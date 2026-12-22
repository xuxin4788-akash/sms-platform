"""Shared grant storage and lifecycle. Callers own the transaction on roster edits."""
import json

from staff import bindings


# Separate from read_* grants. Selecting all reports alone never grants resets.
LEAD = ['group_lead', '']
MEMBER_BUNDLE = ('read_sms','read_sms_detail','read_mail','read_mail_detail','read_voice','read_audio')


def init_policy(db):
    db.execute("""CREATE TABLE IF NOT EXISTS business_access (
        uid INTEGER PRIMARY KEY REFERENCES users(id), team_id INTEGER NOT NULL REFERENCES users(id),
        settings TEXT NOT NULL, voice_country TEXT)""")
    db.execute("CREATE TABLE IF NOT EXISTS explicit_menu (uid INTEGER PRIMARY KEY REFERENCES users(id))")
    key = 'SERIAL PRIMARY KEY' if db.db_type == 'postgres' else 'INTEGER PRIMARY KEY'
    db.execute("""CREATE TABLE IF NOT EXISTS access_grants (
        subject_id INTEGER NOT NULL REFERENCES users(id),
        team_id INTEGER NOT NULL REFERENCES users(id),
        capability TEXT NOT NULL,
        resource TEXT NOT NULL,
        PRIMARY KEY(subject_id, capability, resource))""")
    db.execute(f"""CREATE TABLE IF NOT EXISTS access_history (
        id {key}, actor_id INTEGER NOT NULL, subject_id INTEGER NOT NULL,
        team_id INTEGER NOT NULL, previous TEXT NOT NULL, current_grants TEXT NOT NULL,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""INSERT INTO role_permissions(role, label, permissions)
        VALUES ('data_agent','Data Agent','[]') ON CONFLICT(role) DO NOTHING""")
    db.commit()


def is_group_lead(db, uid):
    """A delegation is only valid in the account’s current team."""
    return bool(db.execute(
        """SELECT 1 FROM access_grants a JOIN users u ON u.id=a.subject_id AND u.team_creator_id=a.team_id
           WHERE a.subject_id=? AND a.capability='group_lead' AND a.resource=''""",
        (uid,)).fetchone())


def grants(db, uid):
    return sorted([r['capability'], r['resource']] for r in db.execute(
        'SELECT capability, resource FROM access_grants WHERE subject_id=?', (uid,)).fetchall())


def replace(db, actor, uid, team, rights):
    previous = grants(db, uid)
    if previous == rights:
        return
    if LEAD in previous:
        if LEAD not in rights:
            bindings.remove_lead(db, uid, actor)
        else:
            # Valid lead assignments always include the full bundle. Export is optional.
            before = {mid for key, mid in previous if key in MEMBER_BUNDLE}
            after = {mid for key, mid in rights if key in MEMBER_BUNDLE}
            if before - after:
                bindings.release_roster(db, uid, actor, before - after)
    db.execute('DELETE FROM access_grants WHERE subject_id=?', (uid,))
    for action, target in rights:
        db.execute('INSERT INTO access_grants(subject_id,team_id,capability,resource) VALUES (?,?,?,?)',
                   (uid, team, action, target))
    audit(db, actor, uid, team, previous, rights)


def audit(db, actor, uid, team, previous, rights):
    db.execute("""INSERT INTO access_history(actor_id,subject_id,team_id,previous,current_grants)
                  VALUES (?,?,?,?,?)""", (actor, uid, team, json.dumps(previous), json.dumps(rights)))


def revoke(db, uid, actor):
    bindings.release(db, uid, actor, "account_change")
    # Called inside the lifecycle transaction, before team/role changes.
    rows = db.execute("""SELECT DISTINCT subject_id,team_id FROM access_grants
        WHERE subject_id=? OR team_id=? OR (capability LIKE 'read_%' AND resource=?)""",
        (uid, uid, str(uid))).fetchall()
    for row in rows:
        subject, team = row['subject_id'], row['team_id']
        # Remove only the affected grants. Never reinsert other employees
        # from a snapshot taken before a concurrent revocation.
        old = grants(db, subject)
        if uid in (subject, team):
            if LEAD in old:
                bindings.remove_lead(db, subject, actor)
            db.execute('DELETE FROM access_grants WHERE subject_id=? AND team_id=?', (subject, team))
        else:
            db.execute('DELETE FROM access_grants WHERE subject_id=? AND team_id=? AND resource=?',
                       (subject, team, str(uid)))
        new = grants(db, subject)
        if old != new:
            audit(db, actor, subject, team, old, new)


COUNTRIES = {'mx': 'México', 'co': 'Colombia', 'pe': 'Perú', 'ar': 'Argentina'}
