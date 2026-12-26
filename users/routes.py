"""Users routes registration and domain helpers."""
from auth.session import actor_lock_ids
from types import SimpleNamespace
import business_policy
from . import stages as account_stages
import access_policy
from staff.attribution import current_numbers
import work_watch
import sms_numbers
import sms_audit
from flask import g, jsonify, request
from database.locks import lock_users
from staff.bindings import lock_lifecycle
from auth.passwords import MAX_PASSWORD_LENGTH
from .permissions import RETIRED_PAGE_IDS, STAFF_ROLES


def install(app, deps):
    COUNTRY_LABELS = deps.COUNTRY_LABELS
    ROLE_LABELS = deps.ROLE_LABELS
    _extensions_mark_assigned = deps._extensions_mark_assigned
    _extensions_release = deps._extensions_release
    _free_extensions = deps._free_extensions
    _lock_batch = deps._lock_batch
    _normalize_extnumber = deps._normalize_extnumber
    _phone_country = deps._phone_country
    _scope_user_ids = deps._scope_user_ids
    _team_scope_owner_id = deps._team_scope_owner_id
    allocate_extension = deps.allocate_extension
    generate_password = deps.generate_password
    get_db = deps.get_db
    get_db_type = deps.get_db_type
    get_sms_config_for_country = deps.get_sms_config_for_country
    hash_password = deps.hash_password
    invalidate_stats_cache = deps.invalidate_stats_cache
    lock_user_row = deps.lock_user_row
    login_required = deps.login_required
    manager_required = deps.manager_required
    normalize_country = deps.normalize_country

    # ============================================================
    # User Categories (clasificacion de empleados + retencion de contactos)
    # ============================================================

    def get_user_categories(only_active_counts=False):
        """Return all user categories ordered. retention_days=0 means 'forever'."""
        db = get_db()
        rows = db.execute(
            "SELECT id, name, retention_days, is_default, created_at, updated_at "
            "FROM user_categories ORDER BY is_default DESC, name ASC"
        ).fetchall()
        cats = []
        for r in rows:
            cd = dict(r)
            cd['is_default'] = bool(cd.get('is_default'))
            cats.append(cd)
        if only_active_counts:
            count_rows = db.execute(
                "SELECT category_id, COUNT(*) AS c FROM users "
                "WHERE deleted_at IS NULL AND category_id IS NOT NULL GROUP BY category_id"
            ).fetchall()
            counts = {
                (int(rg['category_id']) if isinstance(rg, dict) else int(rg[0])):
                (int(rg['c']) if isinstance(rg, dict) else int(rg[1]))
                for rg in count_rows
            }
            for c in cats:
                c['user_count'] = counts.get(c['id'], 0)
        return cats


    def get_default_category_id():
        db = get_db()
        row = db.execute("SELECT id FROM user_categories WHERE is_default=TRUE LIMIT 1").fetchone()
        if row:
            return row['id'] if isinstance(row, dict) else row[0]
        row = db.execute("SELECT id FROM user_categories ORDER BY id ASC LIMIT 1").fetchone()
        return (row['id'] if isinstance(row, dict) else row[0]) if row else None


    def resolve_category_id(raw):
        """Validate and normalize a category id from request input. Returns int or None."""
        if raw is None or raw == '' or str(raw).strip() == '':
            return None
        try:
            cid = int(raw)
        except (TypeError, ValueError):
            return None
        db = get_db()
        row = db.execute("SELECT id FROM user_categories WHERE id=?", (cid,)).fetchone()
        return cid if row else None


    @app.route('/api/user-categories', methods=['GET'])
    @login_required
    def list_user_categories():
        # Managers configure retention; members only need the list for user forms.
        # Include user counts for any manager.
        counts = g.user['role'] in ('admin', 'team_admin')
        return jsonify({'categories': get_user_categories(only_active_counts=counts)})


    @app.route('/api/user-categories', methods=['POST'])
    @login_required
    @manager_required
    def create_user_category():
        data = request.get_json() or {}
        name = (data.get('name') or '').strip()
        if not name:
            return jsonify({'error': 'El nombre es obligatorio'}), 400
        if len(name) > 100:
            return jsonify({'error': 'El nombre es demasiado largo'}), 400
        try:
            retention_days = int(data.get('retention_days', 7))
        except (TypeError, ValueError):
            return jsonify({'error': 'Dias de retencion invalidos'}), 400
        if retention_days < 1 or retention_days > 7:
            return jsonify({'error': 'Los dias de retencion deben estar entre 1 y 7'}), 400
        db = get_db()
        existing = db.execute("SELECT id FROM user_categories WHERE name=?", (name,)).fetchone()
        if existing:
            return jsonify({'error': 'Ya existe una categoria con ese nombre'}), 409
        cur = db.execute(
            "INSERT INTO user_categories (name, retention_days, is_default) VALUES (?, ?, ?)",
            (name, retention_days, False)
        )
        db.commit()
        return jsonify({'message': 'Categoria creada', 'id': cur.lastrowid}), 201


    @app.route('/api/user-categories/<int:cat_id>', methods=['PUT'])
    @login_required
    @manager_required
    def update_user_category(cat_id):
        data = request.get_json() or {}
        db = get_db()
        cat = db.execute("SELECT * FROM user_categories WHERE id=?", (cat_id,)).fetchone()
        if not cat:
            return jsonify({'error': 'Categoria no encontrada'}), 404
        name = (data.get('name') or '').strip()
        if 'retention_days' in data:
            try:
                retention_days = int(data.get('retention_days'))
            except (TypeError, ValueError):
                return jsonify({'error': 'Dias de retencion invalidos'}), 400
            if retention_days < 1 or retention_days > 7:
                return jsonify({'error': 'Los dias de retencion deben estar entre 1 y 7'}), 400
        else:
            retention_days = cat['retention_days']
        if not name:
            name = cat['name']
        if len(name) > 100:
            return jsonify({'error': 'El nombre es demasiado largo'}), 400
        dup = db.execute("SELECT id FROM user_categories WHERE name=? AND id<>?", (name, cat_id)).fetchone()
        if dup:
            return jsonify({'error': 'Ya existe una categoria con ese nombre'}), 409
        if get_db_type() == 'postgres':
            db.execute(
                "UPDATE user_categories SET name=?, retention_days=?, updated_at=NOW() WHERE id=?",
                (name, retention_days, cat_id)
            )
        else:
            db.execute(
                "UPDATE user_categories SET name=?, retention_days=?, updated_at=datetime('now') WHERE id=?",
                (name, retention_days, cat_id)
            )
        db.commit()
        return jsonify({'message': 'Categoria actualizada'})


    @app.route('/api/user-categories/<int:cat_id>', methods=['DELETE'])
    @login_required
    @manager_required
    def delete_user_category(cat_id):
        db = get_db()
        cat = db.execute("SELECT * FROM user_categories WHERE id=?", (cat_id,)).fetchone()
        if not cat:
            return jsonify({'error': 'Categoria no encontrada'}), 404
        is_default = bool(dict(cat).get('is_default'))
        if is_default:
            return jsonify({'error': 'No se puede eliminar la categoria por defecto'}), 400
        in_use = db.execute("SELECT COUNT(*) AS c FROM users WHERE category_id=?", (cat_id,)).fetchone()
        used = int((in_use['c'] if isinstance(in_use, dict) else in_use[0]) if in_use else 0)
        if used > 0:
            return jsonify({'error': f'No se puede eliminar: {used} usuario(s) pertenecen a esta categoria. Reasignelos primero.'}), 409
        db.execute("DELETE FROM user_categories WHERE id=?", (cat_id,))
        db.commit()
        return jsonify({'message': 'Categoria eliminada'})


    # ============================================================
    # Users API (role-based access control)
    # ============================================================

    @app.route('/api/teams', methods=['GET'])
    @login_required
    def list_teams():
        """List team units (team_admins) for the Equipo assignment dropdown.

        Admin sees every team; team_admin sees only their own team; members/custom
        roles see the team they belong to. Returns [{id, username, label}].
        """
        db = get_db()
        current = g.user
        visible = _scope_user_ids(current['id'], current['role'])
        if visible == []:
            # Admin sees all teams.
            rows = db.execute(
                "SELECT id, username, full_name FROM users WHERE role='team_admin' AND is_active=1 AND deleted_at IS NULL ORDER BY COALESCE(NULLIF(full_name,''), username)"
            ).fetchall()
        else:
            # The team_admin themselves plus any team_admin visible in this scope.
            # For non-admin callers the only relevant team is their own leader.
            owner = _team_scope_owner_id(current['id'], current['role'])
            if current['role'] == 'team_admin':
                rows = db.execute(
                    "SELECT id, username, full_name FROM users WHERE id=? ORDER BY COALESCE(NULLIF(full_name,''), username)",
                    (current['id'],)
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT id, username, full_name FROM users WHERE id=? ORDER BY COALESCE(NULLIF(full_name,''), username)",
                    (owner,)
                ).fetchall() if owner else []
        teams = []
        training = set()
        enabled = set()
        if current['role']=='admin':
            import json
            for b in db.execute("SELECT uid,settings FROM business_access WHERE uid=team_id").fetchall():
                settings = json.loads(b['settings'])
                if business_policy.allowed(settings,'staff_onboarding'):
                    enabled.add(b['uid'])
                    if all(business_policy.allowed(settings,k) is True for k in ('data','manage')):
                        training.add(b['uid'])
        for r in rows:
            if not r:
                continue
            label = (r['full_name'] or '').strip() or r['username']
            teams.append({'id': r['id'], 'username': r['username'], 'label': label, 'staff_onboarding': r['id'] in enabled,
                          'training_access': r['id'] in training})
        return jsonify({'teams': teams})


    _DIRECTORY_LEAD = """EXISTS(SELECT 1 FROM access_grants a WHERE a.subject_id=u.id AND a.team_id=u.team_creator_id
                      AND a.capability='group_lead' AND a.resource='' AND u.role='data_agent')"""


    def _directory_filter(current):
        clauses = ["u.deleted_at IS NULL", "u.role<>'staff_member'", "u.id != ?"]
        params = [current['id']]
        if current['role'] != 'admin':
            clauses.extend(["u.team_creator_id = ?", "u.role NOT IN ('admin','team_admin')"])
            params.append(current['id'])
            if not business_policy.onboarding_enabled(get_db(),current['id']):
                clauses.append("u.role NOT IN ('hr_recruiter','trainer')")
        role = request.args.get('role', '').strip()

        if role in ('group-lead', 'data_agent'):
            clauses.append("u.role = 'data_agent'")
            clauses.append(_DIRECTORY_LEAD if role == 'group-lead' else 'NOT ' + _DIRECTORY_LEAD)
        elif role:
            clauses.append("u.role = ?")
            params.append(role)
        return " WHERE " + " AND ".join(clauses) + " ORDER BY u.created_at DESC, u.id DESC", params


    def _directory_rows(db, rows):
        ids = [r['id'] for r in rows if r['role']=='team_member']
        numbers = current_numbers(db, ids)
        owners = access_policy.directory_owners(db, ids)
        search = request.args.get('search', '').strip().casefold()
        for row in rows:
            key = row['id'], row['team_creator_id']
            number, training = numbers.get(key, ('', False))
            leader, pool = owners.get(key, ('', False))
            if not search or any(search in (v or '').casefold() for v in
                                 (row['username'], row['full_name'], number, leader)):
                yield dict(row, bound_employee_number=number, bound_employee_training=training,
                           bound_lead_name=leader, in_training_pool=pool)

    @app.route('/api/users', methods=['GET'])
    @manager_required
    def list_users():
        db = get_db()
        current = g.user
        base_select = f"""
        SELECT u.id, u.username, u.full_name, u.role, u.permissions, u.team_creator_id,
               u.is_active, u.created_at, u.updated_at,
               u.last_login_ip, u.last_login_at, u.extnumber, u.country,
               u.category_id, (SELECT MIN(e.country) FROM extensions e WHERE e.assigned_to=u.id
                AND LOWER(TRIM(e.extnumber))=LOWER(TRIM(u.extnumber)) HAVING COUNT(*)=1) AS assigned_voice_country,
               c.name AS category_name, c.retention_days AS category_retention_days,
               tc.username AS team_creator_name, tc.full_name AS team_creator_fullname,
               tc.role AS team_creator_role, tc.country AS team_creator_country,
               {_DIRECTORY_LEAD} AS group_lead
        FROM users u
        LEFT JOIN users tc ON u.team_creator_id = tc.id
        LEFT JOIN user_categories c ON u.category_id = c.id
    """

        where, params = _directory_filter(current)
        users = db.execute(base_select + where, params).fetchall()

        result = []
        for ud in _directory_rows(db, users):
            ud['role_label'] = 'Líder de grupo' if ud['group_lead'] else ROLE_LABELS.get(ud['role'], ud['role'])
            ud['country'] = normalize_country(ud.get('country'))
            ud['country_label'] = COUNTRY_LABELS.get(ud['country'], '') if ud['country'] else ''
            # Parse permissions
            import json as _json
            perms_raw = ud.get('permissions', '') or ''
            try:
                ud['permissions'] = _json.loads(perms_raw) if perms_raw else []
                ud["permissions"] = [p for p in ud["permissions"] if p not in RETIRED_PAGE_IDS]
            except Exception:
                ud['permissions'] = []
            # Admin always has all permissions
            if ud['role'] == 'admin':
                ud['permissions'] = ['dashboard', 'contacts', 'groups', 'templates', 'send', 'records', 'content-search', 'users', 'my-account', 'my-team', 'all-teams', 'api-config', 'email-senders', 'extensions']
            # Team affiliation (Equipo column): only a real team admin serves as a
            # team. Historic rows whose team_creator_id points to the system admin
            # account (role='admin') are NOT a team -> show no affiliation ("-").
            # A team_admin with no superior is itself the team.
            if ud.get('team_creator_role') == 'team_admin' and ud['team_creator_name']:
                ud['team_affiliation'] = ud['team_creator_fullname'] or ud['team_creator_name']
            elif ud['role'] == 'team_admin':
                ud['team_affiliation'] = ud['full_name'] or ud['username'] or None
            else:
                ud['team_affiliation'] = None
            result.append(ud)
        can_stage = account_stages.annotate(db,current,result)
        return jsonify(users=result, stage_management=can_stage, actions=business_policy.user_actions(db,current),
                       agent_countries=_creation_countries(db,current))


    def _creation_countries(db,current):
        # Keep team choices available even when the directory is filtered by role.
        teams = db.execute("SELECT id FROM users WHERE role='team_admin' AND deleted_at IS NULL AND is_active=1"
                           + ("" if current['role']=='admin' else " AND id=?"),
                           () if current['role']=='admin' else (current['id'],)).fetchall()
        choices = {t['id']: _agent_choices(db,t['id'],current['role']=='admin')
                   for t in teams}
        return choices


    @app.route('/api/users/extension-availability')
    @manager_required
    def extension_availability():
        db = get_db()
        choices = _creation_countries(db,g.user)
        actions = business_policy.user_actions(db,g.user)
        if actions.get('create', True) and actions.get('voice',True):
            free = _free_extensions(db)
            for choice in choices.values():
                choice['free'] = {cc:len(free.get(cc,())) for cc,flags in choice['routes'].items()
                                  if flags['voice']}
        response = jsonify(agent_countries=choices)
        response.headers['Cache-Control'] = 'private, no-store'
        return response


    def _agent_choices(db, team, root):
        policy = business_policy.load(db,team)
        routes = {}
        for cc in business_policy.COUNTRIES:
            flags = {ch: cc in business_policy.countries(policy,ch) and
                     (root or business_policy.can_delegate(policy,ch)) for ch in ('sms','voice')}
            if any(flags.values()):
                routes[cc] = flags
        return dict(routes=routes)


    def _agent_selection(db, team, raw, root, assign):
        if raw in (None,''):
            if assign:
                return None, {}, ('Seleccione el país de la extensión / 请选择分机国家',400)
            return '', {}, None
        code = normalize_country(raw) if isinstance(raw,str) else ''
        if not code or not team:
            return None, {}, ('Seleccione equipo y país / 请选择团队和国家',400)
        flags = _agent_choices(db,team,root)['routes'].get(code)
        if not flags or (assign and not flags['voice']):
            return None, {}, ('País o telefonía sin autorización / 未授权该国家或话机',403)
        settings = dict(agent_country=code, **flags)
        if flags['sms']:
            # Pin only an unambiguous channel for an explicitly requested country.
            ids = [r['id'] for r in db.execute(
                'SELECT id,country,name FROM sms_api_configs WHERE is_active=1').fetchall()
                if sms_numbers.channel_country(r) == code]
            if len(ids) == 1 and sms_audit.ready(get_sms_config_for_country(code,ids[0])):
                settings.update(channel_id=ids[0], sms_country=code)
        if assign:
            settings['voice_country'] = code
        return code, settings, None


    def _save_agent_selection(db, uid, team, selected, number):
        if not selected:
            return
        if number:
            binding = db.execute("""SELECT id FROM extensions WHERE assigned_to=? AND country=?
                                AND LOWER(TRIM(extnumber))=LOWER(?)""",
                                 (uid,selected['voice_country'],_normalize_extnumber(number))).fetchone()
            selected['extension'] = binding['id']
        business_policy.save(db,uid,team,selected,{})


    def _team_available_for_assignment(db, leader_id, *, locked=False):
        # Serialize new memberships with the last-member check during archival.
        if not locked:
            lock_user_row(db, leader_id)
        return db.execute("SELECT id FROM users WHERE id=? AND role='team_admin' AND deleted_at IS NULL",
                          (leader_id,)).fetchone() is not None


    def _username_key(name):
        # Match the existing bulk policy. Storage and login keep the original case.
        return name.strip().lower()


    def _live_username_keys(db, names):
        # Lock before the snapshot, in stable order across overlapping batches.
        # No schema change or rewriting older accounts that differ only by case.
        if db.db_type == 'postgres':
            keys = sorted({_username_key(name) for name in names})
            if keys:
                marks = ','.join('(?)' for _ in keys)
                db.execute(f"""SELECT pg_advisory_xact_lock(73104, k)
                           FROM (SELECT DISTINCT hashtext(v) AS k
                                 FROM (VALUES {marks}) AS names(v) ORDER BY k) AS locks""",
                           keys).fetchall()
        elif not db.conn.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        return {_username_key(row['username']) for row in
                db.execute("SELECT username FROM users WHERE deleted_at IS NULL").fetchall()}


    @app.route('/api/users', methods=['POST'])
    @manager_required
    def create_user():
        data = request.get_json()
        current = g.user
        db = get_db()
        username = data.get('username', '').strip()
        password = (data.get('password') or '').strip()
        full_name = (data.get('full_name') or '').strip()
        role = data.get('role', 'team_member')
        if role=='staff_member':
            return jsonify(error='Rol restringido'),403
        if role in STAFF_ROLES and (data.get('assign_extension') or data.get('extnumber')):
            return jsonify(error='Rol restringido'), 403
        group_lead = data.get('group_lead', False)
        if type(group_lead) is not bool or (group_lead and role != 'data_agent'):
            return jsonify(error='Permiso de líder no válido / 组长权限无效'), 400
        if not username:
            return jsonify({'error': 'El usuario es requerido'}), 400
        generated_password = None
        if not password:
            # Auto-generate a 10-character alphanumeric password if not provided
            password = generate_password(10)
            generated_password = password
        if len(password) > MAX_PASSWORD_LENGTH:
            return jsonify(error='Contraseña demasiado larga'), 400
        if len(password) < 6:
            return jsonify({'error': 'La contrasena debe tener minimo 6 caracteres'}), 400
        # Role assignment rules
        # Optional team assignment for non-team-admin accounts: the system admin can
        # attach a team_member / custom-role account to an existing team (identified
        # by its team_admin id), so the account appears under that Equipo and shares
        # the team's data scope. Sent as `team_creator_id` or `equipo_id`.
        requested_team_id = data.get('team_creator_id', data.get('equipo_id', None))
        requested_team_id = int(requested_team_id) if str(requested_team_id or '').strip().isdigit() else None
        if current['role'] == 'admin':
            # System admin can create team_admins, team members, or any custom role
            # (e.g. data analysts). Any role value is allowed except assigning admin.
            if role == 'admin':
                return jsonify({'error': 'El Administrador del Sistema no puede crear otra cuenta de administrador'}), 400
            # Ensure the role exists in role_permissions (built-ins or custom).
            rp = db.execute("SELECT role FROM role_permissions WHERE role = ?", (role,)).fetchone()
            if not rp and role not in STAFF_ROLES:
                return jsonify({'error': 'El rol no existe'}), 400
            if role == 'team_admin':
                # A team leader does not belong to another team.
                team_creator_id = None
            else:
                # team_member / custom role: optionally attach to a real team.
                if requested_team_id:
                    team_creator_id = requested_team_id
                else:
                    team_creator_id = None
        elif current['role'] == 'team_admin':
            # Custom roles can expose team-wide data outside the Data Agent grant model.
            if role in STAFF_ROLES and any(k in data and str(data[k])!=str(current['id']) for k in ('team_creator_id','equipo_id')):
                return jsonify(error='Equipo no autorizado'),403
            if role not in ('team_member', 'data_agent', *STAFF_ROLES):
                return jsonify(error='Solo puede crear miembros o Data Agents'), 403
            team_creator_id = current['id']
        else:
            return jsonify({'error': 'Permisos insuficientes'}), 403
        db = get_db()
        if role == 'data_agent' and (not team_creator_id or data.get('assign_extension')):
            return jsonify(error='Data Agent requiere un equipo y no admite extensión'), 400
        # Las extensiones NO se asignan manualmente: se elige automaticamente una
        # libre del pool configurado si el administrador marca "asignar telefono".
        assign_extension = bool(data.get('assign_extension', False))
        extnumber = None
        raw_country = normalize_country(data.get('country')) if isinstance(data.get('country'),str) else ''
        # Keep the manager's own account country for settlement.
        if role == 'team_admin' and not raw_country:
            return jsonify({'error': 'El Administrador de Equipo debe tener un pais asignado (Mexico/Colombia/Peru/Argentina)'}), 400
        # Categoria del empleado (define los dias de retencion de sus contactos).
        # Si no se especifica, se asigna la categoria por defecto.
        category_id = resolve_category_id(data.get('category_id'))
        if category_id is None and not (data.get('category_id') is not None and str(data.get('category_id')).strip() != ''):
            category_id = get_default_category_id()
        if 'stage_id' in data:
            lock_users(db,*actor_lock_ids(current),team_creator_id)
        if team_creator_id and not _team_available_for_assignment(db, team_creator_id):
            return jsonify({'error': 'El equipo seleccionado no existe'}), 400
        if role in STAFF_ROLES:
            if not business_policy.onboarding_enabled(db,team_creator_id) or (
                    current['role']=='team_admin' and not business_policy.allowed(business_policy.load(db,team_creator_id),'manage')):
                return jsonify(error='Equipo no autorizado'),403
            category_id = None
        if group_lead:
            # Team row is locked above. Check the same conditions as promotion.
            settings = business_policy.load(db, team_creator_id)
            required = ('manage', 'data', 'create_data') if current['role'] == 'team_admin' else ('manage', 'data')
            if not all(business_policy.allowed(settings, k) for k in required):
                return jsonify(error='Equipo sin permisos para crear líderes / 团队缺少组长创建所需权限'), 403
            if not db.execute('SELECT id FROM users WHERE id=? AND is_active=1', (team_creator_id,)).fetchone():
                return jsonify(error='Equipo inactivo / 团队已停用'), 400
        if _username_key(username) in _live_username_keys(db, [username]):
            return jsonify(error='El nombre de usuario ya existe'), 409
        if current['role'] == 'team_admin' and assign_extension:
            denial = business_policy.guard(db,current)
            if denial:
                return denial
        selected = {}
        if role == 'team_member':
            country, selected, err = _agent_selection(db,team_creator_id,data.get('country'),
                                                     current['role']=='admin',assign_extension)
            if err:
                return jsonify(error=err[0]),err[1]
        else:
            country = raw_country if role=='team_admin' else ''
        if assign_extension:
            if team_creator_id and not selected:
                return jsonify(error='Seleccione un país autorizado / 请选择已授权国家'), 403
            extnumber = allocate_extension(country=country, catalog_only=bool(team_creator_id))
            if not extnumber:
                label = {'mx': 'Mexico', 'co': 'Colombia', 'pe': 'Peru', 'ar': 'Argentina'}.get(country, 'el pool')
                return jsonify({'error': f'No hay extensiones disponibles para {label}. Pida al administrador del sistema que agregue mas extensiones en Configuracion de Voz.'}), 409
        inserted = db.execute(
            """INSERT INTO users (username, password_hash, full_name, role, team_creator_id, extnumber, country, category_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING RETURNING id""",
            (username, hash_password(password), full_name, role, team_creator_id, extnumber, country or None, category_id)
        ).fetchone()
        if not inserted:
            db.rollback()
            return jsonify(error='El nombre de usuario ya existe'),409
        new_user_id = inserted['id']
        if extnumber and not _extensions_mark_assigned(extnumber, new_user_id, country,
                                                       allow_legacy=not team_creator_id):
            db.rollback()
            return jsonify(error='Extensión no disponible. Inténtelo de nuevo.'), 409
        _save_agent_selection(db,new_user_id,team_creator_id,selected,extnumber)
        if group_lead:
            # Start empty. Member assignments always go through the exclusive grant editor.
            access_policy.replace(db, current['id'], new_user_id, team_creator_id, [access_policy.LEAD])
        denial = account_stages.change(db,team_creator_id,new_user_id,role,data)
        if denial:
            return denial
        # A new manager has no personal SMS binding.
        if role == 'team_admin':
            db.execute(
                "INSERT INTO team_config (team_admin_id) VALUES (?)",
                (new_user_id,)
            )
        db.commit()
        response = {'message': 'Usuario creado exitosamente'}
        if generated_password:
            response['generated_password'] = generated_password
        return jsonify(response), 201

    @app.route('/api/users/<int:user_id>', methods=['PUT'])
    @manager_required
    def update_user(user_id):
        data = request.get_json()
        current = g.user
        db = get_db()
        if current['role'] == 'team_admin' and (data.get('assign_extension') or data.get('release_extension')):
            lock_lifecycle(db, [user_id], *actor_lock_ids(current))
            denial = _lock_batch(db,[user_id])
            if denial:
                return denial
        else:
            raw_team = str(data.get('team_creator_id', data.get('equipo_id', ''))).strip()
            parent = int(raw_team) if current['role']=='admin' and raw_team.isdecimal() else None
            previous_team = None
            if 'stage_id' in data and current['role']=='admin':
                prior=db.execute('SELECT team_creator_id FROM users WHERE id=?',(user_id,)).fetchone()
                previous_team=prior['team_creator_id'] if prior else None
            lock_lifecycle(db, [user_id], *actor_lock_ids(current), parent, previous_team)
        user = db.execute("SELECT * FROM users WHERE id=? AND deleted_at IS NULL", (user_id,)).fetchone()
        if not user:
            return jsonify({'error': 'Usuario no encontrado'}), 404
        if 'stage_id' in data and current['role']=='admin' and previous_team!=user['team_creator_id']:
            db.rollback()
            return jsonify(error='Equipo modificado'),409
        requested = data.get('role',user['role'])
        if 'staff_member' in (requested,user['role']):
            return jsonify(error='Rol restringido'),403
        if requested in STAFF_ROLES or user['role'] in STAFF_ROLES:
            if requested != user['role'] or any(data.get(k) for k in (
                    'assign_extension','extnumber','release_extension','group_lead')):
                return jsonify(error='Rol restringido'),403
            old_team = user['team_creator_id']
            if current['role']=='team_admin' and (old_team!=current['id'] or
                    not business_policy.onboarding_enabled(db,old_team)):
                return jsonify(error='Equipo no autorizado'),403
            if 'team_creator_id' in data or 'equipo_id' in data:
                raw = data.get('team_creator_id',data.get('equipo_id'))
                if not str(raw).isdecimal() or str(data.get('equipo_id',raw))!=str(raw):
                    return jsonify(error='Equipo obligatorio'),400
                dest = int(raw)
                if current['role']!='admin' and dest!=old_team:
                    return jsonify(error='Equipo no autorizado'),403
                if dest!=old_team:
                    from staff.workflow import has_activity
                    if old_team is not None and has_activity(db,user_id):
                        return jsonify(error='Desactive la cuenta y cree otra en el nuevo equipo / 请停用旧号并在新团队新建'),409
                    if not business_policy.onboarding_enabled(db,dest):
                        return jsonify(error='Equipo no autorizado'),403
            data.pop('category_id',None)
            data.pop('role', None)
        # Permission checks
        if current['role'] == 'admin':
            # System admin can edit anyone except changing their own role
            pass
        elif current['role'] == 'team_admin':
            # Team admin can only edit their own team members
            if user['role'] in ('admin', 'team_admin') or user['team_creator_id'] != current['id']:
                return jsonify({'error': 'Solo puede editar miembros de su propio equipo'}), 403
            # Cannot change role
            if 'role' in data and data['role'] != user['role']:
                return jsonify({'error': 'No puede cambiar el rol de un usuario'}), 403
        else:
            return jsonify({'error': 'Permisos insuficientes'}), 403
        full_name = data.get('full_name', user['full_name'])
        is_active = data.get('is_active', user['is_active'])
        password = data.get('password', None)
        updates = ["updated_at=datetime('now')"]
        params = []
        if full_name is not None:
            updates.append("full_name=?")
            params.append(full_name)
        # Only system admin can change roles
        if current['role'] == 'admin' and 'role' in data:
            new_role = data['role']
            if new_role == 'admin':
                return jsonify({'error': 'No puede asignar el rol de Administrador del Sistema'}), 400
            rp = db.execute("SELECT role FROM role_permissions WHERE role = ?", (new_role,)).fetchone()
            if not rp:
                return jsonify({'error': 'El rol no existe'}), 400
            updates.append("role=?")
            params.append(new_role)
        if user['role'] == 'team_admin' and data.get('role', user['role']) != 'team_admin':
            if db.execute("SELECT id FROM users WHERE team_creator_id=? LIMIT 1", (user_id,)).fetchone():
                return jsonify({'error': 'El equipo tiene miembros actuales o archivados.'}), 400
        new_team = user['team_creator_id']
        # System admin can (re)assign a team_member / custom-role account to a team
        # (team_creator_id), or detach it (equipo_id='' / null). team_admin rows are
        # never attached to another team.
        if current['role'] == 'admin' and ('team_creator_id' in data or 'equipo_id' in data):
            raw_team = data.get('team_creator_id', data.get('equipo_id', None))
            if raw_team is None or str(raw_team).strip() == '':
                new_team = None
            elif str(raw_team).strip().isdigit():
                new_team = int(raw_team)
                if not _team_available_for_assignment(db, new_team, locked=True):
                    return jsonify({'error': 'El equipo seleccionado no existe'}), 400
            else:
                new_team = None
            # A team leader cannot be attached to a parent team.
            target_role = (data.get('role') if (current['role'] == 'admin' and 'role' in data) else user['role'])
            if target_role == 'team_admin':
                new_team = None
            updates.append("team_creator_id=?")
            params.append(new_team)
        next_role = data.get('role', user['role'])
        if 'data_agent' in (user['role'], next_role) and user['role'] != next_role:
            return jsonify(error='Cree una cuenta independiente para Data Agent'), 400
        if next_role == 'data_agent' and (not new_team or data.get('assign_extension')):
            return jsonify(error='Data Agent requiere un equipo y no admite extensión'), 400
        if next_role == 'team_admin' and user['role'] != next_role and new_team is not None:
            updates.append('team_creator_id=NULL')
            new_team = None
        changed_scope = next_role != user['role'] or new_team != user['team_creator_id']
        if changed_scope:
            if user['extnumber'] and user['role']=='team_member':
                return jsonify(error='Libere la extensión antes de cambiar el equipo / 转组前请先释放分机'),409
            old_policy = business_policy.load(db, user_id)
            if old_policy:
                if old_policy.get('extension'):
                    return jsonify(error='Libere la extensión desde Permisos antes de cambiar el equipo o rol.'), 409
                access_policy.audit(db, current['id'], user_id, user['team_creator_id'] or user_id, old_policy, {})
            db.execute('DELETE FROM business_access WHERE uid=?', (user_id,))
        if changed_scope or not is_active:
            if user['role']=='team_member':
                work_watch.stop(db,user_id)
            elif user['role']=='team_admin' and not is_active:
                db.execute("""UPDATE users SET session_token=NULL WHERE team_creator_id=?
                              AND role IN ('hr_recruiter','trainer')""",(user_id,))
                ids = [r['id'] for r in db.execute(
                    "SELECT id FROM users WHERE team_creator_id=? AND role='team_member' AND deleted_at IS NULL",
                    (user_id,)).fetchall()]
                work_watch.stop_many(db, ids)
            access_policy.revoke(db, user_id, current['id'])
            if not password:
                updates.append('session_token=NULL')
        if is_active in (0, 1, True, False):
            updates.append("is_active=?")
            params.append(int(is_active))
        # Pais del agente (mx/co/pe). Cambiar de pais no reasigna la extension:
        # si tenia una y el pais cambia, el admin debe liberarla y reasignar.
        # Editing a team or moving an employee must not rewrite billing countries.
        target_role = (data.get('role') if (current['role'] == 'admin' and 'role' in data) else user['role'])
        if target_role == 'team_admin':
            if 'country' in data:
                new_country = normalize_country(data.get('country'))
                if not new_country:
                    return jsonify({'error': 'El Administrador de Equipo debe tener un pais asignado (Mexico/Colombia/Peru/Argentina)'}), 400
                updates.append("country=?")
                params.append(new_country)
        # Categoria del empleado (retencion de contactos). Se permite asignar o
        # desasignar (category_id=null -> usa la default en la practica).
        if 'category_id' in data:
            new_category = resolve_category_id(data.get('category_id'))
            updates.append("category_id=?")
            params.append(new_category)
        if password:
            if not isinstance(password, str) or len(password) > MAX_PASSWORD_LENGTH:
                return jsonify(error='Contraseña inválida'), 400
            if len(password) < 6:
                return jsonify({'error': 'La contrasena debe tener minimo 6 caracteres'}), 400
            work_watch.stop(db,user_id)
            updates.append("password_hash=?")
            params.append(hash_password(password))
            updates.append("session_token=?")
            params.append(None)
        # Gestion de extension: no se permite escribir el numero manualmente.
        # - assign_extension=true  -> asignar automaticamente una libre del catalogo
        # - release_extension=true -> liberar la extension actual
        # El valor manual de 'extnumber' se ignora deliberadamente.
        wants_assign = bool(data.get('assign_extension', False))
        wants_release = bool(data.get('release_extension', False))
        released_ext = None
        new_ext = None
        new_ext_country = None
        if (wants_assign or wants_release) and business_policy.load(db,user_id).get('extension'):
            return jsonify(error='Gestione la extensión desde Permisos'), 409
        if wants_release:
            if 'expected_extension' in data and data['expected_extension'] != user['extnumber']:
                return jsonify(error='La extensión cambió. Actualice la página.'), 409
            released_ext = _normalize_extnumber(user['extnumber'] if 'extnumber' in user.keys() else None)
            updates.append("extnumber=?")
            params.append(None)
        elif wants_assign:
            # Si ya tenia una extension, se conserva; si no, se asigna una libre.
            had_ext = _normalize_extnumber(user['extnumber'] if 'extnumber' in user.keys() else None)
            if not had_ext:
                if new_team:
                    target_country = _phone_country(db,dict(user), for_assignment=True) if not changed_scope else ''
                    if not target_country:
                        return jsonify(error='Asigne la extensión desde Permisos del miembro'), 403
                else:
                    target_country = normalize_country(data.get('country', user['country']))
                    if not target_country:
                        return jsonify(error='Seleccione país / 请选择国家'),400
                new_ext = allocate_extension(exclude_id=user_id, country=target_country, catalog_only=bool(new_team))
                if not new_ext:
                    label = {'mx': 'Mexico', 'co': 'Colombia', 'pe': 'Peru', 'ar': 'Argentina'}.get(target_country, 'el pool')
                    return jsonify({'error': f'No hay extensiones disponibles para {label}. Pida al administrador del sistema que agregue mas extensiones en la pagina de Extensiones.'}), 409
                new_ext_country = target_country
                updates.append("extnumber=?")
                params.append(new_ext)
        params.append(user_id)
        if not db.execute(f"UPDATE users SET {', '.join(updates)} WHERE id=? AND deleted_at IS NULL", params).rowcount:
            return jsonify({'error': 'Usuario no encontrado'}), 404
        if released_ext:
            _extensions_release(released_ext, user_id)
        if new_ext and not _extensions_mark_assigned(new_ext, user_id, new_ext_country,
                                                     allow_legacy=not new_team):
            db.rollback()
            return jsonify(error='Extensión no disponible. Inténtelo de nuevo.'), 409
        denial=account_stages.change(db,new_team,user_id,requested,data)
        if denial:
            return denial
        db.commit()
        return jsonify({'message': 'Usuario actualizado'})

    def _archive_user(db, uid, actor_id):
        access_policy.revoke(db, uid, actor_id)
        # Caller locks and authorizes the row. Keep the id, username and team for
        # historical joins. Release only extensions still owned by this account.
        work_watch.stop(db,uid)
        db.execute("""UPDATE users SET deleted_at=CURRENT_TIMESTAMP, deleted_by=?,
                  updated_at=CURRENT_TIMESTAMP, is_active=0, session_token=NULL, extnumber=NULL
                  WHERE id=? AND deleted_at IS NULL""", (actor_id, uid))
        db.execute("UPDATE extensions SET assigned_to=NULL WHERE assigned_to=?", (uid,))


    @app.route('/api/users/<int:user_id>', methods=['DELETE'])
    @manager_required
    def delete_user(user_id):
        current = g.user
        db = get_db()
        if user_id == current['id']:
            return jsonify({'error': 'No puede eliminar su propia cuenta'}), 400
        lock_lifecycle(db, [user_id], *actor_lock_ids(current))
        user = db.execute("SELECT * FROM users WHERE id=? AND deleted_at IS NULL", (user_id,)).fetchone()
        if not user:
            return jsonify({'error': 'Usuario no encontrado'}), 404
        if user['role']=='staff_member':
            return jsonify(error='Rol restringido'),403
        # Permission checks
        if current['role'] == 'admin':
            # System admin can delete team_admins (but not other system admins)
            if user['role'] == 'admin':
                return jsonify({'error': 'No puede eliminar a otro Administrador del Sistema'}), 403
        elif current['role'] == 'team_admin':
            # Team admin can only delete their own team members
            if user['team_creator_id'] != current['id']:
                return jsonify({'error': 'Solo puede eliminar miembros de su propio equipo'}), 403
            if user['role'] in STAFF_ROLES and not business_policy.onboarding_enabled(db,current['id']):
                return jsonify(error='Equipo no autorizado'),403
            if user['role'] not in ('team_member', 'data_agent', *STAFF_ROLES):
                return jsonify({'error': 'Solo puede eliminar Miembros de Equipo'}), 403
        else:
            return jsonify({'error': 'Permisos insuficientes'}), 403
        # Protection: cannot delete a team_admin who still has members under them
        if user['role'] == 'team_admin':
            member_count = db.execute(
                "SELECT COUNT(*) as cnt FROM users WHERE team_creator_id=? AND deleted_at IS NULL",
                (user_id,)
            ).fetchone()
            if member_count and member_count['cnt'] > 0:
                return jsonify({
                    'error': f"Este Administrador de Equipo tiene {member_count['cnt']} miembro(s) a cargo. Elimine o reasigne los miembros primero."
                }), 400
        _archive_user(db, user_id, current['id'])
        db.commit()
        invalidate_stats_cache()
        return jsonify({'message': 'Usuario eliminado'})

    return SimpleNamespace(
        _DIRECTORY_LEAD=_DIRECTORY_LEAD,
        _agent_choices=_agent_choices,
        _agent_selection=_agent_selection,
        _archive_user=_archive_user,
        _directory_filter=_directory_filter, _directory_rows=_directory_rows,
        _live_username_keys=_live_username_keys,
        _save_agent_selection=_save_agent_selection,
        _team_available_for_assignment=_team_available_for_assignment,
        _username_key=_username_key,
        get_default_category_id=get_default_category_id,
        resolve_category_id=resolve_category_id,
        get_user_categories=get_user_categories,
    )
