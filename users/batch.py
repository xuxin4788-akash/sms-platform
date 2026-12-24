"""Users batch registration and domain helpers."""
from types import SimpleNamespace
import json
import hashlib
import secrets
import business_policy
import work_watch
from .permissions import STAFF_ROLES
import sms_numbers
from flask import g, jsonify, request, session
from database.locks import lock_users
from staff.bindings import lock_lifecycle
from . import stages as account_stages
from auth.passwords import MAX_PASSWORD_LENGTH


def _password_file(rows):
    """Only newly issued credentials. Never spool plaintext XML to disk."""
    import base64
    import io
    import xlsxwriter

    buf = io.BytesIO()
    with xlsxwriter.Workbook(buf, {'in_memory': True}) as book:
        sheet = book.add_worksheet('Cuentas')
        sheet.freeze_panes(1, 0)
        sheet.set_column(0, 3, 28)
        heading = book.add_format({'bold': True, 'bg_color': '#DBEAFE'})
        sheet.write_row(0, 0, ['Equipo', 'Usuario', 'Nombre completo', 'Contraseña'], heading)
        for i, row in enumerate(rows, 1):
            for j, key in enumerate(('team', 'username', 'full_name', 'password')):
                if sheet.write_string(i, j, row[key] or '') != 0:
                    raise ValueError('Invalid spreadsheet field')
    return base64.b64encode(buf.getvalue()).decode('ascii')


def _lock_batch(db, targets=()):
    # Policy writes also lock the manager. Recheck session and role after waiting.
    lock_users(db, g.user['id'], *targets)
    actor = db.execute('''SELECT * FROM users WHERE id=? AND is_active=1
                          AND deleted_at IS NULL AND role=? AND session_token=?''',
                       (g.user['id'], g.user['role'], session['session_token'])).fetchone()
    if not actor:
        db.rollback()
        return jsonify(error='Sesión caducada'), 401
    g.user = dict(actor)
    denial = business_policy.guard(db, g.user)
    if denial:
        db.rollback()
        return denial


def install(app, deps, accounts):
    COUNTRY_LABELS = deps.COUNTRY_LABELS
    _DIRECTORY_LEAD = accounts._DIRECTORY_LEAD
    _SUPPORTED_COUNTRIES = deps._SUPPORTED_COUNTRIES
    _agent_choices = accounts._agent_choices
    _agent_selection = accounts._agent_selection
    _archive_user = accounts._archive_user
    _directory_filter = accounts._directory_filter
    _extensions_mark_assigned = deps._extensions_mark_assigned
    _extensions_seed_from_config = deps._extensions_seed_from_config
    _extensions_table_ready = deps._extensions_table_ready
    _free_extensions = deps._free_extensions
    _get_extension_pool = deps._get_extension_pool
    _live_username_keys = accounts._live_username_keys
    _normalize_extnumber = deps._normalize_extnumber
    _save_agent_selection = accounts._save_agent_selection
    _team_available_for_assignment = accounts._team_available_for_assignment
    _username_key = accounts._username_key
    _utc_to_ve = deps._utc_to_ve
    db_error = deps.db_error
    generate_password = deps.generate_password
    get_db = deps.get_db
    get_default_category_id = accounts.get_default_category_id
    hash_batch = deps.hash_batch
    invalidate_stats_cache = deps.invalidate_stats_cache
    login_required = deps.login_required
    manager_required = deps.manager_required
    normalize_country = deps.normalize_country
    resolve_category_id = accounts.resolve_category_id

    def _bulk_create_users_core(current_user, users, default_api_config_id, credentials, assign_extensions=False, default_country=None, default_category_id=None, member_team=None):
        """Core bulk-creation logic shared by JSON and Excel upload.

        Returns (created, errors, role). Each created item includes the plain-text
        password used (for the password-list export); existing/hashed passwords
        are never returned elsewhere.

        When assign_extensions is True, each created user gets a free extension
        auto-allocated from the pool of their country (u.country mx/co/pe/ar, or the
        global fallback pool). No manual assignment is allowed.
        default_country (mx/co/pe/ar/'') applies to rows that omit their own country.
        """
        db = get_db()
        requested_default = default_country
        default_country = normalize_country(default_country) if isinstance(default_country,str) else ''
        # Categoria por defecto de la tanda; si no es valida, cae a la global.
        bulk_category_id = resolve_category_id(default_category_id)
        if bulk_category_id is None:
            bulk_category_id = get_default_category_id()

        if member_team:
            role,team_creator_id='team_member',member_team
        elif current_user['role'] == 'admin':
            role = 'team_admin'
            team_creator_id = None
        elif current_user['role'] == 'team_admin':
            role = 'team_member'
            team_creator_id = current_user['id']
        else:
            return None, None, None

        created = []
        errors = []
        existing_users = _live_username_keys(db, (row.get('username') or '' for row in users if isinstance(row, dict)))
        _extensions_seed_from_config(commit=False)
        use_catalog = _extensions_table_ready()
        pools = _free_extensions(db) if use_catalog else {
            cc:_get_extension_pool(cc or None) for cc in ('mx','co','pe','ar','')}
        eligible_only = team_creator_id and assign_extensions == 'eligible'
        voice = set()
        if eligible_only:
            routes = _agent_choices(db,team_creator_id,False)['routes']
            voice = {cc for cc,flags in routes.items() if flags['voice']}
            # Recheck the whole request under the team lock before inserting any users.
            needed = {}
            for row in users:
                cc = normalize_country(row.get('country') or requested_default)
                if cc in voice:
                    needed[cc] = needed.get(cc,0) + 1
            for cc,count in needed.items():
                available = len(pools.get(cc,()))
                if count > available:
                    error = f'{cc.upper()} · Extensiones insuficientes / 分机不足 ({available}/{count})'
                    return None, [dict(index=-1,username='',error=error)], role
        elif assign_extensions and not any(pools.values()):
            return None, [dict(index=-1,username='',error='No hay extensiones disponibles / 暂无可用分机')], role
        taken_extensions = set()
        seen_usernames = set()

        for idx, u in enumerate(users):
            if not isinstance(u, dict):
                errors.append({'index': idx, 'username': '', 'error': 'Formato invalido'})
                continue
            username = (u.get('username') or '').strip()
            full_name = (u.get('full_name') or '').strip()
            selected = {}
            assign_row = assign_extensions
            if eligible_only:
                assign_row = normalize_country(u.get('country') or requested_default) in voice
            if role == 'team_admin':
                country = normalize_country(u.get('country')) or default_country
                if not country:
                    errors.append({'index': idx, 'username': username, 'error': 'El Administrador de Equipo debe tener un pais asignado (Mexico/Colombia/Peru/Argentina)'})
                    continue
            else:
                country, selected, err = _agent_selection(db,team_creator_id,u.get('country') or requested_default,
                                                         bool(member_team),assign_row)
                if err:
                    errors.append(dict(index=idx,username=username,error=err[0]))
                    continue
            # Las extensiones nunca se leen del archivo: se asignan automaticamente.
            extnumber = None

            if not username:
                errors.append({'index': idx, 'username': username, 'error': 'Usuario requerido'})
                continue

            password, generated_password, digest = credentials[idx]
            if digest is None:
                errors.append({'index': idx, 'username': username, 'error': 'Contraseña de 6 a 256 caracteres'})
                continue

            uname_lower = _username_key(username)
            if uname_lower in existing_users or uname_lower in seen_usernames:
                errors.append({'index': idx, 'username': username, 'error': 'El nombre de usuario ya existe'})
                continue

            if assign_row:
                if team_creator_id and (not country or not use_catalog or not selected):
                    errors.append({'index': idx, 'username': username, 'error': 'Asigne la extensión desde Permisos del miembro'})
                    continue
                free_pool = [n for n in pools.get(country,()) if n.lower() not in taken_extensions]
                if not free_pool:
                    if eligible_only:
                        return None, [dict(error='Extensiones insuficientes / 分机不足')],role
                    label = COUNTRY_LABELS.get(country, 'el pool')
                    errors.append({'index': idx, 'username': username, 'error': f'No quedan extensiones libres para {label}. Pida al administrador del sistema que agregue mas extensiones.'})
                    continue
                import random as _random
                chosen = _random.choice(free_pool)
                extnumber = chosen
                taken_extensions.add(_normalize_extnumber(chosen).lower())

            # Validate before opening the per-row savepoint.
            if team_creator_id and not _team_available_for_assignment(db, team_creator_id, locked=True):
                errors.append({'index': idx, 'username': username, 'error': 'El equipo ya no existe'})
                continue
            db.execute("SAVEPOINT create_account")
            try:
                # Categoria: por fila o la default de la creacion masiva; si no, la default global.
                row_cat = resolve_category_id(u.get('category_id'))
                if row_cat is None:
                    row_cat = bulk_category_id
                new_user_row = db.execute(
                    """INSERT INTO users (username, password_hash, full_name, role, team_creator_id, extnumber, country, category_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id""",
                    (username, digest, full_name, role, team_creator_id, extnumber, country or None, row_cat)
                ).fetchone()
                new_user_id = new_user_row['id']
                if u.get('stage_id'):
                    account_stages.assign_created(db, team_creator_id, current_user['id'], new_user_id, u['stage_id'])
                if role == 'team_admin':
                    db.execute(
                        "INSERT INTO team_config (team_admin_id) VALUES (?)",
                        (new_user_id,)
                    )
                if extnumber and not _extensions_mark_assigned(extnumber, new_user_id, country,
                                                               allow_legacy=not use_catalog):
                    if eligible_only:
                        return None, [dict(error='Extensión ocupada / 分机已被占用，请刷新后重试')],role
                    raise ValueError('Extensión no disponible. Inténtelo de nuevo.')
                _save_agent_selection(db,new_user_id,team_creator_id,selected,extnumber)
                created.append({
                    'id': new_user_id,
                    'username': username,
                    'full_name': full_name,
                    'role': role,
                    'country': country,
                    'country_label': COUNTRY_LABELS.get(country, ''),
                    'extnumber': extnumber or '',
                    'password': password,
                    'generated': generated_password
                })
                seen_usernames.add(uname_lower)
            except Exception as e:
                db.execute("ROLLBACK TO SAVEPOINT create_account")
                errors.append({'index': idx, 'username': username, 'error': 'Error al crear la cuenta'})
            finally:
                db.execute("RELEASE SAVEPOINT create_account")

        return created, errors, role


    @app.route('/api/users/bulk', methods=['POST'])
    @manager_required
    def bulk_create_users():
        """Bulk create users.
        Admin -> creates team_admins (each needs api_config_id).
        Team_admin -> creates team_members under their management.
        Payload: { "users": [ {"username":..,"password":..,"full_name":..,"api_config_id":..}, ... ], "api_config_id": <optional default>, "default_password": <optional> }
        """
        data = request.get_json(silent=True)
        users = data.get('users') if isinstance(data, dict) else None
        if not isinstance(users, list) or not users:
            return jsonify({'error': 'Debe proporcionar una lista de usuarios'}), 400
        if len(users) > 500:
            return jsonify({'error': 'No se pueden crear mas de 500 usuarios a la vez'}), 400

        assign = data.get('assign_extensions')
        return _create_batch(users, data, 'eligible' if assign == 'eligible' else bool(assign))


    def _parse_excel_users(file_storage):
        """Parse an uploaded Excel file into a list of user dicts.

        Accepts columns (case/space/accent insensitive, first row as header):
        usuario/username, contrasena/password, nombre/full_name/nombre completo.
        Also accepts a 3-column sheet without header (username, password, full_name).

        NOTE: extension/telefono columns are intentionally ignored. Extensions are
        never taken from the file; they are auto-allocated by the system when the
        caller requests assign_extensions.
        """
        from openpyxl import load_workbook
        wb = load_workbook(filename=file_storage.stream, read_only=True, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return []

        def normalize(s):
            if s is None:
                return ''
            return str(s).strip().lower().replace('á', 'a').replace('é', 'e').replace('í', 'i').replace('ó', 'o').replace('ú', 'u').replace('ü', 'u')

        header_map = {
            'cliente':'cliente','etapa':'etapa',
            'usuario': 'username', 'username': 'username', 'user': 'username', 'cuenta': 'username',
            'contrasena': 'password', 'password': 'password', 'clave': 'password', 'pass': 'password',
            'nombre': 'full_name', 'nombre completo': 'full_name', 'nombre_completo': 'full_name', 'fullname': 'full_name', 'name': 'full_name', 'full name': 'full_name',
            'pais': 'country', 'país': 'country', 'country': 'country', '国家': 'country',
        }

        def parse_country(val):
            s = normalize(val)
            if s in ('mx', 'mexico', 'méxico', '52', '+52', '墨西哥'):
                return 'mx'
            if s in ('co', 'colombia', '57', '+57', '哥伦比亚'):
                return 'co'
            if s in ('pe', 'peru', 'perú', '51', '+51', '秘鲁'):
                return 'pe'
            if s in ('ar', 'argentina', '54', '+54', '阿根廷'):
                return 'ar'
            return s

        first = rows[0]
        first_norm = [normalize(c) for c in first]
        has_header = any(h in header_map for h in first_norm)

        users = []
        if has_header:
            col_index = {}
            for ci, h in enumerate(first_norm):
                if h in header_map:
                    col_index[header_map[h]] = ci
            for row_number,row in enumerate(rows[1:],2):
                if row is None or all(c is None or str(c).strip() == '' for c in row):
                    continue
                def get(key):
                    ci = col_index.get(key)
                    if ci is None or ci >= len(row):
                        return ''
                    return '' if row[ci] is None else str(row[ci])
                users.append({
                    'username': get('username'),
                    '_sheet_row':row_number,'cliente':get('cliente').strip(),'etapa':get('etapa').strip(),
                    'password': get('password'),
                    'full_name': get('full_name'),
                    'country': parse_country(get('country')),
                })
        else:
            # No header: treat columns as username, password, full_name, country in order.
            # A trailing numeric column (legacy) is ignored (extensions are auto-allocated).
            for row in rows:
                if row is None or all(c is None or str(c).strip() == '' for c in row):
                    continue
                users.append({
                    'username': '' if row[0] is None else str(row[0]),
                    'password': '' if len(row) < 2 or row[1] is None else str(row[1]),
                    'full_name': '' if len(row) < 3 or row[2] is None else str(row[2]),
                    'country': parse_country('' if len(row) < 4 or row[3] is None else row[3]),
                })
        wb.close()
        return users


    @app.route('/api/users/extension-preview', methods=['POST'])
    @manager_required
    def preview_extension_countries():
        # Return no account names, numbers or passwords. Never seed/claim from a preview.
        if g.user['role'] != 'team_admin' or not business_policy.allowed(
                business_policy.load(get_db(),g.user['id']), 'create'):
            return jsonify(error='Acceso denegado'),403
        upload = request.files.get('file')
        if not upload or not upload.filename.lower().endswith('.xlsx'):
            return jsonify(error='Archivo Excel no válido / 请选择 Excel 文件'),400
        try:
            rows = _parse_excel_users(upload)
        except Exception:
            return jsonify(error='No se pudo leer Excel / 无法读取 Excel'),400
        if not 1 <= len(rows) <= 500:
            return jsonify(error='Se requieren 1–500 filas / 需要 1–500 行'),400
        return jsonify(countries=[row['country'] if row['country'] in _SUPPORTED_COUNTRIES else
                                  ('invalid' if row['country'] else '') for row in rows])


    @app.route('/api/users/bulk-import', methods=['POST'])
    @manager_required
    def bulk_import_users():
        """Bulk create users from an uploaded Excel file (.xlsx).

        Form fields: api_config_id (required for admin), default_password (optional).
        """
        if 'file' not in request.files:
            return jsonify({'error': 'No se ha enviado ningun archivo'}), 400
        file = request.files['file']
        if not file.filename:
            return jsonify({'error': 'Archivo invalido'}), 400
        if not file.filename.lower().endswith('.xlsx'):
            return jsonify({'error': 'El archivo debe ser Excel (.xlsx)'}), 400

        try:
            users = _parse_excel_users(file)
        except Exception:
            return jsonify({'error': 'No se pudo leer el archivo Excel'}), 400

        if not users:
            return jsonify({'error': 'El archivo no contiene usuarios validos'}), 400
        if len(users) > 500:
            return jsonify({'error': 'No se pueden crear mas de 500 usuarios a la vez'}), 400

        mode = request.form.get('assign_extensions','').lower()
        assign = 'eligible' if mode == 'eligible' else mode in ('1','true','on','yes')
        return _create_batch(users, request.form, assign)


    def _batch_result(kind, rows, errors, export=True):
        db = get_db()
        try:
            payload = {kind: [{k: v for k, v in row.items() if k != 'password'} for row in rows],
                       kind + '_count': len(rows), 'errors': errors, 'error_count': len(errors)}
            if export and rows:
                payload['xlsx'] = deps._password_file(rows)
            response = jsonify(payload)
            response.headers['Cache-Control'] = 'private, no-store'
            db.commit()
        except Exception as exc:
            return db_error(exc, db)
        app.logger.warning('Account batch actor=%s operation=%s excel=%s ids=%s',
                           g.user['id'], kind, 'xlsx' in payload, [r['id'] for r in rows])
        return response


    def _create_batch(users, defaults, assign_extensions):
        db = get_db()
        default = defaults.get('default_password') or ''
        if not isinstance(default, str) or not isinstance(defaults.get('country') or '',str) or any(not isinstance(u, dict) or
                any(not isinstance(u.get(k) or '', str) for k in ('username','password','full_name','country'))
                for u in users):
            return jsonify(error='Formato inválido'), 400
        supplied = [(u.get('password') or '').strip() or default.strip() for u in users]
        if not all(supplied) and business_policy.user_actions(db, g.user).get('export', True) is not True:
            return jsonify(error='Sin permiso de exportación, indique todas las contraseñas.'), 403
        db.rollback()  # End the read transaction before expensive password work.
        passwords = [plain or generate_password(10) for plain in supplied]
        hashes = iter(hash_batch(p for p in passwords if 6 <= len(p) <= MAX_PASSWORD_LENGTH))
        credentials = [(p, not original, next(hashes) if 6 <= len(p) <= MAX_PASSWORD_LENGTH else None)
                       for p, original in zip(passwords, supplied)]
        # SQLite SAVEPOINTs must have an outer transaction.
        team=defaults.get('team_id')
        if team not in (None,''):
            if not str(team).isascii() or not str(team).isdigit() or not 0<int(team)<2**31:
                return jsonify(error='Equipo inválido'),400
            team=int(team)
            if g.user['role']!='admin' and team!=g.user['id']:
                return jsonify(error='Equipo inválido'),403
        member_team=team if g.user['role']=='admin' and team else None
        denial = deps._lock_batch(db,[member_team]) if member_team else deps._lock_batch(db)
        if denial:
            return denial
        if member_team and not account_stages.available(db,member_team):
            db.rollback()
            return jsonify(error='Equipo inválido'),403
        denial=account_stages.batch(db,member_team or g.user['id'],users,defaults)
        if denial:
            return denial
        export = business_policy.user_actions(db, g.user).get('export', True) is True
        if not export and not all(supplied):
            db.rollback()
            return jsonify(error='Sin permiso de exportación, indique todas las contraseñas.'), 403
        created, errors, _ = _bulk_create_users_core(
            g.user, users, defaults.get('api_config_id'), credentials, assign_extensions=assign_extensions,
            default_country=defaults.get('country'), default_category_id=defaults.get('category_id'),member_team=member_team)
        if created is None:
            db.rollback()
            return jsonify(error=errors[0]['error']), 409
        if errors and any(u.get('stage_id') for u in users):
            db.rollback()
            return jsonify(error='Revise los usuarios',errors=errors),400
        team_name = db.execute('SELECT username FROM users WHERE id=?',(member_team,)).fetchone()['username'] if member_team else None
        for item in created:
            item['team'] = team_name or (item['username'] if g.user['role'] == 'admin' else g.user['username'])
        return _batch_result('created', created, errors, export)


    @app.route('/api/users/bulk-password', methods=['POST'])
    @manager_required
    def bulk_update_passwords():
        """Confirm exactly the reviewed accounts. Changes invalidate all pending previews."""
        import hmac
        from itsdangerous import URLSafeTimedSerializer, BadSignature

        data = request.get_json(silent=True)
        ids = data.get('ids') if isinstance(data, dict) else None
        if not isinstance(ids, list) or not 1 <= len(ids) <= 500 or any(
                type(uid) is not int or not 0 < uid <= 2147483647 for uid in ids) or len(set(ids)) != len(ids):
            return jsonify(error='Selección inválida'), 400
        preview = data.get('preview') is True
        if not preview and not isinstance(data.get('confirmation'), str):
            return jsonify(error='Confirme la selección'), 400
        db = get_db()
        marks = ','.join('?' for _ in ids)
        def selection():
            return [dict(r) for r in db.execute(f"""
        SELECT u.id,u.username,u.full_name,u.role,u.team_creator_id,u.password_hash,
               CASE WHEN u.role='team_admin' THEN u.username ELSE t.username END AS team
          FROM users u LEFT JOIN users t ON t.id=u.team_creator_id
         WHERE u.id IN ({marks}) AND u.deleted_at IS NULL ORDER BY u.id""", ids).fetchall()]

        def authorized(rows):
            actor = g.user['id']
            if len(rows) != len(ids) or any(r['id'] == actor or r['role'] in ('admin','staff_member') for r in rows):
                return False
            if g.user['role'] == 'admin':
                return True
            roles = {'team_member', 'data_agent'}
            if any(r['role'] in STAFF_ROLES for r in rows) and business_policy.onboarding_enabled(db, actor):
                roles.update(STAFF_ROLES)
            return g.user['role'] == 'team_admin' and all(
                r['team_creator_id'] == actor and r['role'] in roles for r in rows)

        rows = selection()
        if not authorized(rows):
            db.rollback()
            return jsonify(error='Selección no autorizada'), 403

        signer = URLSafeTimedSerializer(app.secret_key, salt='account-batch-v1')
        state = json.dumps([g.user['id'], session['session_token'], rows], sort_keys=True)
        digest = hmac.new(signer.secret_key, state.encode(), hashlib.sha256).hexdigest()
        if preview:
            response = jsonify(confirmation=signer.dumps(digest), usernames=[r['username'] for r in rows])
            response.headers['Cache-Control'] = 'private, no-store'
            return response
        try:
            valid = secrets.compare_digest(signer.loads(data['confirmation'], max_age=120), digest)
        except BadSignature:
            valid = False
        if not valid:
            db.rollback()
            return jsonify(error='Confirmación caducada o selección modificada'), 409
        db.rollback()
        passwords = [generate_password(10) for _ in rows]
        hashes = hash_batch(passwords)
        denial = deps._lock_batch(db, ids)
        if denial:
            return denial
        # Recheck the complete signed selection after hashing and any lock wait.
        locked = selection()
        if not authorized(locked):
            db.rollback()
            return jsonify(error='Selección no autorizada'), 403
        try:
            valid = locked == rows and secrets.compare_digest(
                signer.loads(data['confirmation'], max_age=120), digest)
        except BadSignature:
            valid = False
        if not valid:
            db.rollback()
            return jsonify(error='Confirmación caducada o selección modificada'), 409
        updates = []
        for row, password, hashed in zip(rows, passwords, hashes):
            del row['password_hash']
            row['password'] = password
            updates.append((hashed, row['id']))
        if db.db_type == 'postgres':
            # Only hashes enter SQL. Each pair is bound together, independent of selection order.
            pairs = ','.join('(?,?)' for _ in updates)
            changed = db.execute(f"""UPDATE users AS u SET password_hash=v.digest, session_token=NULL
            FROM (VALUES {pairs}) AS v(digest,uid) WHERE u.id=v.uid""",
                [value for pair in updates for value in pair]).rowcount
        else:
            changed = db.conn.executemany(
                "UPDATE users SET password_hash=?, session_token=NULL WHERE id=?",updates).rowcount
        if changed != len(rows):
            db.rollback()
            return jsonify(error='Selección modificada / 所选账户已变化'),409
        work_watch.stop_many(db,[r['id'] for r in rows])
        return _batch_result('updated', rows, [])


    def _users_for_export(current_user, *, directory=False):
        """Return the list of users visible to the current user, with joined fields."""
        db = get_db()
        if directory or current_user['role'] == 'admin':
            where, params = _directory_filter(current_user) if directory else (" WHERE u.deleted_at IS NULL AND u.role<>'staff_member' ORDER BY u.id", ())
            rows = db.execute(f"""
            SELECT u.id, u.username, u.full_name, u.role, u.is_active, u.created_at,
                   {_DIRECTORY_LEAD} AS group_lead,
                   u.team_creator_id, u.last_login_ip, u.last_login_at, u.extnumber, u.country,
                   c.username as creator_username, b.settings
            FROM users u LEFT JOIN users c ON u.team_creator_id=c.id
            LEFT JOIN business_access b ON b.uid=u.id
        """ + where, params).fetchall()
            channels = {r['id']:r for r in db.execute('SELECT id,name,country FROM sms_api_configs').fetchall()} if current_user['role']=='admin' else {}
            result = []
            for row in rows:
                item = dict(row)
                settings = json.loads(item.pop('settings') or '{}')
                channel = channels.get(settings.get('manager_channel_id' if item['role']=='team_admin' else 'channel_id'))
                item.update(config_name=channel['name'] if channel else '',
                            config_country=sms_numbers.channel_country(channel).upper() if channel else '')
                result.append(item)
            return result
        elif current_user['role'] == 'team_admin':
            rows = db.execute("""
            SELECT u.id, u.username, u.full_name, u.role, u.is_active, u.created_at,
                   u.team_creator_id, u.last_login_ip, u.last_login_at, u.extnumber
            FROM users u
            WHERE u.deleted_at IS NULL AND (u.id=? OR (u.team_creator_id=? AND u.role NOT IN ('admin','team_admin','hr_recruiter','trainer','staff_member')))
            ORDER BY u.id
        """, (current_user['id'], current_user['id'])).fetchall()
        else:
            rows = db.execute("""
            SELECT u.id, u.username, u.full_name, u.role, u.is_active, u.created_at,
                   u.last_login_ip, u.last_login_at, u.extnumber
            FROM users u WHERE u.id=?
        """, (current_user['id'],)).fetchall()
        return rows


    def _build_users_workbook(rows, viewer_role='admin'):
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
        wb = Workbook()
        ws = wb.active
        ws.title = 'Usuarios'

        role_labels = {
            'admin': 'Administrador del Sistema',
            'team_admin': 'Administrador de Equipo',
            'team_member': 'Miembro de Equipo'
        }
        rows = [dict(r) for r in rows]

        headers = ['ID', 'Usuario', 'Nombre Completo', 'Rol', 'Extension', 'Pais Agente', 'Equipo/Admin', 'Pais/Config API', 'Estado', 'Creado', 'Ultimo Login IP', 'Ultimo Login']
        header_font = Font(bold=True, color='FFFFFF')
        header_fill = PatternFill(start_color='2563EB', end_color='2563EB', fill_type='solid')
        for ci, h in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=ci, value=h)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal='center')

        for ri, r in enumerate(rows, start=2):
            creator = r['creator_username'] if viewer_role == 'admin' else None
            config_name = r['config_name'] if viewer_role == 'admin' else None
            config_country = r['config_country'] if viewer_role == 'admin' else None
            team_field = creator if creator else ('Si' if r['role'] == 'team_admin' else '-')
            config_field = ''
            if config_name:
                config_field = f"{config_name} ({config_country})" if config_country else config_name
            elif r['role'] == 'team_admin':
                config_field = '-'
            is_active = r['is_active']
            if hasattr(is_active, 'real'):
                is_active = bool(is_active)
            agent_country = normalize_country(r.get('country'))
            values = [
                r['id'],
                r['username'],
                r['full_name'] or '',
                'Líder de grupo' if r.get('group_lead') else role_labels.get(r['role'], r['role']),
                r.get('extnumber') or '',
                COUNTRY_LABELS.get(agent_country, '') if agent_country else '',
                team_field,
                config_field,
                'Activo' if is_active else 'Inactivo',
                _utc_to_ve(r['created_at']),
                r['last_login_ip'] or '',
                _utc_to_ve(r['last_login_at'])
            ]
            for ci, v in enumerate(values, start=1):
                cell = ws.cell(row=ri, column=ci, value=v)
                if isinstance(v, str):
                    cell.data_type = "s"

        # Auto-ish column widths
        widths = [6, 18, 24, 26, 14, 14, 18, 20, 10, 22, 18, 22]
        for ci, w in enumerate(widths, start=1):
            ws.column_dimensions[chr(64 + ci) if ci <= 26 else 'A' + chr(64 + ci - 26)].width = w

        return wb


    @app.route('/api/users/template', methods=['GET'])
    @login_required
    def download_user_template():
        """Download an Excel template for bulk user creation."""
        from io import BytesIO
        from flask import send_file
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
        from openpyxl.comments import Comment

        wb = Workbook()
        ws = wb.active
        ws.title = 'Usuarios'

        headers = ['usuario', 'contrasena', 'nombre_completo', 'pais']
        header_fill = PatternFill(start_color='2563EB', end_color='2563EB', fill_type='solid')
        header_font = Font(bold=True, color='FFFFFF')

        for col, name in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=col, value=name)
            cell.fill = header_fill
            cell.font = header_font

        # Usage hints as comments on the header cells
        ws.cell(row=1, column=1).comment = Comment(
            'OBLIGATORIO. Nombre de usuario (unico, sin espacios).', 'SMS Platform'
        )
        ws.cell(row=1, column=2).comment = Comment(
            'OPCIONAL. Minimo 6 caracteres. Si se deja vacio, el sistema generara automaticamente una clave de 10 caracteres (letras y numeros).',
            'SMS Platform'
        )
        ws.cell(row=1, column=3).comment = Comment(
            'OPCIONAL. Nombre completo del usuario.', 'SMS Platform'
        )
        # Keep all examples outside the data rows so uploading the template never
        # creates example accounts or counts an instruction as an extra employee.
        from openpyxl.worksheet.datavalidation import DataValidation
        codes = [cc.upper() for cc in _SUPPORTED_COUNTRIES]
        legend = ' · '.join(f'{cc.upper()} {COUNTRY_LABELS[cc]}' for cc in _SUPPORTED_COUNTRIES)
        ws['D1'].comment = Comment(
            legend + '\nOpcional. Use un país autorizado. En blanco se aplica el país predeterminado.'
            '\n国家可选，请使用已授权的国家。留空使用默认国家。', 'SMS Platform')
        team = request.args.get('team_id',type=int)
        if g.user['role']=='team_admin':
            if team and team!=g.user['id']:
                return jsonify(error='Equipo inválido'),403
            team=g.user['id']
        if team is not None and not 0<team<2**31:
            return jsonify(error='Equipo inválido'),400
        if not account_stages.template(get_db(),ws,team):
            ws['F1'] = legend
            ws['F1'].font = Font(bold=True, color='2563EB')
            ws.column_dimensions['F'].width = 68
        for col, width in zip('ABCD', (22,18,28,14)):
            ws.column_dimensions[col].width = width
        ws.freeze_panes = 'A2'
        countries = DataValidation(type='list', formula1='"' + ','.join(codes) + '"', allow_blank=True)
        countries.promptTitle = 'País / 国家'
        countries.prompt = legend
        countries.showInputMessage = True
        ws.add_data_validation(countries)
        countries.add('D2:D501')

        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        return send_file(
            buf,
            as_attachment=True,
            download_name='plantilla_usuarios.xlsx',
            max_age=0,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )


    @app.route('/api/users/export', methods=['GET'])
    @login_required
    def export_users():
        """Export the visible user list as an .xlsx file (no password column).

        """
        from io import BytesIO
        from flask import send_file
        rows = _users_for_export(g.user, directory=True)
        wb = _build_users_workbook(rows, viewer_role=g.user['role'])
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        return send_file(
            buf,
            as_attachment=True,
            download_name='usuarios.xlsx',
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )


    @app.route('/api/users/export-passwords', methods=['POST'])
    @manager_required
    def export_passwords():
        return jsonify(error='Actualice la página. La descarga se incluye en el lote original.'), 410


    @app.route('/api/users/bulk-delete', methods=['POST'])
    @manager_required
    def bulk_delete_users():
        """Bulk delete users. Payload: { "ids": [1,2,3] }
        Enforces the same permission rules as single delete.
        """
        data = request.get_json() or {}
        ids = data.get('ids', [])
        if not isinstance(ids, list) or not ids:
            return jsonify({'error': 'Debe proporcionar una lista de IDs'}), 400
        if len(ids) > 500:
            return jsonify({'error': 'No se pueden eliminar mas de 500 usuarios a la vez'}), 400

        current = g.user
        db = get_db()

        targets = []
        for value in ids:
            try:
                targets.append(int(value))
            except (TypeError, ValueError, OverflowError):
                continue
        lock_lifecycle(db, targets, current['id'])
        if any(db.execute("SELECT 1 FROM users WHERE id=? AND role='staff_member'",(target,)).fetchone()
               for target in targets):
            return jsonify(error='Rol restringido'),403
        deleted = []
        errors = []
        for uid in ids:
            try:
                uid = int(uid)
            except (TypeError, ValueError):
                errors.append({'id': uid, 'error': 'ID invalido'})
                continue
            if uid == current['id']:
                errors.append({'id': uid, 'error': 'No puede eliminar su propia cuenta'})
                continue
            user = db.execute("SELECT * FROM users WHERE id=? AND deleted_at IS NULL", (uid,)).fetchone()
            if not user:
                errors.append({'id': uid, 'error': 'Usuario no encontrado'})
                continue
            # Permission checks (same rules as single delete)
            if current['role'] == 'admin':
                if user['role'] == 'admin':
                    errors.append({'id': uid, 'username': user['username'], 'error': 'No puede eliminar a otro Administrador del Sistema'})
                    continue
            elif current['role'] == 'team_admin':
                if user['role'] in STAFF_ROLES and (user['team_creator_id']!=current['id'] or
                        not business_policy.onboarding_enabled(db,current['id'])):
                    db.rollback()
                    return jsonify(error='Equipo no autorizado'),403
                if user['team_creator_id'] != current['id']:
                    errors.append({'id': uid, 'username': user['username'], 'error': 'No es miembro de su equipo'})
                    continue
                if user['role'] not in ('team_member', 'data_agent', *STAFF_ROLES):
                    errors.append({'id': uid, 'username': user['username'], 'error': 'Solo puede eliminar Miembros de Equipo'})
                    continue
            else:
                errors.append({'id': uid, 'error': 'Permisos insuficientes'})
                continue
            # Protection: cannot delete a team_admin who still has members under them
            if user['role'] == 'team_admin':
                member_count = db.execute(
                    "SELECT COUNT(*) as cnt FROM users WHERE team_creator_id=? AND deleted_at IS NULL",
                    (uid,)
                ).fetchone()
                if member_count and member_count['cnt'] > 0:
                    errors.append({
                        'id': uid,
                        'username': user['username'],
                        'error': f"Tiene {member_count['cnt']} miembro(s) a cargo. Elimínelos o reasígnelos primero."
                    })
                    continue
            _archive_user(db, uid, current['id'])
            deleted.append({'id': uid, 'username': user['username']})

        db.commit()
        if deleted:
            invalidate_stats_cache()
        return jsonify({
            'message': 'Eliminacion masiva completada',
            'deleted_count': len(deleted),
            'error_count': len(errors),
            'deleted': deleted,
            'errors': errors
        }), 200

    return SimpleNamespace(
        _users_for_export=_users_for_export,
        _bulk_create_users_core=_bulk_create_users_core,
        _create_batch=_create_batch,
        _build_users_workbook=_build_users_workbook,
        _parse_excel_users=_parse_excel_users,
    )
