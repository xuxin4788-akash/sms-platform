"""Account lifecycle hooks run inside the caller's transaction."""
from . import handover, duty
from database.locks import lock_users
from .risk import StaffError


def lock_lifecycle(db, targets, *related):
    """Lock accounts that may be freed by removing a lead, before any user update."""
    def members():
        result = set()
        for start in range(0,len(targets),400):
            ids = targets[start:start+400]
            marks = ','.join('?' for _ in ids)
            rows = db.execute(f"""SELECT b.account_id FROM staff_bindings b
                JOIN staff_profiles p ON p.id=b.profile_id AND p.stage='confirmed'
                WHERE p.lead_id IN ({marks}) AND b.ended_at IS NULL""",tuple(ids)).fetchall()
            result.update(r['account_id'] for r in rows)
        return result
    accounts = members()
    lock_users(db,*related,*targets,*accounts)
    if members()-accounts:
        raise StaffError(409,'Actualice los datos / 绑定发生变化，请刷新')


def release(db, account, actor, reason, binding=None):
    """Caller holds the account lock. Keep closed assignments for future attribution."""
    if reason == 'account_change':
        handover.cancel_bind_requests(db, handover.clock(), account_id=account, actor_id=actor)
    row = db.execute('SELECT id FROM staff_bindings WHERE account_id=? AND ended_at IS NULL',
                     (account,)).fetchone()
    if not row or (binding and row['id'] != binding):
        return False
    close_bindings(db, [row['id']], actor, reason)
    return True


def close_bindings(db, ids, actor, reason, *, now=None):
    now = now or handover.clock()
    for start in range(0, len(ids), 400):
        batch = ids[start:start+400]
        marks = ','.join('?' for _ in batch)
        if reason in ('lead_removed','account_change','resigned'):
            # Implicit revocations also invalidate the previous operator's login.
            # Never deliver passwords through user-management or resignation APIs.
            rows = db.execute(f"""SELECT b.id,b.started_at,b.account_id,b.profile_id,p.team_id,p.lead_id,u.username
                FROM staff_bindings b JOIN staff_profiles p ON p.id=b.profile_id
                JOIN users u ON u.id=b.account_id WHERE b.id IN ({marks})
                AND b.ended_at IS NULL AND p.stage='confirmed' ORDER BY b.account_id""",tuple(batch)).fetchall()
            for team in {r['team_id'] for r in rows}:
                group = [r for r in rows if r['team_id']==team]
                hits = handover.binding_first_marks(db,group,now)
                for i in range(0,len(group),32):
                    chunk = group[i:i+32]
                    handover.rotate(db,chunk,actor,'approved_unbind',now,
                                    handover.credentials(len(chunk)),hits,reason)
        handover.end_rows(db,batch,actor,reason,now)


def release_training(db, team, actor):
    """The policy writer holds the team lock. Trainees have no formal team yet."""
    rows = db.execute("""SELECT b.id FROM staff_bindings b
        JOIN users t ON t.id=b.bound_by
        JOIN staff_profiles p ON p.id=b.profile_id
        WHERE ((t.role='trainer' AND t.team_creator_id=?) OR EXISTS (
            SELECT 1 FROM access_grants a WHERE a.subject_id=? AND a.team_id=a.subject_id
              AND a.capability='training_account' AND a.resource=CAST(b.account_id AS TEXT)))
          AND p.stage='in_training' AND b.ended_at IS NULL ORDER BY b.id""", (team,team)).fetchall()
    close_bindings(db, [r['id'] for r in rows], actor, 'policy_disabled')


def release_roster(db, uid, actor, removed=None):
    """Only the originating lead's active links, never a read-only analyst's scope."""
    # The second slot is bound by the approver, but belongs to the profile's lead.
    rows = db.execute("""SELECT b.id,b.account_id FROM staff_bindings b
        JOIN staff_profiles p ON p.id=b.profile_id WHERE b.ended_at IS NULL AND
        ((p.stage='confirmed' AND p.lead_id=?) OR (p.stage='in_training' AND b.bound_by=?))""",
        (uid, uid)).fetchall()
    pending = db.execute("""SELECT account_id FROM staff_bind_requests
        WHERE requested_by=? AND decision IS NULL ORDER BY account_id""", (uid,)).fetchall()
    now = handover.clock()
    for r in pending:
        if removed is None or str(r['account_id']) in removed:
            handover.cancel_bind_requests(db, now, account_id=r['account_id'], actor_id=actor)
    close_bindings(db, [r['id'] for r in rows if removed is None or str(r['account_id']) in removed],
                   actor, 'lead_removed')


def forget_lead(db, uid):
    db.execute('UPDATE staff_profiles SET lead_id=NULL,revision=revision+1 WHERE lead_id=?', (uid,))


def remove_lead(db, uid, actor):
    release_roster(db, uid, actor)
    duty.cancel_pending(db, actor, handover.clock(), lead_id=uid)
    forget_lead(db, uid)


def training_bindings(db, team):
    """Map live accounts to bindings; never make a formal or foreign binding available."""
    rows = db.execute("""SELECT b.id,b.account_id,p.stage,r.team_creator_id AS origin
        FROM staff_bindings b JOIN users u ON u.id=b.account_id
        JOIN staff_profiles p ON p.id=b.profile_id LEFT JOIN users r ON r.id=p.recruiter_id
        WHERE u.team_creator_id=? AND b.ended_at IS NULL""", (team,)).fetchall()
    return {r['account_id']: r['id'] if r['stage']=='in_training' and r['origin']==team else None
            for r in rows}
