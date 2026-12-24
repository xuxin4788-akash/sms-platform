"""Scoped read models and atomic changes for the employee portal and roster."""
from datetime import datetime, timedelta
from io import BytesIO
import json
import re
import secrets
from uuid import uuid4

from flask import g, jsonify, request, session
from werkzeug.security import check_password_hash

import business_policy
from auth.passwords import hash_password
from core.spreadsheet import attachment
from database.locks import lock_users
from . import accounts, application, attachments, rate_limit, risk, workflow
from .bindings import close_bindings
from .directory import teams, leaders
from .risk import StaffError
from .workflow import integer, text
from . import capture, reviews

EDITABLE = {'email','contact_phone','residence_state','power_backup','power_backup_other',
            'payout_account',*application.QUESTIONS}
BASIC = ('id','number','full_name','contact_phone','country','enabled')
PERSONAL = (*BASIC, 'payout_account','confirmed_at','resigned_at','portal_access_until',*application.COLUMNS)
DAY = timedelta(hours=4)


def history(db,p):
    team = db.execute("""SELECT id,username FROM users WHERE id=COALESCE(?,
        (SELECT team_creator_id FROM users WHERE id=?)) AND role='team_admin'""",
        (p['team_id'],p['recruiter_id'])).fetchone()
    rows = db.execute("""SELECT b.account_id,u.username,b.started_at,b.ended_at,b.end_reason
        FROM staff_bindings b JOIN users u ON u.id=b.account_id
        WHERE b.profile_id=? AND u.team_creator_id=? AND u.role='team_member' ORDER BY b.started_at""",
        (p['id'],team['id'])).fetchall() if team else []

    def day(value):
        return ((datetime.fromisoformat(str(value)) if value else datetime.utcnow())-DAY).date().isoformat()

    items = [dict(r,start_date=day(r['started_at']),end_date=day(r['ended_at'])) for r in rows]
    scope = dict(team_name=team['username'] if team else '',account_ids=sorted({r['account_id'] for r in rows}),
                 start_date=min((r['start_date'] for r in items),default=None),
                 end_date=max((r['end_date'] for r in items),default=None))
    return dict(binding_history=items,report_link_scope=scope)


def payload():
    data = request.get_json(silent=True)
    if not isinstance(data,dict) or (request.content_length or 0)>16384:
        raise StaffError()
    return data


def validate(p,data):
    if not data or data.keys()-EDITABLE:
        raise StaffError()
    result = application.validate(data,p)
    if 'payout_account' in data:
        val = data['payout_account']
        if not isinstance(val,str) or not re.fullmatch('[0-9]{0,32}',val):
            raise StaffError()
        result['payout_account'] = val
    result.pop('phone_hash',None)
    return result


def modify(db,p,changes):
    if 'contact_phone' in changes:
        changes['phone_hash'] = risk.fingerprint('phone',changes['contact_phone'])
    if 'payout_account' in changes:
        changes['payout_confirmed_at'] = datetime.utcnow() if changes['payout_account'] else None
    changes['updated_at'] = datetime.utcnow()
    fields = ','.join(k+'=?' for k in changes)
    db.execute(f'UPDATE staff_profiles SET {fields},revision=revision+1 WHERE id=?',(*changes.values(),p['id']))


def safe_changes(db,p,data):
    changes = validate(p,data)
    phone,identity = risk.hashes(db,p)
    if 'contact_phone' in changes:
        phone = risk.fingerprint('phone',changes['contact_phone'])
    risk.check(db,phone,identity,p['country'],changes.get('contact_phone',p['contact_phone']))
    return changes


def missing_fields(db,p):
    documents = {r['field'] for r in db.execute("""
        SELECT field FROM staff_documents WHERE profile_id=?
        UNION SELECT field FROM staff_attachments WHERE profile_id=? AND deleted_at IS NULL
          AND field IN ('front','portrait')""",(p['id'],p['id'])).fetchall()}
    missing = []
    if not p['identity_hash'] or 'identity' not in documents:
        missing.append('identity')
    missing.extend(k for k in ('front','portrait') if k not in documents)
    missing.extend(k for k in ('email','residence_state') if not (p[k] or '').strip())
    other = (p['power_backup_other'] or '').strip()
    if not other:
        if p['power_backup'] in ('other','["other"]'):
            missing.append('power_backup_other')
        elif not json.loads((p['power_backup'] or '').strip() or '[]'):
            missing.append('power_backup')
    return missing


def identity_taken(db,pid,digest):
    if db.execute('SELECT 1 FROM staff_profiles WHERE identity_hash=? AND id<>? LIMIT 1',
                  (digest,pid)).fetchone():
        return True
    # Only profiles without an indexed fingerprint need the legacy encrypted lookup.
    legacy = db.execute("""SELECT p.id,p.phone_hash,p.identity_hash FROM staff_profiles p
        JOIN staff_documents d ON d.profile_id=p.id AND d.field='identity'
        WHERE (p.identity_hash IS NULL OR p.identity_hash='') AND p.id<>?""",(pid,)).fetchall()
    return any(risk.hashes(db,row)[1]==digest for row in legacy)


def completion(db,p,data):
    missing = set(missing_fields(db,p))
    photos = missing & {'front','portrait'}
    if not missing:
        raise StaffError(409)
    if set(request.files)!=photos or any(len(request.files.getlist(k))!=1 for k in photos):
        raise StaffError()
    values = dict(data)
    if 'power_backup' in missing and values.get('power_backup')==['other']:
        values['power_backup'] = []
    required = missing - photos
    if 'power_backup' in missing and values.get('power_backup_other'):
        required.add('power_backup_other')
        values.setdefault('power_backup',[])
    if set(values)!=required:
        raise StaffError()
    identity = values.pop('identity',None)
    if 'power_backup_other' in missing:
        # A legacy "other" marker represents a free-text answer, not a named option.
        application.power([],values['power_backup_other'])
        changes = {'power_backup_other':values.pop('power_backup_other').strip()}
    else:
        changes = {}
    if values:
        changes.update(validate(p,values))
    _,known = risk.hashes(db,p)
    digest = known
    if identity is not None:
        digest = application.validate({'identity':identity},p)['identity_hash']
        if known and known!=digest:
            raise risk.BlockedApplicant()
        changes['identity_hash'] = digest
    risk.risk_lock(db)
    if db.execute('SELECT 1 FROM staff_blacklist WHERE source_profile_id=? AND lifted_at IS NULL',
                  (p['id'],)).fetchone():
        raise risk.BlockedApplicant()
    if identity is not None and identity_taken(db,p['id'],digest):
        raise risk.BlockedApplicant()
    return changes


def finish(db,p,event,note='',status=200,**result):
    workflow.log(db,p,p['stage'],event,g.user['id'],note)
    db.commit()
    return jsonify(ok=True,**result),status


def last_day(p):
    if p['portal_access_until']:
        until = datetime.fromisoformat(str(p['portal_access_until']))
        return (until-DAY-timedelta(seconds=1)).date().isoformat()


def view(p):
    fields = {k:p[k] for k in PERSONAL}
    if not (fields['power_backup'] or '').strip() or fields['power_backup'] in ('other','["other"]'):
        fields['power_backup'] = '[]'
    result = application.present(fields)
    result['last_day'] = last_day(p)
    return result


def request_values(raw):
    values = json.loads(raw)
    if 'power_backup' in values:
        value = values['power_backup']
        if isinstance(value,str):
            value = json.loads(value or '[]')
        values['power_backup'] = value or []
    return values


def requests_for(db,where,args):
    rows = db.execute(f"""SELECT c.id,c.profile_id,c.previous_json,c.changes_json,c.status,c.note,c.review_note,
        c.created_at,c.reviewed_at,c.photo_object_key IS NOT NULL AS has_photo,c.photo_captured_at,p.number,p.full_name FROM staff_profile_change_requests c
        JOIN staff_profiles p ON p.id=c.profile_id AND c.team_id=p.team_id
        WHERE {where} ORDER BY c.created_at DESC""",args).fetchall()
    return [{**{k:r[k] for k in r.keys() if not k.endswith('_json')},
             'has_photo':bool(r['has_photo']),'photo_captured_at':reviews.local(r['photo_captured_at']),
             'changes':request_values(r['changes_json']),'previous':request_values(r['previous_json'])} for r in rows]


def current_user(db):
    row = db.execute("""SELECT * FROM users WHERE id=? AND session_token=? AND role=?
        AND is_active=1 AND deleted_at IS NULL""",(g.user['id'],g.user['session_token'],g.user['role'])).fetchone()
    if not row:
        raise StaffError(403)
    return dict(row)


def own(db,write=True):
    uid = g.user['id']
    if g.user['role']!='staff_member':
        raise StaffError(403)
    if write:
        lock_users(db,uid)
        if current_user(db)['must_change_password'] and request.endpoint!='portal_password':
            raise StaffError(403)
    row = db.execute('SELECT id FROM staff_profiles WHERE portal_user_id=?',(uid,)).fetchone()
    if not row or not accounts.eligible(db,uid):
        raise StaffError(403)
    person = workflow.profile(db,row['id'],write)
    if person['resigned_at'] and db.execute("""SELECT 1 FROM staff_review_log
            WHERE profile_id=? AND action='resign' AND actor=target_lead_id""",(person['id'],)).fetchone():
        if request.endpoint not in ('portal_password','portal_me','portal_payroll'):
            raise StaffError(403)
        person['read_only'] = True
    return person


ACTIVE = "(p.enabled=1 AND p.resigned_at IS NULL)"
PASSWORD_PENDING = f"({ACTIVE} AND (p.portal_user_id IS NULL OR u.must_change_password=1))"
IDENTITY_MISSING = f"""({ACTIVE} AND (COALESCE(p.identity_hash,'')=''
    OR NOT EXISTS (SELECT 1 FROM staff_documents d WHERE d.profile_id=p.id AND d.field='identity')
    OR (NOT EXISTS (SELECT 1 FROM staff_documents d WHERE d.profile_id=p.id AND d.field='front')
        AND NOT EXISTS (SELECT 1 FROM staff_attachments a WHERE a.profile_id=p.id
                        AND a.field='front' AND a.deleted_at IS NULL))))"""
FLAGS = f"{PASSWORD_PENDING} AS password_pending,{IDENTITY_MISSING} AS identity_missing"


def flags(row):
    return {k:bool(row[k]) for k in ('password_pending','identity_missing')}


def filters(team,lead=False):
    args = request.args
    where = ["p.stage='confirmed'",'p.team_id=?']
    params = [team]
    status = args.get('status','all')
    if status not in ('active','resigned','all'):
        raise StaffError()
    if status!='all':
        where.append('p.enabled=?')
        params.append(int(status=='active'))
    identity = args.get('identity','all')
    if identity=='missing':
        where.append(IDENTITY_MISSING)
    elif identity!='all':
        raise StaffError()
    if lead:
        if args.get('portal')=='must_change':
            where.append(PASSWORD_PENDING)
        elif args.get('portal','all')!='all':
            raise StaffError()
        where.append('p.lead_id=?')
        params.append(g.user['id'])
    else:
        for key,choices in (
            ('country',{'ve':"p.country='ve'",'bo':"p.country='bo'"}),
            ('payout',{'filled':"p.payout_account<>''",'empty':"p.payout_account=''"}),
            ('portal',{'created':'p.portal_user_id IS NOT NULL','missing':'p.portal_user_id IS NULL',
                       'must_change':PASSWORD_PENDING,'expired':'p.portal_access_until<=?'}),
            ('pending',{'yes':'c.id IS NOT NULL'})):
            value = args.get(key,'all')
            if value!='all':
                if value not in choices:
                    raise StaffError()
                where.append(choices[value])
                if value=='expired':
                    params.append(datetime.utcnow())
        if args.get('recruiter_id','all')!='all':
            where.append('r.id=?')
            params.append(integer({'id':args.get('recruiter_id',type=int)},'id'))
        owner = args.get('lead_id','all')
        if owner=='unassigned':
            where.append('p.lead_id IS NULL')
        elif owner!='all':
            where.append('p.lead_id=?')
            params.append(integer({'id':args.get('lead_id',type=int)},'id'))
    q = args.get('q','').strip()
    if q:
        fields = ['p.number','p.full_name','p.contact_phone']
        if not lead:
            fields.extend(['p.email','p.payout_account'])
        search = ["lower("+field+") LIKE lower(?) ESCAPE '!'" for field in fields]
        if not lead:
            search.append("""EXISTS (SELECT 1 FROM staff_bindings b JOIN users w ON w.id=b.account_id
                WHERE b.profile_id=p.id AND w.team_creator_id=p.team_id AND w.role='team_member'
                AND lower(w.username) LIKE lower(?) ESCAPE '!')""")
        params.extend(['%'+q.replace('!','!!').replace('%','!%').replace('_','!_')+'%']*len(search))
        where.append('('+' OR '.join(search)+')')
    return ' AND '.join(where),tuple(params)


def install(app,get_db,login_required,permissions):
    def options(db,user):
        if user['role'] not in ('admin','team_admin'):
            raise StaffError(403)
        choices = teams(db,user,permissions)
        if not choices:
            raise StaffError(403)
        team = request.args.get('team_id',request.args.get('team',str(choices[0]['id'])))
        if team not in {str(t['id']) for t in choices}:
            raise StaffError(403)
        return int(team),choices

    def managed(db,pid,write=False,lead=None,*,by_lead=False):
        roles = ('data_agent',) if by_lead else ('admin','team_admin')
        if g.user['role'] not in roles or (by_lead and not teams(db,g.user,permissions)):
            raise StaffError(403)
        p = workflow.profile(db,pid)

        def authorize(person,user):
            if (user['role'] not in roles or person['stage']!='confirmed'
                    or (by_lead and (person['lead_id']!=user['id'] or person['team_id']!=user['team_creator_id']))
                    or person['team_id'] not in {t['id'] for t in teams(db,user,permissions)}):
                raise StaffError(403)
        authorize(p,g.user)
        if not write:
            return p

        def live():
            return {r['account_id']:r['id'] for r in db.execute(
                'SELECT account_id,id FROM staff_bindings WHERE profile_id=? AND ended_at IS NULL',(pid,)).fetchall()}
        bindings = live()
        lock_users(db,g.user['id'],p['team_id'],p['portal_user_id'],lead,*bindings)
        fresh = workflow.profile(db,pid,True)
        authorize(fresh,current_user(db))
        if live()!=bindings or fresh['portal_user_id']!=p['portal_user_id'] or fresh['team_id']!=p['team_id']:
            raise StaffError(409,'Actualice los datos / 绑定已变更，请刷新')
        return fresh,bindings

    capture.install(app,get_db,login_required,own,managed,current_user)

    @app.post('/api/staff-portal/password')
    @login_required
    def portal_password():
        db = get_db()
        if g.user['role']!='staff_member':
            raise StaffError(403)
        if not rate_limit.consume(db,str(g.user['id']),rate_limit.minute(),portal=True):
            raise StaffError(429,'Demasiados intentos / 尝试次数过多')
        data = payload()
        old,new = data.get('current_password'),data.get('new_password')
        accounts.validate_employee_password(new,old)
        if not isinstance(old,str) or not 1<=len(old)<=128 or not check_password_hash(g.user['password_hash'],old):
            raise StaffError(403,'Contraseña incorrecta / 密码错误')
        token,hashed = secrets.token_urlsafe(32),hash_password(new)
        own(db)
        db.execute('UPDATE users SET password_hash=?,must_change_password=0,session_token=? WHERE id=?',
                   (hashed,token,g.user['id']))
        db.commit()
        session['session_token'] = token
        return jsonify(ok=True)

    @app.get('/api/staff-portal/me')
    @login_required
    def portal_me():
        db = get_db()
        p = own(db,False)
        info = db.execute("""SELECT t.username team_name,l.username lead_name
            FROM users t LEFT JOIN users l ON l.id=? AND l.team_creator_id=t.id WHERE t.id=?""",
            (p['lead_id'],p['team_id'])).fetchone()
        missing = missing_fields(db,p)
        return jsonify(**view(p),read_only=p.get('read_only',False),team_name=info['team_name'],lead_name=info['lead_name'],
                       missing_fields=[] if p.get('read_only') else missing,has_portrait='portrait' not in missing,
                       requests=requests_for(db,'c.profile_id=?',(p['id'],)))

    @app.post('/api/staff-portal/complete-profile')
    @login_required
    def portal_complete():
        db = get_db()
        p = own(db,False)
        data = attachments.form_data(completion=True)
        completion(db,p,data)
        db.rollback()

        def persist():
            fresh = own(db)
            if fresh['id']!=p['id'] or fresh['revision']!=p['revision']:
                raise StaffError(409)
            # Serialize the global duplicate check against concurrent intake and blacklist edits.
            if 'identity' in data:
                risk.risk_lock(db,True)
            changes = completion(db,fresh,data)
            if 'identity' in data and not db.execute(
                    "SELECT 1 FROM staff_documents WHERE profile_id=? AND field='identity'",(p['id'],)).fetchone():
                application.save_identity(db,p['id'],data['identity'],g.user['id'])
            hits = risk.inspect_hits(db,fresh['country'],fresh['contact_phone'],fresh['phone_hash'],
                                     changes.get('identity_hash') or risk.hashes(db,fresh)[1])
            modify(db,fresh,changes)
            workflow.log_hits(db,fresh,g.user['id'],hits)
            workflow.log(db,fresh,fresh['stage'],'profile_first_complete',g.user['id'],'')

        attachments.upload(db,p['id'],g.user['id'],persist)
        return jsonify(ok=True)

    @app.post('/api/staff-portal/payout')
    @login_required
    def portal_payout():
        db,data = get_db(),payload()
        p = own(db)
        if p['country']=='ve':
            raise StaffError(400,'Se requiere foto y revisión / 需实时拍照并提交审核')
        if p['payout_account']:
            raise StaffError(409)
        if data.pop('confirmed',None) is not True or set(data)!={'payout_account'}:
            raise StaffError()
        changes = validate(p,data)
        if not changes['payout_account']:
            if p['country']!='bo':
                raise StaffError()
            return jsonify(ok=True)
        modify(db,p,changes)
        return finish(db,p,'payout_first_set')

    @app.post('/api/staff-portal/change-requests')
    @login_required
    def portal_request():
        db,data = get_db(),payload()
        p = own(db)
        note = text(data,'note')
        data.pop('note',None)
        cid = data.pop('capture_id',None)
        confirmed = data.pop('confirmed',None)
        changes = data['changes'] if set(data)=={'changes'} else data
        if not isinstance(changes,dict) or any(not isinstance(k,str) for k in changes):
            raise StaffError()
        if 'payout_account' in changes:
            if p['country']=='ve':
                if not changes['payout_account']:
                    raise StaffError()
                capture.require_active(p)
                if missing_fields(db,p):
                    raise StaffError(409,'Complete su ficha / 请先补齐档案')
            elif not p['payout_account']:
                raise StaffError(409,'Registra primero tu Binance ID / 请先首次录入 Binance ID')
            if confirmed is not True:
                raise StaffError()
        checked = safe_changes(db,p,changes)
        keys = set(checked)
        previous = {k:p[k] for k in keys}
        if previous==checked:
            raise StaffError()
        rid = uuid4().hex
        if not db.execute("""INSERT INTO staff_profile_change_requests
            (id,profile_id,team_id,requested_by,status,changes_json,previous_json,note,created_at)
            VALUES (?,?,?,?,'pending',?,?,?,?) ON CONFLICT DO NOTHING""",
            (rid,p['id'],p['team_id'],g.user['id'],json.dumps(changes),json.dumps(previous),note,datetime.utcnow())).rowcount:
            raise StaffError(409)
        if 'payout_account' in changes and p['country']=='ve':
            capture.consume(db,p,cid,rid)
        return finish(db,p,'change_requested',status=201,id=rid)

    @app.post('/api/staff-portal/change-requests/<rid>/cancel')
    @login_required
    def portal_cancel(rid):
        db = get_db()
        p = own(db)
        if not db.execute("""UPDATE staff_profile_change_requests SET status='canceled',reviewed_at=?
             WHERE profile_id=? AND id=? AND status='pending'""",(datetime.utcnow(),p['id'],rid)).rowcount:
            raise StaffError(409)
        return finish(db,p,'change_canceled')

    @app.get('/api/staff/lead-roster')
    @login_required
    def lead_roster():
        db = get_db()
        if g.user['role']!='data_agent' or not teams(db,g.user,permissions):
            raise StaffError(403)
        where,args = filters(g.user['team_creator_id'],True)
        fields = (*BASIC,'revision','confirmed_at','resigned_at','resign_reason')
        columns = ','.join('p.'+key for key in fields)
        rows = db.execute(f'''SELECT {columns},{FLAGS},u.must_change_password,w.id AS account_id,w.username
            FROM staff_profiles p LEFT JOIN users u ON u.id=p.portal_user_id LEFT JOIN staff_bindings b ON b.profile_id=p.id AND b.ended_at IS NULL
            LEFT JOIN users w ON w.id=b.account_id AND w.team_creator_id=p.team_id AND w.role='team_member'
            WHERE {where} ORDER BY p.number,p.id,b.account_id''',args)
        profiles = {}
        for row in rows.fetchall():
            pid = row['id']
            if pid not in profiles:
                item = {k:row[k] for k in fields}
                for k in ('confirmed_at','resigned_at'):
                    item[k] = reviews.local(row[k])
                profiles[pid] = dict(item,accounts=[],must_change_password=bool(row['must_change_password']),**flags(row))
            if row['account_id'] is not None:
                profiles[pid]['accounts'].append(dict(account_id=row['account_id'],username=row['username']))
        return jsonify(profiles=list(profiles.values()))

    def can_export(db,team):
        return g.user['role']=='admin' or business_policy.allowed(business_policy.load(db,team),'export') is True

    joins = """ FROM staff_profiles p LEFT JOIN users u ON u.id=p.portal_user_id
        LEFT JOIN users l ON l.id=p.lead_id AND l.team_creator_id=p.team_id
        LEFT JOIN users r ON r.id=p.recruiter_id AND r.team_creator_id=p.team_id
        LEFT JOIN staff_profile_change_requests c ON c.profile_id=p.id AND c.team_id=p.team_id AND c.status='pending'
        WHERE """
    columns = f"""SELECT {FLAGS},p.id,p.full_name,p.number,p.contact_phone,p.country,p.enabled,p.lead_id,p.revision,p.training_issued_at,p.confirmed_at,
        p.portal_user_id,p.portal_access_until,u.must_change_password,p.payout_account,c.id AS pending,
        l.username AS lead_name,r.id AS recruiter_id,{workflow.RECRUITER_NAME} AS recruiter_name"""

    @app.get('/api/staff/roster/import-template')
    @app.post('/api/staff/roster/import')
    @login_required
    def roster_import():
        from core.spreadsheet import InvalidSheet
        from . import importer

        db = get_db()

        def selected():
            user = current_user(db)
            if user['role'] not in ('admin', 'team_admin'):
                raise StaffError(403)
            choices = teams(db, user, permissions)
            ids = [v for source in (request.args, request.form)
                   for key in ('team_id', 'team') for v in source.getlist(key)]
            if not choices or len(set(ids)) > 1:
                raise StaffError(403)
            value = ids[0] if ids else str(choices[0]['id'])
            if value not in {str(t['id']) for t in choices}:
                raise StaffError(403)
            return int(value)

        team = selected()

        def recheck():
            if selected() != team:
                raise StaffError(403)

        if request.method != 'POST':
            return importer.template(db, team)
        try:
            result = importer.import_people(db, team, g.user['id'], request.files.get('file'), recheck)
            db.commit()
            return jsonify(result), 201
        except InvalidSheet as exc:
            return exc.response()
        finally:
            db.rollback()

    @app.get('/api/staff/roster/export')
    @login_required
    def roster_export():
        from xlsxwriter import Workbook
        db = get_db()
        team,_ = options(db,g.user)
        if not can_export(db,team):
            raise StaffError(403)
        where,args = filters(team)
        rows = db.execute(columns+joins+where+' ORDER BY p.number',args).fetchall()
        stream = BytesIO()
        with Workbook(stream,{'in_memory':True,'strings_to_formulas':False,'strings_to_urls':False}) as book:
            sheet = book.add_worksheet('Nómina')
            sheet.freeze_panes(1,0)
            sheet.set_column(0,10,26)
            sheet.write_row(0,0,['Número','Nombre','País','Líder','Estado','Acceso hasta','Binance ID','Teléfono','Reclutador','Inicio de capacitación (VE)','Fecha de contratación (VE)'],
                            book.add_format({'bold':True,'bg_color':'#DDEEFF'}))
            for i,p in enumerate(rows,1):
                values = (p['number'],p['full_name'],p['country'].upper(),p['lead_name'],
                          'Activo' if p['enabled'] else 'Baja',last_day(p),p['payout_account'],p['contact_phone'],p['recruiter_name'],
                          reviews.local(p['training_issued_at']),reviews.local(p['confirmed_at']))
                for j,value in enumerate(values):
                    # Force literal text even for formula prefixes, URLs and leading zeros.
                    sheet.write_string(i,j,value or '')
        return attachment(stream, 'nomina.xlsx')

    @app.get('/api/staff/roster')
    @login_required
    def roster():
        db = get_db()
        team,choices = options(db,g.user)
        where,args = filters(team)
        sql = joins+where
        totals = f"""SELECT count(CASE WHEN {PASSWORD_PENDING} THEN 1 END) password_pending,
            count(CASE WHEN {IDENTITY_MISSING} THEN 1 END) identity_missing,count(*) total,coalesce(sum(p.enabled),0) active,
            count(c.id) pending,count(p.portal_user_id) created,count(NULLIF(p.payout_account,'')) filled"""
        summary = dict(db.execute(totals+sql,args).fetchone())
        all_rows = db.execute(totals+joins+"p.stage='confirmed' AND p.team_id=?",(team,)).fetchone()
        total = all_rows['total']
        team_summary = dict(password_pending=all_rows['password_pending'],identity_missing=all_rows['identity_missing'],
                            active=all_rows['active'],resigned=total-all_rows['active'],pending=all_rows['pending'],
                            payout_empty=total-all_rows['filled'],portal_missing=total-all_rows['created'])
        page = max(1,min(1000000,request.args.get('page',1,type=int)))
        size = max(1,min(100,request.args.get('page_size',30,type=int)))
        rows = db.execute(columns+sql+' ORDER BY p.number LIMIT ? OFFSET ?',(*args,size,(page-1)*size)).fetchall()
        profiles = db.execute('SELECT p.id,p.country,p.contact_phone,p.phone_hash,p.identity_hash'+sql,args).fetchall()
        alerts = risk.alerts(db,profiles)
        summary['blacklist_count'] = sum(bool(a) for a in alerts.values())
        recruiters = db.execute(f"""SELECT r.id,{workflow.RECRUITER_NAME} AS name FROM users r
            WHERE r.team_creator_id=? AND r.role='hr_recruiter' AND (r.deleted_at IS NULL OR EXISTS (
                SELECT 1 FROM staff_profiles p WHERE p.team_id=r.team_creator_id AND p.stage='confirmed'
                AND p.recruiter_id=r.id)) ORDER BY name,r.id""",(team,)).fetchall()
        return jsonify(team_id=team,teams=choices,leads=leaders(db,team),page=page,page_size=size,
                       recruiters=[dict(r) for r in recruiters],
                       team_summary=team_summary,filtered_total=summary['total'],can_export=can_export(db,team),
                       profiles=[dict(r,**flags(r),**{k:reviews.local(r[k]) for k in reviews.DATES},blacklist_alert=alerts.get(r['id']),expired=accounts.expired(r),last_day=last_day(r)) for r in rows],summary=summary)

    @app.route('/api/staff/roster/<pid>',methods=['GET','PUT'])
    @login_required
    def roster_detail(pid):
        db = get_db()
        if request.method=='GET':
            p = managed(db,pid)
            recruiter = db.execute(f"""SELECT r.id AS recruiter_id,{workflow.RECRUITER_NAME} AS recruiter_name
                FROM users r WHERE r.id=? AND r.team_creator_id=?""",(p['recruiter_id'],p['team_id'])).fetchone()
            owner = dict(recruiter) if recruiter else dict(recruiter_id=None,recruiter_name=None)
            details = view(p)
            details.update({k:reviews.local(p[k]) for k in reviews.DATES})
            return jsonify(**owner,**details,**history(db,p),blacklist_alert=risk.alerts(db,[p])[pid],notes=p['notes'],revision=p['revision'],lead_id=p['lead_id'],
                           portal_user_id=p['portal_user_id'],expired=accounts.expired(p),resign_reason=p['resign_reason'],
                           requests=requests_for(db,"c.profile_id=? AND c.status='pending'",(pid,)))
        data = payload()
        dates = reviews.date_fields(g.user,data)
        lead = integer(data,'lead_id') if data.get('lead_id') is not None else None
        p,bindings = managed(db,pid,True,lead)
        if integer(data,'revision')!=p['revision']:
            raise StaffError(409)
        data.pop('revision')
        extra = {}
        if dates:
            extra,note = reviews.edit_dates(p,data)
        if 'notes' in data:
            extra['notes'] = text(data,'notes')
            data.pop('notes')
        if 'lead_id' in data:
            data.pop('lead_id')
            if lead!=p['lead_id']:
                if bindings:
                    raise StaffError(409,'Desvincule primero / 请先解除工作账户绑定')
                if lead and lead not in {r['id'] for r in leaders(db,p['team_id'])}:
                    raise StaffError(403)
                extra['lead_id'] = lead
        if 'full_name' in data:
            extra['full_name'] = application.required(data.pop('full_name'),100)
            db.execute("UPDATE users SET full_name=? WHERE id=? AND role='staff_member'",
                       (extra['full_name'],p['portal_user_id']))
        if p['country']=='ve' and 'payout_account' in data:
            raise StaffError(403,'Se requiere foto y revisión / 需员工拍照提交审核')
        if data:
            extra.update(safe_changes(db,p,data))
        if not extra:
            raise StaffError()
        modify(db,p,extra)
        p.update(extra)
        if dates:
            # A correction is not a new lead assignment.
            audit = dict(p,lead_id=None)
            if set(extra)<=set(reviews.DATES)|{'updated_at'}:
                return finish(db,audit,'edit_dates',note)
            workflow.log(db,audit,p['stage'],'edit_dates',g.user['id'],note)
        return finish(db,p,'roster_edit')

    @app.post('/api/staff/roster/<pid>/portal')
    @app.post('/api/staff/roster/<pid>/reset-password')
    @login_required
    def roster_account(pid):
        db = get_db()
        p,_ = managed(db,pid,True)
        if accounts.expired(p):
            raise StaffError(409)
        risk.check_profile(db,p)
        if request.path.endswith('/portal'):
            accounts.create_account(db,p)
            event = 'portal_created'
        else:
            if not accounts.eligible(db,p['portal_user_id']) or not db.execute("""UPDATE users SET
                password_hash=?,must_change_password=1,session_token=NULL WHERE id=? AND role='staff_member'
                AND deleted_at IS NULL AND is_active=1""",(hash_password('123456'),p['portal_user_id'])).rowcount:
                raise StaffError(409)
            event = 'portal_password_reset'
        modify(db,p,{})
        return finish(db,p,event)

    @app.post('/api/staff/roster/<pid>/resign')
    @login_required
    def roster_resign(pid):
        return resign(pid,by_lead=False)

    @app.post('/api/staff/lead-roster/<pid>/resign')
    @login_required
    def lead_resign(pid):
        return resign(pid,by_lead=True)

    def resign(pid,*,by_lead):
        db = get_db()
        p,bindings = managed(db,pid,True,by_lead=by_lead)
        data = payload()
        reason = text(data,'reason',True)
        if p['resigned_at'] or (by_lead and not p['enabled']) or integer(data,'revision')!=p['revision']:
            raise StaffError(409,'Actualice los datos / 请刷新员工资料')
        if by_lead or 'account_ids' in data:
            ids = data.get('account_ids')
            if not isinstance(ids,list) or any(type(i) is not int for i in ids) or sorted(ids)!=sorted(bindings):
                raise StaffError(409,'Actualice los datos / 绑定已变更，请刷新')
        now = datetime.utcnow()
        close_bindings(db,list(bindings.values()),g.user['id'],'resigned')
        modify(db,p,dict(enabled=0,resigned_at=now,resigned_by=g.user['id'],resign_reason=reason,
                         portal_access_until=accounts.deadline(now,by_lead=by_lead)))
        return finish(db,p,'resign',reason)

    @app.post('/api/staff/roster/<pid>/revoke-access')
    @login_required
    def revoke_access(pid):
        db = get_db()
        p,_ = managed(db,pid,True)
        if not (p['resigned_at'] and p['portal_user_id'] and p['portal_access_until']) or accounts.expired(p):
            raise StaffError(409)
        modify(db,p,dict(portal_access_until=datetime.utcnow()))
        db.execute("UPDATE users SET session_token=NULL WHERE id=? AND role='staff_member'",(p['portal_user_id'],))
        return finish(db,p,'portal_access_revoked')

    @app.get('/api/staff/change-requests')
    @login_required
    def change_queue():
        db = get_db()
        team,_ = options(db,g.user)
        return jsonify(requests=requests_for(db,"c.team_id=? AND c.status='pending'",(team,)))

    @app.post('/api/staff/change-requests/<rid>/review')
    @login_required
    def review_change(rid):
        db,data = get_db(),payload()
        if g.user['role'] not in ('admin','team_admin'):
            raise StaffError(403)
        row = db.execute('SELECT * FROM staff_profile_change_requests WHERE id=?',(rid,)).fetchone()
        if not row:
            raise StaffError(404)
        p,_ = managed(db,row['profile_id'],True)
        decision = data.get('action')
        if decision not in ('approve','reject'):
            raise StaffError()
        note = text(data,'note',decision=='reject')
        status = 'approved' if decision=='approve' else 'rejected'
        if not db.execute("""UPDATE staff_profile_change_requests SET status=?,review_note=?,reviewed_by=?,reviewed_at=?
            WHERE id=? AND team_id=? AND status='pending'""",(status,note,g.user['id'],datetime.utcnow(),rid,p['team_id'])).rowcount:
            raise StaffError(409)
        if status=='approved':
            if any(p[k]!=v for k,v in json.loads(row['previous_json']).items()):
                raise StaffError(409)
            changes = json.loads(row['changes_json'])
            if 'payout_account' in changes and p['country']=='ve':
                capture.require_active(p)
                if not row['photo_object_key'] or not changes['payout_account']:
                    raise StaffError(409,'Solicite una nueva foto / 请重新拍照申请')
            modify(db,p,safe_changes(db,p,changes))
        return finish(db,p,'change_'+status,note)
