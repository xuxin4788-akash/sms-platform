from auth.session import verify_actor
from flask import g, request, jsonify, send_file
from core.http_utils import json_body
import extension_keys
import business_policy
from types import SimpleNamespace


def install(app, deps, infinity):
    COUNTRY_LABELS = deps.COUNTRY_LABELS
    _lock_batch = deps._lock_batch
    _parse_extension_pool = infinity._parse_extension_pool
    _utc_to_ve = infinity._utc_to_ve
    admin_required = deps.admin_required
    get_db = deps.get_db
    get_voice_config = deps.get_voice_config
    login_required = deps.login_required
    manager_required = deps.manager_required
    normalize_country = deps.normalize_country

    def _normalize_extnumber(value):
        """Normalize an extension: strip, collapse internal whitespace, keep digits/letters/-/_/*#."""
        if value is None:
            return ''
        ext = ' '.join(str(value).strip().split())
        # Drop a header row such as "Extension" / "extension" / "ext".
        if ext.lower() in ('extension', 'extensiones', 'ext', 'extnumber', 'telefono', 'phone', '分机号'):
            return ''
        return ext


    def _find_user_by_extnumber(extnumber, exclude_id=None):
        """Return the first active user already bound to the given extension, or None.

        Extensions are matched case-insensitively and after whitespace normalization.
        """
        ext = _normalize_extnumber(extnumber)
        if not ext:
            return None
        db = get_db()
        q = "SELECT * FROM users WHERE is_active = 1 AND LOWER(TRIM(extnumber)) = LOWER(?)"
        params = [ext]
        if exclude_id:
            q += " AND id != ?"
            params.append(exclude_id)
        return db.execute(q, tuple(params)).fetchone()


    def _get_extension_pool(country=None):
        """Legacy fallback pool from the single voice_config row.

        Extensions are now managed in the dedicated `extensions` catalog (see the
        Extensiones page); this only supports older installs that never used it.
        The `country` argument is accepted for call-site compatibility but the
        catalog is the authoritative source.
        """
        try:
            db = get_db()
            row = db.execute("SELECT voice_extnumber FROM voice_config ORDER BY id LIMIT 1").fetchone()
            if row and row['voice_extnumber']:
                return _parse_extension_pool(row['voice_extnumber'])
        except Exception:
            pass
        return []


    def allocate_extension(exclude_id=None, country=None, catalog_only=False):
        """Auto-assign a free extension for a country.

        Prefers the extensions catalog (managed from the Extensiones page); when
        the catalog is empty (older installs that only configured pool strings),
        falls back to the voice_config pool strings. Returns the chosen extension
        or '' if none is available. The caller must invoke
        deps._extensions_mark_assigned(ext, user_id, country) after the user is created.
        """
        import random as _random
        _extensions_seed_from_config(commit=False)
        country = normalize_country(country)
        if _extensions_table_ready():
            picked = _extensions_allocate(country, exclude_id=exclude_id)
            if picked:
                return picked
        if catalog_only:
            return ''
        pool = _get_extension_pool(country)
        if not pool:
            return ''
        db = get_db()
        # Extensions already assigned to active users (normalized, lowercase).
        taken_rows = db.execute(
            "SELECT extnumber FROM users WHERE is_active = 1 AND extnumber IS NOT NULL AND TRIM(extnumber) <> ''"
        ).fetchall()
        taken = set()
        for row in taken_rows:
            val = row['extnumber'] if not isinstance(row, tuple) else row[0]
            if exclude_id:
                # The excluded user already holds its own extension; when re-assigning
                # for that user we should not count it as taken.
                owner = db.execute(
                    "SELECT extnumber FROM users WHERE id = ?", (exclude_id,)
                ).fetchone()
                own = owner['extnumber'] if owner and not isinstance(owner, tuple) else ''
                if own and _normalize_extnumber(own).lower() == _normalize_extnumber(val).lower():
                    continue
            taken.add(_normalize_extnumber(val).lower())
        free = [ext for ext in pool if _normalize_extnumber(ext).lower() not in taken]
        if not free:
            return ''
        return _random.choice(free)


    EXT_COUNTRIES = ('', 'mx', 'co', 'pe', 'ar')


    def _extensions_table_ready():
        """Return True if the extensions table exists."""
        db = get_db()
        if db.db_type == 'postgres':
            row = db.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_name='extensions'"
            ).fetchone()
        else:
            row = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='extensions'"
            ).fetchone()
        return row is not None


    def _extensions_seed_from_config(force=False, *, commit=True):
        """Import legacy pool strings (ext_pool_mx/co/pe, voice_extnumber) into the
        extensions table on first use. Idempotent: only seeds when the table is empty
        (or force=True). Already-assigned extensions (found in users.extnumber) are
        linked via assigned_to.
        """
        if not _extensions_table_ready():
            return
        db = get_db()
        if not force:
            cnt = db.execute("SELECT COUNT(*) AS c FROM extensions").fetchone()
            if cnt and (cnt['c'] if not isinstance(cnt, tuple) else cnt[0]):
                return
        try:
            cfg = get_voice_config()
        except Exception:
            cfg = {}
        country_map = [
            ('mx', cfg.get('ext_pool_mx')),
            ('co', cfg.get('ext_pool_co')),
            ('pe', cfg.get('ext_pool_pe')),
            ('', cfg.get('voice_extnumber')),
        ]
        for country, raw in country_map:
            for ext in _parse_extension_pool(raw):
                norm = _normalize_extnumber(ext)
                if not norm:
                    continue
                exists = db.execute(
                    "SELECT id FROM extensions WHERE LOWER(TRIM(extnumber))=LOWER(?) AND country=?",
                    (norm, country)
                ).fetchone()
                if exists:
                    continue
                owner = _find_user_by_extnumber(norm)
                db.execute(
                    "INSERT INTO extensions (extnumber, country, assigned_to) VALUES (?,?,?)",
                    (norm, country, owner['id'] if owner else None)
                )
        if commit:
            db.commit()


    def _free_extensions(db, exclude_id=None):
        """One catalogue definition for previews, single requests and batch creation."""
        taken = {_normalize_extnumber(r['extnumber']).lower() for r in db.execute(
            "SELECT id,extnumber FROM users WHERE is_active=1 AND TRIM(extnumber)<>''"
        ).fetchall() if r['id'] != exclude_id}
        pools = {}
        for row in db.execute("SELECT country,extnumber,assigned_to FROM extensions ORDER BY id").fetchall():
            number = _normalize_extnumber(row['extnumber'])
            key = number.lower()
            if not number or row['assigned_to'] is not None:
                taken.add(key)
                continue
            pool = pools.setdefault(row['country'], {})
            # Duplicate normalized rows cannot be claimed unambiguously.
            pool[key] = number if key not in pool and number == row['extnumber'].strip() else None
        return {cc:[num for key,num in pool.items() if num and key not in taken]
                for cc,pool in pools.items()}


    def _extensions_allocate(country, exclude_id=None):
        """The caller still has to claim the choice atomically."""
        import random
        pool = _free_extensions(get_db(),exclude_id).get(normalize_country(country))
        return random.choice(pool) if pool else ''


    def _extensions_mark_assigned(extnumber, user_id, country, *, allow_legacy=False):
        """Claim a candidate inside the user's transaction. Never overwrite another owner."""
        db = get_db()
        country = normalize_country(country)
        norm = _normalize_extnumber(extnumber)
        if not norm or _find_user_by_extnumber(norm, exclude_id=user_id):
            return False
        if allow_legacy:
            db.execute("""INSERT INTO extensions(extnumber,country)
                      SELECT ?,? WHERE NOT EXISTS (SELECT 1 FROM extensions
                      WHERE country=? AND LOWER(TRIM(extnumber))=LOWER(?))
                      ON CONFLICT(extnumber,country) DO NOTHING""", (norm,country,country,norm))
        claimed = db.execute("""UPDATE extensions SET assigned_to=?
        WHERE country=? AND LOWER(TRIM(extnumber))=LOWER(?) AND assigned_to IS NULL""",
            (user_id,country,norm))
        return claimed.rowcount == 1


    def _extensions_release(extnumber, user_id):
        get_db().execute("""UPDATE extensions SET assigned_to=NULL
        WHERE assigned_to=? AND LOWER(TRIM(extnumber))=LOWER(?)""",
            (user_id, _normalize_extnumber(extnumber)))


    @app.route('/api/extensions', methods=['GET'])
    @admin_required
    def list_extensions():
        """List extensions, optionally filtered by country.

        Returns each extension with its status (free/assigned) and the agent it is
        assigned to. Query param: ?country=mx|co|pe (empty = general pool).
        """
        _extensions_seed_from_config()
        country = normalize_country(request.args.get('country'))
        db = get_db()
        rows = db.execute(
            "SELECT e.id, e.extnumber, e.country, e.assigned_to, e.created_at, "
            "u.username AS agent_username, u.full_name AS agent_full_name, "
            "EXISTS(SELECT 1 FROM extension_secrets s WHERE s.extension_id=e.id) AS has_password "
            "FROM extensions e "
            "LEFT JOIN users u ON u.id = e.assigned_to "
            "WHERE e.country = ? "
            "ORDER BY e.extnumber",
            (country,)
        ).fetchall()
        items = []
        for r in rows:
            d = dict(r) if not isinstance(r, tuple) else {
                'id': r[0], 'extnumber': r[1], 'country': r[2], 'assigned_to': r[3],
                'created_at': r[4], 'agent_username': r[5], 'agent_full_name': r[6]
            }
            d['status'] = 'assigned' if d.get('assigned_to') else 'free'
            # 注册时间按 DB=UTC 基线转委内瑞拉时间（America/Caracas UTC-4）展示
            d['created_at_ve'] = _utc_to_ve(d.get('created_at'))
            items.append(d)
        total = len(items)
        assigned = sum(1 for i in items if i['status'] == 'assigned')
        return jsonify({
            'country': country,
            'country_label': COUNTRY_LABELS.get(country, 'General'),
            'extensions': items,
            'total': total,
            'free': total - assigned,
            'assigned': assigned,
        })


    @app.route('/api/extensions/template', methods=['GET'])
    @admin_required
    def download_extensions_template():
        import io
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = 'Extensiones'
        ws.append(['Extension','Password'])
        ws.column_dimensions['B'].width = 28
        for col in ('A','B'):
            ws.column_dimensions[col].number_format = '@'
        ws.column_dimensions['A'].width = 18
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return send_file(
            buf,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name='plantilla_extensiones.xlsx'
        )


    def _phone_country(db, user, for_assignment=False):
        team = user['team_creator_id']
        leader = db.execute("""SELECT country FROM users WHERE id=? AND role='team_admin'
        AND is_active=1 AND deleted_at IS NULL""",(team,)).fetchone()
        if not leader or user['role'] != 'team_member':
            return ''
        if not for_assignment:
            route = business_policy.member(db, user)
            return route['voice_country'] if route['voice'] else ''
        # Provisioning needs a requested pool before a live binding exists.
        own = business_policy.load(db,user['id'])
        cc = normalize_country(own.get('agent_country') or user.get('country'))
        grants = business_policy.load(db, team).get('voice_countries', [])
        return cc if business_policy.allowed(own,'voice') and cc in grants else ''


    @app.route('/api/my-extension')
    @login_required
    def my_extension():
        db = get_db()
        user = g.user
        if not verify_actor(db, user, role='team_member'):
            return jsonify(error='Acceso denegado'),403
        cc = _phone_country(db,user)
        if not cc or not user['extnumber']:
            return jsonify(error='Sin extensión autorizada / 暂无可用分机'),403
        rows = db.execute("""SELECT e.id,e.extnumber,s.ciphertext FROM extensions e
        JOIN users u ON u.id=e.assigned_to AND LOWER(TRIM(u.extnumber))=LOWER(TRIM(e.extnumber))
        LEFT JOIN extension_secrets s ON s.extension_id=e.id
        WHERE u.id=? AND e.country=? AND u.team_creator_id=? AND u.role='team_member'
        AND u.is_active=1 AND u.deleted_at IS NULL""",
            (user['id'],cc,user['team_creator_id'])).fetchall()
        if len(rows)!=1 or business_policy.load(db,user['id']).get('extension',rows[0]['id'])!=rows[0]['id']:
            return jsonify(error='Sin extensión autorizada / 暂无可用分机'),403
        row = rows[0]
        try:
            password = extension_keys.reveal(row) if row['ciphertext'] else None
        except Exception:
            return jsonify(error='Clave no disponible / 分机密码暂不可用'),503
        return jsonify(number=row['extnumber'],password=password,country=cc),200,{'Cache-Control':'private, no-store'}


    @app.route('/api/users/refill-extensions',methods=['POST'])
    @manager_required
    def refill_extensions():
        db = get_db()
        if not request.is_json:
            return jsonify(error='JSON requerido'),400
        ids = json_body().get('ids')
        if not isinstance(ids,list) or not 1<=len(ids)<=500 or any(type(i)!=int or not 0<i<2**31 for i in ids):
            return jsonify(error='Selección inválida / 选择无效'),400
        ids = list(dict.fromkeys(ids))
        sql = "SELECT * FROM users WHERE id IN (" + ','.join('?' for _ in ids) + ") AND role='team_member' AND is_active=1 AND deleted_at IS NULL"
        def members():
            return {r['id']:dict(r) for r in db.execute(sql,ids).fetchall()}
        before = members()
        teams = {r['team_creator_id'] for r in before.values()}
        root = g.user['role']=='admin'
        if len(before)!=len(ids) or None in teams or not root and teams!={g.user['id']}:
            return jsonify(error='Solo agentes activos de su equipo / 仅限所属团队的活跃员工'),403
        denied = _lock_batch(db,set(ids)|teams)
        if denied:
            return denied
        current = members()
        # _lock_batch rechecks the voice delegation after locking the manager.
        if any(i not in current or current[i]['team_creator_id']!=before[i]['team_creator_id'] for i in ids):
            db.rollback()
            return jsonify(error='Sin autorización / 无权分配'),403
        pools = _free_extensions(db)
        assigned, shortage, skipped = 0, {}, 0
        for uid in ids:
            user = current[uid]
            cc = _phone_country(db,user,for_assignment=True)
            if not cc or user['extnumber'] or db.execute('SELECT id FROM extensions WHERE assigned_to=?',(uid,)).fetchone():
                skipped += 1
                continue
            if not pools.get(cc):
                shortage[cc] = shortage.get(cc,0)+1
                continue
            number = pools[cc].pop()
            if not deps._extensions_mark_assigned(number,uid,cc):
                db.rollback()
                return jsonify(error='Inventario cambiado, reintente / 库存已变化，请重试'),409
            db.execute('UPDATE users SET extnumber=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',(number,uid))
            ext = db.execute('SELECT id FROM extensions WHERE assigned_to=?',(uid,)).fetchone()
            old = business_policy.load(db,uid)
            business_policy.save(db,uid,user['team_creator_id'],dict(old,extension=ext['id'],voice_country=cc),old)
            assigned += 1
        db.commit()
        return jsonify(assigned=assigned,shortage=shortage,skipped=skipped)


    def _bulk_insert_extensions(country, candidates, passwords):
        db = get_db()
        if passwords:
            if not country:
                raise ValueError()
            extension_keys.cipher()
        _extensions_seed_from_config(commit=False)
        added, duplicates = [], []
        seen = set()
        for value in candidates:
            ext = _normalize_extnumber(value)
            key = ext.lower()
            if not ext or key in seen:
                continue
            seen.add(key)
            matches = db.execute("SELECT id,country FROM extensions WHERE LOWER(TRIM(extnumber))=LOWER(?)",
                                 (ext,)).fetchall()
            if matches:
                if key in passwords:
                    local = [r for r in matches if r['country']==country]
                    if len(local)!=1:
                        raise ValueError()
                    row = local[0]
                else:
                    duplicates.append(dict(extnumber=ext,country=matches[0]['country']))
            else:
                owner = _find_user_by_extnumber(ext)
                db.execute("INSERT INTO extensions(extnumber,country,assigned_to) VALUES (?,?,?)",
                           (ext,country,owner['id'] if owner else None))
                row = db.execute('SELECT id FROM extensions WHERE extnumber=? AND country=?',(ext,country)).fetchone()
                added.append(dict(extnumber=ext,auto_linked=bool(owner)))
            if key in passwords:
                extension_keys.store(db,row,passwords[key])
        db.commit()
        return added, duplicates


    @app.route('/api/extensions', methods=['POST'])
    @admin_required
    def add_extensions():
        passwords = {}
        if request.headers.get('Sec-Fetch-Site') in ('cross-site','same-site'):
            return jsonify(error='Origen inválido'),403
        country = normalize_country(
            request.form.get('country') if request.files else (json_body()).get('country')
        )
        if request.files and 'file' in request.files:
            up = request.files['file']
            if not up or not up.filename:
                return jsonify({'error': 'No se selecciono ningun archivo'}), 400
            try:
                candidates,passwords = extension_keys.parse(up,_normalize_extnumber)
            except Exception:
                return jsonify(error='Revise la plantilla Extension, Password / 请检查分机和密码列及重复行'),400
        else:
            data = json_body()
            raw = data.get('extensions', '')
            if isinstance(raw, list):
                candidates = [str(x) for x in raw]
            else:
                candidates = str(raw).replace(';', ',').replace('\n', ',').replace('\t', ',').split(',')
        try:
            added, duplicates = _bulk_insert_extensions(country, candidates, passwords)
        except Exception:
            get_db().rollback()
            return jsonify(error='Revise país, duplicados y clave del servidor / 请检查国家、重复分机及服务器密钥'),409
        if not added and not duplicates and not passwords:
            return jsonify({'error': 'Debe proporcionar al menos una extension valida'}), 400
        return jsonify({
            'message': 'Extensiones procesadas', 'password_count': len(passwords),
            'added_count': len(added),
            'duplicate_count': len(duplicates),
            'invalid_count': 0,
            'added': added,
            'duplicates': duplicates,
            'invalid': [],
        }), 201 if added else 200


    @app.route('/api/extensions/<int:ext_id>', methods=['DELETE'])
    @admin_required
    def delete_extension(ext_id):
        """Delete a single extension. Only free (unassigned) extensions can be removed."""
        _extensions_seed_from_config()
        db = get_db()
        row = db.execute("SELECT * FROM extensions WHERE id=?", (ext_id,)).fetchone()
        if not row:
            return jsonify({'error': 'Extension no encontrada'}), 404
        assigned_to = row['assigned_to'] if 'assigned_to' in row.keys() else (row[3] if len(row) > 3 else None)
        if assigned_to:
            agent = db.execute("SELECT username, full_name FROM users WHERE id=?", (assigned_to,)).fetchone()
            name = ''
            if agent:
                name = agent['full_name'] if 'full_name' in agent.keys() and agent['full_name'] else (agent['username'] if not isinstance(agent, tuple) else agent[0])
            return jsonify({'error': f'La extension esta asignada a {name}. Liberela primero desde el usuario.'}), 409
        if not db.execute("DELETE FROM extensions WHERE id=? AND assigned_to IS NULL", (ext_id,)).rowcount:
            return jsonify(error='La extensión cambió. Actualice la página.'), 409
        db.commit()
        return jsonify({'message': 'Extension eliminada'})

    return SimpleNamespace(
        _normalize_extnumber=_normalize_extnumber,
        _find_user_by_extnumber=_find_user_by_extnumber,
        _get_extension_pool=_get_extension_pool,
        allocate_extension=allocate_extension,
        EXT_COUNTRIES=EXT_COUNTRIES,
        _extensions_table_ready=_extensions_table_ready,
        _extensions_seed_from_config=_extensions_seed_from_config,
        _free_extensions=_free_extensions,
        _extensions_allocate=_extensions_allocate,
        _extensions_mark_assigned=_extensions_mark_assigned,
        _extensions_release=_extensions_release,
        list_extensions=list_extensions,
        download_extensions_template=download_extensions_template,
        _phone_country=_phone_country,
        my_extension=my_extension,
        refill_extensions=refill_extensions,
        _bulk_insert_extensions=_bulk_insert_extensions,
        add_extensions=add_extensions,
        delete_extension=delete_extension,
    )
