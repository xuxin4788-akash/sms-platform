"""Switch the identity in a signed session without taking ownership of the target token."""
from datetime import datetime, timezone
import json
import logging
import secrets

from flask import g, jsonify, request, session
from database.locks import lock_users
import business_policy
from staff import accounts
from users.permissions import STAFF_ROLES
import work_watch
from .session import active_user, administrator, impersonating, verify_actor

logger = logging.getLogger('sms.impersonation')


def eligible(db, user):
    if not user or user['role'] == 'admin':
        return False
    if user['role'] == 'staff_member':
        return accounts.eligible(db, user['id'])
    return user['role'] not in STAFF_ROLES or business_policy.onboarding_enabled(db, user['team_creator_id'])


def context():
    if not impersonating():
        return None
    return dict(admin_id=session['impersonator_id'], admin_username=session['impersonate_admin'],
                target_id=session['user_id'], target_username=session['impersonate_target'],
                target_role=session['role'], team_id=session['user_id'] if session['role']=='team_admin' else session['impersonate_team'],
                bypass_guards=session['impersonate_bypass'], log_mode=session['impersonate_log_mode'],
                note=session['impersonate_note'])


def audit(event, info, **extra):
    fields = dict(info, **extra, ip=request.headers.get('X-Real-IP') or request.remote_addr or '', utc=datetime.now(timezone.utc).isoformat())
    logger.warning('%s %s', event, json.dumps(fields, separators=(',', ':')))


def finish(reason):
    info = context()
    audit('IMPERSONATE_END', info, reason=reason)
    for key in list(session):
        if key.startswith('impersonat'):
            del session[key]
    session.update(user_id=info['admin_id'], role='admin', login_ms=work_watch.now_ms())


def resolve(db):
    g.impersonator = None
    g.impersonate_bypass = False
    if impersonating():
        g.impersonator = administrator(db)
        if not g.impersonator:
            audit('IMPERSONATE_END', context(), reason='admin_invalid')
            session.clear()
            return None, (jsonify(error='Sesión vencida'), 401)
        g.impersonate_bypass = session['impersonate_bypass']
    user = work_watch.session_user(db, session['user_id'])
    if impersonating() and (not eligible(db, user) or user['role'] != session['role']
                            or user['team_creator_id'] != session['impersonate_team']):
        finish('target_invalid')
        return None, (jsonify(error='Cuenta no disponible', impersonation_ended=True), 409)
    return user, None


def install(app, get_db, admin_required):
    @app.before_request
    def remember_switch():
        g.switch_context = context()

    @app.after_request
    def protect_switch(response):
        if request.path.startswith('/api/auth/impersonate') or request.path == '/api/auth/me':
            response.headers['Cache-Control'] = 'private, no-store'
        info = g.switch_context if hasattr(g, 'switch_context') else context()
        if (info and info['log_mode'] == 'note' and request.endpoint not in ('impersonate_exit', 'logout')
                and request.method in ('POST', 'PUT', 'PATCH', 'DELETE')):
            # Never write raw URL parameters (including bearer links) or request data.
            audit('IMPERSONATE_WRITE', info, method=request.method,
                  path=request.url_rule.rule if request.url_rule else '<unknown>', status=response.status_code)
        return response

    @app.get('/api/auth/impersonate/targets')
    @admin_required
    def impersonate_targets():
        db = get_db()
        q = request.args.get('q', '').strip().casefold()
        role, team = request.args.get('role'), request.args.get('team_id')
        limit = min(500, max(1, request.args.get('limit', 100, type=int)))
        profiles = accounts.portal_summaries(db)
        rows = db.execute("""SELECT id,username,full_name,role,team_creator_id,must_change_password
            FROM users WHERE deleted_at IS NULL AND is_active=1 AND role<>'admin' ORDER BY username,id""").fetchall()
        teams, items, roles, enabled = [], [], set(), {}
        for row in rows:
            u = dict(row)
            if u['role'] == 'team_admin':
                teams.append(dict(id=u['id'], username=u['username']))
            tid = u.pop('team_creator_id')
            u['team_id'] = u['id'] if u['role']=='team_admin' else tid
            if u['role']=='staff_member':
                if u['id'] not in profiles:
                    continue
                u.update(profiles[u['id']])
            if u['role'] in STAFF_ROLES:
                if tid not in enabled:
                    enabled[tid] = business_policy.onboarding_enabled(db, tid)
                if not enabled[tid]:
                    continue
            roles.add(u['role'])
            if 'target_user_id' in request.args and str(u['id']) != request.args['target_user_id']:
                continue
            if (role and role != u['role']) or (team and team != str(u['team_id'])):
                continue
            if q and not any(q in (u.get(k) or '').casefold() for k in ('username','full_name','number')):
                continue
            if len(items) < limit:
                items.append(u)
        return jsonify(targets=items, teams=teams, roles=sorted(roles))

    @app.post('/api/auth/impersonate')
    @admin_required
    def impersonate():
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or set(data)-{'target_user_id','bypass_guards','log_mode','note'}:
            return jsonify(error='Solicitud inválida'),400
        uid, bypass = data.get('target_user_id'), data.get('bypass_guards',True)
        mode, note = data.get('log_mode','silent'), data.get('note','')
        if (type(uid) is not int or not 0 < uid <= 2147483647 or type(bypass) is not bool
                or mode not in ('silent','note') or not isinstance(note,str) or (mode == 'silent' and note)):
            return jsonify(error='Solicitud inválida'),400
        note = ' '.join(''.join(c if c.isprintable() else ' ' for c in note).split())
        if len(note)>200:
            return jsonify(error='Nota demasiado larga'),400
        db = get_db()
        lock_users(db, uid, g.user['id'])
        actor = verify_actor(db, g.user, role='admin')
        target = active_user(db, uid)
        if not actor or uid == g.user['id'] or not eligible(db, target):
            return jsonify(error='Acceso denegado'),403
        session.update(impersonator_id=actor['id'], impersonate_admin=actor['username'],
                       impersonate_target=target['username'], impersonate_team=target['team_creator_id'],
                       impersonate_bypass=bypass, impersonate_log_mode=mode, impersonate_note=note,
                       impersonate_nonce=secrets.token_hex(12), user_id=uid, role=target['role'],
                       login_ms=work_watch.now_ms())
        audit('IMPERSONATE_START', context())
        return jsonify(ok=True, redirect='/empleado#/my-profile' if target['role']=='staff_member' else '/panel')

    @app.post('/api/auth/impersonate/exit')
    def impersonate_exit():
        if not impersonating():
            return jsonify(error='Acceso denegado'),403
        if not administrator(get_db()):
            audit('IMPERSONATE_END', context(), reason='admin_invalid')
            session.clear()
            return jsonify(error='Sesión vencida'),401
        if request.headers.get('X-Work-User') != str(session['user_id']):
            return jsonify(error='Cuenta cambiada'),409
        finish('manual_exit')
        return jsonify(ok=True, redirect='/panel')
