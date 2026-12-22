"""Shared live recipient policy for shift events, inbox and scanner."""
import uuid
from account_grants import MEMBER_BUNDLE

# Internal policy only. Neither clients nor team settings can select an audience.
INBOX_ROLE = 'data_agent'


def inbox_allowed(user, is_lead, pages):
    if user['role'] == 'trainer':
        return is_lead and 'agent-report' in pages and recipient_role() in ('data_agent','group_lead')
    role = 'group_lead' if is_lead else 'data_agent'
    return user['role']=='data_agent' and 'agent-report' in pages and role==recipient_role()


def recipient_role():
    return INBOX_ROLE


# Match full assignments only. Both dispatch and read check current live membership.
def audiences(db, agent=None):
    marks = ','.join('?' for _ in MEMBER_BUNDLE)
    # Group grants before joining employees: avoid repeating the integer/text
    # comparison for every individual capability. Keep the live scope checks.
    where = 'AND a.subject_id=?' if agent is not None else ''
    args = (agent,) if agent is not None else ()
    if recipient_role() not in ('data_agent','group_lead'):
        return {}
    marker = "EXISTS (SELECT 1 FROM access_grants l WHERE l.subject_id=d.id AND l.team_id=t.id AND l.capability='group_lead' AND l.resource='')"
    exclude = 'NOT' if recipient_role()=='data_agent' else ''
    rows = db.execute(f"""WITH bundled AS (
        SELECT a.subject_id,a.team_id,a.resource,0 AS training FROM access_grants a
        WHERE a.capability IN ({marks}) {where}
        GROUP BY a.subject_id,a.team_id,a.resource HAVING COUNT(DISTINCT a.capability)=?
        UNION ALL
        SELECT a.subject_id,a.team_id,p.resource,1 FROM access_grants a
        JOIN access_grants p ON p.subject_id=a.team_id AND p.team_id=a.team_id
        WHERE a.capability='group_lead' AND a.resource='' AND p.capability='training_account' {where}
    )
    SELECT d.role,d.id AS agent,t.id AS team,m.id AS member FROM bundled b
    JOIN users d ON d.id=b.subject_id AND d.team_creator_id=b.team_id
    JOIN users t ON t.id=b.team_id
    JOIN users m ON m.team_creator_id=t.id AND CAST(m.id AS TEXT)=b.resource
    WHERE d.is_active=1 AND d.deleted_at IS NULL
      AND t.role='team_admin' AND t.is_active=1 AND t.deleted_at IS NULL
      AND m.role='team_member' AND m.is_active=1 AND m.deleted_at IS NULL
      AND ((d.role='data_agent' AND b.training=0 AND {exclude} {marker}) OR (d.role='trainer' AND b.training=1 AND {marker}))""",
        (*MEMBER_BUNDLE,*args,len(MEMBER_BUNDLE),*args)).fetchall()
    out, training = {}, {}
    for r in rows:
        if r['role'] == 'trainer':
            import business_policy
            if r['team'] not in training:
                training[r['team']] = business_policy.training_access(db, r['team'])
            if not training[r['team']]:
                continue
        out.setdefault((r['team'],r['member']),set()).add(r['agent'])
    return out


def emit(db, uid, team, kind, anchor, issued, recipients=None):
    eid = uuid.uuid4().hex
    # Do not reissue a legacy warning or send a lower level after escalation.
    guard = ''
    args = (eid,uid,team,kind,anchor,issued)
    if kind in ('idle_notice','idle_warning'):
        guard = """ WHERE NOT EXISTS (SELECT 1 FROM work_event
            WHERE uid=? AND team=? AND anchor=? AND kind IN ('idle','idle_warning'))"""
        args += (uid,team,anchor)
    inserted = db.execute("""INSERT INTO work_event(eid,uid,team,kind,anchor,issued)
        SELECT ?,?,?,?,?,?""" + guard + ' ON CONFLICT(uid,team,kind,anchor) DO NOTHING',args)
    if not inserted.rowcount or kind in ('replace','lunch'):
        return
    if recipients is None:
        recipients = audiences(db)
    for agent in recipients.get((team,uid),()):
        db.execute('INSERT INTO work_inbox(agent,eid) VALUES(?,?)',(agent,eid))
