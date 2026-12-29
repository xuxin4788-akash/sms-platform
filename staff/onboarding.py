"""Registration, scoped read models and administrative controls for staff v3."""
import business_policy
import hashlib
import re
import secrets
from datetime import datetime, timedelta
from uuid import uuid4

from flask import g, jsonify, request
from core.time_utils import ve_day_utc_bounds
from database.locks import lock_users
from . import attachments, capture, storage, application, reviews, risk, workflow as flow
from .directory import leaders
from .risk import StaffError
from .invitations import invitation, recruiter
from .rate_limit import consume, minute
from .workflow import integer, text


def body():
    if request.content_length is None or request.content_length>16384:
        raise StaffError(413)
    data = request.get_json(silent=True)
    if not isinstance(data,dict):
        raise StaffError()
    return data


def rate(db,token):
    if not consume(db, token, minute()):
        raise StaffError(429)


def public(db,token):
    rate(db,token)
    link = invitation(db,token)
    uid = link['recruiter_id']
    if request.method!='POST':
        return jsonify(ok=True,country=link['country'])
    data = attachments.form_data()
    if set(request.files) != {'resume'} or len(request.files.getlist('resume')) != 1:
        raise StaffError()
    tickets = {}
    for field in ('front','portrait'):
        row = capture.apply_lookup(db,link=link,cid=data.pop(field+'_capture_id',None),
                                   viewer=data.pop(field+'_viewer_token',None),purpose=field)
        if not row['object_key']:
            raise StaffError()
        tickets[field] = row
    if data.get('website') or data.keys()-(application.INPUTS | {'website'}):
        raise StaffError()
    data['country'] = link['country']
    application.validate(data)
    db.rollback()
    captured = {}
    for field,row in tickets.items():
        try:
            raw,mime = storage.read_apply_capture(row)
        except StaffError:
            # A concurrent successful submission can already have removed the object.
            state = db.execute('SELECT used_at FROM staff_apply_capture_tokens WHERE id=?',(row['id'],)).fetchone()
            if not state or state['used_at']:
                raise StaffError() from None
            raise
        captured[field] = (mime,raw)
    pid = uuid4().hex

    def reserve():
        lock_users(db,uid)
        recruiter(db,uid)
        now = datetime.utcnow()
        if not db.execute("""UPDATE staff_invite_links SET used_count=used_count+1
                WHERE id=? AND recruiter_id=? AND token_hash=? AND revoked_at IS NULL
                AND (expires_at IS NULL OR expires_at>?) AND (max_uses=0 OR used_count<max_uses)""",
                (link['id'],uid,capture.digest(token),now)).rowcount:
            raise StaffError()
        for field,row in tickets.items():
            if not db.execute("""UPDATE staff_apply_capture_tokens SET used_at=? WHERE id=?
                    AND viewer_hash=? AND invite_link_id=? AND purpose=? AND object_key=?
                    AND used_at IS NULL AND expires_at>?""",
                    (now,row['id'],row['viewer_hash'],link['id'],field,row['object_key'],now)).rowcount:
                raise StaffError()
        flow.create(db,data,uid,None,link,pid=pid)

    attachments.upload(db,pid,None,reserve,captured=captured)
    from .retention import cleanup_apply
    for row in tickets.values():
        cleanup_apply(db,row)
    return jsonify(ok=True),201


def scoped_owner(db,user,data,*,link=False):
    if link and user['role']=='team_admin':
        owner = integer(data,'recruiter_id')
        flow.actor_lock(db,user,owner)
        recruiter(db,owner)
        if not db.execute('SELECT id FROM users WHERE id=? AND team_creator_id=?',(owner,user['id'])).fetchone():
            raise StaffError(403)
        return owner
    if user['role'] not in ('admin','hr_recruiter'):
        raise StaffError(403)
    owner = integer(data,'recruiter_id') if 'recruiter_id' in data else user['id']
    if user['role']!='admin' and owner!=user['id']:
        raise StaffError(403)
    flow.actor_lock(db,user,owner)
    recruiter(db,owner)
    return owner


def install(app,get_db,login_required,admin_required,permissions):
    from . import portal, insights
    capture.install_apply(app,get_db,body)
    portal.install(app,get_db,login_required,permissions)

    @app.get('/apply/<token>')
    def staff_form(token):
        from flask import render_template
        from core.assets import panel_assets
        db = get_db()
        try:
            nation = public(db,token).get_json()['country']
        except StaffError as exc:
            db.rollback()
            return 'No es posible procesar esta solicitud',429 if exc.status==429 else 400
        return render_template('staff-apply.html',country=nation,**panel_assets(app.static_folder))

    @app.route('/api/staff/apply/<token>',methods=['GET','POST'])
    def staff_apply(token):
        db = get_db()
        try:
            return public(db,token)
        except StaffError as exc:
            db.rollback()
            if isinstance(exc,(risk.InvalidMobile,risk.InvalidIdentity)):
                return jsonify(error=exc.message),400
            if exc.status==503:
                return jsonify(error='Servicio no disponible'),503
            return jsonify(error='No es posible procesar esta solicitud / 当前无法受理此申请'),(429 if exc.status==429 else 400)

    @app.route('/api/staff/invite-links',methods=['GET','POST'])
    @app.route('/api/staff/links',methods=['GET','POST'])
    @login_required
    def staff_links():
        db,user = get_db(),g.user
        if user['role'] not in ('admin','hr_recruiter','team_admin'):
            raise StaffError(403)
        where,args = ('1=1',()) if user['role']=='admin' else ('recruiter_id=?',(user['id'],))
        if user['role']=='team_admin':
            where = '(recruiter_id=? OR recruiter_id IN (SELECT id FROM users WHERE team_creator_id=?))'
            args = (user['id'],user['id'])
        if request.method=='GET':
            rows = db.execute(f"""SELECT l.id,l.country,l.recruiter_id,l.label,l.source,l.max_uses,
                l.used_count,l.expires_at,l.revoked_at,l.created_at,{flow.RECRUITER_NAME} AS recruiter_name
                FROM staff_invite_links l LEFT JOIN users r ON r.id=l.recruiter_id
                WHERE {where} ORDER BY l.created_at DESC""",args).fetchall()
            recruiters = []
            if user['role']=='team_admin':
                recruiters = [dict(r) for r in db.execute("""SELECT id,username,full_name FROM users
                    WHERE team_creator_id=? AND role='hr_recruiter' AND is_active=1 AND deleted_at IS NULL
                    ORDER BY username""",(user['id'],)).fetchall()]
            return jsonify(links=[dict(r) for r in rows], recruiters=recruiters)
        data = body()
        now = datetime.utcnow()
        if 'revoke' in data:
            key = text(data,'revoke',True)
            link = db.execute('SELECT recruiter_id FROM staff_invite_links WHERE id=?',(key,)).fetchone()
            if not link:
                raise StaffError(409)
            flow.actor_lock(db,user,link['recruiter_id'])
            if not db.execute(f"""UPDATE staff_invite_links SET revoked_at=? WHERE id=? AND revoked_at IS NULL
                              AND recruiter_id=? AND {where}""",(now,key,link['recruiter_id'],*args)).rowcount:
                raise StaffError(409)
            db.commit()
            return jsonify(ok=True)
        owner = scoped_owner(db,user,data,link=True)
        source = data.get('source')
        label = data.get('label','')
        if source not in ('Computrabajo','Facebook','Recomendado') or not isinstance(label,str):
            raise StaffError()
        if source=='Recomendado':
            label = application.required(label.strip(),100)
        elif label:
            raise StaffError()
        token,key = secrets.token_urlsafe(24),uuid4().hex
        expires = now+timedelta(minutes=integer(data,'ttl_minutes',1,2880) if 'ttl_minutes' in data else 1440)
        db.execute("""INSERT INTO staff_invite_links
            (id,token_hash,recruiter_id,label,source,max_uses,expires_at,created_at,country) VALUES (?,?,?,?,?,?,?,?,?)""",
            (key,hashlib.sha256(token.encode()).hexdigest(),owner,label,source,
             integer(data,'max_uses',0) if 'max_uses' in data else 1,expires,now,application.country(data)))
        db.commit()
        return jsonify(id=key,token=token),201

    @app.get('/api/staff/candidates/archive')
    @login_required
    def staff_archive():
        return jsonify(insights.archive(get_db(),g.user,request.args,permissions))

    @app.get('/api/staff/retention-summary')
    @login_required
    def staff_retention():
        report = insights.retention(get_db(),g.user,request.args,permissions)
        if request.args.get('export')=='1':
            return insights.export(report)
        return jsonify(report)

    @app.route('/api/staff/candidates',methods=['GET','POST'])
    @app.get('/api/staff/candidates/<pid>')
    @login_required
    def staff_candidates(pid=None):
        db,user = get_db(),g.user
        if request.method=='POST':
            raise StaffError(403,'Use el enlace de postulación para tomar ambas fotos. / 已停用后台代录，请由候选人通过招聘链接实拍提交本人照片与身份证。')
        role = user['role']
        if pid and role=='team_admin':
            # Attachment access alone never grants review history or risk alerts.
            person = flow.profile(db,pid)
            fields = attachments.allowed(db,user,person,permissions)
            if person['stage']=='confirmed' or not fields:
                raise StaffError(403)
            reviewer = False
            if flow.teams(db,user,permissions):
                where,args = flow.scope(db,user,permissions)
                reviewer = db.execute(f'SELECT 1 FROM staff_profiles WHERE id=? AND ({where})',
                                      (pid,*args)).fetchone()
            if not reviewer:
                return jsonify(id=pid,full_name=person['full_name'],stage=person['stage'],
                               provisional_id=bool(person['id_recheck_set_at']),preview_fields=sorted(fields),can_review=False,preview_only=True)
        else:
            where,args = flow.scope(db,user,permissions)
        if request.args.get('history')=='1' and not pid:
            return jsonify(history=reviews.history(db,user,request.args))
        if not pid and 'recruiter_id' in request.args:
            where = f'({where}) AND recruiter_id=?'
            args = (*args,integer({'id':request.args.get('recruiter_id',type=int)},'id'))
        cols = 'id,id_recheck_set_at,recruiter_id,country,full_name,training_number,training_issued_at,confirmed_at,stage,revision,team_id,lead_id,created_at'
        if role in ('hr_recruiter','admin'):
            cols+=',number,notes,reject_reason,'+','.join(application.COLUMNS)
        elif role=='trainer':
            cols+=',residence_state,power_backup,power_backup_other,'+','.join(application.QUESTIONS)
        else:
            cols+=','+','.join(application.QUESTIONS)

        manager = role in ('admin','team_admin')
        if manager:
            cols += ',phone_hash,identity_hash'
            if role=='team_admin':
                cols += ',contact_phone'

        def present(row,alerts):
            result = application.present(row)
            result['provisional_id'] = bool(result.pop('id_recheck_set_at'))
            if manager:
                result.pop('phone_hash')
                result.pop('identity_hash')
                if role=='team_admin':
                    result.pop('contact_phone')
                result['blacklist_alert'] = alerts.get(row['id'])
            if role not in ('admin','hr_recruiter','trainer'):
                for field in application.QUESTIONS:
                    result.pop(field)
            return result

        selected = ','.join('p.'+c for c in cols.split(','))
        sql = f"""SELECT {selected},COALESCE(NULLIF(p.source,''),l.source,'') AS source,
                       COALESCE(l.label,'') AS referral_label,l.label AS invite_label,
                       {flow.RECRUITER_NAME} AS recruiter_name
                  FROM (SELECT {cols},source,invite_link_id FROM staff_profiles WHERE ({where})) p
                  LEFT JOIN staff_invite_links l ON l.id=p.invite_link_id AND l.recruiter_id=p.recruiter_id
                  LEFT JOIN users r ON r.id=p.recruiter_id"""
        if not pid:
            rows = db.execute(sql+' ORDER BY p.created_at DESC',args).fetchall()
            alerts = risk.alerts(db,rows) if manager else {}
            items = [present(r,alerts) for r in rows]
            if role=='trainer':
                latest = reviews.feedback(db,user['team_creator_id'])
                for item in items:
                    item['latest_feedback'] = latest.get(item['id'])
            return jsonify(candidates=items)
        row = db.execute(sql+' WHERE p.id=?',(*args,pid)).fetchone()
        if not row:
            raise StaffError(403)
        result = present(row,risk.alerts(db,[row]) if manager else {})
        person = flow.profile(db,pid)
        if role in ('admin','team_admin','trainer'):
            result.update(portal.history(db,person))
        result['preview_fields'] = sorted(attachments.allowed(db,user,person,permissions))
        result['can_review'] = person['stage'] in flow.MOVES and (
            role!='hr_recruiter' or (person['stage']=='hr_review' and bool(person['invite_link_id'])))
        if role in ('team_admin','data_agent','trainer'):
            # Include qualifications in the detail view without contact data or ID.
            answers = application.present({k:person[k] for k in application.COLUMNS
                                           if k not in ('email','contact_phone')})
            result.update(answers)
        result['events'] = reviews.events(db,pid,role)
        if role in ('admin','hr_recruiter','trainer'):
            phones = risk.phone_hashes(person['country'],person['contact_phone'],person['phone_hash'])
            marks = ','.join('?' for _ in phones) or 'NULL'
            condition,params = '',(pid,person['phone_hash'],*phones)
            if role!='admin':
                condition = """WHERE h.stage NOT IN ('lead_review','final_review')
                    AND (h.team_id=? OR EXISTS (SELECT 1 FROM users r
                    WHERE r.id=h.recruiter_id AND r.team_creator_id=?))"""
                params += (user['team_creator_id'],)*2
            result['history'] = [dict(r) for r in db.execute(f"""SELECT h.stage,h.created_at,h.rejected_at,h.confirmed_at,h.reject_reason
                FROM staff_profiles h JOIN staff_profiles p ON p.id=? AND h.id<>p.id
                  AND (h.phone_hash=? OR (h.country='ve' AND h.phone_hash IN ({marks}))
                       OR h.identity_hash=p.identity_hash)
                {condition} ORDER BY h.created_at DESC,h.id DESC""",params).fetchall()]
        if role=='admin':
            result['reviews'] = [dict(r) for r in db.execute(
                'SELECT * FROM staff_review_log WHERE profile_id=? ORDER BY occurred_at',(pid,)).fetchall()]
        return jsonify(result)

    @app.post('/api/staff/candidates/<pid>/review')
    @login_required
    def staff_review(pid):
        db = get_db()
        data = body()
        reviews.date_fields(g.user,data)
        result = flow.review(db,g.user,permissions,pid,data)
        db.commit()
        return jsonify(result)

    @app.get('/api/staff/targets')
    @login_required
    def staff_targets():
        if g.user['role'] not in ('admin','trainer','team_admin'):
            raise StaffError(403)
        db = get_db()
        teams = [dict(r) for r in db.execute("""SELECT id,username FROM users WHERE role='team_admin'
                     AND is_active=1 AND deleted_at IS NULL ORDER BY id""").fetchall()]
        if g.user['role']=='team_admin':
            teams = flow.teams(db,g.user,permissions)
        if g.user['role']=='trainer':
            teams = [t for t in teams if t['id']==g.user['team_creator_id']]
        if 'team_id' in request.args:
            team = request.args.get('team_id',type=int)
            if team not in {r['id'] for r in teams}:
                raise StaffError(403)
            return jsonify(leads=leaders(db,team))
        return jsonify(teams=teams)

    @app.route('/api/staff/lead-codes',methods=['GET','POST'])
    @login_required
    def staff_codes():
        db = get_db()
        actor = g.user
        if actor['role'] not in ('admin','team_admin'):
            raise StaffError(403)

        def scope(user):
            if user['role']=='team_admin' and not business_policy.onboarding_enabled(db,user['id']):
                raise StaffError(403)
            allowed = {r['id'] for r in flow.teams(db,user,permissions)}
            if user['role']=='team_admin' and user['id'] not in allowed:
                raise StaffError(403)
            return allowed

        allowed = scope(actor)
        if request.method=='GET':
            if actor['role']=='admin':
                rows = db.execute('SELECT * FROM staff_lead_codes').fetchall()
            else:
                rows = db.execute("""SELECT c.* FROM staff_lead_codes c JOIN users u ON u.id=c.lead_id
                                     WHERE u.team_creator_id=?""",(actor['id'],)).fetchall()
            return jsonify(codes=[dict(r) for r in rows])
        data = body()
        lead,nation = integer(data,'lead_id'),application.country(data)
        code = data.get('code')
        if not isinstance(code,str) or not code.isascii() or not re.fullmatch('[A-Z0-9]{1,2}',code.upper()):
            raise StaffError()
        code = code.upper()
        row = db.execute('SELECT team_creator_id FROM users WHERE id=?',(lead,)).fetchone()
        if not row or row['team_creator_id'] not in allowed:
            raise StaffError(403)
        team = row['team_creator_id']
        flow.actor_lock(db,actor,team,lead)
        if actor['role']=='team_admin':
            # Re-read the user's menu override after waiting for the team lock.
            current = db.execute('SELECT permissions FROM users WHERE id=?',(team,)).fetchone()
            if not current or team not in scope(dict(actor,permissions=current['permissions'])):
                raise StaffError(403)
        flow.lead_valid(db,team,lead)
        if db.db_type=='postgres':
            db.execute("SELECT pg_advisory_xact_lock(hashtext('staff_lead_codes'))").fetchone()
        if db.execute('SELECT 1 FROM staff_lead_codes WHERE code=? AND (lead_id<>? OR country<>?)',
                      (code,lead,nation)).fetchone():
            raise StaffError(409,'Código no disponible / 代号已被占用')
        prior = db.execute('SELECT next_seq FROM staff_lead_codes WHERE lead_id=? AND country=?',(lead,nation)).fetchone()
        floor = max(prior['next_seq'] if prior else 1,flow.next_number(db,code))
        seq = integer(data,'next_seq',1,2147483646) if 'next_seq' in data else floor
        if seq<floor or seq>=2147483647:
            raise StaffError(409,'Secuencia ya reservada / 序号已占用')
        db.execute("""INSERT INTO staff_lead_codes(lead_id,country,code,next_seq,updated_by,updated_at) VALUES (?,?,?,?,?,?)
           ON CONFLICT(lead_id,country) DO UPDATE SET code=excluded.code,next_seq=excluded.next_seq,
           updated_by=excluded.updated_by,updated_at=excluded.updated_at""",(lead,nation,code,seq,g.user['id'],datetime.utcnow()))
        db.commit()
        return jsonify(ok=True)

    @app.route('/api/staff/blacklist',methods=['GET','POST'])
    @admin_required
    def staff_blacklist():
        db = get_db()
        if request.method=='GET':
            return jsonify(entries=[dict(r) for r in db.execute("""SELECT id,full_name,source_profile_id,
                reason,created_by,created_at,lifted_by,lifted_at,lift_reason FROM staff_blacklist
                ORDER BY created_at DESC""").fetchall()])
        data = body()
        uid,now = g.user['id'],datetime.utcnow()
        if 'lift' in data:
            flow.actor_lock(db,g.user)
            risk.risk_lock(db,True)
            if not db.execute("""UPDATE staff_blacklist SET lifted_at=?,lifted_by=?,lift_reason=?
                WHERE id=? AND lifted_at IS NULL""",(now,uid,text(data,'lift_reason',True),text(data,'lift',True))).rowcount:
                raise StaffError(409)
            db.commit()
            return jsonify(ok=True)
        pid = text(data,'profile_id') or None
        if pid:
            person = flow.profile(db,pid)
            phone,identity = risk.hashes(db,person)
            name = person['full_name']
        else:
            phone = risk.fingerprint('phone',data['phone']) if 'phone' in data else None
            identity = risk.fingerprint('identity',data['identity']) if 'identity' in data else None
            name = text(data,'full_name',size=100)
        if not phone and not identity:
            raise StaffError()
        phones = risk.phone_hashes(person['country'] if pid else 've',
                                   person['contact_phone'] if pid else data.get('phone'),phone)
        marks = ','.join('?' for _ in phones) or 'NULL'
        affected_sql = f'''SELECT portal_user_id FROM staff_profiles WHERE portal_user_id IS NOT NULL
            AND (phone_hash=? OR (country='ve' AND phone_hash IN ({marks})) OR identity_hash=? OR id=?)'''
        params = (phone,*phones,identity,pid)
        def affected():
            return {r['portal_user_id'] for r in db.execute(affected_sql,params).fetchall()}
        # Never wait for portal users while holding the exclusive risk lock.
        locked = affected()
        flow.actor_lock(db,g.user,*locked)
        if pid and flow.profile(db,pid,True)['revision']!=person['revision']:
            raise StaffError(409)
        risk.risk_lock(db,True)
        if affected()!=locked:
            raise StaffError(409)
        key = uuid4().hex
        if not db.execute("""INSERT INTO staff_blacklist
            (id,phone_hash,identity_hash,full_name,source_profile_id,reason,created_by,created_at)
            VALUES (?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
            (key,phone,identity,name,pid,text(data,'reason',True),uid,now)).rowcount:
            raise StaffError(409)
        db.execute(f"""UPDATE users SET is_active=0, session_token=NULL WHERE role='staff_member'
            AND id IN ({affected_sql})""",params)
        db.commit()
        return jsonify(id=key),201

    @app.get('/api/staff/recruiter-summary')
    @login_required
    def staff_summary():
        db = get_db()
        if g.user['role']=='team_admin':
            where = "recruiter_id IN (SELECT id FROM users WHERE role='hr_recruiter' AND team_creator_id=?)"
            args = (g.user['id'],)
        elif g.user['role'] in ('admin','hr_recruiter'):
            # Funnel totals include decisions pending outside the recruiter queue.
            where,args = ('recruiter_id=?',(g.user['id'],)) if g.user['role']=='hr_recruiter' else ('1=1',())
        else:
            raise StaffError(403)
        start, end = request.args.get('date_from'), request.args.get('date_to')
        for day in (start,end):
            if day is not None and not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}',day):
                raise StaffError()
        if start and end and end < start:
            raise StaffError()
        try:
            lo, hi = ve_day_utc_bounds(start,end)
        except (ValueError,OverflowError):
            raise StaffError() from None
        if lo:
            where += ' AND created_at>=?'
            args += (lo,)
        if hi:
            where += ' AND created_at<?'
            args += (hi,)

        def empty(uid,name):
            return dict(recruiter_id=uid,recruiter_name=name,counts=dict.fromkeys(flow.STAGES,0),total=0,trained=0)

        result = {}
        role = g.user['role']
        if role!='admin':
            scope = 'r.id=?' if role=='hr_recruiter' else (
                "r.role='hr_recruiter' AND r.team_creator_id=? AND r.deleted_at IS NULL")
            for row in db.execute(f"""SELECT r.id,{flow.RECRUITER_NAME} AS name FROM users r
                    WHERE {scope}""",(g.user['id'],)).fetchall():
                result[row['id']] = empty(row['id'],row['name'])
        for r in db.execute(f"""SELECT f.*,{flow.RECRUITER_NAME} AS recruiter_name FROM (
                    SELECT recruiter_id,stage,count(*) AS n,count(training_number) AS trained
                    FROM staff_profiles WHERE recruiter_id IS NOT NULL AND {where}
                    GROUP BY recruiter_id,stage) f LEFT JOIN users r ON r.id=f.recruiter_id""",args).fetchall():
            uid = r['recruiter_id']
            item = result.setdefault(uid,empty(uid,r['recruiter_name']))
            item['counts'][r['stage']] = r['n']
            item['total'] += r['n']
            item['trained'] += r['trained']
        for item in result.values():
            counts = item['counts']
            denominator = max(item['total'],1)
            item.update(confirmed=counts['confirmed'],rejected=counts['rejected'],
                        training_rate=item['trained']/denominator,
                        conversion_rate=counts['confirmed']/denominator)
        return jsonify(recruiters=list(result.values()))
