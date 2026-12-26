"""Users permissions registration and domain helpers."""
from types import SimpleNamespace
import json
import access_policy
from account_grants import is_group_lead
from flask import g, jsonify, request


# ============================================================
# Permissions API (admin manages menu access for each user)
# ============================================================

STAFF_ROLES = ('hr_recruiter', 'trainer')

# Available menu pages that can be assigned
AVAILABLE_PAGES = [
    {'id': 'work-quality', 'label': 'Calidad del Trabajo', 'icon': 'grid'},
    {'id': 'agent-report', 'label': 'Resumen de agentes', 'icon': 'grid'},
    {'id': 'dashboard', 'label': 'Panel Principal', 'icon': 'grid'},
    {'id': 'contacts', 'label': 'Contactos', 'icon': 'users'},
    {'id': 'groups', 'label': 'Grupos', 'icon': 'folder'},
    {'id': 'templates', 'label': 'Plantillas', 'icon': 'file-text'},
    {'id': 'send', 'label': 'Enviar SMS', 'icon': 'send'},
    {'id': 'records', 'label': 'Registros SMS', 'icon': 'activity'},
    {'id': 'email', 'label': 'Correos', 'icon': 'mail'},
    {'id': 'email-records', 'label': 'Registros de Correo', 'icon': 'activity'},
    {'id': 'email-records-team', 'label': 'Correos del Equipo', 'icon': 'activity'},
    {'id': 'email-replies', 'label': 'Respuestas de Correo', 'icon': 'mail'},
    {'id': 'content-search', 'label': 'Buscar Contenido', 'icon': 'search'},
    {'id': 'users', 'label': 'Usuarios', 'icon': 'user-plus'},
    {'id': 'my-account', 'label': 'Mi Cuenta', 'icon': 'user'},
    {'id': 'my-team', 'label': 'Mi Equipo', 'icon': 'users'},
    {'id': 'all-teams', 'label': 'Todos los Equipos', 'icon': 'bar-chart'},
    {'id': 'api-config', 'label': 'Configuracion de APIs', 'icon': 'settings'},
    {'id': 'email-senders', 'label': 'Envios por APP', 'icon': 'mail'},
    {'id': 'extensions', 'label': 'Extensiones', 'icon': 'phone'},
    {'id': 'retention', 'label': 'Retencion de Contactos', 'icon': 'shield'},
    {'id': 'email-pricing', 'label': 'Facturacion', 'icon': 'mail'},
]

# Pages that are strictly reserved for the system administrator. Their backend
# endpoints are @admin_required and their frontend routes reject non-admins, so
# granting them to a team role is meaningless (the menu shows but the page
# bounces to the dashboard). They are therefore hidden for non-admin roles in
# the permission editors and always stripped from non-admin effective
# permissions, even if a stale/older stored permission set still contains them.
# email-senders (Envios por APP) is team-manageable: each team may maintain
# its own (team_creator_id-scoped) APP->sender mapping, with the global
# (NULL team) mappings read-only as fallback. It must therefore NOT be in
# ADMIN_ONLY_PAGES, so it can be granted to team_admin. The remaining pages
# stay system-admin exclusive.
ADMIN_ONLY_PAGES = {'api-config', 'extensions',
                    'email-pricing', 'email-config', 'voice-config',
                    'role-permissions', 'team-api-select'}

# Default permissions per role when the role_permissions table has no explicit
# configuration (empty string or missing row). This avoids blank sidebars on
# fresh installations or after role_permissions were reset. Admins always get
# every page plus role-permissions management, handled explicitly in /api/auth/me.
DEFAULT_ROLE_PERMISSIONS = {
    'admin': [p['id'] for p in AVAILABLE_PAGES] + ['role-permissions'],
    'team_admin': [
        'work-quality',
        'dashboard', 'contacts', 'groups', 'templates', 'send', 'records',
        'email', 'email-records', 'email-records-team', 'email-replies', 'content-search', 'users',
        'my-account', 'my-team', 'all-teams', 'retention', 'email-senders',
    ],
    'team_member': [
        'dashboard', 'contacts', 'groups', 'templates', 'send', 'records',
        'email', 'email-records', 'email-replies', 'my-account',
    ],
}

# Pages that are auto-granted to every non-admin role even when the role has
# an explicit (possibly older) permission set stored. Used to roll out new
# features without forcing an admin to re-check permissions for existing teams.
# Admin-only pages (e.g. email-config) must never be added here.
AUTO_GRANT_PAGES = {'email', 'email-records', 'email-records-team', 'email-replies',
                    'email-senders'}
# Older role and user overrides may still contain these menu IDs.
RETIRED_PAGE_IDS = ('calls', 'webphone-stats', 'sip-trunks', 'client-trunks')

# Sidebar preferences are never consulted by authorization decorators.
ROLE_MENU_IDS = [p['id'] for p in AVAILABLE_PAGES] + [
    'voice-cdr', 'voice-cdr-stats', 'extension-stats', 'voice-monitor',
    'settlement', 'activity', 'role-permissions', 'team-api-select', 'ai-assist']
ROLE_MENU_KEY = 'sidebar.role.'


def install(app, deps):
    ROLE_LABELS = deps.ROLE_LABELS
    _setting_get = deps._setting_get
    _setting_set = deps._setting_set
    admin_required = deps.admin_required
    get_db = deps.get_db
    lock_user_row = deps.lock_user_row

    def _sidebar_key(role):
        return 'sidebar.v2.' + role if role in ('admin','data_agent') else ROLE_MENU_KEY + role


    def _is_group_lead(uid):
        return is_group_lead(get_db(), uid)


    def _agent_pages(is_lead=False):
        menu = _role_menu('group-lead' if is_lead else 'data_agent')
        return ['agent-report'] if menu is None or 'agent-report' in menu else []


    def _role_menu(role):
        if role in (*STAFF_ROLES, 'staff_member'):
            return ['staff-onboarding']
        raw = _setting_get(_sidebar_key(role), None)
        # Virtual menu only. The hyphen cannot collide with a custom account role.
        if raw is None and role == 'group-lead':
            # Preserve the previously shared report setting and assignment-based voice access.
            return [*_agent_pages(), 'voice-cdr']
        if raw is None and role in ('admin','data_agent'):
            # Legacy menus could not express a choice for the report.
            legacy = _setting_get(ROLE_MENU_KEY + role)
            if legacy:
                return list(dict.fromkeys([*json.loads(legacy), 'agent-report']))
        return json.loads(raw) if raw else None


    def _valid_menu(items):
        return (isinstance(items, list) and all(isinstance(i, str) and i in ROLE_MENU_IDS for i in items)
                and len(set(items)) == len(items))


    def _default_sidebar(role, permissions):
        if role == 'admin':
            return ROLE_MENU_IDS
        if role == 'data_agent':
            return _agent_pages()
        visible = set(permissions) | AUTO_GRANT_PAGES | {'voice-cdr','voice-cdr-stats','voice-monitor'}
        return [k for k in ROLE_MENU_IDS if k in visible and k not in ADMIN_ONLY_PAGES]


    @app.route('/api/role-permissions', methods=['GET'])
    @admin_required
    def get_role_permissions():
        """Get permissions for all roles"""
        import json as _json
        db = get_db()

        # Get all roles and their permissions
        roles = db.execute("""
        SELECT role, permissions, label FROM role_permissions
        ORDER BY role
    """).fetchall()

        by_role = {r['role']: dict(r) for r in roles}
        role_perms = []
        for key in dict.fromkeys([*DEFAULT_ROLE_PERMISSIONS, 'group-lead', 'data_agent', *by_role]):
            if key in (*STAFF_ROLES, 'staff_member'):
                continue  # isolated roles are never editable business menus
            row = by_role.get(key, {})
            label = row.get('label') or ''
            raw = row.get('permissions')
            try:
                stored = _json.loads(raw) if raw else DEFAULT_ROLE_PERMISSIONS.get(key, [])
            except (TypeError, ValueError):
                stored = DEFAULT_ROLE_PERMISSIONS.get(key, [])
            if not isinstance(stored, list):
                stored = []
            valid = [p['id'] for p in AVAILABLE_PAGES if p['id'] not in ADMIN_ONLY_PAGES]
            permissions = [k for k in valid if k in stored]
            if key == 'admin':
                permissions = DEFAULT_ROLE_PERMISSIONS['admin']
            elif key == 'group-lead':
                permissions = _agent_pages(True)
                label = 'Líder de grupo'
            elif key == 'data_agent':
                permissions = _agent_pages()
                label = 'Data Agent'
            menu = _role_menu(key)
            role_perms.append(dict(menu=menu if menu is not None else _default_sidebar(key, permissions),
                                   role=key, role_label=ROLE_LABELS.get(key, label or key),
                                   is_builtin=key in DEFAULT_ROLE_PERMISSIONS or key == 'group-lead',
                                   label=label, permissions=permissions))
        return jsonify(available_pages=[dict(p, admin_only=p['id'] in ADMIN_ONLY_PAGES,
                                             automatic=p['id'] in AUTO_GRANT_PAGES)
                                        for p in AVAILABLE_PAGES], roles=role_perms, locked_roles=STAFF_ROLES)

    @app.route('/api/role-permissions/<role>', methods=['PUT'])
    @admin_required
    def update_role_permissions(role):
        if role in (*STAFF_ROLES, 'staff_member'):
            return jsonify(error="Rol restringido"), 403
        """Update permissions for a specific role."""
        import json as _json
        db = get_db()
        data = request.get_json() or {}
        if not isinstance(data, dict) or not ('menu' in data or 'permissions' in data):
            return jsonify(error='Falta el menú'), 400
        if 'menu' in data:
            menu = data['menu']
            if not _valid_menu(menu):
                return jsonify(error='Menú inválido'), 400
            if role != 'group-lead' and role not in DEFAULT_ROLE_PERMISSIONS and not db.execute(
                    'SELECT 1 FROM role_permissions WHERE role=?', (role,)).fetchone():
                return jsonify(error='Rol no encontrado'), 404
            if role == 'data_agent':
                # Freeze the old shared default once, without overwriting a concurrent lead edit.
                db.execute('''INSERT INTO system_settings (key,value,updated_at)
                          VALUES (?,?,CURRENT_TIMESTAMP) ON CONFLICT(key) DO NOTHING''',
                           (_sidebar_key('group-lead'), json.dumps(_role_menu('group-lead'))))
            _setting_set(_sidebar_key(role), json.dumps(menu), commit=False)
            if role in ('admin', 'data_agent', 'group-lead'):
                db.commit()
                return jsonify(success=True, role=role, menu=menu)
            permissions = [p['id'] for p in AVAILABLE_PAGES if p['id'] in menu]
        else:
            if role in ('data_agent','group-lead'):
                return jsonify(error='Rol reservado. Use Usuarios → Accesos.'), 403
            permissions = data.get('permissions', [])
            db.execute("UPDATE system_settings SET value='', updated_at=CURRENT_TIMESTAMP WHERE key=?", (_sidebar_key(role),))

        # Validate permissions
        if not _valid_menu(permissions) or any(p not in {item['id'] for item in AVAILABLE_PAGES} for p in permissions):
            return jsonify(error='Permisos inválidos'), 400

        # Admin role always has all permissions
        if role == 'admin':
            permissions = [p['id'] for p in AVAILABLE_PAGES] + ['role-permissions']
        else:
            # Admin-only pages can never be granted to a non-admin role, even if a
            # stale client sends them.
            permissions = [p for p in permissions if p not in ADMIN_ONLY_PAGES]

        perms_json = _json.dumps(permissions)

        # Update or insert
        existing = db.execute("SELECT role FROM role_permissions WHERE role = ?", (role,)).fetchone()
        if existing:
            db.execute("UPDATE role_permissions SET permissions = ? WHERE role = ?", (perms_json, role))
        else:
            db.execute("INSERT INTO role_permissions (role, permissions) VALUES (?, ?)", (role, perms_json))
        db.commit()

        return jsonify(success=True, role=role, permissions=permissions, menu=data.get('menu'))

    @app.route('/api/role-permissions', methods=['POST'])
    @admin_required
    def create_role_permission():
        """Create a custom role (e.g. a data analyst) with a display label."""
        import json as _json, re as _re
        db = get_db()
        data = request.get_json() or {}
        role = (data.get('role') or '').strip().lower()
        label = (data.get('label') or '').strip()
        permissions = data.get('permissions', []) or []

        if not role or not _re.match(r'^[a-z0-9_]+$', role):
            return jsonify({'error': 'El identifador del rol solo admite minusculas, numeros y guiones bajos'}), 400
        if len(role) > 40:
            return jsonify({'error': 'El identifador del rol no puede superar 40 caracteres'}), 400
        if not label:
            return jsonify({'error': 'El nombre del rol es requerido'}), 400
        if role in (*STAFF_ROLES, 'staff_member') or role in ('admin', 'team_admin', 'team_member', 'data_agent'):
            return jsonify({'error': 'No puede crear un rol con un identifador reservado'}), 400

        if 'menu' in data:
            if not _valid_menu(data['menu']):
                return jsonify(error='Menú inválido'), 400
            permissions = [p['id'] for p in AVAILABLE_PAGES if p['id'] in data['menu']]
        if not _valid_menu(permissions) or any(p not in {item['id'] for item in AVAILABLE_PAGES} for p in permissions):
            return jsonify(error='Permisos inválidos'), 400
        # Custom roles are always non-admin -> admin-only pages cannot be granted.
        permissions = [p for p in permissions if p not in ADMIN_ONLY_PAGES]

        existing = db.execute("SELECT role FROM role_permissions WHERE role = ?", (role,)).fetchone()
        if existing:
            return jsonify({'error': 'Ya existe un rol con ese identifador'}), 409

        db.execute("INSERT INTO role_permissions (role, permissions, label) VALUES (?, ?, ?)",
                   (role, _json.dumps(permissions), label))
        if 'menu' in data:
            _setting_set(ROLE_MENU_KEY + role, json.dumps(data['menu']), commit=False)
        db.commit()
        return jsonify({'success': True, 'role': role, 'label': label, 'permissions': permissions}), 201

    @app.route('/api/role-permissions/<role>', methods=['DELETE'])
    @admin_required
    def delete_role_permission(role):
        if role in (*STAFF_ROLES, 'staff_member'):
            return jsonify(error="Rol restringido"), 403
        if role in ('data_agent','group-lead'):
            return jsonify(error='Rol reservado. Use Usuarios → Accesos.'), 403
        db = get_db()
        if role in ('admin', 'team_admin', 'team_member'):
            return jsonify({'error': 'No puede eliminar un rol del sistema'}), 400
        rp = db.execute("SELECT role FROM role_permissions WHERE role = ?", (role,)).fetchone()
        if not rp:
            return jsonify({'error': 'El rol no existe'}), 404
        in_use = db.execute("SELECT COUNT(*) AS c FROM users WHERE role = ?", (role,)).fetchone()['c']
        if in_use:
            return jsonify({'error': 'El rol esta asignado a ' + str(in_use) + ' usuarios. Reasignelos antes de eliminar.'}), 409
        db.execute("DELETE FROM role_permissions WHERE role = ?", (role,))
        db.execute("UPDATE system_settings SET value='', updated_at=CURRENT_TIMESTAMP WHERE key=?", (ROLE_MENU_KEY + role,))
        db.commit()
        return jsonify({'success': True, 'role': role})
    @admin_required
    def get_permissions():
        """Get all available pages and current permissions for all users"""
        import json as _json
        db = get_db()
        users = db.execute("""
        SELECT id, username, full_name, role, permissions
        FROM users WHERE deleted_at IS NULL
        ORDER BY role, username
    """).fetchall()

        user_perms = []
        for u in users:
            perms_raw = u['permissions'] or ''
            try:
                perms = _json.loads(perms_raw) if perms_raw else []
            except Exception:
                perms = []
            # Admin always has all permissions
            if u['role'] in (*STAFF_ROLES, 'staff_member'):
                continue
            if u['role'] == 'admin':
                perms = [p['id'] for p in AVAILABLE_PAGES]
            else:
                # Never surface admin-only pages as granted for non-admin users.
                perms = [p for p in perms if p not in ADMIN_ONLY_PAGES]
            user_perms.append({
                'id': u['id'],
                'username': u['username'],
                'full_name': u['full_name'],
                'role': u['role'],
                'role_label': ROLE_LABELS.get(u['role'], u['role']),
                'permissions': [p for p in perms if p not in RETIRED_PAGE_IDS]
            })

        return jsonify({
            'available_pages': [dict(p, admin_only=(p['id'] in ADMIN_ONLY_PAGES))
                                for p in AVAILABLE_PAGES],
            'users': user_perms
        })

    @app.route('/api/permissions/<int:user_id>', methods=['PUT'])
    @admin_required
    def update_permissions(user_id):
        """Update permissions for a specific user"""
        import json as _json
        db = get_db()

        # Cannot modify admin permissions
        lock_user_row(db, user_id)
        target = db.execute("SELECT id, role, team_creator_id, permissions FROM users WHERE id=? AND deleted_at IS NULL", (user_id,)).fetchone()
        if not target:
            return jsonify({'error': 'Usuario no encontrado'}), 404
        if target['role'] in (*STAFF_ROLES, 'staff_member') or target['role'] in ('admin', 'data_agent'):
            return jsonify({'error': 'No se pueden modificar los permisos del administrador'}), 403

        data = request.get_json()
        permissions = data.get('permissions', [])

        if 'previous' in data and target['permissions'] != data['previous']:
            return jsonify(error='Permisos modificados. Actualice la página.'), 409
        valid_ids = [p['id'] for p in AVAILABLE_PAGES]
        permissions = [p for p in permissions if p in valid_ids]
        # Non-admin accounts can never be granted system-admin-only pages.
        permissions = [p for p in permissions if p not in ADMIN_ONLY_PAGES]

        access_policy.audit(db,g.user['id'],user_id,target['team_creator_id'] or user_id,
                            {'menu':target['permissions']},{'menu':permissions})
        db.execute('INSERT INTO explicit_menu(uid) VALUES (?) ON CONFLICT(uid) DO NOTHING',(user_id,))
        db.execute("UPDATE users SET permissions=?, updated_at=datetime('now') WHERE id=? AND deleted_at IS NULL",
                   (_json.dumps(permissions), user_id))
        db.commit()

        return jsonify({'message': 'Permisos actualizados', 'permissions': permissions})

    return SimpleNamespace(
        _agent_pages=_agent_pages,
        _is_group_lead=_is_group_lead,
        _role_menu=_role_menu,
    )
