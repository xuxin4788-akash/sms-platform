"""Desktop credentials are independent of the portal cookie."""
from datetime import datetime
import hashlib
import re
import secrets

from flask import jsonify, request

from auth.passwords import hash_password, verify_and_upgrade
from auth.session import impersonating
from database.locks import lock_users
from staff import accounts, rate_limit
from staff.risk import StaffError


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def public(profile):
    return dict(id=profile['profile_id'], **{k: profile[k] for k in ('number','full_name','team_id','lead_id')})


def authenticate(db, change=False):
    if impersonating():
        return jsonify(error='Salga de la cuenta primero'), 403
    data = request.get_json(silent=True)
    key = 'current_password' if change else 'password'
    if not isinstance(data, dict) or any(
        not isinstance(data.get(k), str) or not data[k].strip() or len(data[k]) > limit
        or not data[k].isprintable()
        for k, limit in [('username',128), (key,128), ('device_id',128), ('app_version',64)]
    ):
        return jsonify(error='Datos no válidos'), 400
    username = data['username'].strip()
    if not rate_limit.consume(db, 'desktop:'+username, rate_limit.minute()):
        return jsonify(error='Demasiados intentos'), 429
    row = db.execute("""SELECT id,password_hash FROM users WHERE username=?
        AND deleted_at IS NULL AND role='staff_member'""", (username,)).fetchone()
    if not row or not verify_and_upgrade(row['password_hash'], data[key])[0]:
        return jsonify(error='Credenciales inválidas'), 401
    if change:
        try:
            accounts.validate_employee_password(data.get('new_password'), data[key])
        except StaffError:
            return jsonify(error='Contraseña no válida'), 400
        hashed = hash_password(data['new_password'])
    # Serialize issuance with staff changes. Expensive password work stays outside the lock.
    uid = row['id']
    lock_users(db, uid)
    user = db.execute("""SELECT must_change_password,team_creator_id FROM users WHERE id=?
        AND is_active=1 AND role='staff_member' AND deleted_at IS NULL AND password_hash=?""",
        (uid, row['password_hash'])).fetchone()
    p = accounts.active_desktop_profile(db, uid)
    if not user or not p or not p['team_id'] or p['team_id'] != user['team_creator_id']:
        return jsonify(error='Acceso denegado'), 403
    if change:
        db.execute('UPDATE users SET password_hash=?,must_change_password=0,session_token=NULL WHERE id=?',
                   (hashed, uid))
        accounts.revoke_desktop_sessions(db, uid, 'password_change')
    elif user['must_change_password']:
        return jsonify(must_change_password=True, requires_password_change=True)
    now, token = datetime.utcnow(), secrets.token_urlsafe(32)
    db.execute("""INSERT INTO desktop_sessions(id,profile_id,portal_user_id,team_id,lead_id,
        token_hash,device_id,app_version,created_at,last_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (secrets.token_hex(16), p['profile_id'], uid, p['team_id'], p['lead_id'],
         digest(token), data['device_id'], data['app_version'], now, now))
    db.commit()
    return jsonify(token=token, profile=public(p))


def current(db, *, write=False):
    token = request.headers.get('X-Desktop-Session','')
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
        return None
    if write and db.db_type == 'sqlite' and not db.conn.in_transaction:
        db.execute('BEGIN IMMEDIATE')
    row = db.execute("""SELECT s.id,s.portal_user_id,s.team_id,s.profile_id,s.app_version
        FROM desktop_sessions s JOIN users u ON u.id=s.portal_user_id AND u.team_creator_id=s.team_id
        WHERE s.token_hash=? AND s.revoked_at IS NULL AND u.is_active=1 AND u.deleted_at IS NULL
        AND u.role='staff_member' AND u.must_change_password=0""" +
        (' FOR UPDATE OF s' if write and db.db_type == 'postgres' else ''), (digest(token),)).fetchone()
    if row:
        p = accounts.active_desktop_profile(db, row['portal_user_id'])
        if p and p['profile_id'] == row['profile_id'] and p['team_id'] == row['team_id']:
            return dict(p, session_id=row['id'], app_version=row['app_version'])
    return None


def owns_work_account(db, user):
    p = current(db)
    return (p and p['team_id'] == user['team_creator_id']
            and accounts.profile_owns_account(db, p['profile_id'], user['id']))
