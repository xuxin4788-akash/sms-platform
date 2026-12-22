"""Account lifecycle hooks run inside the caller's transaction."""
from datetime import datetime


def release(db, account, actor, reason, binding=None):
    """Caller holds the account lock. Keep closed assignments for future attribution."""
    row = db.execute('SELECT id FROM staff_bindings WHERE account_id=? AND ended_at IS NULL',
                     (account,)).fetchone()
    if not row or (binding and row['id'] != binding):
        return False
    close_bindings(db, [row['id']], actor, reason)
    return True


def close_bindings(db, ids, actor, reason):
    now = datetime.utcnow()
    for start in range(0, len(ids), 400):
        batch = ids[start:start+400]
        marks = ','.join('?' for _ in batch)
        db.execute(f"""UPDATE staff_requests SET decided_at=?,decided_by=?,decision='closed'
                       WHERE binding_id IN ({marks}) AND decision IS NULL""", (now,actor,*batch))
        db.execute(f"""UPDATE staff_bindings SET ended_at=?,ended_by=?,end_reason=?
                       WHERE id IN ({marks}) AND ended_at IS NULL""", (now,actor,reason,*batch))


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
    rows = db.execute("""SELECT id,account_id FROM staff_bindings
                         WHERE bound_by=? AND ended_at IS NULL""", (uid,)).fetchall()
    close_bindings(db, [r['id'] for r in rows if removed is None or str(r['account_id']) in removed],
                   actor, 'lead_removed')


def forget_lead(db, uid):
    db.execute('UPDATE staff_profiles SET lead_id=NULL,revision=revision+1 WHERE lead_id=?', (uid,))


def remove_lead(db, uid, actor):
    release_roster(db, uid, actor)
    forget_lead(db, uid)


def training_bindings(db, team):
    """Map live accounts to bindings; never make a formal or foreign binding available."""
    rows = db.execute("""SELECT b.id,b.account_id,p.stage,r.team_creator_id AS origin
        FROM staff_bindings b JOIN users u ON u.id=b.account_id
        JOIN staff_profiles p ON p.id=b.profile_id LEFT JOIN users r ON r.id=p.recruiter_id
        WHERE u.team_creator_id=? AND b.ended_at IS NULL""", (team,)).fetchall()
    return {r['account_id']: r['id'] if r['stage']=='in_training' and r['origin']==team else None
            for r in rows}
