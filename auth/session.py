"""Session ownership checks for transactions that lock users before business rows."""
from flask import has_request_context, session
from database.locks import lock_users


def impersonating():
    return has_request_context() and session.get('impersonator_id') is not None


def actor_lock_ids(user):
    ids = {user['id']}
    if impersonating():
        ids.add(session['impersonator_id'])
    return sorted(ids)


def active_user(db, uid):
    row = db.execute('SELECT * FROM users WHERE id=? AND is_active=1 AND deleted_at IS NULL', (uid,)).fetchone()
    return dict(row) if row else None


def administrator(db):
    actor = active_user(db, session['impersonator_id'])
    if actor and actor['role'] == 'admin' and actor['session_token'] and actor['session_token'] == session.get('session_token'):
        return actor


def verify_actor(db, expected_user, *, role=None, team_id=None):
    switched = impersonating()
    if switched:
        lock_users(db, *actor_lock_ids(expected_user))
        if not administrator(db) or session['user_id'] != expected_user['id']:
            return None
    fresh = active_user(db, expected_user['id'])
    if not fresh or fresh['role'] != (role or expected_user['role']):
        return None
    if switched:
        if fresh['role'] == 'admin' or fresh['role'] != session['role']:
            return None
        if fresh['team_creator_id'] != session['impersonate_team']:
            return None
    else:
        token = session.get('session_token') if has_request_context() else expected_user['session_token']
        if not token or token != fresh['session_token']:
            return None
    if team_id is not None and fresh['team_creator_id'] != team_id:
        return None
    if 'team_creator_id' in expected_user.keys() and fresh['team_creator_id'] != expected_user['team_creator_id']:
        return None
    return fresh


def session_fingerprint(user):
    if not impersonating():
        return session['session_token']
    return [session['session_token'], session['impersonator_id'], user['id'], session['impersonate_nonce']]
