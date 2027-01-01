"""Staff HTTP endpoints. Serialize roster changes with the existing account locks."""
from auth.session import actor_lock_ids, verify_actor
from database.locks import lock_users
import re
from uuid import uuid4

from flask import g, jsonify, request

from . import application, risk, handover, shift_api, reviews, schedule, dual
from .bindings import release
from .directory import TRAINING, bind_alerts, directory, leaders, teams
from access_policy import lead_members


FIELDS = {
    'create': {'number','full_name','lead_id'},
    'edit': {'profile','revision','full_name','lead_id','enabled'},
    'request_bind': {'profile','account'},
    'cancel_bind': {'request_id'},
    'approve_bind': {'request_id'},
    'reject_bind': {'request_id'},
    'bind': {'profile','account'},
    'request': {'profile','account','binding'},
    'release': {'profile','account','binding'},
    'approve': {'profile','account','binding','pending'},
    'reject': {'profile','account','binding','pending'},
}


def install(app, get_db, login_required, lock, permissions, write_ruling):
    @app.get('/api/staff/bindings/no-checkin-alerts')
    @app.get('/api/staff/handover-log')
    @app.get('/api/staff/handover-log/export')
    @app.post('/api/staff/bindings/unbind')
    @app.post('/api/staff/bindings/batch-unbind')
    @app.post('/api/staff/profiles')
    @app.route('/api/staff', methods=['GET','POST'])
    @login_required
    def staff_directory():
        db, user = get_db(), g.user
        uid = user['id']
        training = user['role']=='trainer'
        lead = uid if training or user['role']=='data_agent' else None
        denied = jsonify(error='Acceso denegado / 无权操作'),403
        invalid = jsonify(error='Datos no válidos / 请检查填写内容'),400
        stale = jsonify(error='Actualice los datos / 记录已变更，请刷新'),409
        if request.method == 'GET':
            options = teams(db,user,permissions)
            if not options:
                return denied
            selected = request.args.get('team',request.args.get('team_id'))
            if request.path.endswith('/no-checkin-alerts'):
                if user['role'] not in ('admin','team_admin'):
                    return denied
                scope = [t['id'] for t in options if selected is None or str(t['id'])==selected]
                if not scope:
                    return denied
                now = handover.clock()
                result = handover.overdue_no_checkin(db,scope,now)
                if request.args.get('with_dual')=='1':
                    result['pending_bind_requests'] = bind_alerts(db,scope,now)
                return shift_api.private(jsonify(result))
            team = str(options[0]['id']) if selected is None else selected
            if team not in {str(t['id']) for t in options}:
                return denied
            team = int(team)
            if request.path.startswith('/api/staff/handover-log'):
                return shift_api.journal(db,user,team,request.path.endswith('/export'))
            now = handover.clock()
            if not training:
                changed = handover.expire_unbind_requests(db, now, team=team)
                changed += handover.expire_bind_requests(db, now, team=team)
                if changed:
                    db.commit()
            result = directory(db,team,lead,training,now=now)
            if not training:
                day, cutoff = handover.boundary(now)
                result['cutoff_ms'] = int((cutoff-now).total_seconds()*1000)
                if not lead:
                    result['no_checkin_alerts'] = handover.overdue_no_checkin(db,[team],now)
                bindings = [b for profile in result['profiles'] for b in profile['bindings']]
                hits = handover.binding_first_marks(db, [dict(b, team_id=team) for b in bindings], now)
                result.update(work_date_ve=day,morning=now<cutoff,monitored=handover.monitored(db,team),
                              can_export=shift_api.can_export(db,user,team))
                for b in bindings:
                    ms = hits.get(b['id'])
                    b.update(checked_in=ms is not None, checkin_time_ve=handover.mark_time(ms) if ms is not None else None)
            return shift_api.private(jsonify(teams=options,team=team,**result))

        data = request.get_json(silent=True)
        if isinstance(data,dict):
            reviews.date_fields(user,data)
        if request.path=='/api/staff/profiles' and isinstance(data,dict):
            if data.setdefault('action','create')!='create':
                return invalid
        if not isinstance(data,dict) or not isinstance(data.get('action'),str):
            return invalid
        action, team = data['action'], data.get('team')
        options = {}
        if not training and not lead and action in ('release','approve'):
            options = {k:data.pop(k) for k in ('ruling','note','custom_base_micros') if k in data}
        if request.path.endswith(('/batch-unbind','/unbind')):
            if set(data)!={'team','action','items'} or action not in ('release','request','approve','confirm_absence'):
                return invalid
            return shift_api.unbind(db,user,permissions,team,data['items'],action,write_ruling,**options)
        extra = {'phone','identity'} & data.keys() if action=='create' else set()
        if lead and not training and action in ('release','request') and 'pending' in data:
            extra.add('pending')
        if action not in FIELDS or set(data)-extra != FIELDS[action] | {'team','action'}:
            return invalid
        if not training and action in ('release','request','approve','reject'):
            return shift_api.unbind(db,user,permissions,team,[{k:data[k] for k in FIELDS[action]|extra}],action,write_ruling,**options)
        if training:
            if action not in ('bind','release'):
                return denied
        elif action!='bind' and 'request_id' not in data and bool(lead) != (action in ('request_bind','request')):
            return denied
        for key in ('account','team','revision','lead_id'):
            if key in data and not (key=='lead_id' and data[key] is None):
                if type(data[key]) != int or not 0 < data[key] < 2**31:
                    return invalid
        for key in ('profile','binding','pending','request_id'):
            if key in data and (not isinstance(data[key],str) or not re.fullmatch('[a-f0-9]{32}',data[key])):
                return invalid
        if team not in {t['id'] for t in teams(db,user,permissions)}:
            return denied
        if 'request_id' in data:
            return dual.decide(db,user,permissions,team,data['request_id'],action)
        # Match grant editor lock order. Re-check scope after waiting.
        lock_users(db, *actor_lock_ids(user), team, data.get('account'), data.get('lead_id'))
        current = verify_actor(db, user)
        if (not current
                or team not in {t['id'] for t in teams(db,dict(current),permissions)}):
            return denied
        account = data.get('account')
        if account:
            if not db.execute("""SELECT 1 FROM users WHERE id=? AND team_creator_id=? AND role='team_member'
                                 AND is_active=1 AND deleted_at IS NULL""",(account,team)).fetchone():
                return denied
            if lead and account not in lead_members(db,lead,team):
                return denied
        pid = data.get('profile')
        if pid:
            suffix = ' FOR UPDATE' if db.db_type=='postgres' else ''
            scope = TRAINING if training else "team_id=? AND stage='confirmed'"
            profile = db.execute("SELECT * FROM staff_profiles WHERE id=? AND "+scope+suffix,(pid,team)).fetchone()
            if not profile or (lead and not training and (profile['lead_id'] != lead or not profile['enabled'])):
                return denied
        now = handover.clock()
        if action in ('create','edit'):
            name, owner = data['full_name'],data['lead_id']
            if not isinstance(name,str) or not 1 <= len(name.strip()) <= 100 or not name.isprintable():
                return invalid
            if owner and owner not in {r['id'] for r in leaders(db,team)}:
                return denied
            if action=='create':
                number = data['number']
                if not isinstance(number,str) or not re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9_.-]{0,39}',number.strip()):
                    return invalid
                if 'identity' in extra:
                    data['identity'] = risk.normalize_identity(data['identity'])
                if 'phone' in extra:
                    data['phone'] = risk.normalize_phone('ve',data['phone'])
                phone = risk.fingerprint('phone',data['phone']) if 'phone' in extra else None
                identity = risk.fingerprint('identity',data['identity']) if 'identity' in extra else None
                risk.check(db,phone,identity,'ve',data.get('phone'))
                from .workflow import number_lock
                # Manual historical entries can be higher than the configured counter.
                # Keep the same order as issue(): counter before the number lock.
                imported = re.fullmatch(r'([A-Z0-9]{1,8})-([0-9]+)',number.strip().upper())
                if imported:
                    code,seq = imported.groups()
                    if db.db_type=='postgres':
                        db.execute("SELECT pg_advisory_xact_lock(hashtext('staff_lead_codes'))").fetchone()
                    counter = db.execute('SELECT lead_id FROM staff_lead_codes WHERE code=?',(code,)).fetchone()
                    if counter:
                        if counter['lead_id'] not in {r['id'] for r in leaders(db,team)}:
                            return denied
                        if int(seq)>=2147483647:
                            return invalid
                        db.execute('UPDATE staff_lead_codes SET next_seq=? WHERE code=? AND next_seq<=?',
                                   (int(seq)+1,code,int(seq)))
                number_lock(db,number.strip().upper())
                pid = uuid4().hex
                result = db.execute("""INSERT INTO staff_profiles
                    (id,number,full_name,team_id,lead_id,enabled,created_by,created_at,phone_hash,identity_hash,contact_phone)
                    VALUES (?,?,?,?,?,1,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                    (pid,number.strip().upper(),name.strip(),team,owner,uid,now,phone,identity,data.get('phone')))
                if not result.rowcount:
                    return jsonify(error='Número no disponible / 工号已占用'),409
                if identity:
                    application.save_identity(db,pid,data['identity'],uid)
            else:
                if profile['resigned_at'] or profile['portal_user_id']:
                    return jsonify(error='Edite en la nómina / 请在花名册维护'),409
                if type(data['enabled']) != bool:
                    return invalid
                if data['enabled']:
                    risk.check_profile(db,profile)
                if (owner != profile['lead_id'] or not data['enabled']) and db.execute(
                        'SELECT 1 FROM staff_bindings WHERE profile_id=? AND ended_at IS NULL',(pid,)).fetchone():
                    return jsonify(error='Desvincule primero / 请先解除工作账户绑定'),409
                if not db.execute("""UPDATE staff_profiles SET full_name=?,lead_id=?,enabled=?,revision=revision+1
                        WHERE id=? AND revision=?""",(name.strip(),owner,int(data['enabled']),pid,data['revision'])).rowcount:
                    return stale
                if owner != profile['lead_id'] or not data['enabled']:
                    schedule.cancel_pending(db, user['id'], now, profile_id=pid)
                    handover.cancel_bind_requests(db, now, profile_id=pid, actor_id=uid)
        elif action in ('bind','request_bind'):
            if not training and (not profile['enabled'] or profile['resigned_at']):
                return denied
            handover.expire_bind_requests(db,now,profile_id=pid)
            handover.expire_bind_requests(db,now,account_id=account)
            day = handover.boundary(now)[0]
            if not training and day>=schedule.SCHEDULE_ENFORCE_FROM:
                status = schedule.effective_status(db,profile,day)
                if status=='absent':
                    raise risk.StaffError(409,'Hoy está marcado como ausencia / 今日排班缺勤，不可绑定工作账户')
                if status=='off':
                    raise risk.StaffError(409,'Hoy tiene descanso programado / 今日排班休息，不可绑定工作账户')
                if not status:
                    raise risk.StaffError(409,'Sin horario aprobado para hoy / 今日未排班，请组长提交补报审批后再绑定')
            risk.check_profile(db,profile)
            slots = dual.active_slots(db,pid)
            if len(slots)>=2:
                return jsonify(error='Máximo dos cuentas / 每人最多两个账户'),409
            if lead and not training and action=='bind' and slots:
                return jsonify(error='Solicite aprobación para la segunda cuenta / 已有 1 个绑定账户，绑定第 2 个需提交管理员审批'),409
            if db.execute("SELECT 1 FROM staff_bind_requests WHERE account_id=? AND decision IS NULL",
                          (account,)).fetchone():
                return jsonify(error='Cuenta reservada / 账户已被待审申请占用'),409
            if action=='request_bind':
                if len(slots)!=1:
                    return stale
                return dual.reserve(db,profile,account,uid,now)
            if not dual.assign(db,profile,account,slots,uid,now):
                return stale
            if not lead and slots:
                handover.cancel_bind_requests(db, now, profile_id=pid, actor_id=uid)
        else:
            # Only training releases reach here. They do not rotate formal work accounts.
            bid = data['binding']
            if not db.execute('''SELECT 1 FROM staff_bindings WHERE id=? AND profile_id=?
                    AND account_id=? AND ended_at IS NULL''',(bid,pid,account)).fetchone():
                return denied
            release(db,account,uid,'trainer_release',bid)
        db.commit()
        return jsonify(ok=True)
