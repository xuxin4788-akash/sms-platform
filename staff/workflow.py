"""Onboarding state transitions. Lock users first, profile second, counters last."""
from auth.session import actor_lock_ids, verify_actor
from datetime import datetime, timedelta

import business_policy
from database.locks import lock_users
from . import application, risk
from .bindings import close_bindings
from .directory import leaders, teams
from .risk import StaffError
from .records import profile, log

MOVES = {
    'hr_review': {'edit':'hr_review', 'hr_approve':'training_review'},
    'training_review': {'training_confirm':'in_training', 'return_to_hr':'hr_review'},
    'in_training': {'training_pass':'lead_review', 'retrain':'in_training'},
    'lead_review': {'lead_approve':'confirmed','return_to_training':'in_training'},
    'final_review': {'final_confirm':'confirmed','lead_approve':'confirmed','return_to_training':'in_training','final_return':'lead_review'},
}
STAGES = (*MOVES,'confirmed','rejected')


def text(data, name, required=False, size=500):
    value = data.get(name,'')
    if not isinstance(value,str) or len(value)>size or not value.isprintable() or (required and not value.strip()):
        raise StaffError()
    return value.strip()


def integer(data, name, minimum=1, maximum=2147483647):
    value = data.get(name)
    if type(value) is not int or not minimum <= value <= maximum:
        raise StaffError()
    return value


def actor_lock(db, user, *ids):
    if user['role']=='admin':
        lock_users(db,*actor_lock_ids(user),*ids)
    else:
        team = user['id'] if user['role']=='team_admin' else user['team_creator_id']
        lock_users(db,*actor_lock_ids(user),team,*ids)
        if not business_policy.onboarding_enabled(db,team):
            raise StaffError(403)
    if not verify_actor(db, user):
        raise StaffError(403)


def has_activity(db,uid):
    return bool(db.execute("""SELECT 1 WHERE EXISTS (SELECT 1 FROM staff_invite_links WHERE recruiter_id=?)
        OR EXISTS (SELECT 1 FROM staff_profiles WHERE recruiter_id=?)
        OR EXISTS (SELECT 1 FROM staff_review_log WHERE actor=?)""",(uid,uid,uid)).fetchone())


RECRUITER_NAME = "COALESCE(NULLIF(TRIM(r.full_name),''),r.username)"


def scope(db, user, permissions):
    role, uid = user['role'],user['id']
    if role=='admin':
        return '1=1',()
    if role=='hr_recruiter':
        return "recruiter_id=? AND stage NOT IN ('lead_review','final_review')",(uid,)
    if role=='trainer':
        return """stage IN ('training_review','in_training') AND EXISTS (
            SELECT 1 FROM users r WHERE r.id=staff_profiles.recruiter_id AND r.team_creator_id=?)""",(user['team_creator_id'],)
    if role=='team_admin' and teams(db,user,permissions):
        # A manual application needs a second reviewer, but never a global final review.
        return """(stage IN ('lead_review','final_review') AND team_id=?) OR
            (stage='hr_review' AND invite_link_id IS NULL AND (team_id IS NULL OR team_id=?) AND EXISTS (
             SELECT 1 FROM users r WHERE r.id=staff_profiles.recruiter_id AND r.team_creator_id=?))""",(uid,uid,uid)
    raise StaffError(403)


def lead_valid(db,team,lead):
    if not db.execute("""SELECT id FROM users WHERE id=? AND role='team_admin'
                          AND is_active=1 AND deleted_at IS NULL""",(team,)).fetchone():
        raise StaffError(409)
    if lead not in {r['id'] for r in leaders(db, team)}:
        raise StaffError(409)


def log_hits(db,p,actor,hits):
    warning = risk.alert(hits)
    if warning:
        # A risk observation is not a new lead assignment.
        log(db,dict(id=p['id'],stage=p['stage']),p['stage'],'blacklist_hit',actor,
            ','.join(warning['fields'])+' · '+warning['reason'])
    return warning


def create(db,data,recruiter,actor,link=None,*,pid):
    fields = application.validate(data)
    hits = risk.inspect_hits(db,fields['country'],fields['contact_phone'],fields['phone_hash'],fields['identity_hash'])
    if hits and not link:
        raise risk.BlockedApplicant()
    now = datetime.utcnow()
    fields.update(id=pid,stage='hr_review',enabled=0,recruiter_id=recruiter,
                  invite_link_id=link['id'] if link else None,
                  source=link['source'] if link else text(data,'source',size=100),
                  notes=text(data,'notes'),created_by=actor or recruiter,created_at=now,updated_at=now)
    columns = ','.join(fields)
    marks = ','.join('?' for _ in fields)
    db.execute(f'INSERT INTO staff_profiles ({columns}) VALUES ({marks})',tuple(fields.values()))
    application.save_identity(db,pid,data['identity'],actor)
    log(db,dict(id=pid,stage='hr_review'),None,'apply' if link else 'create',actor)
    log_hits(db,fields,actor,hits)
    return pid


def next_number(db,code):
    numbers = db.execute('SELECT number FROM staff_profiles WHERE number LIKE ?', (code+'-%',)).fetchall()
    return 1 + max((int(r['number'].split('-')[1]) for r in numbers
                    if r['number'].partition('-')[2].isascii() and r['number'].partition('-')[2].isdigit()), default=0)


def issue(db,lead=None,country='ve'):
    if lead is None:
        row = db.execute("""INSERT INTO staff_sequences(seq_key,next_val) VALUES ('training',2)
            ON CONFLICT(seq_key) DO UPDATE SET next_val=staff_sequences.next_val+1
            RETURNING next_val""").fetchone()
        return f"TR-{row['next_val']-1:04d}"
    # UPDATE locks the lead counter. Other leads may reuse a former prefix;
    # manual inserts share the number lock until the transaction commits.
    suffix = ' FOR UPDATE' if db.db_type=='postgres' else ''
    row = db.execute('SELECT code,next_seq FROM staff_lead_codes WHERE lead_id=? AND country=?'+suffix,
                     (lead,country)).fetchone()
    if not row:
        raise StaffError(409,'Configure el código de líder para este país / 请先配置该国家的组长代号')
    seq = row['next_seq']
    while seq < 2147483647:
        number = f"{row['code']}-{seq:03d}"
        number_lock(db,number)
        seq += 1
        if not db.execute('SELECT 1 FROM staff_profiles WHERE number=? UNION ALL SELECT 1 FROM users WHERE username=? AND deleted_at IS NULL',
                          (number,number)).fetchone():
            db.execute('UPDATE staff_lead_codes SET next_seq=? WHERE lead_id=? AND country=?',(seq,lead,country))
            return number
    raise StaffError(409)


def number_lock(db,number):
    if db.db_type=='postgres':
        db.execute("SELECT pg_advisory_xact_lock(107,hashtext(?))",(number,)).fetchone()


def provisional_fields(uid, note, now, confirmed=False):
    if uid is None:
        return dict(id_recheck_by=None, id_recheck_set_at=None, id_recheck_note='', id_recheck_due_ve=None)
    return dict(id_recheck_by=uid, id_recheck_set_at=now,
                id_recheck_note=risk.redact_note(note or 'Documento vencido: aprobación temporal (30 días)'),
                id_recheck_due_ve=recheck_date(now) if confirmed else None)


def recheck_date(now):
    return ((now - timedelta(hours=4)).date() + timedelta(days=30)).isoformat()


def review(db,user,permissions,pid,data):
    uid,role = user['id'], user['role']
    revision = integer(data,'revision')
    action = text(data,'action',True,32)
    if role == 'trainer' and action in MOVES['lead_review']:
        raise StaffError(403)
    where,args = scope(db,user,permissions)
    if not db.execute(f'SELECT 1 FROM staff_profiles WHERE id=? AND ({where})',(pid,*args)).fetchone():
        # A stale submission may already have left this reviewer's queue.
        if db.execute('SELECT 1 FROM staff_review_log WHERE profile_id=? AND actor=?',(pid,uid)).fetchone():
            raise StaffError(409)
        raise StaffError(403)
    old = profile(db,pid)
    ids = [integer(data,k) for k in ('team_id','lead_id') if k in data]
    if action=='training_pass':
        recruiter = db.execute('SELECT team_creator_id FROM users WHERE id=?',(old['recruiter_id'],)).fetchone()
        if not recruiter or not recruiter['team_creator_id']:
            raise StaffError(403)
        team = recruiter['team_creator_id']
        ids.extend([team,old['recruiter_id']])
    closing = old['stage'] == 'in_training' and action in ('training_pass','reject')
    if closing:
        accounts = db.execute('SELECT account_id FROM staff_bindings WHERE profile_id=? AND ended_at IS NULL',
                              (pid,)).fetchall()
        locked_accounts = {r['account_id'] for r in accounts}
        ids.extend(locked_accounts)
    actor_lock(db,user,old['team_id'],old['lead_id'],*ids)
    p = profile(db,pid,True)
    if p['revision']!=revision or old['revision']!=revision:
        raise StaffError(409)
    where,args = scope(db,user,permissions)
    if not db.execute(f'SELECT 1 FROM staff_profiles WHERE id=? AND ({where})',(pid,*args)).fetchone():
        raise StaffError(403)
    stage = p['stage']
    # Recruiters retain read access to their funnel, not later approval powers.
    if role=='team_admin' and stage=='hr_review' and action not in ('hr_approve','reject'):
        raise StaffError(403)
    if role=='hr_recruiter' and stage!='hr_review':
        raise StaffError(403)
    if stage not in MOVES or action not in (*MOVES[stage],'reject'):
        raise StaffError(409)
    if role!='admin' and p['created_by']==uid and not p['invite_link_id'] and action!='edit':
        raise StaffError(403)
    note = text(data,'reason',action in ('reject','return_to_hr','return_to_training','final_return'))
    target = 'rejected' if action=='reject' else MOVES[stage][action]
    if action=='final_return':
        target = data.get('to_stage','lead_review')
        if target not in ('hr_review','lead_review'):
            raise StaffError()
    fields = {'revision','action','reason'}
    temporary, clear = data.get('provisional_id',False), data.get('clear_provisional_id',False)
    if action in ('hr_approve','training_confirm','training_pass','lead_approve','final_confirm'):
        fields.update(('provisional_id','clear_provisional_id','note'))
        if type(temporary) is not bool or type(clear) is not bool or (temporary and clear):
            raise StaffError()
        if temporary:
            note = risk.redact_note(text(data,'note') or note)
    if action=='edit':
        fields.update(application.INPUTS | {'notes'})
    elif action in ('training_pass','lead_approve','final_confirm'):
        fields.update(('team_id','lead_id'))
    elif action=='final_return':
        fields.add('to_stage')
    if data.keys()-fields:
        raise StaffError()
    if action!='reject':
        risk.check_profile(db,p)
    now,issued = datetime.utcnow(),None
    changes = dict(stage=target,updated_at=now)
    if temporary or clear:
        changes.update(provisional_fields(uid if temporary else None, note, now))
    if target=='confirmed' and not clear and (temporary or p['id_recheck_set_at']):
        changes['id_recheck_due_ve'] = recheck_date(now)
    if action=='edit':
        changes.update(application.validate(data,p))
        if 'notes' in data:
            changes['notes'] = text(data,'notes')
        risk.check(db,changes.get('phone_hash',p['phone_hash']),changes.get('identity_hash',p['identity_hash']),
                   p['country'],changes.get('contact_phone',p['contact_phone']))
    elif action=='training_confirm':
        changes['training_issued_at'] = p['training_issued_at'] or now
        if not p['training_number']:
            issued = issue(db)
            changes['training_number'] = issued
    elif action=='training_pass':
        if (data.get('team_id',team)!=team or (role=='trainer' and team!=user['team_creator_id'])
                or not db.execute('SELECT id FROM users WHERE id=? AND team_creator_id=?',(p['recruiter_id'],team)).fetchone()
                or not business_policy.onboarding_enabled(db,team)):
            raise StaffError(403)
        changes.update(team_id=team,lead_id=None)
    elif action in ('lead_approve','final_confirm'):
        team = p['team_id']
        lead = p['lead_id'] if stage=='final_review' and 'lead_id' not in data else integer(data,'lead_id')
        if data.get('team_id',team)!=team or lead not in {r['id'] for r in leaders(db,team)}:
            raise StaffError(403)
        lead_valid(db,team,lead)
        issued = issue(db,lead,p['country'])
        changes.update(number=issued,confirmed_at=p['confirmed_at'] or now,enabled=1,lead_id=lead)
    elif action=='reject':
        changes.update(reject_reason=note,rejected_at=now)
    elif target in ('hr_review','in_training') and stage in ('final_review','lead_review'):
        changes.update(team_id=None,lead_id=None)
    if closing:
        active = db.execute('SELECT id,account_id FROM staff_bindings WHERE profile_id=? AND ended_at IS NULL',
                            (pid,)).fetchall()
        # A bind can finish between the initial read and the profile lock.
        if any(r['account_id'] not in locked_accounts for r in active):
            raise StaffError(409)
        close_bindings(db, [r['id'] for r in active], uid,
                       'training_pass' if action == 'training_pass' else 'training_reject')
    sets = ','.join(k+'=?' for k in changes)
    if not db.execute(f'UPDATE staff_profiles SET {sets},revision=revision+1 WHERE id=? AND revision=?',
                      (*changes.values(),pid,revision)).rowcount:
        raise StaffError(409)
    if action=='edit' and 'identity' in data:
        application.save_identity(db,pid,data['identity'],uid)
    p.update(changes)
    if target=='confirmed':
        from .accounts import create_account
        create_account(db,p)
        log(db,p,target,'portal_created',uid)
    # A return clears the live assignment, but its audit keeps the deciding team.
    log(db,dict(p,team_id=p['team_id'] or old['team_id']),stage,action,uid,note,issued)
    return dict(stage=target,revision=revision+1,issued_number=issued)
