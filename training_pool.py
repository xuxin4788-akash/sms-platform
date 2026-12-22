"""Team-owned training accounts. All mutations serialize on the team and user rows."""
import secrets

from flask import g, jsonify, request

import account_grants as grants
import business_policy
import work_watch
from auth.passwords import hash_batch
from database.locks import lock_users
from staff import bindings


def valid_ids(ids):
    return (isinstance(ids,list) and all(type(i) is int and 0 < i < 2**31 for i in ids)
            and len(ids)==len(set(ids)))


def members(db, team):
    return [dict(r) for r in db.execute("""SELECT id,username,full_name FROM users
        WHERE team_creator_id=? AND role='team_member' AND is_active=1 AND deleted_at IS NULL
        ORDER BY username""",(team,)).fetchall()]


def active_actor(db):
    """Recheck identity and session after acquiring the ordered user locks."""
    row = db.execute("SELECT * FROM users WHERE id=? AND is_active=1 AND deleted_at IS NULL",
                     (g.user['id'],)).fetchone()
    if row and all(row[k]==g.user[k] for k in ('role','session_token','team_creator_id')):
        return dict(row)


def allowed(db, team, actor, permissions):
    return bool(actor and (actor['role'] == 'admin' or (
        actor['role'] == 'team_admin' and actor['id'] == team and 'users' in permissions(actor)
    )) and business_policy.training_access(db, team))


def occupancy(db, team, other_leads):
    occupied = other_leads(db, team, team, include_pool=False)
    live = bindings.training_bindings(db, team)
    for mid, bid in live.items():
        if bid is None:
            occupied.setdefault(str(mid), 'Cuenta vinculada')
    return occupied, live


def snapshot(db, team, other_leads):
    ids = grants.pool_ids(db, team)
    occupied, live = occupancy(db, team, other_leads)
    return dict(pool_members=members(db, team), pool_ids=ids,
                pool_bound_ids=[mid for mid in ids if live.get(mid)], other_leads=occupied)


def validate_selection(db, team, ids, previous):
    if not valid_ids(ids) or not valid_ids(previous):
        return jsonify(error='Selección inválida'), 400
    if not set(ids) <= {r['id'] for r in members(db, team)}:
        return jsonify(error='Acceso denegado'), 403


def save_locked(db, team, actor, permissions, other_leads, before, previous, ids):
    """Caller locks actor, team, old and new accounts together and owns the commit."""
    if not allowed(db, team, actor, permissions):
        return jsonify(error='Acceso denegado'), 403
    if before != sorted(previous) or before != grants.pool_ids(db, team):
        return jsonify(error='Los permisos cambiaron. Actualice la página.'), 409
    error = validate_selection(db, team, ids, previous)
    if error:
        return error
    occupied, live = occupancy(db, team, other_leads)
    conflicts = sorted(i for i in ids if str(i) in occupied)
    if conflicts:
        return jsonify(error='Hay cuentas asignadas. Actualice la página.', conflicts=conflicts), 409
    uid = actor['id']
    removed = sorted(set(before)-set(ids))
    bindings.close_bindings(db,[live[i] for i in removed if live.get(i)],uid,'pool_removed')
    for mid in removed:
        db.execute("""DELETE FROM access_grants WHERE subject_id=? AND team_id=?
            AND capability='training_account' AND resource=?""",(team,team,str(mid)))
    for mid in sorted(set(ids)-set(before)):
        db.execute("""INSERT INTO access_grants(subject_id,team_id,capability,resource)
            VALUES (?,?,'training_account',?)""",(team,team,str(mid)))
    grants.audit_pool(db,uid,team,before,sorted(ids))


def install(app, get_db, manager_required, login_required, permissions, local_time, other_leads, lead_members):
    @app.route('/api/training-accounts', methods=['GET','PUT'])
    @manager_required
    def training_accounts():
        db = get_db()
        uid = g.user['id']
        write = request.method=='PUT'
        body = request.get_json(silent=True) if write else {}
        if not isinstance(body,dict):
            return jsonify(error='Solicitud no válida'),400
        team = body.get('team') if write else request.args.get('team',type=int)
        if g.user['role']=='team_admin':
            if (write or 'team' in request.args) and team!=uid:
                return jsonify(error='Acceso denegado'),403
            team = uid
        if type(team) is not int or not 0 < team < 2**31:
            return jsonify(error='Seleccione un equipo'),400

        if not allowed(db, team, g.user, permissions):
            return jsonify(error='Acceso denegado'),403
        if not write:
            pool = snapshot(db, team, other_leads)
            history = db.execute("""SELECT actor_id,created_at,previous,current_grants FROM access_history
                WHERE subject_id=? AND team_id=? AND current_grants LIKE '%"training_accounts"%'
                ORDER BY id DESC LIMIT 10""",(team,team)).fetchall()
            return jsonify(team=team, members=pool['pool_members'], account_ids=pool['pool_ids'],
                           previous=pool['pool_ids'], bound_ids=pool['pool_bound_ids'],
                           other_leads=pool['other_leads'],
                           history=[dict(h,created_at=local_time(h['created_at'])) for h in history])
        ids, previous = body.get('account_ids'), body.get('previous')
        error = validate_selection(db, team, ids, previous)
        if error:
            return error
        before = grants.pool_ids(db, team)
        lock_users(db, uid, team, *before, *ids)
        error = save_locked(db, team, active_actor(db), permissions, other_leads, before, previous, ids)
        if error:
            return error
        db.commit()
        return jsonify(ok=True)

    @app.post('/api/agent/members/passwords')
    @login_required
    def trainer_passwords():
        db = get_db()
        uid,team = g.user['id'],g.user['team_creator_id']
        if g.user['role']!='trainer' or 'agent-report' not in permissions(g.user):
            return jsonify(error='Acceso denegado'),403
        body = request.get_json(silent=True)
        ids = body.get('user_ids') if isinstance(body,dict) else None
        if not isinstance(ids,list) or not 1 <= len(ids) <= 500 or not valid_ids(ids):
            return jsonify(error='Selección inválida'),400
        random = body.get('random',False)
        password = body.get('password')
        if (set(body)-{'user_ids','random','password'} or type(random) is not bool or (random and password is not None) or
                (not random and (not isinstance(password,str) or not 6<=len(password)<=128
                                 or password.strip()!=password))):
            return jsonify(error='Contraseña no válida'),400
        if not set(ids)<=lead_members(db,uid,team):
            return jsonify(error='Acceso denegado'),403
        db.rollback()
        passwords = [secrets.token_urlsafe(12) if random else password for _ in ids]
        hashes = hash_batch(passwords)
        lock_users(db,uid,team,*ids)
        actor = active_actor(db)
        if (not actor or 'agent-report' not in permissions(actor) or not business_policy.training_access(db,team)
                or not set(ids)<=lead_members(db,uid,team)):
            return jsonify(error='Acceso denegado'),403
        for mid,digest in zip(ids,hashes):
            db.execute('UPDATE users SET password_hash=?,session_token=NULL WHERE id=?',(digest,mid))
            work_watch.stop(db,mid)
            grants.audit(db,uid,mid,team,[],[['trainer_bulk_password_reset',str(mid)]])
        db.commit()
        return jsonify(ok=True,results=[dict(id=i,password=p) for i,p in zip(ids,passwords)] if random else [])
