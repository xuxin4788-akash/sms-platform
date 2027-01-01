from auth.passwords import MAX_PASSWORD_LENGTH, hash_password
from werkzeug.security import check_password_hash
from staff import rate_limit, accounts
from core.assets import panel_assets
from flask import g
from flask import jsonify
from flask import redirect
from flask import render_template
from flask import request
from flask import session
from functools import wraps
from database.locks import lock_users
from types import SimpleNamespace
from users.permissions import ADMIN_ONLY_PAGES, STAFF_ROLES
from users.permissions import AUTO_GRANT_PAGES
from users.permissions import AVAILABLE_PAGES
from users.permissions import DEFAULT_ROLE_PERMISSIONS
from users.permissions import RETIRED_PAGE_IDS
import access_policy
import business_policy
import re
import secrets
import sms_audit
import sms_numbers
import string
import work_watch
from . import impersonation
from .session import impersonating


def install(app, deps):
    UNCATEGORIZED_RETENTION_DAYS = deps.UNCATEGORIZED_RETENTION_DAYS
    _COUNTRY_CALLING_CODES = deps._COUNTRY_CALLING_CODES
    _agent_pages = deps._agent_pages
    _is_group_lead = deps._is_group_lead
    _role_menu = deps._role_menu
    _sms_dial_country = deps._sms_dial_country
    count_today_emails = deps.count_today_emails
    count_today_sms = deps.count_today_sms
    effective_daily_email_limit = deps.effective_daily_email_limit
    get_db = deps.get_db
    get_team_sms_config = deps.get_team_sms_config
    lock_user_row = deps.lock_user_row
    member_sms_quota = deps.member_sms_quota
    normalize_country = deps.normalize_country
    verify_and_upgrade = deps.verify_and_upgrade

    # ============================================================
    # Auth helpers
    # ============================================================

    def generate_password(length=10):
        alphabet = string.ascii_letters + string.digits
        while True:
            pwd = ''.join(secrets.choice(alphabet) for _ in range(length))
            # Asegurar que contenga al menos una mayuscula, una minuscula y un digito
            if (any(c.islower() for c in pwd) and any(c.isupper() for c in pwd)
                    and any(c.isdigit() for c in pwd)):
                return pwd


    def training_lead(user):
        return (user['role'] == 'trainer' and _is_group_lead(user['id'])
                and business_policy.training_access(get_db(), user['team_creator_id']))

    def login_required(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            if 'user_id' not in session:
                return jsonify({'error': 'No autorizado'}), 401
            user_row, error = impersonation.resolve(get_db())
            if error:
                return error
            if not user_row:
                session.clear()
                return jsonify({'error': 'Sesion expirada'}), 401
            user = dict(user_row)
            if user['role'] not in ('admin','staff_member') and (user['role'] in STAFF_ROLES or request.endpoint in {
                    'staff_archive','staff_retention','staff_candidates','staff_review','staff_links','staff_summary','staff_targets','staff_codes'}):
                team = user['id'] if user['role']=='team_admin' else user['team_creator_id']
                if not business_policy.onboarding_enabled(get_db(),team):
                    if user['role'] in STAFF_ROLES:
                        if impersonating():
                            impersonation.finish('target_invalid')
                            return jsonify(error='Cuenta no disponible', impersonation_ended=True),409
                        session.clear()
                    return jsonify(error='Acceso restringido'),403
            # Estrategia B: solo la ultima sesion iniciada es valida.
            # Si el token de la cookie no coincide con el de la base, se invalida.
            if not impersonating() and (not user.get('session_token') or session.get('session_token') != user.get('session_token')):
                session.clear()
                return jsonify({'error': 'Sesion invalidada. Se ha iniciado sesion en otro dispositivo.'}), 401
            if impersonating() and request.endpoint in ('portal_password','change_password','work_pulse'):
                return jsonify(error='Acceso restringido'),403
            if user['role']=='staff_member':
                db = get_db()
                if not impersonating() and not accounts.eligible(db,user['id']):
                    db.execute('UPDATE users SET session_token=NULL WHERE id=? AND session_token=?',
                               (user['id'],user['session_token']))
                    db.commit()
                    session.clear()
                    return jsonify(error='Sesión vencida'),401
                if request.endpoint not in ('get_me','portal_password'):
                    if user['must_change_password'] and not g.impersonate_bypass:
                        return jsonify(error='Cambie la contraseña',code='password_change_required'),403
                    if request.endpoint not in ('portal_payroll','portal_me','portal_complete','portal_correction','portal_payout','portal_request','portal_cancel','capture_token','capture_status','capture_photo','staff_attachment'):
                        return jsonify(error='Acceso restringido'),403
            if user['role']=='team_member':
                issued = session.get('login_ms')
                if issued is None:
                    # Sessions issued before this release have a UTC login in users.
                    issued = work_watch.epoch(user['last_login_at']) if user.get('last_login_at') else g.watch_now
                    session['login_ms'] = issued
                if not g.impersonate_bypass and issued < g.logout_at - work_watch.DAY:
                    if impersonating():
                        impersonation.finish('shift_expired')
                        return jsonify(error='Sesión vencida', impersonation_ended=True),409
                    session.clear()
                    return jsonify(error='Sesión vencida a las 02:00 / 已于凌晨 2 点下线'),401
            if session.get('role') != user['role']:
                session['role'] = user['role']
            if user['role'] in STAFF_ROLES:
                allowed = {'get_me','staff_candidates','staff_review','staff_attachment'}
                allowed.update({'staff_archive','staff_links','staff_summary','change_password'} if user['role']=='hr_recruiter' else {'staff_targets','staff_retention'})
                if request.endpoint not in allowed and training_lead(user):
                    allowed.update({'agent_report','agent_voice','trainer_passwords','lead_password','work_watch','staff_directory'})
                if request.endpoint not in allowed:
                    return jsonify(error='Acceso restringido'),403
            if user['role'] == 'data_agent' and request.endpoint not in ('get_me', 'agent_report', 'agent_voice', 'lead_password', 'work_watch', 'staff_directory','lead_roster','lead_resign','desktop_stats','schedule_view','schedule_submit','schedule_cancel'):
                return jsonify(error='Acceso de solo lectura restringido'), 403
            if request.headers.get('X-Work-User',str(user['id']))!=str(user['id']):
                return jsonify(error='Cuenta cambiada'),409
            g.user = user
            denial = work_watch.guard() or business_policy.guard(get_db(), user)
            if denial:
                return denial
            return f(*args, **kwargs)
        return decorated

    def restricted(f, roles):
        @wraps(f)
        def decorated(*args, **kwargs):
            if 'user_id' not in session:
                return jsonify(error='No autorizado'),401
            user, error = impersonation.resolve(get_db())
            if error:
                return error
            if not user or (not impersonating() and (not user['session_token'] or
                    session.get('session_token') != user['session_token'])):
                session.clear()
                return jsonify(error='Sesion expirada'),401
            if user['role'] not in roles:
                return jsonify(error='Permisos insuficientes'),403
            if request.headers.get('X-Work-User',str(user['id'])) != str(user['id']):
                return jsonify(error='Cuenta cambiada'),409
            g.user = user
            return business_policy.guard(get_db(), user) or f(*args, **kwargs)
        return decorated

    def admin_required(f):
        return restricted(f, ('admin',))

    def manager_required(f):
        return restricted(f, ('admin','team_admin'))

    impersonation.install(app, get_db, admin_required)

    def quality_access(role, pages):
        # An explicit user menu was already handled. Respect saved role menus
        # while enabling this new page for teams with legacy user overrides.
        if role=='team_admin' and 'work-quality' not in pages:
            menu = _role_menu(role)
            if menu is None or 'work-quality' in menu:
                pages.append('work-quality')

    def _resolve_user_permissions(user):
        """Resolve a user's effective page-level permission list (mirrors the logic
    in get_me, reused server-side so data endpoints can hard-enforce the same
    menu permissions an admin configured for roles/users).

    admin -> every page; otherwise user override -> role_permissions ->
    role defaults, always stripping admin-only pages and auto-granting
    AUTO_GRANT_PAGES."""
        import json as _json
        role = user.get('role')
        uid = user.get('id')
        permissions = []
        if role in STAFF_ROLES:
            return ['staff-onboarding'] + (_agent_pages(True) if training_lead(user) else [])
        if role == 'data_agent':
            return _agent_pages(_is_group_lead(uid))
        if role == 'admin':
            return [p['id'] for p in AVAILABLE_PAGES] + ['role-permissions']
        # user-level override
        user_perms = []
        has_user_config = False
        _pu = user.get('permissions')
        try:
            if isinstance(_pu, (list, dict)):
                user_perms = _pu if isinstance(_pu, list) else []
                has_user_config = True
            else:
                _pu = _pu or ''
                if _pu:
                    user_perms = _json.loads(_pu) if _pu else []
                    has_user_config = bool(_pu)
        except Exception:
            user_perms = []
        if has_user_config:
            permissions = user_perms or []
        else:
            row = get_db().execute("SELECT permissions FROM role_permissions WHERE role=?", (role,)).fetchone()
            raw_perms = None
            has_explicit = False
            if row:
                pr = row['permissions']
                if isinstance(pr, (list, dict)):
                    raw_perms = pr if isinstance(pr, list) else []
                    has_explicit = True
                else:
                    pr = pr or ''
                    try:
                        raw_perms = _json.loads(pr) if pr else []
                        has_explicit = bool(pr)
                    except Exception:
                        raw_perms = []
            if has_explicit:
                permissions = raw_perms or []
            else:
                permissions = list(DEFAULT_ROLE_PERMISSIONS.get(role, []))
        # Mirror get_me: strip admin-only, auto-grant roll-out pages.
        permissions = [p for p in permissions if p not in RETIRED_PAGE_IDS and p not in ADMIN_ONLY_PAGES]
        if uid and business_policy.explicit_menu(get_db(),uid):
            return permissions
        quality_access(role, permissions)
        for p in AUTO_GRANT_PAGES:
            if p not in permissions:
                permissions.append(p)
        return permissions


    def has_page_permission(user, page):
        """True when a (already authenticated) user may access the given menu page,
    enforcing the same permission rules shown in the role/user editors."""
        try:
            return page in _resolve_user_permissions(user)
        except Exception:
            if page=='work-quality':
                return False
            # Failsafe: fall back to default role membership rather than blocking.
            role = (user or {}).get('role')
            try:
                return page in DEFAULT_ROLE_PERMISSIONS.get(role, [])
            except Exception:
                return True


    @app.route('/')
    def index():
        if request.host.partition(':')[0].lower() in ('pagoserve.com', 'www.pagoserve.com'):
            query = '?' + request.query_string.decode('latin1') if request.query_string else ''
            return redirect('/home' + query, code=302)
        return panel()


    @app.route('/empleado')
    @app.route('/panel')
    @app.route('/login')
    def panel():
        return render_template(
            'index.html', portal_mode='employee' if request.path=='/empleado' else 'panel',
            **panel_assets(app.static_folder),
            app_environment=app.config['APP_ENVIRONMENT'],
            app_label=app.config['APP_LABEL'],
        )


    @app.route('/home')
    def public_landing():
        # Public brand landing page (no login required).
        return render_template(
            'landing.html',
            app_environment=app.config['APP_ENVIRONMENT'],
            app_label=app.config['APP_LABEL'],
        )

    # ============================================================
    # Auth API
    # ============================================================

    ROLE_LABELS = {
        'hr_recruiter': 'RR. HH.',
        'trainer': 'Capacitación',
        'admin': 'Administrador del Sistema',
        'team_admin': 'Administrador de Equipo',
        'team_member': 'Miembro de Equipo'
    }

    # Paises soportados para extensiones/agentes (marcado y pool por pais).
    COUNTRY_LABELS = {
        'mx': 'Mexico',
        'co': 'Colombia',
        'pe': 'Peru',
        'ar': 'Argentina'
    }

    @app.route('/api/auth/login', methods=['POST'])
    def login():
        if impersonating():
            return jsonify(error='Salga de la cuenta primero'),403
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            data = {}
        portal = data.get('portal','panel')
        if portal not in ('employee','panel'):
            return jsonify(error='Portal inválido'),400
        username = data.get('username')
        password = data.get('password')
        username = username.strip() if isinstance(username, str) else ''
        if not isinstance(password, str):
            password = ''
        if not username or not password or len(password) > MAX_PASSWORD_LENGTH or re.search(r'[\x00\ud800-\udfff]', username + password):
            return jsonify({'error': 'Usuario y contrasena son requeridos'}), 400
        db = get_db()
        user = db.execute("SELECT * FROM users WHERE username=? AND deleted_at IS NULL", (username,)).fetchone()
        valid, upgraded = verify_and_upgrade(user['password_hash'], password) if user else (False, None)
        if not valid:
            return jsonify({'error': 'Credenciales invalidas'}), 401
        if not user['is_active']:
            return jsonify({'error': 'Cuenta desactivada. Contacte al administrador.'}), 403

        if user['role'] in STAFF_ROLES:
            team = user['team_creator_id']
            lock_users(db, team, user['id'])
            if not business_policy.onboarding_enabled(db,team) or not db.execute(
                    'SELECT id FROM users WHERE id=? AND team_creator_id=? AND is_active=1 AND deleted_at IS NULL AND password_hash=?',
                    (user['id'],team,user['password_hash'])).fetchone():
                return jsonify(error='Acceso restringido'),403
        if user['role']=='staff_member':
            lock_users(db,user['id'])
            if not accounts.eligible(db,user['id']):
                db.execute('UPDATE users SET session_token=NULL WHERE id=?',(user['id'],))
                db.commit()
                session.clear()
                return jsonify(error='Acceso vencido'),403
        if portal=='employee' and user['role']!='staff_member':
            return jsonify(error='Esta entrada es solo para cuentas personales de empleados. Use /panel para cuentas de trabajo / 此入口仅限员工个人工号登录，工作及管理账号请前往 /panel'),403
        if portal=='panel' and user['role']=='staff_member':
            return jsonify(error='Los empleados deben iniciar sesión en /empleado con su número de empleado / 员工个人工号请前往 /empleado 入口登录'),403
        # Single-session policy: generate a new token for this login.
        # Any older session with a different token is invalidated.
        session_token = secrets.token_urlsafe(32)

        # Record login IP and rotate session token
        login_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
        changed = db.execute(
            "UPDATE users SET last_login_ip=?, last_login_at=datetime('now'), session_token=?"
            + (", password_hash=?" if upgraded else "")
            + " WHERE id=? AND deleted_at IS NULL AND is_active=1 AND password_hash=? AND role=?",
            (login_ip, session_token) + ((upgraded,) if upgraded else ()) + (user['id'], user['password_hash'], user['role'])
        )
        if not changed.rowcount:
            session.clear()
            return jsonify({'error': 'Credenciales invalidas'}), 401
        work_watch.pulse(db, user, work_watch.now_ms(), login=True)
        db.commit()
        session.update(user_id=user['id'], role=user['role'], session_token=session_token,
                       login_ms=work_watch.now_ms())
        return jsonify({
            'user': {
                'id': user['id'],
                'username': user['username'],
                'full_name': user['full_name'],
                'role': user['role'],
                'role_label': ROLE_LABELS.get(user['role'], user['role'])
            }
        })

    @app.post('/api/auth/password')
    @login_required
    def change_password():
        if g.user['role'] != 'hr_recruiter':
            return jsonify(error='Acceso restringido'), 403
        data = request.get_json(silent=True)
        if (not isinstance(data, dict) or set(data) != {'current_password', 'new_password'}
                or any(not isinstance(v, str) or not 1 <= len(v) <= MAX_PASSWORD_LENGTH
                       or re.search(r'[\x00\ud800-\udfff]', v) for v in data.values())
                or len(data['new_password']) < 6 or not data['new_password'].strip()
                or data['current_password'] == data['new_password']):
            return jsonify(error='Solicitud inválida'), 400
        db = get_db()
        uid, team = g.user['id'], g.user['team_creator_id']
        if not rate_limit.consume(db, str(uid), rate_limit.minute(), password=True):
            return jsonify(error='Demasiados intentos'), 429, {'Cache-Control': 'no-store'}
        new_hash = hash_password(data['new_password'])
        lock_users(db, uid, team)
        row = db.execute("""SELECT password_hash FROM users WHERE id=? AND role='hr_recruiter'
            AND team_creator_id=? AND is_active=1 AND deleted_at IS NULL AND session_token=?""",
            (uid, team, session['session_token'])).fetchone()
        if (not row or not business_policy.onboarding_enabled(db, team)
                or not check_password_hash(row['password_hash'], data['current_password'])):
            db.rollback()
            return jsonify(error='Acceso restringido'), 403
        token = secrets.token_urlsafe(32)
        db.execute("UPDATE users SET password_hash=?, session_token=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                   (new_hash, token, uid))
        db.commit()
        session['session_token'] = token
        return jsonify(ok=True), 200, {'Cache-Control': 'no-store'}

    @app.route('/api/auth/logout', methods=['POST'])
    def logout():
        if impersonating():
            if request.headers.get('X-Work-User',str(session['user_id'])) != str(session['user_id']):
                return jsonify(error='Cuenta cambiada'),409
            db = get_db()
            db.execute("UPDATE users SET session_token=NULL WHERE id=? AND role='admin' AND session_token=?",
                       (session['impersonator_id'], session['session_token']))
            db.commit()
            impersonation.finish('logout')
            session.clear()
            return jsonify(message='Sesion cerrada')
        if session.get('user_id') and request.headers.get('X-Work-Exit')=='manual':
            db = get_db()
            uid = session['user_id']
            if request.headers.get('X-Work-User',str(uid))!=str(uid):
                return jsonify(error='Cuenta cambiada'),409
            lock_user_row(db,uid)
            user = db.execute('SELECT * FROM users WHERE id=? AND session_token=? AND is_active=1 AND deleted_at IS NULL',
                              (uid,session.get('session_token'))).fetchone()
            if user:
                work_watch.pulse(db,user,work_watch.now_ms(),leaving=True)
                db.execute('UPDATE users SET session_token=NULL WHERE id=?',(uid,))
            db.commit()
        session.clear()
        return jsonify({'message': 'Sesion cerrada'})

    @app.route('/api/auth/me', methods=['GET'])
    @login_required
    def get_me():
        info = impersonation.context()
        if info:
            info.update(real_work_phase=g.watch_phase,
                        real_must_change_password=bool(g.user.get('must_change_password')))
            if g.impersonate_bypass:
                g.watch_enabled, g.logout_at = False, None
                g.user['must_change_password'] = 0
        return me_response(info)

    def me_response(switch):
        if g.user['role']=='staff_member':
            info = {k:g.user[k] for k in ('id','username','full_name','role','must_change_password')}
            return jsonify(impersonation=switch, user=dict(info, impersonation=switch, permissions=['my-profile'],sidebar=['my-profile'],
                                     role_label='Empleado',permsConfigured=True))
        trainer = training_lead(g.user)
        if g.user['role'] in STAFF_ROLES and not trainer:
            info = {k:g.user[k] for k in ('id','username','full_name','role')}
            return jsonify(impersonation=switch, user=dict(info, impersonation=switch,  permissions=['staff-onboarding'], sidebar=['staff-onboarding'],
                                     staff_onboarding=True, group_lead=False, work_inbox=False, agent_voice=False,
                                     permsConfigured=True, role_label='RR. HH.' if info['role']=='hr_recruiter' else 'Capacitación'))
        if trainer or g.user['role'] == 'data_agent':
            is_lead = trainer or _is_group_lead(g.user['id'])
            menu = _role_menu('group-lead' if is_lead else 'data_agent')
            pages = _agent_pages(is_lead)
            voice = (not is_lead or 'voice-cdr' in menu) and bool(access_policy.voice_members(get_db(), g.user['id']))
            if trainer:
                pages = ['staff-onboarding', *pages]
                menu = pages + (['voice-cdr'] if voice else [])
            return jsonify(impersonation=switch, user=dict(impersonation=switch, id=g.user['id'], username=g.user['username'],
                                full_name=g.user['full_name'], role=g.user['role'],
                                staff_onboarding=is_lead and business_policy.onboarding_enabled(get_db(),g.user['team_creator_id']),
                                group_lead=is_lead, work_inbox=work_watch.inbox_allowed(g.user,is_lead,pages),
                                role_label='Capacitación' if trainer else 'Líder de grupo' if is_lead else 'Data Agent', permissions=pages, permsConfigured=True,
                                agent_voice=voice,
                                sidebar=menu))
        db = get_db()
        # Permissions resolution: per-user overrides (assigned by an admin via the
        # user page) -> role_permissions -> role defaults.
        permissions = []
        perms_configured = True
        import json as _json
        user_perms = []
        has_user_config = False
        try:
            urow = db.execute("SELECT permissions FROM users WHERE id=?", (g.user['id'],)).fetchone()
            if urow:
                _pu = urow['permissions']
                if isinstance(_pu, (list, dict)):
                    user_perms = _pu if isinstance(_pu, list) else []
                    has_user_config = True
                else:
                    _pu = _pu or ''
                    if _pu:
                        try:
                            user_perms = _json.loads(_pu) if _pu else []
                            has_user_config = bool(_pu)
                        except Exception:
                            user_perms = []
        except Exception:
            user_perms = []
        try:
            role = g.user['role']
            if role == 'admin':
                # Admin always has all permissions
                permissions = ['agent-report', 'dashboard', 'contacts', 'groups', 'templates', 'send', 'records', 'content-search', 'users', 'my-account', 'my-team', 'all-teams', 'api-config', 'email-senders', 'extensions', 'email', 'email-records', 'email-config', 'retention', 'role-permissions']
                perms_configured = True
            elif has_user_config:
                permissions = user_perms or []
                perms_configured = True
            else:
                # Get permissions from role_permissions table
                row = db.execute("SELECT permissions FROM role_permissions WHERE role = ?", (role,)).fetchone()
                raw_perms = None
                has_explicit_config = False
                if row:
                    perms_raw = row['permissions']
                    if isinstance(perms_raw, (list, dict)):
                        # PostgreSQL JSON/JSONB column already parsed by psycopg2
                        raw_perms = perms_raw if isinstance(perms_raw, list) else []
                        has_explicit_config = True
                    else:
                        perms_raw = perms_raw or ''
                        import json as _json
                        try:
                            raw_perms = _json.loads(perms_raw) if perms_raw else []
                            # An empty string / no JSON means the role was never
                            # configured; treat that as "use defaults". A literal
                            # "[]" means an admin explicitly removed all pages.
                            has_explicit_config = bool(perms_raw)
                        except Exception:
                            raw_perms = []
                # Fall back to role defaults only when the row is missing or the
                # stored value is empty (never configured). This prevents a blank
                # sidebar for team_admin/team_member on fresh databases while still
                # respecting an admin who explicitly sets permissions to [].
                if has_explicit_config:
                    permissions = raw_perms or []
                    perms_configured = True
                else:
                    permissions = list(DEFAULT_ROLE_PERMISSIONS.get(role, []))
                    perms_configured = False
        except Exception as e:
            import traceback
            app.logger.error(f"Error loading permissions for role {g.user.get('role')}: {e}\n{traceback.format_exc()}")
            permissions = []
            perms_configured = False

        # Hard security boundary: never let a non-admin carry an admin-only page in
        # their effective permissions, regardless of any stored role/user override.
        # This cleans stale configs (e.g. an older release let admins tick
        # "Envios por APP" for team_admin, which then showed a menu that bounced to
        # the dashboard instead of the real page).
        if g.user.get('role') != 'admin':
            permissions = [p for p in permissions if p not in ADMIN_ONLY_PAGES]

        # Auto-grant newly rolled-out pages (e.g. email) to all non-admin roles,
        # even when an explicit/older permission set is stored. Admin pages excluded.
        if g.user.get('role') != 'admin' and not business_policy.explicit_menu(db,g.user['id']):
            quality_access(role, permissions)
            for p in AUTO_GRANT_PAGES:
                if p not in permissions:
                    permissions.append(p)

        # Keep the legacy profile key for SMS clients. A member's prefix follows
        # their single SMS route, never the voice route or settlement country.
        routes = business_policy.member(db, g.user) if g.user['role'] != 'admin' else {}
        if routes:
            prefix = sms_numbers.CODES.get(routes['sms_country'])
            team_country_code = '+' + prefix if prefix else ''
        else:
            team_country = ''
            try:
                team_country = _sms_dial_country(g.user)
            except Exception as e:
                app.logger.error(f"Error loading team country: {e}")
            country_codes = {**_COUNTRY_CALLING_CODES, 'us': '1', 'br': '55'}
            team_country_code = '+' + country_codes.get(team_country.strip().lower(), '52')

        # Categoria del empleado (define retencion de contactos). Un usuario SIN
        # categoria retiene sus contactos UNCATEGORIZED_RETENTION_DAYS dias (1).
        category_id = None
        category_name = None
        category_retention_days = UNCATEGORIZED_RETENTION_DAYS
        try:
            if 'category_id' in g.user.keys():
                category_id = g.user['category_id']
            if category_id:
                crow = db.execute("SELECT name, retention_days FROM user_categories WHERE id=?", (category_id,)).fetchone()
                if crow:
                    category_name = crow['name'] if isinstance(crow, dict) else crow[0]
                    rd = crow['retention_days'] if isinstance(crow, dict) else crow[1]
                    category_retention_days = int(rd or 0)
        except Exception:
            pass

        can_settle, can_export_settlement = business_policy.settlement_rights(db, g.user)
        blocked_pages = [page for page, channel in (('send','sms'),('email','mail'))
                         if not business_policy.channel_enabled(db, g.user, channel)]
        return jsonify({
            'impersonation': switch,
            'user': {
                'impersonation': switch,
                'id': g.user['id'],
                'username': g.user['username'],
                'full_name': g.user['full_name'],
                'role': g.user['role'],
                'role_label': ROLE_LABELS.get(g.user['role'], g.user['role']),
                'permissions': [p for p in permissions if p not in RETIRED_PAGE_IDS],
                'permsConfigured': perms_configured,
                'training_access': role=='team_admin' and business_policy.training_access(db,g.user['id']),
                'staff_onboarding': role=='team_admin' and business_policy.onboarding_enabled(db,g.user['id']),
                'staff_roster': role=='admin' or (role=='team_admin' and 'users' in permissions
                    and business_policy.allowed(business_policy.load(db,g.user['id']), 'manage')),
                'case_import': role=='team_admin' and business_policy.case_access(db,g.user['id']),
                'work_watch': g.watch_enabled,
                'server_ms': g.watch_now,
                'watch_end': g.watch_end if g.watch_enabled else None,
                'logout_at': g.logout_at if role=='team_member' else None,
                'work_phase': g.watch_phase,
                'lunch_deadline': g.watch_start + work_watch.LUNCH_MS if g.watch_phase=='lunch' else None,
                'team_settlement': can_settle,
                'team_export': can_export_settlement,
                'blocked_pages': blocked_pages,
                'sidebar': _role_menu(role) if role == 'admin' or not has_user_config else None,
                'extnumber': g.user['extnumber'] if 'extnumber' in g.user.keys() else None,
                'country': normalize_country(g.user['country']) if 'country' in g.user.keys() else '',
                'country_label': COUNTRY_LABELS.get(normalize_country(g.user['country'])) if 'country' in g.user.keys() else '',
                'category_id': category_id,
                'category_name': category_name,
                'category_retention_days': category_retention_days,
                'team_country_code': team_country_code,
                'sms_country': routes.get('sms_country'),
                'can_call': role == 'admin' or bool(routes.get('voice')),
                'voice_country': routes.get('voice_country'),
                'environment': app.config['APP_ENVIRONMENT'],
                'app_label': app.config['APP_LABEL'],
            }
        })


    @app.route('/api/my/send-quota', methods=['GET'])
    @login_required
    def my_send_quota():
        """Current user's today-used counts and effective daily limits (SMS + email).
    Used by the compose pages for an optimistic pre-check; the authoritative
    check still runs server-side under a row lock at send time."""
        db = get_db()
        uid = g.user['id']
        role = g.user['role']

        sms_enforced = (role == 'team_member')
        mail_enforced = role not in ('admin', 'team_admin')

        sms = member_sms_quota(db, g.user) if sms_enforced else dict(used=count_today_sms(db, uid), limit=0)
        mail_limit = effective_daily_email_limit(db, g.user) if mail_enforced else 0
        mail_used = count_today_emails(db, uid)

        def _block(used, limit, enforced):
            return {
                'used': used,
                'limit': limit,
                'remaining': (limit - used) if enforced and limit > 0 else None,
                'enforced': enforced,
            }

        # Lowering a cap preserves attempts already used. Available SMS cannot be negative.
        sms.update(_block(sms['used'], sms['limit'], sms_enforced))
        if sms_enforced and not sms_audit.ready(get_team_sms_config(uid)):
            sms.update(available=False, remaining=0)
        if sms['remaining'] is not None:
            sms['remaining'] = max(0, sms['remaining'])
        return jsonify({
            'role': role,
            'sms': sms,
            'email': _block(mail_used, mail_limit, mail_enforced),
        })

    return SimpleNamespace(
        generate_password=generate_password, login_required=login_required,
        admin_required=admin_required, manager_required=manager_required,
        _resolve_user_permissions=_resolve_user_permissions,
        has_page_permission=has_page_permission, index=index, panel=panel,
        public_landing=public_landing, ROLE_LABELS=ROLE_LABELS, COUNTRY_LABELS=COUNTRY_LABELS,
        login=login, logout=logout, get_me=get_me, my_send_quota=my_send_quota
    )
