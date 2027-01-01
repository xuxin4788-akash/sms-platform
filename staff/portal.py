"""Scoped read models and atomic changes for the employee portal and roster."""
from auth.session import actor_lock_ids
from datetime import datetime, timedelta
from io import BytesIO
import json
import secrets

from flask import g, jsonify, request, session
from werkzeug.security import check_password_hash

import business_policy
from auth.passwords import hash_password
from core.spreadsheet import attachment
from database.locks import lock_users
from . import rechecks, accounts, application, rate_limit, risk, workflow, schedule, handover
from .bindings import close_bindings
from .directory import teams, leaders
from .risk import StaffError
from .workflow import integer, text
from . import capture, reviews, changes as requests_api
from .profile import current_user, finish, missing_fields, modify, own, payload, request_values, safe_changes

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


def last_day(p):
    if p['portal_access_until']:
        until = datetime.fromisoformat(str(p['portal_access_until']))
        return (until-DAY-timedelta(seconds=1)).date().isoformat()


def recheck_info(p):
    due = p['id_recheck_due_ve']
    return dict(id_recheck_due_ve=due, id_recheck_overdue=bool(due and due<=rechecks.today()))


def view(p):
    fields = {k:p[k] for k in PERSONAL}
    if not (fields['power_backup'] or '').strip() or fields['power_backup'] in ('other','["other"]'):
        fields['power_backup'] = '[]'
    result = application.present(fields)
    result['last_day'] = last_day(p)
    result.update(recheck_info(p))
    return result


QUEUE_FROM = """FROM staff_profile_change_requests c JOIN staff_profiles p
    ON p.id=c.profile_id AND c.team_id=p.team_id WHERE p.stage='confirmed'"""


def requests_for(db,where,args,limit=None,offset=0):
    manager = g.user['role'] in ('admin','team_admin')
    extra = joins = ''
    if manager:
        extra = """,COALESCE(NULLIF(TRIM(u.full_name),''),u.username) AS reviewed_by_name,
            p.revision,p.enabled,p.resigned_at,p.id_recheck_due_ve,active.due_date_ve,active.id AS order_id,active.reason,active.fields_json,
            active.created_at AS ordered_at,EXISTS(SELECT 1 FROM staff_profile_change_requests q
              WHERE q.team_id=p.team_id AND q.profile_id=p.id AND q.status='pending') AS has_pending"""
        joins = """LEFT JOIN users u ON u.id=c.reviewed_by
            LEFT JOIN staff_profile_corrections active ON active.profile_id=p.id
                AND active.team_id=p.team_id AND active.status='open'"""
    # Page request IDs before joining the one-to-many attachment rows.
    if limit is not None:
        where = f"""c.id IN (SELECT c.id {QUEUE_FROM} AND {where}
            ORDER BY c.created_at DESC,c.id LIMIT ? OFFSET ?)"""
        args = (*args,limit,offset)
    rows = db.execute(f"""SELECT c.provisional_until_ve,c.request_kind,c.correction_id,o.reason AS correction_reason,
        c.identity_hash IS NOT NULL AS has_identity_change,c.id,c.profile_id,c.previous_json,c.changes_json,
        c.status,c.note,c.review_note,c.created_at,c.reviewed_at,c.photo_object_key IS NOT NULL AS has_photo,
        c.photo_captured_at,p.number,p.full_name,p.country,p.contact_phone,p.phone_hash,
        COALESCE(c.identity_hash,p.identity_hash) AS identity_hash,a.field{extra}
        FROM staff_profile_change_requests c
        LEFT JOIN staff_profile_corrections o ON o.id=c.correction_id AND o.profile_id=c.profile_id
        LEFT JOIN staff_change_attachments a ON a.request_id=c.id AND a.profile_id=c.profile_id
        JOIN staff_profiles p ON p.id=c.profile_id AND c.team_id=p.team_id
        {joins}
        WHERE p.stage='confirmed' AND {where} ORDER BY c.created_at DESC,c.id,a.field""",args).fetchall()
    public = ('id','profile_id','number','full_name','request_kind','correction_id','correction_reason',
              'status','note','review_note','created_at','reviewed_at','provisional_until_ve')
    items,checks = [],[]
    for r in rows:
        if not items or items[-1]['id']!=r['id']:
            values = request_values(r['changes_json'])
            items.append(dict({k:r[k] for k in public},attachment_fields=[],
                              has_identity_change=bool(r['has_identity_change']),has_photo=bool(r['has_photo']),
                              photo_captured_at=reviews.local(r['photo_captured_at']),
                              changes=values,previous=request_values(r['previous_json'])))
            if manager:
                order = dict(id=r['order_id'],reason=r['reason'],fields=json.loads(r['fields_json']),
                             created_at=r['ordered_at'],due_date_ve=r['due_date_ve']) if r['order_id'] else None
                items[-1].update(**recheck_info(r),reviewed_by_name=r['reviewed_by_name'],profile_revision=r['revision'],
                                 profile_enabled=bool(r['enabled'] and not r['resigned_at']),
                                 profile_has_pending=bool(r['has_pending']),active_correction=order)
                phone = values.get('contact_phone')
                checks.append(dict(id=r['id'],country=r['country'],identity_hash=r['identity_hash'],
                                   contact_phone=phone or r['contact_phone'],
                                   phone_hash=risk.fingerprint('phone',phone) if phone else r['phone_hash']))
        if r['field']:
            items[-1]['attachment_fields'].append(r['field'])
    if checks:
        ids = sorted({item['profile_id'] for item in items})
        marks = ','.join('?' for _ in ids)
        existing = {pid:[] for pid in ids}
        for row in db.execute(f'''SELECT profile_id,field FROM staff_attachments
                WHERE deleted_at IS NULL AND profile_id IN ({marks})
                UNION SELECT profile_id,field FROM staff_documents WHERE profile_id IN ({marks})
                ORDER BY field''', (*ids,*ids)).fetchall():
            existing[row['profile_id']].append(row['field'])
        for item in items:
            item['existing_fields'] = existing[item['profile_id']]
        alerts = risk.alerts(db,checks)
        for item in items:
            item['blacklist_alert'] = alerts[item['id']]
    return items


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
            ('recheck',{'temporary':'p.id_recheck_due_ve IS NOT NULL','due':'p.id_recheck_due_ve<=?'}),
            ('correction',{'open':'o.id IS NOT NULL'}),
            ('pending',{'yes':'c.id IS NOT NULL'})):
            value = args.get(key,'all')
            if value!='all':
                if value not in choices:
                    raise StaffError()
                where.append(choices[value])
                if value=='due':
                    params.append(rechecks.today())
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
    q = text(args, 'q')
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
        lock_users(db,*actor_lock_ids(g.user),p['team_id'],p['portal_user_id'],lead,*bindings)
        fresh = workflow.profile(db,pid,True)
        authorize(fresh,current_user(db))
        if live()!=bindings or fresh['portal_user_id']!=p['portal_user_id'] or fresh['team_id']!=p['team_id']:
            raise StaffError(409,'Actualice los datos / 绑定已变更，请刷新')
        return fresh,bindings

    requests_api.install(app,get_db,login_required,managed)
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
        accounts.revoke_desktop_sessions(db, g.user['id'], 'password_change')
        db.commit()
        session['session_token'] = token
        return jsonify(ok=True)

    @app.get('/api/staff-portal/me')
    @login_required
    def portal_me():
        db = get_db()
        p = own(db,False)
        if rechecks.ensure_due(db, profile_id=p['id']):
            p = own(db,False)
        info = db.execute("""SELECT t.username team_name,l.username lead_name
            FROM users t LEFT JOIN users l ON l.id=? AND l.team_creator_id=t.id WHERE t.id=?""",
            (p['lead_id'],p['team_id'])).fetchone()
        missing = missing_fields(db,p)
        records = requests_for(db,'c.profile_id=?',(p['id'],))
        pending = next((r for r in records if r['status']=='pending'),None)
        rejected = next((r for r in records if r['status']=='rejected' and r['request_kind']=='first_complete'),None)
        can_edit = bool(p['enabled'] and not p['resigned_at'])
        return jsonify(**view(p),read_only=bool(p.get('read_only',False)),can_edit=can_edit,
                       team_name=info['team_name'],lead_name=info['lead_name'],
                       missing_fields=missing if can_edit else [],has_portrait='portrait' not in missing,
                       requests=records,pending_request=pending,active_correction=requests_api.open_order(db,p),
                       rejected_completion=dict(changes=rejected['changes'],review_note=rejected['review_note'])
                       if can_edit and rejected and missing else None)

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
        LEFT JOIN staff_profile_corrections o ON o.profile_id=p.id AND o.team_id=p.team_id AND o.status='open'
        LEFT JOIN staff_profile_change_requests c ON c.profile_id=p.id AND c.team_id=p.team_id AND c.status='pending'
        WHERE """
    columns = f"""SELECT {FLAGS},p.id_recheck_due_ve,p.id,p.full_name,p.number,p.contact_phone,p.country,p.enabled,p.lead_id,p.revision,p.training_issued_at,p.confirmed_at,
        p.portal_user_id,p.portal_access_until,u.must_change_password,p.payout_account,c.id AS pending,o.id IS NOT NULL AS correction_open,
        l.username AS lead_name,r.id AS recruiter_id,{workflow.RECRUITER_NAME} AS recruiter_name"""

    @app.get('/api/staff/roster/import-template')
    @app.post('/api/staff/roster/import')
    @login_required
    def roster_import():
        from core.spreadsheet import InvalidSheet
        from . import importer

        db = get_db()

        def selected(user):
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

        team = selected(g.user)

        def recheck():
            if selected(current_user(db)) != team:
                raise StaffError(403)

        if request.method != 'POST':
            return importer.template(db, team)
        try:
            result = importer.import_people(db, team, g.user, request.files.get('file'), recheck)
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
        rechecks.ensure_due(db,team_id=team)
        sql = joins+where
        totals = f"""SELECT count(CASE WHEN {PASSWORD_PENDING} THEN 1 END) password_pending,
            count(CASE WHEN {IDENTITY_MISSING} THEN 1 END) identity_missing,count(*) total,coalesce(sum(p.enabled),0) active,
            count(o.id) correction_open,count(c.id) pending,count(p.portal_user_id) created,count(NULLIF(p.payout_account,'')) filled"""
        summary = dict(db.execute(totals+sql,args).fetchone())
        all_rows = db.execute(totals+joins+"p.stage='confirmed' AND p.team_id=?",(team,)).fetchone()
        total = all_rows['total']
        duty_pending = db.execute("""SELECT count(*) AS n FROM staff_duty_change_requests
            WHERE team_id=? AND status='pending'""",(team,)).fetchone()['n']
        team_summary = dict(duty_pending=duty_pending,correction_open=all_rows['correction_open'],password_pending=all_rows['password_pending'],identity_missing=all_rows['identity_missing'],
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
                       profiles=[dict(r,id_recheck_overdue=recheck_info(r)['id_recheck_overdue'],correction_open=bool(r['correction_open']),**flags(r),**{k:reviews.local(r[k]) for k in reviews.DATES},blacklist_alert=alerts.get(r['id']),expired=accounts.expired(r),last_day=last_day(r)) for r in rows],summary=summary)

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
            return jsonify(active_correction=requests_api.open_order(db,p),**owner,**details,**history(db,p),blacklist_alert=risk.alerts(db,[p])[pid],notes=p['notes'],revision=p['revision'],lead_id=p['lead_id'],
                           portal_user_id=p['portal_user_id'],expired=accounts.expired(p),resign_reason=p['resign_reason'],
                           requests=requests_for(db,"c.profile_id=? AND c.status='pending'",(pid,)))
        data = payload()
        dates = reviews.date_fields(g.user,data,roster=True)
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
                now = handover.clock()
                schedule.cancel_pending(db, g.user['id'], now, profile_id=pid)
                handover.cancel_bind_requests(db, now, profile_id=pid, actor_id=g.user['id'])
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
            accounts.revoke_desktop_sessions(db, p['portal_user_id'], event)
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
        handover.cancel_bind_requests(db, handover.clock(), profile_id=pid, actor_id=g.user['id'])
        requests_api.close_all(db,p,now)
        schedule.cancel_pending(db, g.user['id'], now, profile_id=pid)
        close_bindings(db,list(bindings.values()),g.user['id'],'resigned')
        modify(db,p,dict(enabled=0,resigned_at=now,resigned_by=g.user['id'],resign_reason=reason,
                         portal_access_until=accounts.deadline(now,by_lead=by_lead)))
        accounts.revoke_desktop_sessions(db, p['portal_user_id'], 'resign')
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
        accounts.revoke_desktop_sessions(db, p['portal_user_id'], 'portal_access_revoked')
        return finish(db,p,'portal_access_revoked')

    @app.get('/api/staff/change-requests')
    @login_required
    def change_queue():
        db = get_db()
        team,_ = options(db,g.user)
        rechecks.ensure_due(db,team_id=team)
        args = request.args
        status = args.get('status','pending')
        if status not in ('pending','approved','rejected'):
            raise StaffError()
        page = integer({'page':args.get('page',type=int) if 'page' in args else 1},'page',1,1000000)
        legacy = status=='pending' and 'page' not in args and 'page_size' not in args
        size = integer({'size':args.get('page_size',type=int) if 'page_size' in args else 30},'size',1,100)
        where = 'c.team_id=? AND c.status=?'
        params = [team,status]
        q = text(args, 'q')
        if q:
            pattern = '%'+q.replace('!','!!').replace('%','!%').replace('_','!_')+'%'
            where += " AND (lower(p.number) LIKE lower(?) ESCAPE '!' OR lower(p.full_name) LIKE lower(?) ESCAPE '!')"
            params.extend((pattern,pattern))
        total = db.execute(f"SELECT count(*) AS n {QUEUE_FROM} AND {where}",params).fetchone()['n']
        rows = requests_for(db,where,params,None if legacy else size,(page-1)*size)
        response = jsonify(requests=rows,total=total,page=page,page_size=max(size,total) if legacy else size,status=status)
        response.headers['Cache-Control'] = 'private, no-store'
        return response
