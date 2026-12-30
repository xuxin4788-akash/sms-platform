"""Read the existing permission policies and return only permitted profiles and accounts."""
import access_policy
import business_policy
from . import handover


def teams(db, user, permissions):
    role = user['role']
    if role == 'admin':
        return [dict(r) for r in db.execute("""SELECT id,username FROM users WHERE role='team_admin'
                    AND deleted_at IS NULL AND is_active=1 ORDER BY username""").fetchall()]
    lead = role in ('data_agent', 'trainer')
    if not lead and role != 'team_admin':
        return []
    team = user['team_creator_id'] if lead else user['id']
    if not team or ('agent-report' if lead else 'users') not in permissions(user):
        return []
    if role == 'trainer' and not business_policy.onboarding_enabled(db, team):
        return []
    settings = business_policy.load(db, team)
    if not business_policy.allowed(settings, 'manage'):
        return []
    if lead and (not business_policy.allowed(settings, 'data') or not db.execute(
            """SELECT 1 FROM access_grants WHERE subject_id=? AND team_id=?
               AND capability='group_lead' AND resource=''""",(user['id'],team)).fetchone()):
        return []
    return [dict(r) for r in db.execute("""SELECT id,username FROM users WHERE id=? AND role='team_admin'
                AND deleted_at IS NULL AND is_active=1""",(team,)).fetchall()]


def leaders(db, team):
    return [dict(r) for r in db.execute("""SELECT u.id,u.username FROM users u JOIN access_grants a
        ON a.subject_id=u.id AND a.team_id=u.team_creator_id AND a.capability='group_lead' AND a.resource=''
        WHERE u.team_creator_id=? AND u.role='data_agent' AND u.is_active=1 AND u.deleted_at IS NULL
        ORDER BY u.username""",(team,)).fetchall()]


TRAINING = """stage='in_training' AND training_number IS NOT NULL AND EXISTS (
    SELECT 1 FROM users r WHERE r.id=staff_profiles.recruiter_id AND r.team_creator_id=?)"""


def directory(db, team, lead, training=False, *, now):
    scope = access_policy.lead_members(db,lead,team) if lead else None
    if training:
        profiles = {r['id']:dict(r, bindings=[]) for r in db.execute(
            """SELECT id,training_number,full_name,
                (SELECT COUNT(*) FROM staff_bindings b WHERE b.profile_id=staff_profiles.id
                 AND b.ended_at IS NULL) AS slot_count FROM staff_profiles WHERE """ + TRAINING +
            ' ORDER BY training_number', (team,)).fetchall()}
        for r in db.execute('''SELECT b.id,b.profile_id,b.account_id,u.username,b.started_at,b.bound_by,a.username AS binder
                FROM staff_bindings b JOIN users u ON u.id=b.account_id
                JOIN users a ON a.id=b.bound_by WHERE u.team_creator_id=? AND b.ended_at IS NULL ORDER BY b.started_at''',(team,)).fetchall():
            if r['profile_id'] in profiles and r['account_id'] in scope:
                profiles[r['profile_id']]['bindings'].append(dict(r,started_at=str(r['started_at'])))
    else:
        profiles = {r['id']:dict(r, bindings=[]) for r in db.execute(
            """SELECT id,number,full_name,enabled,lead_id,revision FROM staff_profiles WHERE stage='confirmed' AND team_id=?"""
            + (' AND lead_id=? AND enabled=1' if lead else '') + ' ORDER BY number',
            (team,lead) if lead else (team,)).fetchall()}
        for r in db.execute("""SELECT b.id,b.profile_id,b.account_id,u.username,b.started_at,
                    q.id AS pending, a.username AS requester FROM staff_bindings b
                    JOIN staff_profiles p ON p.id=b.profile_id JOIN users u ON u.id=b.account_id
                    LEFT JOIN staff_requests q ON q.binding_id=b.id AND q.decision IS NULL AND q.requested_at >= ?
                    LEFT JOIN users a ON a.id=q.requested_by
                    WHERE p.team_id=? AND u.team_creator_id=p.team_id AND b.ended_at IS NULL
                    ORDER BY b.started_at""",(handover.request_cutoff(now),team)).fetchall():
            if r['profile_id'] in profiles and (not lead or r['account_id'] in scope):
                profiles[r['profile_id']]['bindings'].append(dict(r,started_at=str(r['started_at'])))
    free = []
    if lead:
        free = [dict(r) for r in db.execute("""SELECT u.id,u.username FROM users u
            WHERE u.team_creator_id=? AND u.is_active=1 AND u.deleted_at IS NULL AND u.role='team_member'
            AND NOT EXISTS (SELECT 1 FROM staff_bindings b WHERE b.account_id=u.id AND b.ended_at IS NULL)
            ORDER BY u.username""",(team,)).fetchall() if r['id'] in scope]
    return dict(pool_size=len(scope) if training else None, profiles=list(profiles.values()), accounts=free, leaders=[] if lead else leaders(db,team))
