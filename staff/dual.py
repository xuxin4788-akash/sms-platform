"""Second formal work account. Serialize decisions with grants and profile edits."""
from datetime import datetime, timedelta
from uuid import uuid4

from flask import jsonify

from access_policy import lead_members
from auth.session import actor_lock_ids, verify_actor
from database.locks import lock_users
from . import handover, risk, schedule
from .directory import teams


def active_slots(db, pid):
    return {r['slot'] for r in db.execute(
        'SELECT slot FROM staff_bindings WHERE profile_id=? AND ended_at IS NULL', (pid,)).fetchall()}


def assign(db, profile, account, slots, actor, now, note=''):
    if not db.execute("""INSERT INTO staff_bindings(id,profile_id,account_id,slot,bound_by,started_at)
            VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
            (uuid4().hex, profile['id'], account, 2 if 1 in slots else 1, actor, now)).rowcount:
        return False
    if profile['stage']=='confirmed':
        handover.record(db, dict(team_id=profile['team_id'], lead_id=profile['lead_id'],
                        profile_id=profile['id'], account_id=account), actor, 'same_day_assign', now, False, note)
    return True


def reserve(db, profile, account, actor, now):
    expires = now + handover.BIND_REQUEST_TTL
    if db.execute('SELECT 1 FROM staff_bindings WHERE account_id=? AND ended_at IS NULL',
                  (account,)).fetchone() or not db.execute("""INSERT INTO staff_bind_requests
            (id,team_id,profile_id,account_id,requested_by,requested_at,expires_at)
            VALUES (?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
            (uuid4().hex, profile['team_id'], profile['id'], account, actor, now, expires)).rowcount:
        return jsonify(error='Cuenta o solicitud no disponible / 账户已占用或已有待审申请'),409
    db.commit()
    return jsonify(ok=True, bind_requested=True, expires_at=str(expires),
                   expires_in_ms=handover.BIND_REQUEST_TTL//timedelta(milliseconds=1))


def eligible(db, profile, q, now):
    if (profile['stage']!='confirmed' or not profile['enabled'] or profile['resigned_at']
            or profile['lead_id']!=q['requested_by']
            or q['account_id'] not in lead_members(db,q['requested_by'],q['team_id'])):
        return False
    try:
        risk.check_profile(db,profile)
    except risk.BlockedApplicant:
        return False
    day = handover.boundary(now)[0]
    return day < schedule.SCHEDULE_ENFORCE_FROM or schedule.effective_status(db,profile,day)=='duty'


def decide(db, user, permissions, team, rid, action):
    uid = user['id']
    cancel = action=='cancel_bind'
    denied = jsonify(error='Acceso denegado / 无权操作'),403
    if user['role'] not in (('data_agent',) if cancel else ('admin','team_admin')):
        return denied
    hint = db.execute("""SELECT q.profile_id,q.account_id,q.requested_by,p.lead_id
        FROM staff_bind_requests q JOIN staff_profiles p ON p.id=q.profile_id
        WHERE q.id=? AND q.team_id=? AND p.team_id=q.team_id""", (rid,team)).fetchone()
    if not hint:
        return denied
    # Only the applicant can withdraw. Nobody can decide their own application.
    if (hint['requested_by']==uid) != cancel:
        return denied
    lock_users(db, *actor_lock_ids(user), team, hint['account_id'], hint['requested_by'], hint['lead_id'])
    current = verify_actor(db,user)
    if not current or team not in {t['id'] for t in teams(db,dict(current),permissions)}:
        return denied
    lock = ' FOR UPDATE' if db.db_type=='postgres' else ''
    profile = db.execute('SELECT * FROM staff_profiles WHERE id=? AND team_id=?'+lock,
                         (hint['profile_id'],team)).fetchone()
    q = db.execute('SELECT * FROM staff_bind_requests WHERE id=? AND team_id=?'+lock,(rid,team)).fetchone()
    if not profile or not q or any(q[k]!=hint[k] for k in ('profile_id','account_id','requested_by')):
        return denied
    expired = 'Solicitud rechazada automáticamente (10 min) / 申请已超过 10 分钟自动驳回'
    if q['decision']:
        return jsonify(error=expired if q['decision']=='expired' else 'Solicitud cerrada / 申请已处理'),409

    def finish(decision, error=None):
        db.execute("""UPDATE staff_bind_requests SET decision=?,decided_by=?,decided_at=?
                   WHERE id=? AND decision IS NULL""", (decision,None if decision=='expired' else uid,now,rid))
        db.commit()
        return (jsonify(error=error),409) if error else jsonify(ok=True)

    now = handover.clock()
    deadline = datetime.fromisoformat(str(q['expires_at']))
    if now >= deadline:
        return finish('expired', expired)
    if cancel or action=='reject_bind':
        return finish('canceled' if cancel else 'reject')
    slots = active_slots(db,profile['id'])
    valid = (len(slots)==1 and eligible(db,profile,q,now)
             and not db.execute('SELECT 1 FROM staff_bindings WHERE account_id=? AND ended_at IS NULL',
                                (q['account_id'],)).fetchone())
    now = handover.clock()
    if now >= deadline:
        return finish('expired', expired)
    if not valid or not assign(db,profile,q['account_id'],slots,uid,now,'Segunda cuenta aprobada'):
        return finish('canceled','Solicitud cancelada por cambios / 条件已变化，申请已取消')
    return finish('approve')
