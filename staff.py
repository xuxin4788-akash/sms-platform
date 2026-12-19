"""Employee numbers are company identities, never login credentials."""
import re
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from flask import g, jsonify, request



def init(db):
    script = Path(__file__).with_name('deploy').joinpath('install-staff.sql').read_text()
    schema = script.split('-- BEGIN SHARED SCHEMA')[1].split('-- END SHARED SCHEMA')[0]
    for sql in schema.split(';'):
        if sql.strip():
            db.execute(sql)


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


def release_roster(db, uid, actor, removed=None):
    """Only the originating lead's active links, never a read-only analyst's scope."""
    rows = db.execute("""SELECT id,account_id FROM staff_bindings
                         WHERE bound_by=? AND ended_at IS NULL""", (uid,)).fetchall()
    close_bindings(db, [r['id'] for r in rows if removed is None or str(r['account_id']) in removed],
                   actor, 'lead_removed')


def forget_lead(db, uid):
    db.execute('UPDATE staff_profiles SET lead_id=NULL,revision=revision+1 WHERE lead_id=?', (uid,))


def teams(db, user, permissions):
    import business_policy
    role = user['role']
    if role == 'admin':
        return [dict(r) for r in db.execute("""SELECT id,username FROM users WHERE role='team_admin'
                    AND deleted_at IS NULL AND is_active=1 ORDER BY username""").fetchall()]
    lead = role == 'data_agent'
    if not lead and role != 'team_admin':
        return []
    team = user['team_creator_id'] if lead else user['id']
    if not team or ('agent-report' if lead else 'users') not in permissions(user):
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


def directory(db, team, lead):
    import access_policy
    scope = access_policy.lead_members(db,lead,team) if lead else None
    profiles = {r['id']:dict(r, bindings=[]) for r in db.execute(
        """SELECT id,number,full_name,enabled,lead_id,revision FROM staff_profiles WHERE team_id=?"""
        + (' AND lead_id=? AND enabled=1' if lead else '') + ' ORDER BY number',
        (team,lead) if lead else (team,)).fetchall()}
    for r in db.execute("""SELECT b.id,b.profile_id,b.account_id,u.username,b.started_at,
                q.id AS pending, a.username AS requester FROM staff_bindings b
                JOIN staff_profiles p ON p.id=b.profile_id JOIN users u ON u.id=b.account_id
                LEFT JOIN staff_requests q ON q.binding_id=b.id AND q.decision IS NULL
                LEFT JOIN users a ON a.id=q.requested_by
                WHERE p.team_id=? AND u.team_creator_id=p.team_id AND b.ended_at IS NULL
                ORDER BY b.started_at""",(team,)).fetchall():
        if r['profile_id'] in profiles and (not lead or r['account_id'] in scope):
            profiles[r['profile_id']]['bindings'].append(dict(r,started_at=str(r['started_at'])))
    free = []
    if lead:
        free = [dict(r) for r in db.execute("""SELECT u.id,u.username FROM users u
            WHERE u.team_creator_id=? AND u.is_active=1 AND u.deleted_at IS NULL AND u.role='team_member'
            AND NOT EXISTS (SELECT 1 FROM staff_bindings b WHERE b.account_id=u.id AND b.ended_at IS NULL)
            ORDER BY u.username""",(team,)).fetchall() if r['id'] in scope]
    return dict(profiles=list(profiles.values()), accounts=free, leaders=[] if lead else leaders(db,team))


FIELDS = {
    'create': {'number','full_name','lead_id'},
    'edit': {'profile','revision','full_name','lead_id','enabled'},
    'bind': {'profile','account'},
    'request': {'profile','account','binding'},
    'release': {'profile','account','binding'},
    'approve': {'profile','account','binding','pending'},
    'reject': {'profile','account','binding','pending'},
}


def install(app, get_db, login_required, lock, permissions):
    import access_policy
    @app.route('/api/staff', methods=['GET','POST'])
    @login_required
    def staff_directory():
        db, user = get_db(), g.user
        uid = user['id']
        lead = uid if user['role']=='data_agent' else None
        denied = jsonify(error='Acceso denegado / 无权操作'),403
        invalid = jsonify(error='Datos no válidos / 请检查填写内容'),400
        stale = jsonify(error='Actualice los datos / 记录已变更，请刷新'),409
        if request.method == 'GET':
            options = teams(db,user,permissions)
            if not options:
                return denied
            team = request.args.get('team',str(options[0]['id']))
            if team not in {str(t['id']) for t in options}:
                return denied
            return jsonify(teams=options,team=int(team),**directory(db,int(team),lead))

        data = request.get_json(silent=True)
        if not isinstance(data,dict) or not isinstance(data.get('action'),str):
            return invalid
        action, team = data['action'], data.get('team')
        if action not in FIELDS or set(data) != FIELDS[action] | {'team','action'}:
            return invalid
        if bool(lead) != (action in ('bind','request')):
            return denied
        for key in ('account','team','revision','lead_id'):
            if key in data and not (key=='lead_id' and data[key] is None):
                if type(data[key]) != int or not 0 < data[key] < 2**31:
                    return invalid
        for key in ('profile','binding','pending'):
            if key in data and (not isinstance(data[key],str) or not re.fullmatch('[a-f0-9]{32}',data[key])):
                return invalid
        if team not in {t['id'] for t in teams(db,user,permissions)}:
            return denied
        # Match grant editor lock order. Re-check scope after waiting.
        lock(db,uid)
        if team != uid:
            lock(db,team)
        current = db.execute('SELECT * FROM users WHERE id=? AND is_active=1 AND deleted_at IS NULL',(uid,)).fetchone()
        if (not current or current['session_token'] != user['session_token'] or current['role'] != user['role']
                or team not in {t['id'] for t in teams(db,dict(current),permissions)}):
            return denied
        account = data.get('account')
        if account:
            lock(db,account)
            if not db.execute("""SELECT 1 FROM users WHERE id=? AND team_creator_id=? AND role='team_member'
                                 AND is_active=1 AND deleted_at IS NULL""",(account,team)).fetchone():
                return denied
            if lead and account not in access_policy.lead_members(db,lead,team):
                return denied
        pid = data.get('profile')
        if pid:
            profile = db.execute('SELECT * FROM staff_profiles WHERE id=? AND team_id=?',(pid,team)).fetchone()
            if not profile or (lead and (profile['lead_id'] != lead or not profile['enabled'])):
                return denied
        now = datetime.utcnow()
        if action in ('create','edit'):
            name, owner = data['full_name'],data['lead_id']
            if not isinstance(name,str) or not 1 <= len(name.strip()) <= 100 or not name.isprintable():
                return invalid
            if owner and owner not in {r['id'] for r in leaders(db,team)}:
                return denied
            if action=='create':
                number = data['number']
                if not isinstance(number,str) or not re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9_.-]{0,39}',number.strip()):
                    return invalid
                result = db.execute("""INSERT INTO staff_profiles
                    (id,number,full_name,team_id,lead_id,enabled,created_by,created_at)
                    VALUES (?,?,?,?,?,1,?,?) ON CONFLICT(number) DO NOTHING""",
                    (uuid4().hex,number.strip().upper(),name.strip(),team,owner,uid,now))
                if not result.rowcount:
                    return jsonify(error='Número no disponible / 工号已占用'),409
            else:
                if type(data['enabled']) != bool:
                    return invalid
                if (owner != profile['lead_id'] or not data['enabled']) and db.execute(
                        'SELECT 1 FROM staff_bindings WHERE profile_id=? AND ended_at IS NULL',(pid,)).fetchone():
                    return jsonify(error='Desvincule primero / 请先解除工作账户绑定'),409
                if not db.execute("""UPDATE staff_profiles SET full_name=?,lead_id=?,enabled=?,revision=revision+1
                        WHERE id=? AND revision=?""",(name.strip(),owner,int(data['enabled']),pid,data['revision'])).rowcount:
                    return stale
        elif action=='bind':
            slots = {r['slot'] for r in db.execute(
                'SELECT slot FROM staff_bindings WHERE profile_id=? AND ended_at IS NULL',(pid,)).fetchall()}
            if len(slots)>=2:
                return jsonify(error='Máximo dos cuentas / 每人最多两个账户'),409
            if not db.execute("""INSERT INTO staff_bindings(id,profile_id,account_id,slot,bound_by,started_at)
                    VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                    (uuid4().hex,pid,account,2 if 1 in slots else 1,uid,now)).rowcount:
                return stale
        else:
            bid = data['binding']
            row = db.execute("""SELECT q.id,q.requested_by FROM staff_bindings b LEFT JOIN staff_requests q
                ON q.binding_id=b.id AND q.decision IS NULL
                WHERE b.id=? AND b.profile_id=? AND b.account_id=? AND b.ended_at IS NULL""",
                (bid,pid,account)).fetchone()
            if not row or row['id'] != data.get('pending'):
                return stale
            if action=='request':
                db.execute("""INSERT INTO staff_requests(id,binding_id,requested_by,requested_at)
                              VALUES (?,?,?,?)""",(uuid4().hex,bid,uid,now))
            elif action in ('approve','reject'):
                if row['requested_by']==uid:
                    return denied
                db.execute('UPDATE staff_requests SET decision=?,decided_by=?,decided_at=? WHERE id=?',
                           (action,uid,now,row['id']))
            if action in ('approve','release'):
                release(db,account,uid,action,bid)
        db.commit()
        return jsonify(ok=True)
