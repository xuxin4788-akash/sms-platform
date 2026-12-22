"""Onboarding state transitions. Lock users first, profile second, counters last."""
from datetime import datetime
from uuid import uuid4

import business_policy
from database.locks import lock_users
from . import application, risk
from .bindings import close_bindings
from .directory import leaders, teams
from .risk import StaffError

MOVES = {
    'hr_review': {'edit':'hr_review', 'hr_approve':'training_review'},
    'training_review': {'training_confirm':'in_training', 'return_to_hr':'hr_review'},
    'in_training': {'training_pass':'lead_review', 'retrain':'in_training'},
    'lead_review': {'lead_approve':'final_review', 'reassign_lead':'lead_review',
                    'return_to_training':'in_training'},
    'final_review': {'final_confirm':'confirmed', 'final_return':'lead_review'},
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
        lock_users(db,user['id'],*ids)
    else:
        team = user['id'] if user['role']=='team_admin' else user['team_creator_id']
        lock_users(db,user['id'],team,*ids)
        if not business_policy.onboarding_enabled(db,team):
            raise StaffError(403)
    if not db.execute("""SELECT id FROM users WHERE id=? AND role=? AND is_active=1
                         AND deleted_at IS NULL AND session_token=?""",
                      (user['id'],user['role'],user['session_token'])).fetchone():
        raise StaffError(403)


def profile(db, pid, lock=False):
    suffix = ' FOR UPDATE' if lock and db.db_type=='postgres' else ''
    row = db.execute('SELECT * FROM staff_profiles WHERE id=?'+suffix,(pid,)).fetchone()
    if not row:
        raise StaffError(404)
    return dict(row)


def has_activity(db,uid):
    return bool(db.execute("""SELECT 1 WHERE EXISTS (SELECT 1 FROM staff_invite_links WHERE recruiter_id=?)
        OR EXISTS (SELECT 1 FROM staff_profiles WHERE recruiter_id=?)
        OR EXISTS (SELECT 1 FROM staff_review_log WHERE actor=?)""",(uid,uid,uid)).fetchone())


def scope(db, user, permissions):
    role, uid = user['role'],user['id']
    if role=='admin':
        return '1=1',()
    if role=='hr_recruiter':
        return 'recruiter_id=?',(uid,)
    if role=='trainer':
        return """stage IN ('training_review','in_training') AND EXISTS (
            SELECT 1 FROM users r WHERE r.id=staff_profiles.recruiter_id AND r.team_creator_id=?)""",(user['team_creator_id'],)
    if role in ('team_admin','data_agent'):
        allowed = teams(db,user,permissions)
        if allowed:
            clause = "stage='lead_review' AND team_id=?"
            team = allowed[0]['id']
            if role=='data_agent':
                return clause+' AND lead_id=?',(team,uid)
            return clause,(team,)
    raise StaffError(403)


def lead_valid(db,team,lead):
    if not db.execute("""SELECT id FROM users WHERE id=? AND role='team_admin'
                          AND is_active=1 AND deleted_at IS NULL""",(team,)).fetchone():
        raise StaffError(409)
    if lead not in {r['id'] for r in leaders(db, team)}:
        raise StaffError(409)


def log(db,p,previous,action,actor,note=None,issued=None):
    db.execute("""INSERT INTO staff_review_log
        (id,profile_id,from_stage,to_stage,action,actor,note,target_team_id,target_lead_id,issued_number,occurred_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (uuid4().hex,p['id'],previous,p['stage'],action,actor,note,p.get('team_id'),p.get('lead_id'),
         issued,datetime.utcnow()))


def create(db,data,recruiter,actor,link=None,*,pid):
    fields = application.validate(data)
    risk.check(db,fields['phone_hash'],fields['identity_hash'])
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
    return pid


def issue(db,lead=None):
    if lead is None:
        row = db.execute("""INSERT INTO staff_sequences(seq_key,next_val) VALUES ('training',2)
            ON CONFLICT(seq_key) DO UPDATE SET next_val=staff_sequences.next_val+1
            RETURNING next_val""").fetchone()
        return f"TR-{row['next_val']-1:04d}"
    # UPDATE locks the lead counter. Other leads may reuse a former prefix;
    # manual inserts share the number lock until the transaction commits.
    while True:
        row = db.execute("""UPDATE staff_lead_codes SET next_seq=next_seq+1 WHERE lead_id=?
                            RETURNING code,next_seq""",(lead,)).fetchone()
        if not row:
            raise StaffError(409,'Falta código de líder / 请配置组长缩写')
        number = f"{row['code']}-{row['next_seq']-1:03d}"
        number_lock(db,number)
        if not db.execute('SELECT 1 FROM staff_profiles WHERE number=?',(number,)).fetchone():
            return number


def number_lock(db,number):
    if db.db_type=='postgres':
        db.execute("SELECT pg_advisory_xact_lock(107,hashtext(?))",(number,)).fetchone()


def review(db,user,permissions,pid,data):
    uid,role = user['id'], user['role']
    revision = integer(data,'revision')
    action = text(data,'action',True,32)
    if role == 'trainer' and action in MOVES['lead_review']:
        raise StaffError(403)
    where,args = scope(db,user,permissions)
    if not db.execute(f'SELECT 1 FROM staff_profiles WHERE id=? AND {where}',(pid,*args)).fetchone():
        # A stale submission may already have left this reviewer's queue.
        if db.execute('SELECT 1 FROM staff_review_log WHERE profile_id=? AND actor=?',(pid,uid)).fetchone():
            raise StaffError(409)
        raise StaffError(403)
    old = profile(db,pid)
    ids = [integer(data,k) for k in ('team_id','lead_id') if k in data]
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
    if not db.execute(f'SELECT 1 FROM staff_profiles WHERE id=? AND {where}',(pid,*args)).fetchone():
        raise StaffError(403)
    stage = p['stage']
    # Recruiters retain read access to their funnel, not later approval powers.
    if role=='hr_recruiter' and stage!='hr_review':
        raise StaffError(403)
    if stage not in MOVES or action not in (*MOVES[stage],'reject'):
        raise StaffError(409)
    if role!='admin' and p['created_by']==uid and not p['invite_link_id'] and action!='edit':
        raise StaffError(403)
    if action=='reassign_lead' and role not in ('admin','team_admin'):
        raise StaffError(403)
    note = text(data,'reason',action in ('reject','return_to_hr','return_to_training','final_return'))
    target = 'rejected' if action=='reject' else MOVES[stage][action]
    if action=='final_return':
        target = data.get('to_stage','lead_review')
        if target not in ('hr_review','lead_review'):
            raise StaffError()
    fields = {'revision','action','reason'}
    if action=='edit':
        fields.update(application.INPUTS | {'notes'})
    elif action in ('training_pass','reassign_lead'):
        fields.update(('team_id','lead_id'))
    elif action=='final_return':
        fields.add('to_stage')
    if data.keys()-fields:
        raise StaffError()
    if action!='reject':
        risk.check(db,*risk.hashes(db,p))
    now,issued = datetime.utcnow(),None
    changes = dict(stage=target,updated_at=now)
    if action=='edit':
        changes.update(application.validate(data,p))
        if 'notes' in data:
            changes['notes'] = text(data,'notes')
        risk.check(db,changes.get('phone_hash',p['phone_hash']),changes.get('identity_hash',p['identity_hash']))
    elif action=='training_confirm' and not p['training_number']:
        issued = issue(db)
        changes.update(training_number=issued,training_issued_at=now)
    elif action in ('training_pass','reassign_lead'):
        team = integer(data,'team_id') if action=='training_pass' else p['team_id']
        if role=='trainer' and team!=user['team_creator_id']:
            raise StaffError(403)
        lead = integer(data,'lead_id')
        if data.get('team_id',team)!=team:
            raise StaffError(403)
        lead_valid(db,team,lead)
        changes.update(team_id=team,lead_id=lead)
    elif action in ('lead_approve','final_confirm'):
        lead_valid(db,p['team_id'],p['lead_id'])
        if action=='final_confirm':
            issued = issue(db,p['lead_id'])
            changes.update(number=issued,confirmed_at=now,enabled=1)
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
    log(db,p,stage,action,uid,note,issued)
    return dict(stage=target,revision=revision+1,issued_number=issued)
