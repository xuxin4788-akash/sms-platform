"""Delegation settings and isolated, read-only Data Agent reports."""
from auth.session import actor_lock_ids, verify_actor
from database.locks import lock_users
from staff.bindings import lock_lifecycle
import csv
import io
from datetime import datetime, timedelta, timezone

from flask import Response, g, jsonify, request

# Preserve the public entry points used by existing integrations and maintenance tools.
from account_grants import pool_ids, COUNTRIES, LEAD, MEMBER_BUNDLE, audit, grants, init_policy, replace, revoke


DETAIL_FIELDS = {
    'read_sms': 'r.phone AS telefono, r.content AS mensaje',
    'read_mail': 'r.recipient_email AS destinatario, r.subject AS asunto, r.body AS mensaje',
}

REPORTS = {
    'read_sms': ('sms_attempts', 'SMS', 'r.status, r.billed_segments AS segmentos, r.retry_index AS reintento'),
    'read_voice': ('voice_records', 'Llamadas locales', 'r.status, r.duration AS segundos'),
    'read_mail': ('email_records', 'Correos', 'r.status'),
}


LIVE_SCOPE = """ AND d.is_active=1 AND d.deleted_at IS NULL
            AND t.role='team_admin' AND t.is_active=1 AND t.deleted_at IS NULL
            AND m.role='team_member' AND m.is_active=1 AND m.deleted_at IS NULL"""

AGENT_SCOPE = """ FROM access_grants a
            JOIN users d ON d.id=a.subject_id AND d.team_creator_id=a.team_id
            JOIN users t ON t.id=a.team_id
            JOIN users m ON m.team_creator_id=t.id AND CAST(m.id AS TEXT)=a.resource
            WHERE d.id=? AND d.role='data_agent'""" + LIVE_SCOPE


def agent_scope(db, uid):
    """Derive trainer grants from the live pool, never from legacy personal rows."""
    import business_policy as policy
    row = db.execute("SELECT team_creator_id FROM users WHERE id=? AND role='trainer'", (uid,)).fetchone()
    if not row or not policy.training_access(db, row['team_creator_id']):
        return AGENT_SCOPE
    caps = MEMBER_BUNDLE
    if policy.allowed(policy.load(db,row['team_creator_id']),'export') is True:
        caps += ('read_export',)
    actions = ' UNION ALL '.join("SELECT '"+cap+"' AS capability" for cap in caps)
    return f""" FROM users d JOIN users t ON t.id=d.team_creator_id
        JOIN access_grants l ON l.subject_id=d.id AND l.team_id=t.id AND l.capability='group_lead' AND l.resource=''
        JOIN access_grants p ON p.subject_id=t.id AND p.team_id=t.id AND p.capability='training_account'
        JOIN users m ON m.team_creator_id=t.id AND CAST(m.id AS TEXT)=p.resource
        CROSS JOIN ({actions}) a WHERE d.id=? AND d.role='trainer'
        AND (a.capability<>'read_export' OR EXISTS (
            SELECT 1 FROM access_grants x WHERE x.subject_id=d.id AND x.team_id=t.id
            AND x.capability='read_export' AND x.resource=''))""" + LIVE_SCOPE


def other_leads(db, uid, team, include_pool=True):
    """Find existing assignments, excluding ordinary Data Agents and this editor's target."""
    owners = {row['resource']: row['username'] for row in db.execute("""
        SELECT DISTINCT a.resource, d.username
        FROM access_grants a
        JOIN access_grants l ON l.subject_id=a.subject_id AND l.team_id=a.team_id
             AND l.capability='group_lead' AND l.resource=''
        JOIN users d ON d.id=l.subject_id AND d.team_creator_id=l.team_id
        JOIN users m ON m.team_creator_id=l.team_id AND CAST(m.id AS TEXT)=a.resource
        WHERE a.team_id=? AND a.subject_id<>? AND a.capability IN ('read_sms','read_voice','read_mail')
          AND d.role='data_agent' AND d.deleted_at IS NULL
          AND m.role='team_member' AND m.is_active=1 AND m.deleted_at IS NULL
        ORDER BY a.resource,d.username""", (team, uid)).fetchall()}
    if include_pool:
        owners.update({str(mid): 'Capacitación' for mid in pool_ids(db,team)})
    return owners


def lead_members(db, uid, team):
    """Require a live team, an explicit delegation and complete member assignments."""
    import business_policy as policy
    settings = policy.load(db, team)
    if not all(policy.allowed(settings, k) for k in ('data','manage')):
        return set()
    placeholders = ','.join('?' for _ in MEMBER_BUNDLE)
    rows = db.execute("SELECT m.id" + agent_scope(db,uid) + f"""
        AND t.id=? AND EXISTS (SELECT 1 FROM access_grants x
            WHERE x.subject_id=d.id AND x.team_id=t.id AND x.capability='group_lead' AND x.resource='')
        AND a.capability IN ({placeholders})
        GROUP BY m.id HAVING COUNT(*)=?""", (uid,team,*MEMBER_BUNDLE,len(MEMBER_BUNDLE))).fetchall()
    return {r['id'] for r in rows}


def voice_members(db, uid):
    """Live per-member voice grants, including independent audio/export capabilities."""
    rows = db.execute("""SELECT m.id,m.username,t.id AS team_id,t.username AS team,
        MAX(CASE WHEN a.capability='read_audio' THEN 1 ELSE 0 END) AS audio,
        MAX(CASE WHEN a.capability='read_export' THEN 1 ELSE 0 END) AS csv"""
        + agent_scope(db,uid) + """ GROUP BY m.id,m.username,t.id,t.username
        HAVING MAX(CASE WHEN a.capability='read_voice' THEN 1 ELSE 0 END)=1""",(uid,)).fetchall()
    return {str(r['id']):dict(r) for r in rows}


# Constant SQL, never derived from request parameters. Match the call-time team
# as well as the employee so a transfer cannot reveal the previous team's calls.
MANAGER_SCOPE = """ FROM users m JOIN users t ON t.id=m.team_creator_id
            CROSS JOIN (SELECT 'read_sms' AS capability UNION ALL SELECT 'read_mail'
                        UNION ALL SELECT 'read_voice' UNION ALL SELECT 'read_export') a
            WHERE t.role='team_admin' AND t.is_active=1 AND t.deleted_at IS NULL
            AND m.role='team_member' AND m.is_active=1 AND m.deleted_at IS NULL"""


def overview_data(db, uid, team, lo, hi, routes, can_export, *, parse_time=None, manager=False, selected=(), export=False, counts_only=False):
    """Only service activity for currently assigned members, no settlement fields."""
    import infinity_archive as archive
    from collections import defaultdict

    if manager:
        scope, params = MANAGER_SCOPE, ()
        if team is not None:
            scope += ' AND t.id=?'
            params = (team,)
    else:
        scope, params = agent_scope(db,uid), (uid,)
    people = {}
    team_ids = {}
    rights = defaultdict(set)
    grants_sql = "SELECT m.id,m.username,m.country,t.username AS team,t.id AS team_id,a.capability" + scope
    if not counts_only:
        # Join one current leader per scoped member. Do not multiply activity by grant count.
        grants_sql = """WITH visible AS (""" + grants_sql + """), owners AS (
            SELECT a.team_id,a.resource,MIN(d.username) AS lead_name
            FROM access_grants a
            JOIN access_grants l ON l.subject_id=a.subject_id AND l.team_id=a.team_id
                AND l.capability='group_lead' AND l.resource=''
            JOIN users d ON d.id=a.subject_id AND d.team_creator_id=a.team_id
            WHERE a.capability IN ('read_sms','read_voice','read_mail')
              AND d.role='data_agent' AND d.is_active=1 AND d.deleted_at IS NULL
            GROUP BY a.team_id,a.resource HAVING COUNT(DISTINCT d.id)=1
        )
        SELECT v.*,CASE WHEN EXISTS (SELECT 1 FROM access_grants p WHERE p.team_id=v.team_id
            AND p.subject_id=v.team_id AND p.capability='training_account' AND p.resource=CAST(v.id AS TEXT))
            THEN 'Capacitación' ELSE o.lead_name END AS lead_name FROM visible v LEFT JOIN owners o
          ON o.team_id=v.team_id AND o.resource=CAST(v.id AS TEXT)"""
    for grant in db.execute(grants_sql, params).fetchall():
        mid = grant['id']
        team_ids[mid] = grant['team_id']
        cap = grant['capability']
        rights[mid].add(cap)
        if cap in REPORTS:
            row = people.setdefault(mid, dict(id=mid, name=grant['username'], team=grant['team'],
                                              country=(grant['country'] or '').upper()))
            if not counts_only:
                row['lead_name'] = grant['lead_name']
            if cap == 'read_voice':
                row.update(calls=0, answered=0, seconds=0, connected_seconds=0, long_calls=0,
                           recordings=0, extensions=[], routes=[], first='', last='', unique_calls=0)
            elif cap == 'read_sms':
                row.update(sms=0, sms_ok=0, sms_failed=0, segments=0, unique_sms=0)
            elif cap == 'read_mail':
                row.update(mail=0, mail_ok=0, mail_failed=0)
    if selected:
        if not set(selected) <= {str(k) for k in people}:
            raise PermissionError('Sin autorización')
        people = {k:v for k,v in people.items() if str(k) in selected}
    for mid,row in people.items():
        row['export'] = can_export and 'read_export' in rights[mid]
    if not counts_only and people:
        from staff.attribution import current_numbers
        numbers = current_numbers(db, people.keys())
        for mid, row in people.items():
            row['staff_number'] = numbers.get((mid, team_ids[mid]), ('', False))[0]
    if export and (not people or not all(r['export'] for r in people.values())):
        raise PermissionError('Exportación no autorizada')

    if not counts_only:
        import work_watch
        work_watch.statistics(db,{mid:r for mid,r in people.items()
                                  if manager or set(MEMBER_BUNDLE)<=rights[mid]},lo,hi,
                              routes=routes,parse_time=parse_time)
    for service in ('sms','mail'):
        cap = 'read_'+service
        if not any(cap in rights[mid] for mid in people):
            continue
        # Recheck the live grants in the aggregation statement, even when
        # the caller has already restricted the member selection.
        source = f"""{REPORTS[cap][0]} r WHERE r.created_at>=? AND r.created_at<?
            AND r.created_by IN (SELECT m.id {scope} AND a.capability=?)"""
        args = (lo,hi,*params,cap)
        if selected:
            source += " AND r.created_by IN (" + ",".join("?" for _ in people) + ")"
            args += tuple(people)
        if counts_only:
            # Quality only consumes action totals. No distinct or billing work.
            sql = f"SELECT r.created_by AS id, COUNT(*) AS {service} FROM {source} GROUP BY r.created_by"
        elif service == 'sms' and db.db_type == 'postgres':
            # Exact distinct destinations, with narrow hash groups instead of
            # sorting the full attempt payload (including billing expressions).
            sql = f"""SELECT id, SUM(n) AS sms, SUM(ok) AS sms_ok, SUM(failed) AS sms_failed,
                       SUM(segments) AS segments, COUNT(phone) AS unique_sms
                FROM (SELECT r.created_by AS id, NULLIF(r.phone,'') AS phone,
                        COUNT(*) AS n, COUNT(*) FILTER (WHERE r.status IN ('sent','delivered')) AS ok,
                        COUNT(*) FILTER (WHERE r.status='failed') AS failed,
                        SUM(r.billed_segments) AS segments
                      FROM {source} GROUP BY r.created_by,NULLIF(r.phone,'')) per_phone
                GROUP BY id"""
        else:
            extra = ",SUM(r.billed_segments) AS segments,COUNT(DISTINCT NULLIF(r.phone,'')) AS unique_sms" if service=='sms' else ''
            ok = "r.status IN ('sent','delivered')" if service=='sms' else "r.status='sent'"
            sql = f"""SELECT r.created_by AS id,COUNT(*) AS {service},
                SUM(CASE WHEN {ok} THEN 1 ELSE 0 END) AS {service}_ok,
                SUM(CASE WHEN r.status='failed' THEN 1 ELSE 0 END) AS {service}_failed {extra}
                FROM {source} GROUP BY r.created_by"""
        for result in db.execute(sql,args).fetchall():
            row = people.get(result['id'])
            if row and service in row:
                row.update({k:int(result[k] or 0) for k in result.keys() if k!='id'})

    coverage = []
    windows = {}
    def local(dt):
        return (dt-timedelta(hours=4)).isoformat(' ',timespec='seconds')

    if any('calls' in r for r in people.values()):
        for cfg in routes():
            cc, src = cfg['country'],archive.source(cfg)
            point = db.execute('SELECT first_start,through_utc FROM infinity_progress WHERE source=? AND country=?',
                               (src,cc)).fetchone()
            begin = max(datetime.fromisoformat(lo),datetime.fromisoformat(str(point['first_start']))) if point else None
            stop = min(datetime.fromisoformat(hi),datetime.fromisoformat(str(point['through_utc']))) if point else None
            if not point or begin >= stop:
                coverage.append(cc.upper()+' · Sin cobertura')
                continue
            windows[cc] = dict(start=local(begin),end=local(stop-timedelta(seconds=1)))
            coverage.append(cc.upper()+' · '+local(begin)+' → '+local(stop))
            dest = "raw_json::jsonb->>'destnumber'" if db.db_type == 'postgres' else "json_extract(raw_json,'$.destnumber')"
            audio = "raw_json::jsonb->>'recordfilename'" if db.db_type == 'postgres' else "json_extract(raw_json,'$.recordfilename')"
            ext_list = "string_agg(DISTINCT extension, ',')" if db.db_type == 'postgres' else 'group_concat(DISTINCT extension)'
            sql = f"""SELECT account_id, {ext_list} AS extensions,
                 MIN(started_at) AS first_call, MAX(started_at) AS last_call,
                 COUNT(*) AS calls,SUM(answered) AS answered,SUM(seconds) AS seconds,
                 SUM(CASE WHEN answered=1 THEN seconds ELSE 0 END) AS connected_seconds,
                 SUM(CASE WHEN answered=1 AND seconds>30 THEN 1 ELSE 0 END) AS long_calls,
                 SUM(CASE WHEN TRIM(COALESCE({audio},''))<>'' THEN 1 ELSE 0 END) AS recordings,
                 COUNT(DISTINCT NULLIF({dest},'')) AS unique_calls
                 FROM infinity_cdr
                 WHERE source=? AND country=? AND started_at>=? AND started_at<? AND binding='matched'
                 AND TRIM(COALESCE(account_name,''))<>'' AND TRIM(COALESCE(team_name,''))<>''
                 AND (account_id,team_id) IN (SELECT m.id,t.id {scope} AND a.capability='read_voice')
                 GROUP BY account_id"""
            records = db.execute(sql,(src,cc,archive.stamp(begin),archive.stamp(stop),*params))
            for call in records.fetchall():
                row = people.get(call['account_id'])
                if not row or 'calls' not in row:
                    continue
                first = local(datetime.fromisoformat(str(call['first_call'])))
                last = local(datetime.fromisoformat(str(call['last_call'])))
                row['first'] = min(row['first'] or first,first)
                row['last'] = max(row['last'],last)
                for key in ('calls','answered','seconds','connected_seconds','long_calls','recordings','unique_calls'):
                    row[key] += int(call[key])
                row['routes'].append(cc)
                row['extensions'].extend(call['extensions'].split(','))
    for mid,row in people.items():
        if 'calls' in row:
            row['extensions'] = ', '.join(sorted(set(row['extensions'])))
            row['missed'] = row['calls']-row['answered']
            row['rate'] = round(100*row['answered']/row['calls'],2) if row['calls'] else 0
            row['average'] = round(row['connected_seconds']/row['answered']) if row['answered'] else 0
    return people, coverage, windows


def export_promises(db, uid, team, routes, can_export, rights, scope):
    from reports.promises import summarize_member_promises
    from staff.attribution import current_numbers

    if not team or can_export is not True:
        return jsonify(error='Acceso denegado'), 403
    allowed = lead_members(db, uid, team)
    exports = {resource for capability, resource in rights if capability == 'read_export'}
    # Resolve names against live team-scoped grants, including the derived training pool.
    rows = db.execute("SELECT m.id,m.username" + scope +
                      " AND t.id=? AND a.capability='read_export' ORDER BY m.username",
                      (uid, team)).fetchall()
    accounts = {str(r['id']): r['username'] for r in rows
                if r['id'] in allowed and str(r['id']) in exports}
    if not accounts:
        return jsonify(error='Acceso denegado'), 403
    if 'export' not in request.args:
        return jsonify(error='Se requiere exportar'), 400
    selected = list(dict.fromkeys(request.args.getlist('member'))) or list(accounts)
    if any(not mid.isascii() or not mid.isdecimal() or mid.startswith('0') for mid in selected):
        return jsonify(error='Cuenta no válida'), 400
    if any(mid not in accounts for mid in selected):
        return jsonify(error='Acceso denegado'), 403

    ids = [int(mid) for mid in selected]
    utc_now = datetime.now(timezone.utc).replace(tzinfo=None)
    now = utc_now - timedelta(hours=4)
    numbers = current_numbers(db, ids)
    stats = summarize_member_promises(db, routes(), ids, utc_now)
    rows = [(accounts[str(mid)], numbers.get((mid, team), ('', False))[0], stats[mid]) for mid in ids]
    return promise_workbook(rows, now)


def promise_workbook(rows, now):
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = 'Promesas'
    sheet.append(['Cuenta', 'Empleado vinculado', 'Contactos', 'Promesas', 'Vencidas', 'Cumplidas',
                  'Próximas', 'Sin promesa', 'Vencidas (%)', 'Máx. atraso (días)', 'Últ. contacto VE'])
    fields = ('total_contacts', 'promised', 'overdue', 'promised_done', 'upcoming', 'no_promise')
    total = {key: sum(row[key] for _, _, row in rows) for key in fields}
    total['overdue_rate'] = round(100 * total['overdue'] / total['promised'], 2) if total['promised'] else 0.0
    total['overdue_days_max'] = max(row['overdue_days_max'] for _, _, row in rows)
    total['last_touch'] = max(row['last_touch'] for _, _, row in rows)
    for index, (name, number, row) in enumerate(rows + [('Total', '', total)], 2):
        sheet.append([name, number, *(row[k] for k in fields), row['overdue_rate'],
                      row['overdue_days_max'], row['last_touch']])
        sheet.cell(index, 9).number_format = '0.00'
    sheet.freeze_panes = 'B2'
    sheet.auto_filter.ref = f'A1:K{len(rows) + 1}'
    info = book.create_sheet('Info')
    info.append(['Generado VE', now.strftime('%Y-%m-%d %H:%M:%S')])
    info.append(['Alcance', 'Solo conteo de promesas, sin datos de clientes'])
    info.append(['Cuentas', len(rows)])
    for page in book:
        for column in page.columns:
            page.column_dimensions[column[0].column_letter].width = 52 if page is info and column[0].column == 2 else 23
            for cell in column:
                if isinstance(cell.value, str):
                    cell.data_type = 's'
    buf = io.BytesIO()
    book.save(buf)
    return Response(buf.getvalue(), mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    headers={'Content-Disposition': f'attachment; filename="promesas-{now.date()}.xlsx"'})


def agent_overview(db, uid, team, lo, hi, start, end, routes, can_export, *, manager=False, parse_time=None):
    export = 'export' in request.args
    selected = request.args.getlist('member')
    try:
        people, coverage, windows = overview_data(
            db, uid, team, lo, hi, routes, can_export, manager=manager,
            selected=selected, export=export, parse_time=parse_time)
    except PermissionError as exc:
        return jsonify(error=str(exc)), 403
    rows = sorted(people.values(),key=lambda r:r['name'].lower())
    if not export:
        today = (datetime.now(timezone.utc) - timedelta(hours=4)).date().isoformat()
        if start <= today <= end and any('calls' in r for r in rows):
            g.report_country = None
        if not manager:
            assigned = lead_members(db, uid, team)
            for row in rows:
                if row['id'] in assigned:
                    row['can_reset'] = True
        return jsonify(rows=rows,start=start,end=end,coverage=coverage,windows=windows)
    if selected:
        # Preserve the table order only after overview_data validates every ID and export grant.
        rows = [people[int(mid)] for mid in dict.fromkeys(selected)]
    from openpyxl import Workbook
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Resumen'
    columns = dict(name='Cuenta',staff_number='Empleado vinculado',team='Equipo',country='País de cuenta',extensions='Extensiones',
                   calls='Llamadas',answered='Conectadas',missed='Sin conexión',rate='Conexión (%)',
                   seconds='Duración (s)',average='Promedio (s)',long_calls='Más de 30 s',
                   recordings='Grabaciones',unique_calls='Destinos únicos',first='Primera VE',last='Última VE',
                   sms='SMS',sms_ok='SMS enviados',sms_failed='SMS fallidos',segments='Segmentos',
                   unique_sms='Números SMS únicos',mail='Correos',mail_ok='Correos enviados',mail_failed='Correos fallidos')
    columns['lead_name'] = 'Líder asignado'
    columns.update(presence='Estado actual',warnings='Alertas de inactividad',logouts='Salidas voluntarias',
                   drops='Desconexiones',offline='Sin conexión (s)',
                   idle_notices='Avisos de 3 min',idle_warnings='Alertas de 10 min',
                   idle_intervals='Intervalos de 3 min',idle_seconds='Inactividad acumulada')
    sheet.append(list(columns.values()))
    for row in rows:
        sheet.append([row.get(k) for k in columns])
        if 'idle_seconds' in row:
            duration = sheet.cell(sheet.max_row,len(columns))
            duration.value = timedelta(seconds=row['idle_seconds'])
            duration.number_format = '[h]:mm:ss'
        for cell in sheet[sheet.max_row]:
            if isinstance(cell.value,str):
                cell.data_type = 's'
    sheet.freeze_panes = 'B2'
    sheet.auto_filter.ref = sheet.dimensions
    for col in sheet.columns:
        sheet.column_dimensions[col[0].column_letter].width = 23
    info = workbook.create_sheet('Cobertura')
    info.append(['Venezuela',start,end])
    for line in coverage:
        info.append([line])
    buf = io.BytesIO()
    workbook.save(buf)
    return Response(buf.getvalue(),mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    headers={'Content-Disposition':f'attachment; filename="resumen-{start}-{end}.xlsx"'})


def install(app, get_db, manager_required, login_required, lock, bounds, local_time, voice_config, get_record, routes, permissions, hash_password, parse_time):
    import business_policy as policy
    import training_pool
    training_pool.install(app, get_db, manager_required, login_required, permissions, local_time, other_leads, lead_members)

    @app.route('/api/access/<int:uid>', methods=['GET', 'PUT'])
    @manager_required
    def access_settings(uid):
        db = get_db()
        write = request.method == 'PUT'
        target = db.execute("""SELECT role,team_creator_id,username FROM users
            WHERE id=? AND is_active=1 AND deleted_at IS NULL""", (uid,)).fetchone()
        admin = g.user['role'] == 'admin'
        if not target or target['role'] not in ('team_admin', 'data_agent', 'trainer'):
            return jsonify(error='Cuenta no disponible'), 404
        leader = target['role'] == 'team_admin'
        team = uid if leader else target['team_creator_id']
        if not admin and ((leader and write) or team != g.user['id']):
            return jsonify(error='Acceso denegado'), 403
        if not team or not db.execute("""SELECT id FROM users WHERE id=? AND role='team_admin'
                AND is_active=1 AND deleted_at IS NULL""", (team,)).fetchone():
            return jsonify(error='Equipo inactivo o ausente'), 409
        trainer = target['role'] == 'trainer'
        if trainer and not admin and not policy.training_access(db, team):
            return jsonify(error='Acceso denegado'), 403
        if trainer:
            actions, options = {}, {}
        elif leader:
            options = COUNTRIES
            actions = {'delegate_voice': 'Telefonía', 'delegate_sms': 'SMS'}
        else:
            actions = {k: v[1] for k, v in REPORTS.items()}
            actions.update(read_sms_detail='Detalle SMS', read_mail_detail='Detalle correo', read_audio='Grabaciones',read_export='Exportación')
            options = {str(r['id']): r['username'] for r in db.execute("""SELECT id,username FROM users
                WHERE team_creator_id=? AND role='team_member' AND is_active=1
                AND deleted_at IS NULL ORDER BY username""", (team,)).fetchall()}
        if write:
            body = request.get_json(silent=True)
            values = body.get('rights', [] if trainer else None) if isinstance(body, dict) else None
            if not isinstance(values, list) or any(
                not isinstance(p, list) or len(p) != 2 or not all(isinstance(x, str) for x in p)
                or p[0] not in actions or p[1] not in options for p in values):
                return jsonify(error='Permisos o destino no válidos'), 400
            members = [] if leader else [int(mid) for _, mid in values]
            edit_pool = 'account_ids' in body or 'pool_previous' in body
            if edit_pool:
                if not trainer or not {'account_ids', 'pool_previous'} <= body.keys():
                    return jsonify(error='Selección inválida'), 400
                if not training_pool.allowed(db, team, g.user, permissions):
                    return jsonify(error='Acceso denegado'), 403
                ids, previous = body['account_ids'], body['pool_previous']
                error = training_pool.validate_selection(db, team, ids, previous)
                if error:
                    return error
                before = pool_ids(db, team)
                members = before + ids
            lock_lifecycle(db, [uid], *actor_lock_ids(g.user), team, *members)
            actor = training_pool.active_actor(db)
            if not actor:
                if edit_pool:
                    return jsonify(error='Los permisos cambiaron. Actualice la página.'), 409
                return jsonify(error='Acceso denegado'),403
            fresh = db.execute('''SELECT role,team_creator_id FROM users
                WHERE id=? AND is_active=1 AND deleted_at IS NULL''', (uid,)).fetchone()
            if not fresh or any(fresh[k] != target[k] for k in ('role', 'team_creator_id')):
                return jsonify(error='Equipo modificado'), 409
            # Reject stale forms and serialize changes with member transfers.
            if body.get('previous') != grants(db, uid) or body.get('team') != team:
                return jsonify(error='Los permisos cambiaron. Actualice la página.'), 409
            if leader:
                old = policy.load(db, uid)
                new = {**old, **{ch+'_countries': sorted({r for k,r in values if k == 'delegate_'+ch})
                                 for ch in ('voice','sms')}}
                policy.save(db,uid,team,new,old)
            else:
                team_policy = policy.load(db,team)
                if not admin and not policy.allowed(team_policy,'data'):
                    return jsonify(error='Asignación no autorizada'), 403
                was_lead = LEAD in body['previous']
                if was_lead and 'group_lead' not in body:
                    return jsonify(error='Actualice la página antes de editar un líder'), 409
                promote = body.get('group_lead', False)
                if type(promote) is not bool:
                    return jsonify(error='Permiso no válido'), 400
                if trainer:
                    if (promote or not admin) and not policy.training_access(db, team):
                        return jsonify(error='Acceso denegado'), 403
                    export = body.get('read_export', False)
                    if type(export) is not bool or type(body.get('group_lead')) is not bool:
                        return jsonify(error='Permiso no válido'),400
                    if promote and export and policy.allowed(team_policy,'export') is not True:
                        return jsonify(error='Exportación no autorizada'),403
                    flags = [LEAD] if promote else []
                    if promote and export:
                        flags.append(['read_export',''])
                    if edit_pool:
                        error = training_pool.save_locked(db, team, actor, permissions, other_leads,
                                                          before, previous, ids)
                        if error:
                            return error
                    replace(db,g.user['id'],uid,team,flags)
                    db.commit()
                    return jsonify(ok=True)
                if promote and not all(policy.allowed(team_policy,k) for k in ('data','manage')):
                    return jsonify(error='El equipo requiere gestión y asignación de datos / 团队需有账户管理及数据分配权限'), 403
                if was_lead and not admin and not policy.allowed(team_policy,'manage'):
                    return jsonify(error='Se requiere gestionar cuentas'), 403
                if was_lead and not promote:
                    # Demotion releases the whole roster, even for clients posting old selections.
                    # Ordinary read grants require a separate save against the empty snapshot.
                    values = []
                if promote:
                    # Never let partial, legacy report access authorize a password reset.
                    assigned = {}
                    for key, mid in values:
                        assigned.setdefault(mid,set()).add(key)
                    if (not assigned and not was_lead) or any(not keys.issuperset(MEMBER_BUNDLE) for keys in assigned.values()):
                        return jsonify(error='Seleccione miembros con acceso completo / 请选择完整授权的员工'), 400
                if any(action=='read_audio' and ['read_voice',mid] not in values for action,mid in values):
                    return jsonify(error='Las grabaciones requieren permiso de llamadas'), 400
                for base in DETAIL_FIELDS:
                    if any(k == base+'_detail' and [base,mid] not in values for k,mid in values):
                        return jsonify(error='El detalle requiere el informe del mismo miembro'), 400
                readable = {mid for action, mid in values if action in REPORTS}
                if any(k == 'read_export' and mid not in readable for k, mid in values):
                    return jsonify(error='Seleccione un informe antes de habilitar la exportación'), 400
                if not policy.allowed(team_policy,'export') and any(k=='read_export' for k,_ in values):
                    return jsonify(error='Exportación no autorizada'), 403
                for mid in sorted({int(p[1]) for p in values}):
                    if not db.execute("""SELECT id FROM users WHERE id=? AND team_creator_id=?
                            AND is_active=1 AND deleted_at IS NULL AND role='team_member'""",
                            (mid, team)).fetchone():
                        return jsonify(error='Miembro no disponible'), 409
                if not db.execute("""SELECT id FROM users WHERE id=? AND role='team_admin'
                        AND is_active=1 AND deleted_at IS NULL""", (team,)).fetchone():
                    return jsonify(error='Equipo no disponible'), 409
                if promote:
                    # The team row stays locked through replace/commit, including competing promotions.
                    occupied = other_leads(db, uid, team)
                    conflicts = sorted(assigned.keys() & occupied.keys(), key=int)
                    if conflicts:
                        return jsonify(error='Primero desvincule del líder anterior y guarde / 请先在原组长下解绑并保存',
                                       conflicts=conflicts), 409
                    values.append(LEAD)
            replace(db, g.user['id'], uid, team, [list(p) for p in sorted(set(map(tuple, values)))])
            db.commit()
            return jsonify(ok=True)
        history = db.execute("""SELECT actor_id,created_at,previous,current_grants FROM access_history
            WHERE subject_id=? AND team_id=? AND current_grants NOT LIKE '%"training_accounts"%'
            ORDER BY id DESC LIMIT 10""", (uid, team)).fetchall()
        # Explicit allowlist so future report types are never granted implicitly.
        bundle = [] if leader else list(MEMBER_BUNDLE)
        if not leader and policy.allowed(policy.load(db,team),'export'):
            bundle.append('read_export')
        current = grants(db, uid)
        extra = {}
        if trainer:
            extra = training_pool.snapshot(db, team, other_leads)
            extra['pool_enabled'] = training_pool.allowed(db, team, g.user, permissions)
        else:
            extra['other_leads'] = {} if leader else other_leads(db, uid, team)
        return jsonify(team=team, leader=leader, options=options, actions=actions, rights=current,
                       read_export=trainer and ['read_export',''] in current,
                       **extra,
                       bundle=bundle, group_lead=not leader and LEAD in current,
                       history=[dict(dict(r), created_at=local_time(r['created_at'])) for r in history])

    @app.post('/api/agent/members/<int:mid>/password')
    @login_required
    def lead_password(mid):
        user = g.user
        team, uid = user['team_creator_id'], user['id']
        if user['role'] not in ('data_agent','trainer') or not team or 'agent-report' not in permissions(user):
            return jsonify(error='Acceso denegado'), 403
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {'password'}:
            return jsonify(error='Solicitud no válida'), 400
        password = body['password']
        if not isinstance(password,str) or password != password.strip() or not 6 <= len(password) <= 128:
            return jsonify(error='Contraseña no válida / 密码格式错误'), 400
        db = get_db()
        # Same lock order as assignment changes. Recheck the session after waiting.
        lock_users(db, *actor_lock_ids(user), team, mid)
        if 'agent-report' not in permissions(user):
            return jsonify(error='Acceso denegado'), 403
        if not verify_actor(db, user) or mid not in lead_members(db,uid,team):
            return jsonify(error='Acceso denegado'), 403
        db.execute("UPDATE users SET password_hash=?,session_token=NULL WHERE id=?",
                   (hash_password(password),mid))
        import work_watch
        work_watch.stop(db,mid)
        audit(db, uid, mid, team, [], [['lead_password_reset',str(mid)]])
        db.commit()
        return jsonify(ok=True)

    @app.after_request
    def private_access_response(response):
        if request.endpoint in ('training_accounts','trainer_passwords','lead_password', 'agent_report', 'agent_voice', 'access_settings','account_policy'):
            response.headers['Cache-Control'] = 'private, no-store'
        return response

    @app.get('/api/agent/report')
    @login_required
    def agent_report():
        role = g.user['role']
        manager = role in ('admin','team_admin')
        if (not manager and role not in ('data_agent','trainer')) or 'agent-report' not in permissions(g.user):
            return jsonify(error='Acceso denegado'), 403
        if manager and request.args.get('kind') != 'overview':
            return jsonify(error='Solo resumen'), 403
        db = get_db()
        # Re-check both ends of every grant, even after a transfer or suspension.
        uid = g.user['id']
        scope = agent_scope(db,uid) if not manager else None
        today = (datetime.now(timezone.utc) - timedelta(hours=4)).date().isoformat()
        team = (None if role == 'admin' else uid if manager else g.user['team_creator_id'])
        can_export = role == 'admin' or policy.allowed(policy.load(db,team),'export')
        rights = [] if manager else grants(db,uid)
        if role == 'trainer':
            rights = [[r['capability'],str(r['id'])] for r in db.execute(
                "SELECT m.id,a.capability" + scope + " AND a.capability IN ('read_audio','read_export')",(uid,)).fetchall()]
        if not request.args:
            rows = db.execute('SELECT m.id,m.username,a.capability' + scope +
                              ' ORDER BY m.username,a.capability', (uid,)).fetchall()
            return jsonify(today=today, options=[dict(dict(r), label=REPORTS[r['capability']][1],
                           export=can_export and ['read_export',str(r['id'])] in rights)
                           for r in rows if r['capability'] in REPORTS])
        key = request.args.get('kind')
        if key == 'promises':
            return export_promises(db, uid, team, routes, can_export, rights, scope)
        day = request.args.get('day', today)
        end = request.args.get('end', day)
        try:
            lo,hi = bounds(day,end)
            if not lo or not hi or lo >= hi:
                raise ValueError()
        except (ValueError,OverflowError):
            return jsonify(error='Fecha no válida'),400
        if key == 'overview':
            return agent_overview(db,uid,team,lo,hi,day,end,routes,can_export,manager=manager,parse_time=parse_time)
        member = request.args.get('member', type=int)
        page = request.args.get('page', 1, type=int)
        summary = request.args.get('member') == 'all'
        if key not in REPORTS or not 1 <= page <= 100000:
            return jsonify(error='Filtro no válido'), 400
        if summary and ('export' in request.args or 'record' in request.args):
            return jsonify(error='Seleccione un miembro autorizado'), 403
        if not summary and (not member or not 1 <= member <= 2147483647):
            return jsonify(error='Filtro no válido'), 400
        table, _, fields = REPORTS[key]
        if summary:
            # Use the same live scope as details, including members with zero activity.
            rows = db.execute(f"""SELECT permitted.id, permitted.username, COUNT(r.created_by) AS registros
                FROM (SELECT m.id,m.username {scope} AND a.capability=?) permitted
                LEFT JOIN {table} r ON r.created_by=permitted.id AND r.created_at>=? AND r.created_at<?
                GROUP BY permitted.id, permitted.username ORDER BY registros DESC, permitted.username""",
                (uid, key, lo, hi)).fetchall()
            if not rows:
                return jsonify(error='Sin autorización'), 403
            return jsonify(rows=[dict(row) for row in rows], total=sum(row['registros'] for row in rows))
        match = 'SELECT m.id' + scope + ' AND a.capability=? AND m.id=?'
        args = (uid, key, member)
        if not db.execute(match, args).fetchone():
            return jsonify(error='Sin autorización'), 403
        audio = key=='read_voice' and ['read_audio',str(member)] in rights
        export = 'export' in request.args
        if export and not (can_export and ['read_export',str(member)] in rights):
            return jsonify(error='Exportación no autorizada'), 403
        if 'record' in request.args:
            if not audio:
                return jsonify(error='Grabación no autorizada'), 403
            rid = request.args.get('record', type=int)
            row = db.execute(f'''SELECT record_file,country FROM voice_records WHERE id=? AND created_by IN ({match})
                 AND created_at>=? AND created_at<?''',(rid,*args,lo,hi)).fetchone()
            if not row or not row['record_file'] or not row['country']:
                return jsonify(error='Grabación no disponible'), 404
            cfg = voice_config(row['country'])
            if not cfg or cfg.get('country') != row['country'] or not cfg['is_active']:
                return jsonify(error='Proveedor no disponible'), 409
            url, error = get_record(cfg,row['record_file'])
            if error or not url:
                return jsonify(error='Grabación no disponible'), 502
            return jsonify(url=url)
        # Detail is opt-in per channel and employee. Keep the existing CSV projection.
        if key in DETAIL_FIELDS and not export:
            detail = (uid, key+'_detail', member)
            if db.execute(match, detail).fetchone():
                fields += ', ' + DETAIL_FIELDS[key]
                match += ' AND EXISTS (' + match + ')'
                args += detail
        if audio and not export:
            fields += ", CASE WHEN COALESCE(r.record_file,'')<>'' THEN r.id END AS grabacion"
        status_filter = ''
        if key in DETAIL_FIELDS and request.args.get('status') == 'failed':
            status_filter = " AND r.status='failed'"
        elif key in DETAIL_FIELDS and request.args.get('status') == 'sent':
            status_filter = " AND r.status IN ('sent','delivered')" if key=='read_sms' else " AND r.status='sent'"
        paging = '' if export else ' LIMIT 50 OFFSET ?'
        order = 'r.created_at DESC,r.id DESC' + (',r.retry_index DESC' if key == 'read_sms' else '')
        rows = db.execute(f"""SELECT r.created_at,{fields},COUNT(*) OVER() AS total FROM {table} r
            WHERE r.created_by IN ({match}) AND r.created_at>=? AND r.created_at<?
            {status_filter} ORDER BY {order}{paging}""", args + (lo, hi) + (() if export else ((page-1)*50,))).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item.pop('total')
            item['fecha'] = local_time(item.pop('created_at'))
            result.append(item)
        if export:
            buf = io.StringIO()
            writer = csv.writer(buf)
            if result:
                writer.writerow(result[0].keys())
            for item in result:
                writer.writerow(["'"+v if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@')) else v
                                 for v in item.values()])
            return Response(buf.getvalue().encode('utf-8-sig'), mimetype='text/csv',
                            headers={'Content-Disposition':f'attachment; filename="{key}-{member}.csv"'})
        return jsonify(rows=result, total=rows[0]['total'] if rows else 0)


def directory_owners(db, ids):
    ids = tuple(ids)
    result = {}
    for start in range(0, len(ids), 400):
        result.update(_directory_owners(db, ids[start:start + 400]))
    return result


def _directory_owners(db, ids):
    rows = db.execute(f"""SELECT m.id,m.team_creator_id,
        min(CASE WHEN l.subject_id IS NOT NULL THEN d.username END) AS leader,
        max(CASE WHEN a.capability='training_account' AND a.subject_id=a.team_id THEN 1 ELSE 0 END) AS pool
        FROM users m JOIN access_grants a ON a.team_id=m.team_creator_id AND a.resource=CAST(m.id AS TEXT)
        LEFT JOIN users d ON d.id=a.subject_id AND d.team_creator_id=a.team_id
          AND d.role='data_agent' AND d.is_active=1 AND d.deleted_at IS NULL
          AND a.capability IN ('read_sms','read_mail','read_voice')
        LEFT JOIN access_grants l ON l.subject_id=d.id AND l.team_id=a.team_id
          AND l.capability='group_lead' AND l.resource=''
        WHERE m.role='team_member' AND m.id IN ({','.join('?' for _ in ids)})
        GROUP BY m.id,m.team_creator_id""", tuple(ids)).fetchall()
    return {(r['id'], r['team_creator_id']): (r['leader'] or '', bool(r['pool'])) for r in rows}
