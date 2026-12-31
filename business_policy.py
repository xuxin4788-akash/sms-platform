"""Explicit channel assignments. Missing policy means legacy routing and limits."""
from auth.session import actor_lock_ids, verify_actor, impersonating
from desktop_watch.sessions import owns_work_account
from database.locks import lock_users
import sms_numbers
import hashlib
import json
from flask import g, jsonify, request
from staff.bindings import release_training
from account_grants import COUNTRIES, audit, grants, replace

MANAGEMENT = {
    'create': 'Crear miembros', 'create_data': 'Crear Data Agents',
    'manage': 'Gestionar cuentas', 'voice': 'Asignar telefonía y extensiones',
    'sms': 'Asignar SMS', 'mail': 'Asignar correo', 'data': 'Asignar acceso a datos',
    'export': 'Exportar datos', 'cost': 'Ver costos del equipo',
    'settlement': 'Consultar liquidación del equipo (solo lectura)',
}
EXPORTS = {'export_users', 'bulk_update_passwords', 'export_passwords', 'export_sms_records', 'export_email_records', 'export_teams_stats'}
EDITS = {'update_user', 'delete_user', 'bulk_delete_users', 'bulk_update_passwords'}
CREATES = {'create_user', 'bulk_create_users', 'bulk_import_users'}


def load(db, uid):
    if not uid:
        return {}
    row = db.execute('SELECT settings FROM business_access WHERE uid=?', (uid,)).fetchone()
    return json.loads(row['settings']) if row else {}


def onboarding_enabled(db, team):
    if not team:
        return False
    row = db.execute("""SELECT b.settings FROM users t JOIN business_access b
        ON b.uid=t.id AND b.team_id=t.id WHERE t.id=? AND t.role='team_admin'
        AND t.is_active=1 AND t.deleted_at IS NULL""", (team,)).fetchone()
    return bool(row and allowed(json.loads(row['settings']), 'staff_onboarding'))


def training_access(db, team):
    settings = load(db, team)
    return (onboarding_enabled(db, team)
            and all(allowed(settings, k) is True for k in ('data', 'manage')))


def case_access(db, team):
    row = db.execute("""SELECT b.settings FROM users t JOIN business_access b
        ON b.uid=t.id AND b.team_id=t.id WHERE t.id=? AND t.role='team_admin'
        AND t.is_active=1 AND t.deleted_at IS NULL""", (team,)).fetchone()
    settings = json.loads(row['settings']) if row else {}
    return allowed(settings,'case_import') and allowed(settings,'manage') is True


def allowed(settings, key):
    if key in ('staff_onboarding','case_import','desktop_required'):
        return settings.get(key) is True
    if key == 'settlement':
        return settings.get('settlement') is True and settings.get('cost', True) is True
    return settings.get(key, True)


def settlement_rights(db, user):
    """A grant belongs to the current manager's own billing team only."""
    if user['role'] != 'team_admin':
        return False, False
    row = db.execute("SELECT team_id,settings FROM business_access WHERE uid=?", (user['id'],)).fetchone()
    if not row or row['team_id'] != user['id']:
        return False, False
    settings = json.loads(row['settings'])
    view = allowed(settings, 'settlement')
    return view, view and allowed(settings, 'export') is True


def countries(settings, channel):
    # Only explicit grants authorize destinations. Missing grants never switch
    # a member to the manager's account country.
    return settings.get(channel + '_countries', [])


def voice_bindings(db, uid=None):
    """A route requires one catalogue owner and a matching live account number."""
    rows = db.execute("""SELECT e.id,e.country,e.assigned_to,u.extnumber AS current_number,e.extnumber
        FROM extensions e JOIN users u ON u.id=e.assigned_to
        WHERE u.deleted_at IS NULL""" + (' AND u.id=?' if uid is not None else ''),
        (uid,) if uid is not None else ()).fetchall()
    result = {}
    for row in rows:
        owner = row['assigned_to']
        number = (row['extnumber'] or '').strip().lower()
        cc = (row['country'] or '').strip().lower()
        valid = number and number == (row['current_number'] or '').strip().lower() and cc in COUNTRIES
        result[owner] = (row['id'], cc) if valid and owner not in result else None
    return result


def member(db, user):
    uid = user['id']
    team = user.get('team_creator_id')
    personal = load(db, uid)
    if user.get('role') == 'team_admin':
        team = uid
        # Management rights do not grant the manager a personal sending route.
        personal = dict(channel_id=personal.get('manager_channel_id'))
    cid = personal.get('channel_id')
    sms = _channel_country(db, cid) if cid else ''
    return _routes(personal, load(db, team), sms, voice_bindings(db, uid).get(uid))


def _channel_country(db, channel_id):
    row = db.execute('SELECT country,name FROM sms_api_configs WHERE id=?', (channel_id,)).fetchone()
    return sms_numbers.channel_country(row) if row else ''


def _routes(personal, policy, sms, binding):
    result = dict(personal)
    result.pop('extension', None)
    if binding:
        result['extension'] = binding[0]
    for channel, cc in [('sms', sms), ('voice', binding[1] if binding else '')]:
        result[channel + '_country'] = cc
        result[channel] = bool(cc and allowed(personal, channel) and cc in countries(policy, channel))
    return result


def limit(db, user, channel):
    if channel == 'sms':
        return load(db, user.get('team_creator_id')).get('sms_cap', 0)
    own = load(db, user.get('id')).get(channel + '_limit', 0)
    cap = load(db, user.get('team_creator_id')).get(channel + '_cap', 0)
    return min((n for n in (own, cap) if n > 0), default=0)


def unlimited_routes(settings):
    if settings.get('sms_cap', 0):
        return set()
    return {cc for cc in countries(settings, 'sms')
            if not settings.get('sms_cap_' + cc, 0)}


def can_delegate(settings, key):
    # Managing phones requires account management. Employee service access
    # remains independent, including existing calls and assignments.
    return allowed(settings, key) and (key != 'voice' or allowed(settings, 'manage'))


def user_actions(db, user):
    if user['role'] != 'team_admin':
        return {}
    settings = load(db, user['id'])
    flags = {key: can_delegate(settings, key) for key in MANAGEMENT}
    flags['staff_onboarding'] = onboarding_enabled(db,user['id'])
    flags['auto_voice'] = flags['voice'] and bool(settings.get('voice_countries'))
    return flags


def channel_enabled(db, user, channel):
    if user['role'] == 'admin':
        return True
    if channel in ('sms','voice'):
        return allowed(member(db, user), channel)
    if user['role'] == 'team_member':
        return allowed(load(db,user['id']), channel)
    return True


def guard(db, user):
    endpoint = request.endpoint
    if (user['role'] == 'team_member' and endpoint not in ('get_me','work_shift','work_pulse')
            and not impersonating() and allowed(load(db, user['team_creator_id']), 'desktop_required')
            and not owns_work_account(db, user)):
        return jsonify(desktop_required=True, error='Use el navegador de trabajo con su cuenta / 请用本人专用工作浏览器登录'), 403
    if user['role'] != 'admin' and endpoint in ('send_sms','voice_place_call_route','send_email'):
        channel = {'send_sms':'sms','voice_place_call_route':'voice','send_email':'mail'}[endpoint]
        if not channel_enabled(db, user, channel):
            return jsonify(error='Canal no autorizado para esta cuenta'), 403
    if user['role'] != 'team_admin':
        return
    settings = load(db, user['id'])
    if not settings:
        return
    body = request.get_json(silent=True) or request.form
    if not hasattr(body,'get'):
        return jsonify(error='Solicitud no válida'),400
    if endpoint=='create_user' and body.get('role')=='data_agent' and body.get('assign_extension'):
        return jsonify(error='Data Agent no admite extensión'),400
    checks = []
    if endpoint == 'refill_extensions':
        checks.append('voice')
    if endpoint in EDITS:
        checks.append('manage')
    if endpoint in CREATES:
        checks.append('create_data' if endpoint == 'create_user' and body.get('role') == 'data_agent' else 'create')
    if endpoint in CREATES | {'update_user'}:
        assign = bool(body.get('assign_extension'))
        if endpoint == 'bulk_create_users':
            assign = bool(body.get('assign_extensions'))
        elif endpoint == 'bulk_import_users':
            assign = str(body.get('assign_extensions', '')).lower() in ('true','1','yes','on','eligible')
        if assign or body.get('release_extension'):
            checks.append('voice')
        if assign and endpoint == 'bulk_create_users' and body.get('assign_extensions') is True and not body.get('country') and isinstance(body.get('users'),list) and not any(
                isinstance(row,dict) and row.get('country') for row in (body.get('users') or [])):
            return jsonify(error='Seleccione el país de la extensión / 请选择分机国家'),403
    if endpoint in {'email_app_senders_create', 'email_app_senders_update',
                    'email_app_senders_delete', 'email_app_senders_bulk'}:
        checks.append('mail')
    if endpoint == 'access_settings' and request.method == 'PUT':
        checks.append('data')
    if endpoint == 'set_daily_limit':
        checks.append('mail' if body.get('type') == 'email' else 'sms')
    if endpoint in EXPORTS or request.args.get('export','').strip().lower() in ('1','true','yes'):
        checks.append('export')
    if any(not can_delegate(settings, key) for key in checks):
        return jsonify(error='Operación no autorizada por el administrador'), 403


def save(db, uid, team, settings, previous):
    had_training = uid == team and training_access(db, team)
    db.execute("""INSERT INTO business_access(uid,team_id,settings,voice_country)
        VALUES (?,?,?,?) ON CONFLICT(uid) DO UPDATE SET settings=excluded.settings,
        team_id=excluded.team_id,voice_country=excluded.voice_country""",
        (uid, team, json.dumps(settings), settings.get('voice_country')))
    if had_training and not training_access(db, team):
        release_training(db, team, g.user['id'])
    audit(db, g.user['id'], uid, team, previous, settings)


def assign_extension(db, user, code, ext_id):
    uid = user['id']
    lock = ' FOR UPDATE' if db.db_type == 'postgres' else ''
    row = db.execute("SELECT * FROM extensions WHERE id=? AND country=?" + lock, (ext_id, code)).fetchone()
    if not row or row['assigned_to'] not in (None, uid):
        return False
    number = row['extnumber']
    if db.execute("""SELECT id FROM users WHERE id<>? AND deleted_at IS NULL
            AND LOWER(TRIM(extnumber))=LOWER(TRIM(?))""", (uid, number)).fetchone():
        return False
    db.execute('UPDATE extensions SET assigned_to=NULL WHERE assigned_to=? AND id<>?', (uid, ext_id))
    db.execute('UPDATE extensions SET assigned_to=? WHERE id=?', (uid, ext_id))
    db.execute('UPDATE users SET extnumber=?, updated_at=CURRENT_TIMESTAMP WHERE id=?', (number, uid))
    return True


def staff_routes(api, db):
    """Current assignments only. Keep archived accounts in settlement and history."""
    rows = db.execute("""SELECT u.id,u.username,u.extnumber,u.is_active,
        t.username AS team,t.id AS team_id,t.country,p.settings AS personal,b.settings AS parent
        FROM users u JOIN users t ON u.team_creator_id=t.id AND t.role='team_admin'
        LEFT JOIN business_access p ON p.uid=u.id LEFT JOIN business_access b ON b.uid=t.id
        WHERE u.role='team_member' AND u.deleted_at IS NULL ORDER BY t.username,u.username""").fetchall()
    channels = {}
    bindings = voice_bindings(db)
    channel_map = {r['id']: sms_numbers.channel_country(r) for r in
                   db.execute('SELECT id,country,name FROM sms_api_configs').fetchall()}
    result = []
    for r in rows:
        own = json.loads(r['personal'] or '{}')
        parent = json.loads(r['parent'] or '{}')
        item = {k:r[k] for k in ('id','username','team','extnumber','is_active')}
        routes = _routes(own, parent, channel_map.get(own.get('channel_id'), ''), bindings.get(r['id']))
        for field in ('sms','voice','sms_country','voice_country'):
            item[field] = routes[field]
        key = (item['sms_country'],own.get('channel_id'))
        if key not in channels:
            cfg = api.get_sms_config_for_country(*key)
            channels[key] = cfg['name'] if cfg else None
        item['channel'] = channels[key]
        item['total_cap'] = parent.get('sms_cap',0)
        item['country_cap'] = parent.get('sms_cap_'+key[0],0)
        item.update(mail=allowed(own,'mail'), mail_limit=own.get('mail_limit',0))
        item['version'] = hashlib.sha256(json.dumps([dict(r),item],sort_keys=True).encode()).hexdigest()
        result.append(item)
    return result


def channel_status(db, lo, hi):
    stats = []
    # Aggregate observed activity only, without contacting providers.
    for name, table, route in [('SMS','sms_attempts','quota_country'),
                               ('Infinity','voice_records','country'),('Correo','email_records',"''")]:
        exclude = "AND COALESCE(api_msg,'') NOT LIKE '%simulado%'" if name == 'SMS' else ''
        rows = db.execute(f"""SELECT LOWER(TRIM(COALESCE({route},''))) AS route,status,COUNT(*) AS n,
            MIN(created_at) AS oldest FROM {table}
            WHERE created_at>=? AND created_at<? {exclude} GROUP BY 1,2""",(lo,hi)).fetchall()
        groups = {}
        for row in rows:
            if row['status'] in ('simulated','suppressed'):
                continue
            bucket = groups.setdefault(row['route'], dict(total=0,failed=0,pending=0))
            bucket['total'] += row['n']
            if row['status'] == 'failed':
                bucket['failed'] += row['n']
            elif row['status'] in ('no-answer','busy','canceled'):
                bucket['unanswered'] = bucket.get('unanswered', 0) + row['n']
            elif row['status'] in ('initiated','pending','verifying','ringing','answered'):
                bucket['pending'] += row['n']
                bucket['oldest'] = min(row['oldest'], bucket.get('oldest', row['oldest']))
        if not groups:
            groups[''] = dict(total=0,failed=0,pending=0)
        stats.extend(dict(channel=name,country=code,**values) for code,values in groups.items())
    return stats


def bulk_staff_policy(api, db, body):
    """One field, one active team and one transaction. Preserve all routes."""
    if not isinstance(body, dict) or set(body) != {'members', 'field', 'value'}:
        return jsonify(error='Solicitud no válida'), 400
    members, field, value = body['members'], body['field'], body['value']
    if not isinstance(members, list) or not 1 <= len(members) <= 500:
        return jsonify(error='Seleccione de 1 a 500 miembros'), 400
    if field in ('mail','sms','voice'):
        valid = type(value) is bool
    else:
        valid = field == 'mail_limit' and type(value) is int and 0 <= value <= 2147483647
    if not valid:
        return jsonify(error='Cambio no permitido'), 400
    versions = {}
    for item in members:
        if not isinstance(item, dict) or type(item.get('id')) is not int or not 0 < item['id'] <= 2147483647 or item['id'] in versions:
            return jsonify(error='Miembro no válido o repetido'), 400
        versions[item['id']] = item.get('version')
    def selection():
        return db.execute("SELECT id, team_creator_id, extnumber FROM users WHERE id IN (" +
                      ','.join('?' for _ in versions) + ") AND role='team_member' AND is_active=1 AND deleted_at IS NULL",
                      tuple(versions)).fetchall()
    rows = selection()
    teams = {r['team_creator_id'] for r in rows}
    if len(rows) != len(versions) or len(teams) != 1 or None in teams:
        return jsonify(error='Seleccione miembros activos del mismo equipo'), 409
    team = teams.pop()
    lock_users(db, g.user['id'], team, *versions)
    rows = selection()
    if len(rows) != len(versions) or any(r['team_creator_id'] != team for r in rows):
        return jsonify(error='Equipo modificado'), 409
    if not db.execute("SELECT id FROM users WHERE id=? AND role='team_admin' AND is_active=1 AND deleted_at IS NULL", (team,)).fetchone():
        return jsonify(error='Equipo inactivo'), 409
    current = {r['id']:r for r in staff_routes(api, db) if r['id'] in versions}
    parent = load(db, team)
    pending = []
    for row in rows:
        uid = row['id']
        entry = current.get(uid)
        if not entry or versions[uid] != entry['version']:
            return jsonify(error='Los permisos cambiaron. Actualice la lista.'), 409
        old = load(db, uid)
        if field in ('sms','voice') and value:
            code = entry[field+'_country']
            if not code:
                return jsonify(error='Sin ruta asignada / 未绑定线路'),409
            if code not in countries(parent, field):
                return jsonify(error='País fuera de la delegación del equipo'), 403
            if field == 'sms':
                cfg = api.get_sms_config_for_country(code, old.get('channel_id')) if old.get('channel_id') else None
                if not api.sms_audit.ready(cfg):
                    return jsonify(error='Revise el canal SMS de ' + entry['username']), 409
            else:
                cfg = api.get_voice_config(code)
                binding = db.execute('''SELECT id FROM extensions WHERE country=? AND assigned_to=?
                              AND extnumber=?''' + (' FOR UPDATE' if db.db_type=='postgres' else ''),
                              (code,uid,row['extnumber'])).fetchone()
                if (not api._infinity_ready(cfg) or cfg.get('country') != code or not binding
                        or not row['extnumber'] or old.get('extension',binding['id']) != binding['id']):
                    return jsonify(error='Revise la telefonía de ' + entry['username']), 409
        if old.get(field, 0 if field.endswith('_limit') else True) != value:
            pending.append((uid,old))
    for uid, old in pending:
        save(db, uid, team, {**old,field:value}, old)
    db.commit()
    if pending:
        api.invalidate_stats_cache()
    return jsonify(changed=len(pending))


def install_operations(api, archive_report):
    @api.app.put('/api/admin/operations/staff')
    @api.admin_required
    def update_staff():
        return bulk_staff_policy(api, api.get_db(), request.get_json(silent=True))

    @api.app.get('/api/admin/operations')
    @api.admin_required
    def operations():
        from datetime import datetime, timezone
        db = api.get_db()
        view = request.args.get('view','audit')
        if view == 'staff':
            return jsonify(rows=staff_routes(api,db))
        today = datetime.now(timezone.utc).astimezone(api.VE_TZ).date().isoformat()
        start, end = (v or today for v in api.date_range_params())
        try:
            lo, hi = api.ve_day_utc_bounds(start,end)
            if lo >= hi:
                raise ValueError()
        except (ValueError, OverflowError):
            return jsonify(error='Fechas no válidas'), 400
        if view == 'channels':
            rows = channel_status(db,lo,hi)
            for row in rows:
                if row.get('oldest'):
                    row['oldest'] = api._utc_to_ve(row['oldest'])
            return jsonify(rows=rows, mail_paused=api.email_paused(api.get_email_config()))
        page = request.args.get('page',1,type=int)
        if view == 'archive' and 1 <= page <= 100000:
            return jsonify(archive_report(api,db,lo,hi,page,request.args.get('q','').strip().lower()[:100]))
        if view != 'audit' or not 1 <= page <= 100000:
            return jsonify(error='Filtro no válido'),400
        search = request.args.get('q','').strip().lower()[:100]
        params = [lo,hi]
        where = 'h.created_at>=? AND h.created_at<?'
        if search:
            where += ' AND (LOWER(a.username) LIKE ? OR LOWER(u.username) LIKE ? OR LOWER(t.username) LIKE ?)'
            params.extend(['%'+search+'%']*3)
        rows = db.execute(f"""SELECT h.id,h.created_at,a.username AS actor,u.username AS subject,
            t.username AS team,h.previous,h.current_grants FROM access_history h
            LEFT JOIN users a ON a.id=h.actor_id LEFT JOIN users u ON u.id=h.subject_id
            LEFT JOIN users t ON t.id=h.team_id AND t.role='team_admin'
            WHERE {where} ORDER BY h.created_at DESC,h.id DESC LIMIT 51 OFFSET ?""",
            params+[(page-1)*50]).fetchall()
        return jsonify(rows=[dict(dict(r),created_at=api._utc_to_ve(r['created_at'])) for r in rows[:50]],
                       more=len(rows)>50)

    @api.app.after_request
    def protect_operations(response):
        if request.endpoint in ('operations','update_staff','admin_settlement','team_settlement','team_export_check','get_me'):
            response.headers['Cache-Control'] = 'private, no-store'
        return response


def install(api, archive_report):
    install_operations(api, archive_report)
    @api.app.route('/api/users/<int:uid>/policy', methods=['GET','PUT'])
    @api.manager_required
    def account_policy(uid):
        db = api.get_db()
        write = request.method == 'PUT'
        if write:
            before = db.execute('SELECT team_creator_id FROM users WHERE id=?', (uid,)).fetchone()
            parent_id = before['team_creator_id'] if before else None
            lock_users(db, *actor_lock_ids(g.user), parent_id, uid)
            if not verify_actor(db, g.user):
                return jsonify(error='Acceso denegado'), 403
        row = db.execute("""SELECT id,username,role,team_creator_id,country,extnumber,permissions,
                            is_active FROM users WHERE id=? AND deleted_at IS NULL""", (uid,)).fetchone()
        if not row or row['role'] in ('admin','staff_member'):
            return jsonify(error='Cuenta no disponible'), 404
        user = dict(row)
        leader = user['role'] == 'team_admin'
        team = uid if leader else user['team_creator_id']
        root = g.user['role'] == 'admin'
        if not root and (team != g.user['id'] or (leader and write)):
            return jsonify(error='Acceso denegado'), 403
        if write and user['team_creator_id'] != parent_id:
            return jsonify(error='Equipo modificado'), 409
        config = load(db, uid)
        parent = load(db, team)
        previous = dict(config=config, team=team, role=user['role'],
                        extension=user['extnumber'], parent=parent, permissions=user['permissions'])
        if write:
            body = request.get_json(silent=True) or {}
            if not isinstance(body, dict) or body.get('previous') != previous:
                return jsonify(error='Configuración modificada. Abra Permisos de nuevo.'), 409
            patch = body.get('changes')
            if not isinstance(patch, dict) or not patch:
                return jsonify(error='Sin cambios'), 400
            if user['role'] not in ('team_admin','team_member') or not team or not user['is_active']:
                return jsonify(error='Se requiere una cuenta activa con equipo'), 400
            if not db.execute("""SELECT id FROM users WHERE id=? AND role='team_admin'
                    AND is_active=1 AND deleted_at IS NULL""", (team,)).fetchone():
                return jsonify(error='Equipo inactivo'), 409
            flags = (set(MANAGEMENT) | {'work_watch','staff_onboarding','case_import','desktop_required'}) if leader else {'sms','mail','voice'}
            nums = {'manager_channel_id','sms_cap','mail_cap', *('sms_cap_' + cc for cc in COUNTRIES)} if leader else {'mail_limit','extension','channel_id'}
            extra = {'sms_countries','voice_countries'} if leader else {'sms_country','voice_country'}
            if set(patch) - flags - nums - extra:
                return jsonify(error='Campo no autorizado'), 400
            for key, value in patch.items():
                if key in flags and type(value) is not bool:
                    return jsonify(error='Indicador inválido'), 400
                if key in nums and (type(value) is not int or not 0 <= value <= 2147483647):
                    return jsonify(error='Cantidad inválida'), 400
                if key in extra:
                    items = value if leader else [value]
                    if not isinstance(items,list) or any(not isinstance(c,str) or c not in COUNTRIES for c in items):
                        return jsonify(error='País no válido'), 400
            updated = {**config, **patch}
            if leader:
                if patch.get('voice') and not allowed(updated,'manage'):
                    return jsonify(error='Active Gestionar cuentas / 请先开启账户管理权限'), 400
                if patch.get('manage') is False:
                    updated['voice'] = False
                if patch.get('manager_channel_id'):
                    cid = patch['manager_channel_id']
                    cc = _channel_country(db, cid)
                    if cc not in countries(updated,'sms'):
                        return jsonify(error='País SMS no autorizado / 未授权该短信国家'), 403
                    if not api.sms_audit.ready(api.get_sms_config_for_country(cc, cid)):
                        return jsonify(error='Canal SMS no disponible / 短信通道不可用'), 409
                newly_free = sorted(unlimited_routes(updated) - unlimited_routes(config))
                if newly_free and body.get('confirm_unlimited') != newly_free:
                    return jsonify(error='Confirme los países sin límite de SMS.',
                                   unlimited=newly_free), 409
                if patch.get('settlement') and not allowed(updated,'cost'):
                    return jsonify(error='Active Ver costos del equipo para consultar la liquidación.'), 400
                if patch.get('cost') is False:
                    updated['settlement'] = False
                if set(patch) & {'voice_countries','sms_countries'}:
                    for ch in ('sms','voice'):
                        updated.setdefault(ch+'_countries', [])
                    rights = sorted(['delegate_'+ch, c] for ch in ('sms','voice')
                                    for c in set(updated[ch+'_countries']))
                    replace(db, g.user['id'], uid, team, rights)
            else:
                for ch, fields in [('voice',{'voice','voice_country','extension'}),
                                   ('sms',{'sms','sms_country','channel_id'}),
                                   ('mail',{'mail','mail_limit'})]:
                    if not fields.intersection(patch):
                        continue
                    if not root and not can_delegate(parent, ch):
                        return jsonify(error='Asignación no autorizada'), 403
                    if ch == 'voice' and patch.get('extension') == 0:
                        if patch.get('voice') is not False or 'voice_country' in patch:
                            return jsonify(error='Desactive telefonía para liberar la extensión'), 400
                        db.execute('UPDATE extensions SET assigned_to=NULL WHERE assigned_to=?', (uid,))
                        db.execute("UPDATE users SET extnumber='', updated_at=CURRENT_TIMESTAMP WHERE id=?", (uid,))
                        updated.pop('extension', None)
                        updated.pop('voice_country', None)
                        continue
                    if ch == 'mail':
                        continue
                    if not allowed(updated,ch) and set(patch).intersection(fields - {ch}):
                        return jsonify(error='Active el canal antes de cambiar la ruta'), 400
                    if not allowed(updated,ch):
                        continue
                    code = patch.get(ch+'_country')
                    if ch == 'voice' and not code:
                        binding = voice_bindings(db, uid).get(uid)
                        if not binding:
                            return jsonify(error='Seleccione una extensión / 请选择分机'), 409
                        updated['extension'], code = binding
                    if ch == 'sms' and not updated.get('channel_id'):
                        return jsonify(error='Seleccione un canal SMS / 请选择短信通道'), 409
                    if ch == 'sms' and 'sms_country' not in patch and updated.get('channel_id') is not None:
                        code = _channel_country(db, updated['channel_id'])
                        if not code:
                            return jsonify(error='Canal SMS no disponible'), 409
                    if code not in countries(parent,ch):
                        return jsonify(error='País fuera de la delegación del equipo'), 403
                    if ch == 'sms':
                        cfg = api.get_sms_config_for_country(code, updated.get('channel_id'))
                        if not api.sms_audit.ready(cfg):
                            return jsonify(error='Canal SMS incompleto o inactivo'), 409
                        updated.update(sms_country=code, channel_id=cfg['id'])
                    else:
                        cfg = api.get_voice_config(code)
                        if not api._infinity_ready(cfg) or cfg.get('country') != code:
                            return jsonify(error='Infinity no disponible para este país'), 409
                        ext = updated.get('extension')
                        if not ext:
                            old = db.execute("""SELECT id FROM extensions WHERE country=? AND assigned_to=?
                                          AND extnumber=?""", (code,uid,user['extnumber'])).fetchone()
                            ext = old['id'] if old else None
                        if not ext or not assign_extension(db,user,code,ext):
                            return jsonify(error='Seleccione una extensión disponible del país'), 409
                        updated.update(voice_country=code, extension=ext)
            if leader and updated.get('work_watch',False) != config.get('work_watch',False):
                ids = [r['uid'] for r in db.execute('SELECT uid FROM work_watch WHERE team=?',(team,)).fetchall()]
                api.work_watch.stop_many(db,ids)
            if leader and allowed(config,'staff_onboarding') and patch.get('staff_onboarding') is False:
                db.execute("""UPDATE users SET session_token=NULL WHERE team_creator_id=?
                              AND role IN ('hr_recruiter','trainer')""",(team,))
            save(db,uid,team,updated,config)
            db.commit()
            api.invalidate_stats_cache()
            return jsonify(ok=True)

        # No credentials or provider secrets leave the server.
        channels = []
        extensions = []
        if user['role'] == 'team_member' or (leader and root):
            for code in (COUNTRIES if leader else countries(parent,'sms')):
                for r in db.execute('SELECT * FROM sms_api_configs WHERE is_active=1 ORDER BY id').fetchall():
                    if (api.normalize_country(r['country']) or code) == code and api._sms_row_matches_country(r,code):
                        channels.append(dict(id=r['id'],name=r['name'],country=code,
                            ready=api.sms_audit.ready(dict(r))))
        if user['role'] == 'team_member':
            for r in db.execute("""SELECT id,country,extnumber,assigned_to FROM extensions
                    WHERE assigned_to IS NULL OR assigned_to=? ORDER BY country,extnumber""",(uid,)).fetchall():
                if (root or can_delegate(parent,'voice')) and r['country'] in countries(parent,'voice'):
                    extensions.append(dict(id=r['id'],country=r['country'],number=r['extnumber'],mine=r['assigned_to']==uid))
        pages = [p['id'] for p in api.AVAILABLE_PAGES if p['id'] not in api.ADMIN_ONLY_PAGES
                 and (p['id'] != 'agent-report' or user['role'] == 'team_admin')]
        history = db.execute('''SELECT actor_id,created_at,previous,current_grants FROM access_history
            WHERE subject_id=? AND team_id=? AND current_grants NOT LIKE '%"training_accounts"%'
            ORDER BY id DESC LIMIT 10''',(uid,team)).fetchall()
        count = db.execute('''SELECT COUNT(*) n FROM users WHERE team_creator_id=? AND role='team_member'
            AND is_active=1 AND deleted_at IS NULL''',(team,)).fetchone()['n'] if leader else 0
        selected = api.get_team_sms_config(uid) if user['role']=='team_member' else None
        return jsonify(previous=previous, countries=COUNTRIES, management=MANAGEMENT,
             history=[dict(dict(h), created_at=api._utc_to_ve(h['created_at'])) for h in history],
             members=count, sms_name=(selected or {}).get('name'),
             root=root, active=bool(user['is_active']), name=user['username'], channels=channels,
             extensions=extensions, pages=pages, menu=api._resolve_user_permissions(user),
             staged=grants(db,uid) if leader else [],
             effective=member(db,user) if user['role']=='team_member' else {},
             country_cap=parent.get('sms_cap_' + member(db,user)['sms_country'], 0) if user['role']=='team_member' else 0,
             limits={k:fn(db,user) for k,fn in [('sms',api.effective_daily_sms_limit),
                           ('mail',api.effective_daily_email_limit)]} if user['role']=='team_member' else {})

    @api.app.after_request
    def hide_team_costs(response):
        user = getattr(g,'user',None)
        if response.status_code < 500 and user and user['role']=='team_admin' and request.endpoint != 'account_policy' and response.is_json and not allowed(load(api.get_db(),user['id']),'cost'):
            def hide(obj):
                if isinstance(obj,list):
                    return [hide(x) for x in obj]
                if isinstance(obj,dict):
                    return {k:hide(v) for k,v in obj.items() if 'cost' not in k and 'price' not in k}
                return obj
            response.set_data(api.app.json.dumps(hide(response.get_json())))
        return response


def explicit_menu(db, uid):
    return bool(db.execute('SELECT uid FROM explicit_menu WHERE uid=?',(uid,)).fetchone())
