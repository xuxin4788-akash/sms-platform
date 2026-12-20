import json
import os
import re
import uuid
from datetime import datetime

from flask import g, jsonify, request, send_file

import mail_guard
import ses_feedback
from core.http_utils import json_body, pagination_params, parse_unit_price
from database import provider_secrets


def install(app, deps, config, feedback, queue):
    _contact_stats_map = deps._contact_stats_map
    _contact_visible_where = deps._contact_visible_where
    _export_records = deps._export_records
    _fmt_money = deps._fmt_money
    _log_error = deps._log_error
    _phone_digits_tail = deps._phone_digits_tail
    _record_list = deps._record_list
    _row_with_dates = deps._row_with_dates
    _scope_where = deps._scope_where
    _setting_set = deps._setting_set
    admin_required = deps.admin_required
    count_today_emails = deps.count_today_emails
    effective_daily_email_limit = deps.effective_daily_email_limit
    get_db = deps.get_db
    has_page_permission = deps.has_page_permission
    invalidate_stats_cache = deps.invalidate_stats_cache
    lock_user_row = deps.lock_user_row
    login_required = deps.login_required
    manager_required = deps.manager_required
    shorten_payment_link = deps.shorten_payment_link
    EMAIL_PAUSED = config.EMAIL_PAUSED
    EMAIL_PROVIDER_PRESETS = config.EMAIL_PROVIDER_PRESETS
    EMAIL_RE = config.EMAIL_RE
    _add_suppression = deps._add_suppression
    _email_html_body = queue._email_html_body
    _email_job_dict = queue._email_job_dict
    _email_scope_where = config._email_scope_where
    _mail_baseline = config._mail_baseline
    _make_email_sender_resolver = queue._make_email_sender_resolver
    _parse_inbound_email = feedback._parse_inbound_email
    _parse_sender_bulk_rows = config._parse_sender_bulk_rows
    _reply_visible_or_404 = feedback._reply_visible_or_404
    _resolve_email_send_targets = queue._resolve_email_send_targets
    _sender_can_edit = config._sender_can_edit
    _sender_scope = config._sender_scope
    _sender_team_clause = config._sender_team_clause
    _store_email_reply = feedback._store_email_reply
    _test_recipient_allowed = deps._test_recipient_allowed
    _unsub_cipher = feedback._unsub_cipher
    _unsub_signature = feedback._unsub_signature
    email_paused = deps.email_paused
    get_email_config = deps.get_email_config
    get_email_config_row = config.get_email_config_row
    get_email_fixed_template = config.get_email_fixed_template
    get_email_unit_price = config.get_email_unit_price
    is_email_configured = config.is_email_configured
    send_email_via_smtp = deps.send_email_via_smtp

    @app.route('/api/email/records/export', methods=['GET'])
    @manager_required
    def export_email_records():
        if not has_page_permission(g.user, 'email-records-team'):
            return jsonify(error='Permisos insuficientes'), 403
        return _export_records('email')


    @app.route('/api/config/email/providers', methods=['GET'])
    @admin_required
    def email_providers():
        return jsonify({'providers': [{'key': k, **v} for k, v in EMAIL_PROVIDER_PRESETS.items()]})


    @app.route('/api/config/email/frequency', methods=['GET', 'PUT'])
    @admin_required
    def email_frequency_config():
        if request.method == 'GET':
            return jsonify(**mail_guard.frequency_limits(get_db()), inbound_configured=bool(mail_guard.inbound_topics()))
        limits = request.get_json(silent=True)
        if not mail_guard.valid_limits(limits):
            return jsonify(error='Usa de 1 a 3 correos y de 1 a 24 horas, en números enteros.'), 400
        _setting_set(mail_guard.FREQUENCY_KEY, json.dumps(limits))
        app.logger.info('SES frequency admin=%s max_per_24h=%s interval_hours=%s',
                        g.user['id'], limits['max_per_24h'], limits['interval_hours'])
        return jsonify(limits)


    @app.route('/api/config/email', methods=['GET'])
    @admin_required
    def get_email_config_api():
        cfg = get_email_config()
        if not cfg:
            return jsonify({'configured': False, 'has_password': False})
        cfg['configured'] = is_email_configured(cfg)
        cfg['has_password'] = bool(cfg.get('password'))
        for field in provider_secrets.FIELDS['email_config']:
            cfg.pop(field, None)
        cfg['is_active'] = bool(cfg['is_active'])
        return jsonify(cfg)


    @app.route('/api/config/email', methods=['POST', 'PUT'])
    @admin_required
    def save_email_config_api():
        data = request.get_json() or {}
        provider = (data.get('provider') or 'custom').strip()
        preset = EMAIL_PROVIDER_PRESETS.get(provider, EMAIL_PROVIDER_PRESETS['custom'])
        host = (data.get('host') or preset['host'] or '').strip()
        port = int(data.get('port') or preset['port'] or 587)
        use_ssl = bool(data.get('use_ssl', preset['use_ssl']))
        use_tls = bool(data.get('use_tls', preset['use_tls']))
        username = (data.get('username') or '').strip()
        from_email = (data.get('from_email') or '').strip()
        from_name = (data.get('from_name') or '').strip()
        unit_price, price_err = parse_unit_price(data)
        if price_err:
            return jsonify({'error': price_err}), 400
        is_active = data.get('is_active')
        if 'is_active' in data and not isinstance(is_active, bool):
            return jsonify({'error': 'Estado SMTP invalido'}), 400
        password = data.get('smtp_password') or data.get('password')  # None/'' => keep existing

        db = get_db()
        row = get_email_config_row()
        now = datetime.utcnow()
        if row:
            provider_secrets.read_row('email_config', row)
            new_pwd = row['password']
            if password not in (None, ''):
                new_pwd = provider_secrets.seal('email_config.password', password)
            elif new_pwd and os.getenv('PROVIDER_SECRET_KEY'):
                previous = provider_secrets.reveal('email_config.password', new_pwd)
                new_pwd = provider_secrets.seal('email_config.password', previous)
            db.execute(
                "UPDATE email_config SET provider=?, host=?, port=?, use_ssl=?, use_tls=?, "
                "username=?, password=?, from_email=?, from_name=?, unit_price=COALESCE(?,unit_price), is_active=COALESCE(?,is_active), updated_at=? "
                "WHERE id=?",
                (provider, host, port, use_ssl, use_tls, username, new_pwd,
                 from_email, from_name, unit_price if 'unit_price' in data else None, is_active, now, row['id'])
            )
        else:
            db.execute(
                "INSERT INTO email_config (provider, host, port, use_ssl, use_tls, username, password, "
                "from_email, from_name, unit_price, is_active, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (provider, host, port, use_ssl, use_tls, username,
                 provider_secrets.seal('email_config.password', password or ''), from_email, from_name, unit_price, data.get('is_active', True), now)
            )
        # Some installations have separate SMTP/IMAP fields. Never add columns at runtime.
        saved = get_email_config_row()
        for name in ('smtp_password', 'imap_password'):
            if name not in saved.keys():
                continue
            incoming = data.get(name) or (password if name == 'smtp_password' else None)
            if not incoming and not (saved[name] and os.getenv('PROVIDER_SECRET_KEY')):
                continue
            field = 'email_config.' + name
            value = incoming or provider_secrets.reveal(field, saved[name])
            db.execute(f'UPDATE email_config SET {name}=? WHERE id=?',
                       (provider_secrets.seal(field, value), saved['id']))
        db.commit()
        invalidate_stats_cache()
        return jsonify({'message': 'Configuracion de correo guardada'})


    @app.route('/api/config/email/test', methods=['POST'])
    @admin_required
    def test_email_config_api():
        cfg = get_email_config()
        if email_paused(cfg):
            return jsonify({'error': EMAIL_PAUSED}), 503
        if not cfg:
            return jsonify({'error': 'El correo no esta configurado'}), 400
        data = json_body()
        to = (data.get('to') or cfg.get('from_email') or '').strip()
        if not EMAIL_RE.match(to or ''):
            return jsonify({'error': 'Correo de prueba invalido'}), 400
        if not _test_recipient_allowed(cfg,to):
            return jsonify(error='Destinatario de prueba no permitido'), 409
        # Optional APP: the test goes out with that APP's sender address so an
        # admin can verify the exact mailbox a real bulk send would use. Without
        # it the test always uses the global default From.
        app_name = (data.get('app_name') or '').strip()
        from_email = from_name = None
        if app_name:
            matches = get_db().execute(
                "SELECT from_email, from_name FROM email_app_senders "
                "WHERE LOWER(TRIM(app_name))=? AND is_active=1 LIMIT 2",
                (app_name.lower(),)).fetchall()
            if len(matches) > 1:
                return jsonify(error="APP de varios equipos / 多个团队使用同名应用，请勿混用发件地址"), 409
            row = matches[0] if matches else None
            if row and (row['from_email'] or '').strip():
                from_email = row['from_email'].strip()
                from_name = (row['from_name'] or '').strip()
            else:
                return jsonify({'error': f"No hay una direccion activa configurada para la APP '{app_name}'"}), 404
        try:
            send_email_via_smtp(
                cfg, to, 'Prueba SMS Marketing',
                _email_html_body('Este es un correo de prueba enviado correctamente desde la plataforma SMS Marketing.'),
                from_email=from_email, from_name=from_name
            )
            used = from_email or (cfg.get('from_email') or '').strip()
            return jsonify({'message': f'Correo de prueba enviado a {to} (remitente: {used})'})
        except Exception as e:
            return jsonify({'error': 'No se pudo enviar', 'error_id': _log_error(e)}), 400


    @app.route('/api/config/email/senders', methods=['GET'])
    @manager_required
    def email_app_senders_list():
        db = get_db()
        own_team_id, is_admin = _sender_scope(g.user)
        clause, params = _sender_team_clause(own_team_id)
        rows = db.execute(
            "SELECT id, app_name, from_email, from_name, team_creator_id, is_active, created_at, updated_at, "
            "(SELECT username FROM users WHERE id=email_app_senders.team_creator_id) AS team_name "
            "FROM email_app_senders WHERE " + clause + " ORDER BY LOWER(app_name)",
            params
        ).fetchall()
        cfg = get_email_config()
        return jsonify({
            'senders': [_row_with_dates(r, ['created_at', 'updated_at']) for r in rows],
            'default_from_email': (cfg.get('from_email') or '') if cfg else '',
            'default_from_name': (cfg.get('from_name') or '') if cfg else '',
        })


    @app.route('/api/config/email/senders', methods=['POST'])
    @manager_required
    def email_app_senders_create():
        data = json_body()
        app_name = (data.get('app_name') or '').strip()
        from_email = (data.get('from_email') or '').strip()
        from_name = (data.get('from_name') or '').strip()
        is_active = bool(data.get('is_active', True))
        if not app_name:
            return jsonify({'error': 'El nombre de la APP es requerido'}), 400
        if not from_email or not EMAIL_RE.match(from_email):
            return jsonify({'error': 'Correo de remitente invalido'}), 400
        db = get_db()
        own_team_id, is_admin = _sender_scope(g.user)
        # Team admins always create rows scoped to their own team. Admins create a
        # global default (NULL team) unless they explicitly target a team.
        if is_admin:
            team_creator_id = data.get('team_creator_id') or None
            if data.get('team_creator_id') == '':
                team_creator_id = None
        else:
            team_creator_id = own_team_id
        if db.execute("SELECT 1 FROM email_app_senders WHERE LOWER(TRIM(app_name))=? "
                      "AND COALESCE(team_creator_id,0)=?", (app_name.lower(),team_creator_id or 0)).fetchone():
            return jsonify(error='Ya existe una direccion para esta APP'), 409
        now = datetime.utcnow()
        cur = db.execute(
            "INSERT INTO email_app_senders (app_name, from_email, from_name, team_creator_id, is_active, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (app_name, from_email, from_name, team_creator_id, is_active, now, now)
        )
        db.commit()
        return jsonify({'message': 'Direccion de envio creada', 'id': cur.lastrowid}), 201


    @app.route('/api/config/email/senders/<int:sid>', methods=['PUT'])
    @manager_required
    def email_app_senders_update(sid):
        data = json_body()
        db = get_db()
        own_team_id, is_admin = _sender_scope(g.user)
        row, can = _sender_can_edit(db, sid, own_team_id, is_admin)
        if not row:
            return jsonify({'error': 'Direccion no encontrada'}), 404
        if not can:
            return jsonify({'error': 'No tiene permiso para modificar esta direccion'}), 403
        app_name = (data.get('app_name') or '').strip()
        from_email = (data.get('from_email') or '').strip()
        from_name = (data.get('from_name') or '').strip()
        if not app_name:
            return jsonify({'error': 'El nombre de la APP es requerido'}), 400
        if not from_email or not EMAIL_RE.match(from_email):
            return jsonify({'error': 'Correo de remitente invalido'}), 400
        is_active = bool(data.get('is_active', True))
        # Admins may also move a mapping to another team (or global with NULL).
        new_team = row['team_creator_id']
        if is_admin:
            if 'team_creator_id' in data:
                new_team = data.get('team_creator_id') or None
        dup = db.execute(
            "SELECT 1 FROM email_app_senders WHERE LOWER(TRIM(app_name))=? AND id<>? AND COALESCE(team_creator_id,0)=?",
            (app_name.lower(), sid, new_team or 0)
        ).fetchone()
        if dup:
            return jsonify({'error': 'Ya existe otra direccion para esta APP'}), 409
        db.execute(
            "UPDATE email_app_senders SET app_name=?, from_email=?, from_name=?, team_creator_id=?, is_active=?, updated_at=? WHERE id=?",
            (app_name, from_email, from_name, new_team, is_active, datetime.utcnow(), sid)
        )
        db.commit()
        return jsonify({'message': 'Direccion de envio actualizada'})


    @app.route('/api/config/email/senders/<int:sid>', methods=['DELETE'])
    @manager_required
    def email_app_senders_delete(sid):
        db = get_db()
        own_team_id, is_admin = _sender_scope(g.user)
        row, can = _sender_can_edit(db, sid, own_team_id, is_admin)
        if not row:
            return jsonify({'error': 'Direccion no encontrada'}), 404
        if not can:
            return jsonify({'error': 'No tiene permiso para eliminar esta direccion'}), 403
        db.execute("DELETE FROM email_app_senders WHERE id=?", (sid,))
        db.commit()
        return jsonify({'message': 'Direccion de envio eliminada'})


    @app.route('/api/config/email/senders/template', methods=['GET'])
    @manager_required
    def download_email_senders_template():
        """Excel template for bulk-uploading APP->sender mappings."""
        import io
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = 'Remitentes'
        ws.append(['APP', 'Correo remitente', 'Nombre remitente (opcional)', 'Activa'])
        for sample in (
            ('CrediToque', 'CrediToque@pagoserve.com', 'Cobranza CrediToque', 'Si'),
            ('FiloCredito', 'FiloCredito@pagoserve.com', '', 'Si'),
            ('Mony24', 'Mony24@pagoserve.com', 'Cobranza Mony24', 'Si'),
        ):
            ws.append(list(sample))
        ws.column_dimensions['A'].width = 22
        ws.column_dimensions['B'].width = 32
        ws.column_dimensions['C'].width = 28
        ws.column_dimensions['D'].width = 10
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return send_file(
            buf,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name='plantilla_remitentes_app.xlsx'
        )


    @app.route('/api/config/email/senders/bulk', methods=['POST'])
    @manager_required
    def email_app_senders_bulk():
        """Bulk create APP->sender mappings from an uploaded .xlsx/.csv/.txt file.

    Columns: APP, Correo remitente, [Nombre remitente], [Activa]. Rows scoped to
    the caller's team (admins create global rows, or target a team via form
    field team_creator_id). Reports added/updated/duplicate/invalid per row so a
    partially-bad file still imports the good rows. Existing APP names are
    updated (upsert) within the caller's editable scope.
    """
        up = request.files.get('file') if request.files else None
        if not up or not up.filename:
            return jsonify({'error': 'No se selecciono ningun archivo'}), 400
        try:
            rows = _parse_sender_bulk_rows(up)
        except ValueError as ve:
            return jsonify({'error': str(ve)}), 400
        if not rows:
            return jsonify({'error': 'El archivo no contiene filas validas para importar'}), 400

        db = get_db()
        own_team_id, is_admin = _sender_scope(g.user)
        if is_admin:
            team_creator_id = request.form.get('team_creator_id') or None
            if request.form.get('team_creator_id') == '':
                team_creator_id = None
        else:
            team_creator_id = own_team_id

        # Never let row order decide which team's sender an import overwrites.
        existing = {}
        ambiguous = set()
        clause, params = _sender_team_clause(own_team_id)
        for r in db.execute("SELECT id, app_name, team_creator_id FROM email_app_senders WHERE " + clause,
                            params).fetchall():
            key = r['app_name'].strip().lower()
            if is_admin and team_creator_id is None:
                if key in existing:
                    ambiguous.add(key)
            elif is_admin:
                if str(r['team_creator_id']) != str(team_creator_id):
                    continue
            elif r['team_creator_id'] is None and key in existing:
                continue
            existing[key] = r

        added, updated, invalid = [], [], []
        seen_in_file = set()
        now = datetime.utcnow()
        for i, item in enumerate(rows, start=2):  # row 1 is the header
            app_name = item['app_name']
            email = item['from_email']
            if not app_name:
                invalid.append({'row': i, 'app': '', 'error': 'Nombre de APP vacio'})
                continue
            if not email or not EMAIL_RE.match(email):
                invalid.append({'row': i, 'app': app_name, 'error': 'Correo remitente invalido o vacio'})
                continue
            key = app_name.lower()
            if key in seen_in_file:
                invalid.append({'row': i, 'app': app_name, 'error': 'APP duplicada dentro del archivo'})
                continue
            seen_in_file.add(key)
            if key in ambiguous:
                invalid.append({'row': i, 'app': app_name, 'error': 'Seleccione equipo / 同名应用请按团队单独编辑'})
                continue
            current = existing.get(key)
            if current:
                # Only update rows the caller may edit (scope already limits this set).
                db.execute(
                    "UPDATE email_app_senders SET from_email=?, from_name=?, is_active=?, updated_at=? WHERE id=?",
                    (email, item['from_name'], bool(item['is_active']), now, current['id'])
                )
                updated.append({'row': i, 'app': app_name})
            else:
                cur = db.execute(
                    "INSERT INTO email_app_senders (app_name, from_email, from_name, team_creator_id, is_active, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (app_name, email, item['from_name'], team_creator_id, bool(item['is_active']), now, now)
                )
                added.append({'row': i, 'app': app_name, 'id': cur.lastrowid})
        db.commit()
        if not added and not updated:
            return jsonify({
                'error': 'Ninguna fila valida para importar',
                'invalid': invalid,
                'added_count': 0, 'updated_count': 0, 'invalid_count': len(invalid),
            }), 400
        return jsonify({
            'message': 'Carga masiva procesada',
            'added_count': len(added),
            'updated_count': len(updated),
            'invalid_count': len(invalid),
            'added': added,
            'updated': updated,
            'invalid': invalid,
        }), 201 if added else 200


    # --- Email pricing (facturacion global, no por pais) ---
    @app.route('/api/config/email/pricing', methods=['GET'])
    @admin_required
    def get_email_pricing():
        return jsonify(unit_price=get_email_unit_price(), legacy_unit_price=_mail_baseline(get_db()) / 1000000)


    @app.route('/api/config/email/pricing', methods=['POST'])
    @admin_required
    def set_email_pricing():
        data = json_body()
        unit_price, price_err = parse_unit_price(data)
        if price_err:
            return jsonify({'error': price_err}), 400
        db = get_db()
        row = get_email_config_row()
        now = datetime.utcnow()
        if row:
            db.execute(
                "UPDATE email_config SET unit_price=?, updated_at=? WHERE id=?",
                (unit_price, now, row['id']))
        else:
            db.execute(
                "INSERT INTO email_config (unit_price, updated_at) VALUES (?, ?)",
                (unit_price, now))
        db.commit()
        invalidate_stats_cache()
        return jsonify({'message': 'Precio actualizado', 'unit_price': unit_price})


    @app.route('/api/email/sender-preview', methods=['POST'])
    @login_required
    def email_sender_preview():
        """Pre-send From-address preview: runs the exact target + sender resolution
    of /api/email/send and aggregates per sender ({total, suppressed,
    senders:[{from_email, from_name, count, is_default, apps}],
    unmatched_apps}) so the compose page shows which mailbox each recipient
    will be mailed from and which APP names have no mapping (fall back to the
    default sender)."""
        data = json_body()
        targets, terr = _resolve_email_send_targets(
            g.user, data.get('mode', 'contacts'), data.get('contact_ids') or [], data.get('group_id'))
        if terr:
            return jsonify({'error': terr[0]}), terr[1]
        db = get_db()
        suppressed_set = mail_guard.blocked_targets(db,targets)
        cfg = get_email_config()
        resolve_sender = _make_email_sender_resolver(db, g.user, cfg)
        if is_email_configured(cfg) and mail_guard.strict(cfg):
            sender = resolve_sender(targets[0][0])[0] if len(targets) == 1 else None
            mail_guard.eligible(db, targets, suppressed_set, sender)
        default_from = ((cfg.get('from_email') or '').strip()) if cfg else ''
        per_sender = {}
        unmatched_apps = {}
        total = suppressed = 0
        for c, email in targets:
            total += 1
            if email.lower() in suppressed_set:
                suppressed += 1
                continue
            from_email, from_name = resolve_sender(c)
            entry = per_sender.setdefault(
                (from_email, from_name),
                {'from_email': from_email, 'from_name': from_name, 'count': 0, 'apps': {}})
            entry['count'] += 1
            app_label = (c.get('app_name') or '').strip() or '(sin APP)'
            entry['apps'][app_label] = entry['apps'].get(app_label, 0) + 1
            if from_email == default_from and (c.get('app_name') or '').strip():
                unmatched_apps[app_label] = unmatched_apps.get(app_label, 0) + 1
        senders = []
        for entry in sorted(per_sender.values(), key=lambda e: -e['count']):
            senders.append({
                'from_email': entry['from_email'],
                'from_name': entry['from_name'],
                'count': entry['count'],
                'is_default': entry['from_email'] == default_from,
                'apps': [{'app_name': a, 'count': n} for a, n in
                         sorted(entry['apps'].items(), key=lambda kv: -kv[1])][:20],
            })
        return jsonify({
            'total': total,
            'suppressed': suppressed,
            'senders': senders,
            'unmatched_apps': [{'app_name': a, 'count': n} for a, n in
                               sorted(unmatched_apps.items(), key=lambda kv: -kv[1])][:20],
        })


    @app.route('/api/email/fixed-template', methods=['GET'])
    @login_required
    def get_fixed_email_template():
        """Return the fixed (locked) email template state. When enabled, bulk email
    sends ONLY use this copy — free-form subject/body from the client are
    discarded server-side (see /api/email/send)."""
        fixed = get_email_fixed_template()
        if not fixed:
            return jsonify({'exists': False, 'enabled': False, 'subject': '', 'body': '', 'updated_by': ''})
        return jsonify({
            'exists': True,
            'enabled': bool(fixed.get('enabled')),
            'subject': fixed.get('subject') or '',
            'body': fixed.get('body') or '',
            'updated_by': fixed.get('updated_by') or '',
        })


    @app.route('/api/email/fixed-template', methods=['POST'])
    @login_required
    def save_fixed_email_template():
        """Admin-only: save the fixed email template (upsert single row id=1).
    Body: {enabled: bool, subject, body}. `enabled` toggles enforcement."""
        if g.user['role'] != 'admin':
            return jsonify({'error': 'Solo el administrador puede configurar la plantilla fija'}), 403
        data = json_body()
        enabled = bool(data.get('enabled'))
        subject = (data.get('subject') or '').strip()
        body = (data.get('body') or '').strip()
        if enabled and (not subject or not body):
            return jsonify({'error': 'Asunto y mensaje son obligatorios al activar la plantilla fija'}), 400
        db = get_db()
        now = datetime.utcnow()
        updater = (g.user.get('full_name') or g.user['username'])
        row = db.execute("SELECT id FROM email_fixed_template WHERE id=1").fetchone()
        if row:
            db.execute(
                "UPDATE email_fixed_template SET subject=?, body=?, enabled=?, updated_by=?, updated_at=? WHERE id=1",
                (subject, body, bool(enabled), updater, now)
            )
        else:
            db.execute(
                "INSERT INTO email_fixed_template (id, subject, body, enabled, updated_by, updated_at) VALUES (1,?,?,?,?,?)",
                (subject, body, bool(enabled), updater, now)
            )
        db.commit()
        return jsonify({'ok': True, 'enabled': enabled, 'message':
                        'Plantilla fija activada: todos los correos usaran este texto' if enabled
                        else 'Plantilla fija desactivada: se vuelve al modo libre'})


    @app.route('/api/email/send', methods=['POST'])
    @login_required
    def send_email():
        """Enqueue a bulk email job. The actual SMTP delivery happens in the
    background worker (email_queue_loop) so the HTTP request returns at once
    even for tens of thousands of recipients."""
        data = json_body()
        mode = data.get('mode', 'contacts')
        contact_ids = data.get('contact_ids') or []
        group_id = data.get('group_id')
        # Non-SES relay only. For SES the guard below requires a fixed template.
        # Fixed (locked) email template is OPTIONAL: the sender decides per-send via
        # `use_fixed_template` (the "Usar plantilla fija" switch). When the flag is
        # true AND the template is enabled+non-empty, the server IGNORES any free-form
        # subject/body from the client and forces the single approved copy. When the
        # flag is false/absent, free-form text is kept (tamper-proof raw calls that
        # explicitly opt in are still covered; opt-out is honored for flexibility).
        fixed_tpl = get_email_fixed_template()
        use_fixed_flag = data.get('use_fixed_template', True)
        fixed_used = bool(use_fixed_flag and fixed_tpl and fixed_tpl.get('enabled')
                         and (fixed_tpl.get('subject') or '').strip()
                         and (fixed_tpl.get('body') or '').strip())
        if fixed_used:
            subject_tpl = (fixed_tpl['subject'] or '').strip()
            body_tpl = (fixed_tpl['body'] or '').strip()
        else:
            subject_tpl = (data.get('subject') or '').strip()
            body_tpl = (data.get('body') or '').strip()
        if not subject_tpl or not body_tpl:
            return jsonify({'error': 'Asunto y mensaje son requeridos'}), 400

        db = get_db()
        user = g.user
        # ---- Lock anti-TOCTOU ANTES de leer el contador diario ----
        # Adquirido sobre la cuenta (users row lock, PG FOR UPDATE) y sostenido
        # hasta el COMMIT de la transaccion de encolado (al final de este request).
        # Asi dos envios concurrentes de la misma cuenta se serializan y no pueden
        # ambos pasar el chequeo del tope diario (igual que en send_sms). SQLite no
        # aplica (un unico writer, dev mode).
        lock_user_row(db, user['id'])
        # Resolve target contacts (must have an email) — shared with sender-preview.
        targets, terr = _resolve_email_send_targets(user, mode, contact_ids, group_id)
        if terr:
            return jsonify({'error': terr[0]}), terr[1]

        # Skip suppressed recipients before counting daily usage.
        suppressed_set = mail_guard.blocked_targets(db,targets)

        cfg = get_email_config()
        if email_paused(cfg):
            return jsonify({'error': EMAIL_PAUSED}), 503
        simulated = not is_email_configured(cfg)
        guarded = not simulated and mail_guard.strict(cfg)
        # Resolve team and fallback senders as in preview, including simulation.
        resolve_sender = _make_email_sender_resolver(db, user, cfg)

        grants = {}
        if guarded:
            if not fixed_used:
                return jsonify(error='Se requiere la plantilla aprobada de cobranza.'), 400
            if not mail_guard.ready(db,cfg):
                return jsonify(error='SES pendiente de verificacion de estado y lista de supresion.'), 503
            mail_guard.lock(db,'guarded-enqueue')
            sender = resolve_sender(targets[0][0])[0] if len(targets) == 1 else None
            grants = mail_guard.eligible(db, targets, suppressed_set, sender)
        # ---- Limite diario de correos (miembros y roles personalizados) ----
        # El valor mas estricto (menor positivo) entre el limite del equipo y el
        # global. Las direcciones en lista de supresion no consumen envio.
        if user['role'] not in ('admin', 'team_admin'):
            eff_email_limit = effective_daily_email_limit(db, user)
            if eff_email_limit > 0:
                sendable = sum(
                    1 for (_c, _email) in targets if _email.lower() not in suppressed_set
                )
                used_emails = count_today_emails(db, user['id'])
                if used_emails + sendable > eff_email_limit:
                    return jsonify({
                        'error': 'Limite diario de correos alcanzado: ya enviaste %s de %s correos hoy. Este envio requiere %s destinatario(s) valido(s).'
                                 % (used_emails, eff_email_limit, sendable)
                    }), 429

        # Short-link cache: one DB upsert per distinct payment URL per job.
        _link_cache = {}

        def render(text, c):
            msg = text.replace('{nombre}', c.get('name') or '')
            msg = msg.replace('{telefono}', c.get('phone') or '')
            msg = msg.replace('{app_name}', c.get('app_name') or '')
            msg = msg.replace('{amount}', _fmt_money(c.get('amount') or 0))
            msg = msg.replace('{discount}', _fmt_money(c.get('discount_amount') or 0))
            plink = c.get('payment_link') or ''
            if plink:
                # Shorten external URLs to our own domain (pagoserve.com/l/...):
                # keeps the visible link on the authenticated domain, adds click
                # tracking and avoids third-party shorteners that mailbox filters
                # treat as phishing (e.g. mipago.cc).
                if plink not in _link_cache:
                    _link_cache[plink] = shorten_payment_link(plink, db=db, auto_commit=False)
                plink = _link_cache[plink]
            msg = msg.replace('{payment_link}', plink)
            return msg

        job_id = uuid.uuid4().hex
        uid = user['id']
        now = datetime.utcnow()
        queued = suppressed_count = 0
        for c, email in targets:
            subj = render(subject_tpl, c)
            html = _email_html_body(render(body_tpl, c))
            app_name = (c.get('app_name') or '').strip()
            from_email, _sender_name = resolve_sender(c)
            if email.lower() in suppressed_set:
                db.execute(
                    "INSERT INTO email_records (recipient_email, contact_name, subject, body, from_email, app_name, "
                    "status, error_msg, created_by, job_id, attempts, created_at, sent_at) "
                    "VALUES (?,?,?,?,?,?,'suppressed','Bloqueado por politica de envio',?,?,0,?,?)",
                    (email, c.get('name') or '', subj, html, from_email, app_name, uid, job_id, now, now)
                )
                suppressed_count += 1
                continue
            if simulated:
                db.execute(
                    "INSERT INTO email_records (recipient_email, contact_name, subject, body, from_email, app_name, "
                    "status, error_msg, created_by, job_id, attempts, created_at, sent_at) "
                    "VALUES (?,?,?,?,?,?,'simulated','Modo simulacion (SMTP no configurado)',?,?,0,?,?)",
                    (email, c.get('name') or '', subj, html, from_email, app_name, uid, job_id, now, now)
                )
            else:
                inserted = db.execute(
                    "INSERT INTO email_records (recipient_email, contact_name, subject, body, from_email, app_name, "
                    "status, error_msg, created_by, job_id, attempts, created_at, sent_at, sender_display_name) "
                    "VALUES (?,?,?,?,?,?,'pending','',?,?,0,?,NULL,?) RETURNING id",
                    (email, c.get('name') or '', subj, html, from_email, app_name, uid, job_id, now, _sender_name)
                )
                record_id = inserted.fetchone()['id']
                if guarded:
                    mail_guard.remember(db,record_id,grants[email.lower()],mail_guard.fingerprint(fixed_tpl))
            queued += 1

        total = len(targets)
        db.execute(
            "INSERT INTO email_jobs (job_id, status, total, sent, failed, suppressed, simulated, created_by, created_at, started_at, finished_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, 'completed' if (simulated or queued == 0) else 'queued',
             total, queued if simulated else 0, 0, suppressed_count, bool(simulated),
             uid, now, now if simulated else None, now if simulated else None)
        )
        db.commit()
        msg = (f'{queued} correo(s) encolado(s)' if not simulated
               else f'{queued} correo(s) simulado(s) (SMTP no configurado)')
        if fixed_used:
            msg += ' · Plantilla fija'
        return jsonify({
            'message': msg + (f'; {suppressed_count} omitido(s) por lista de supresion' if suppressed_count else ''),
            'job_id': job_id, 'queued': queued, 'suppressed': suppressed_count,
            'total': total, 'simulated': simulated,
            'fixed_template_used': fixed_used,
        })


    @app.route('/api/email/jobs/<job_id>', methods=['GET'])
    @login_required
    def email_job_status(job_id):
        db = get_db()
        row = db.execute("SELECT * FROM email_jobs WHERE job_id=?", (job_id,)).fetchone()
        if not row:
            return jsonify({'error': 'Trabajo no encontrado'}), 404
        user = g.user
        if user['role'] != 'admin' and row['created_by'] != user['id'] \
                and not (user['role'] == 'team_admin' and db.execute(
                    "SELECT 1 FROM users WHERE id=? AND team_creator_id=?",
                    (row['created_by'], user['id'])).fetchone()):
            return jsonify({'error': 'No autorizado'}), 403
        return jsonify({'job': _email_job_dict(row)})


    @app.route('/api/email/unsubscribe', methods=['GET', 'POST'])
    def email_unsubscribe():
        """RFC 8058 one-click unsubscribe (public endpoint, no auth).

    Gmail/Yahoo require bulk senders to honor one-click unsubscribe; the link
    travels in the List-Unsubscribe header (+ a visible footer) of every
    message. A successful hit puts the address on the suppression list, so
    both the enqueue path and the queue worker skip it from then on.
      GET  -> human browser click: suppress + minimal confirmation page.
      POST -> mailbox provider one-click (body 'List-Unsubscribe=One-Click').
    The HMAC signature blocks suppressing arbitrary addresses by URL guessing.
    """
        import hmac as _hmac
        from markupsafe import escape as _esc
        email = (request.values.get('e') or '').strip().lower()
        sig = (request.values.get('s') or '').strip()
        token = request.args.get('t')
        if token:
            from cryptography.fernet import InvalidToken
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,1024}={0,2}', token):
                return ('', 404)
            try:
                email = _unsub_cipher().decrypt(token.encode()).decode()
                sig = _unsub_signature(email)
            except (InvalidToken, UnicodeError):
                return ('',404)
        if (not email or not sig or not sig.isascii() or not EMAIL_RE.match(email)
                or not _hmac.compare_digest(sig, _unsub_signature(email))):
            return ('', 404)  # uniform 404: never leak which addresses are valid
        if not _add_suppression(email, 'unsubscribe', 'List-Unsubscribe one-click'):
            return ('',503)
        if request.method == 'POST':
            return ('', 200)
        return ("""<!DOCTYPE html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Suscripcion cancelada</title></head>
<body style="font-family:sans-serif;text-align:center;padding:60px 20px;">
<h2>Suscripcion cancelada</h2>
<p>La direccion <strong>%s</strong> ha sido dada de baja y no recibira mas correos.</p>
</body></html>""" % _esc(email)), 200


    @app.route('/api/email/suppressions', methods=['GET'])
    @admin_required
    def email_suppressions_list():
        db = get_db()
        q = (request.args.get('q') or '').strip()
        page = max(1, int(request.args.get('page', 1)))
        per_page = min(200, max(1, int(request.args.get('per_page', 50))))
        where, params = "1=1", []
        if q:
            where += " AND email LIKE ?"
            params.append(f'%{q}%')
        total = db.execute(f"SELECT COUNT(*) AS n FROM email_suppressions WHERE {where}", params).fetchone()['n']
        rows = db.execute(
            f"SELECT id, email, reason, detail, created_at FROM email_suppressions WHERE {where} "
            f"ORDER BY id DESC LIMIT ? OFFSET ?", params + [per_page, (page - 1) * per_page]).fetchall()
        return jsonify({'total': total, 'page': page, 'per_page': per_page,
                        'suppressions': [_row_with_dates(r, ('created_at',)) for r in rows]})


    @app.route('/api/email/suppressions', methods=['POST'])
    @admin_required
    def email_suppressions_add():
        data = json_body()
        email = (data.get('email') or '').strip().lower()
        if not EMAIL_RE.match(email or ''):
            return jsonify({'error': 'Correo invalido'}), 400
        reason = data.get('reason') if data.get('reason') in ('bounce', 'complaint', 'manual') else 'manual'
        if not _add_suppression(email, reason, data.get('detail') or 'Alta manual'):
            return jsonify(error='Error al guardar'), 503
        return jsonify({'message': 'Correo agregado a la lista de supresion'})


    @app.route('/api/email/suppressions/<int:sid>', methods=['DELETE'])
    @admin_required
    def email_suppressions_delete(sid):
        db = get_db()
        row = db.execute("SELECT email,reason FROM email_suppressions WHERE id=?", (sid,)).fetchone()
        if row:
            mail_guard.lock(db,row['email'])
            if row['reason']!='manual' or db.execute("""SELECT 1 FROM email_recipient_blocks
                WHERE email=? AND reason<>'manual' AND (expires_at IS NULL OR expires_at>?)""",
                    (row['email'],mail_guard.now())).fetchone():
                return jsonify(error='Requiere revision de cumplimiento'),409
            db.execute("UPDATE email_recipient_blocks SET expires_at=? WHERE email=? AND reason='manual'",
                       (mail_guard.now(),row['email']))
            db.execute("DELETE FROM email_suppressions WHERE id=? AND reason='manual'", (sid,))
        db.commit()
        return jsonify({'message': 'Correo retirado de la lista de supresion'})


    @app.route('/api/email/sns/callback', methods=['POST'])
    def email_sns_callback():
        from cryptography.exceptions import InvalidSignature
        payload = request.get_json(force=True,silent=True) or {}
        try:
            ses_feedback.verify(payload)
        except (InvalidSignature,ValueError,KeyError,TypeError):
            return jsonify(error='Invalid SNS notification'),403
        except Exception:
            app.logger.exception('SNS verification unavailable')
            return jsonify(error='Try later'),503
        db = get_db()
        try:
            ses_feedback.process(db,payload)
        except Exception:
            db.rollback()
            app.logger.exception('SES feedback not persisted')
            return jsonify(error='Try later'),503
        return jsonify(message='ok')


    @app.route('/api/email/inbound/sns', methods=['POST'])
    def email_inbound_sns():
        """Public webhook for SES Email receiving -> SNS. The receipt rule must use
    an SNS action with 'Include original email headers' (raw content) enabled."""
        import json as _json
        try:
            payload = request.get_json(force=True, silent=True) or {}
        except Exception:
            return jsonify({'error': 'bad payload'}), 400
        from cryptography.exceptions import InvalidSignature
        if not isinstance(payload, dict):
            return jsonify(error='Invalid envelope'), 400
        mtype = payload.get('Type')
        topics = mail_guard.inbound_topics()
        verified = None
        if topics:
            try:
                ses_feedback.verify(payload, topics=topics)
            except (InvalidSignature, ValueError, KeyError, TypeError):
                return jsonify(error='Invalid inbound notification'), 403
            except Exception:
                return jsonify(error='Verification unavailable'), 503
        if mtype == 'SubscriptionConfirmation':
            # SNS permits token-only confirmation. Never fetch a caller-supplied URL.
            if not topics:
                return jsonify(message='Confirm the inbound subscription in SNS'), 200
            import boto3
            from botocore import UNSIGNED
            from botocore.config import Config
            try:
                boto3.client('sns', region_name=payload['TopicArn'].split(':')[3],
                             config=Config(signature_version=UNSIGNED)).confirm_subscription(
                                 TopicArn=payload['TopicArn'], Token=payload['Token'])
            except Exception:
                return jsonify(error='Confirmation unavailable'), 503
            return jsonify(message='subscribed')
        if mtype != 'Notification':
            return jsonify({'message': 'ignored'})
        try:
            inner = _json.loads(payload.get('Message') or '{}')
        except (ValueError, TypeError):
            inner = {}
        if not isinstance(inner, dict):
            return jsonify(error='Invalid inbound message'), 400
        # Only Message is signed. Preserve legacy inbox delivery without credits until configured.
        content = inner.get('content') or inner.get('rawMessage')
        if topics:
            verified = (inner, payload['MessageId'])
        else:
            content = content or payload.get('content')
        if not content:
            return jsonify({'error': 'no content'}), 400

        import base64 as _b64
        import binascii as _binascii

        def _looks_like_mime(text):
            head = text.lstrip()[:120].lower()
            return any(h in head for h in ('received:', 'from:', 'return-path:',
                                           'mime-version:', 'message-id:', 'date:'))

        raw = content
        if isinstance(raw, str):
            # SES SNS action with Encoding=Base64 delivers the whole RFC-822 message
            # base64-encoded. Decode when the text is not already raw MIME.
            if not _looks_like_mime(raw):
                compact = ''.join(raw.split())
                try:
                    decoded = _b64.b64decode(compact, validate=True)
                    raw = decoded
                except (ValueError, _binascii.Error):
                    raw = content

        try:
            info = _parse_inbound_email(raw)
        except Exception as e:
            return jsonify({'error': f'parse failed: {e}'}), 400

        with app.app_context():
            db = get_db()
            rid = _store_email_reply(db, info, verified)
        return jsonify({'message': 'stored' if rid else 'duplicate', 'id': rid})


    @app.route('/api/email/replies', methods=['GET'])
    @login_required
    def email_replies_api():
        """List inbound replies with the same role scope as outbound records."""
        db = get_db()
        user = g.user
        page, per_page, offset = pagination_params(20, 200)
        search = request.args.get('search', '').strip()
        unread_only = request.args.get('unread_only', request.args.get('unread', '')) == '1'
        where, params = _email_scope_where(user, 'x')
        if search:
            where += (" AND (x.sender_email LIKE ? OR x.sender_name LIKE ? "
                      "OR x.subject LIKE ? OR x.body LIKE ?)")
            params += [f'%{search}%'] * 4
        if unread_only:
            where += " AND x.is_read = ?"
            params.append(False)
        total = db.execute(
            f"SELECT COUNT(*) AS total FROM email_replies x WHERE {where}",
            params).fetchone()['total']
        cwhere, cp = _scope_where('ct', user['id'], user['role'])
        ewhere, ep = _email_scope_where(user, 'er')
        rows = db.execute(
            "SELECT x.*, ct.id AS visible_contact_id, er.id AS visible_original_id, er.subject AS original_subject, er.sent_at AS original_sent_at, "
            "er.created_at AS original_created_at, er.from_email AS original_from_email, "
            "er.app_name AS original_app_name, uu.username AS sent_by_username, "
            "ct.name AS contact_name, ct.phone AS contact_phone, ct.email AS contact_email, "
            "ct.app_name AS contact_app "
            "FROM email_replies x "
            f"LEFT JOIN email_records er ON er.id = x.original_record_id AND {ewhere} "
            "LEFT JOIN users uu ON uu.id = er.created_by "
            f"LEFT JOIN contacts ct ON ct.id = x.contact_id AND {cwhere} "
            f"WHERE {where} ORDER BY x.id DESC LIMIT ? OFFSET ?",
            ep + cp + params + [per_page, offset]).fetchall()
        unread = db.execute(
            "SELECT COUNT(*) AS n FROM email_replies x WHERE " + where + " AND x.is_read = ?",
            params + [False]).fetchone()['n']
        # Auto-resolve a matching contact by sender email for replies not explicitly
        # linked (so every reply surfaces its contact without manual action). Prefer a
        # contact whose app matches the original outbound app, else the lowest id.
        rows = [dict(r) for r in rows]
        for r in rows:
            r['contact_id'] = r.pop('visible_contact_id')
            r['original_record_id'] = r.pop('visible_original_id')
        missing_ids = [r['id'] for r in rows if not r['contact_id'] and r['sender_email']]
        resolved = {}
        if missing_ids:
            emails = sorted({(r['sender_email'] or '').strip().lower() for r in rows if not r['contact_id'] and r['sender_email']})
            if emails:
                ph = ','.join('?' * len(emails))
                cands = db.execute(
                    f"SELECT id, name, phone, email, app_name FROM contacts ct "
                    f"WHERE {cwhere} AND LOWER(TRIM(email)) IN ({ph}) ORDER BY id", cp + emails).fetchall()
                by_email = {}
                for c in cands:
                    by_email.setdefault((c['email'] or '').strip().lower(), []).append(c)
                for r in rows:
                    if r['contact_id'] or not r['sender_email']:
                        continue
                    eml = r['sender_email'].strip().lower()
                    pool = by_email.get(eml) or []
                    if not pool:
                        continue
                    pick = pool[0]
                    for c in pool:
                        if r.get('original_app_name') and (c['app_name'] or '') == r['original_app_name']:
                            pick = c
                            break
                    resolved[r['id']] = pick
        out = []
        for r in rows:
            pc = resolved.get(r['id'])
            if pc:
                r['contact_id'] = pc['id']
                r['contact_name'] = pc['name']
                r['contact_phone'] = pc['phone']
                r['contact_email'] = pc['email']
                r['contact_app'] = pc['app_name']
            d = _row_with_dates(r, ('created_at', 'original_sent_at', 'original_created_at'))
            d['received_at'] = d.get('created_at')
            d['body_text'] = d.get('body')
            d['from_name'] = d.get('sender_name') or ''
            out.append(d)
        return jsonify({
            'replies': out, 'total': total, 'unread': unread, 'page': page,
            'per_page': per_page, 'total_pages': (total + per_page - 1) // per_page,
        })


    @app.route('/api/email/replies/<int:reply_id>/read', methods=['POST'])
    @login_required
    def email_reply_mark_read(reply_id):
        """Mark a reply read/unread, enforcing the same role scope."""
        db = get_db()
        user = g.user
        row = db.execute("SELECT * FROM email_replies WHERE id=?", (reply_id,)).fetchone()
        if not row:
            return jsonify({'error': 'Respuesta no encontrada'}), 404
        where, params = _email_scope_where(user, 'x')
        allowed = db.execute(
            f"SELECT 1 AS ok FROM email_replies x WHERE x.id=? AND {where}",
            [reply_id] + params).fetchone()
        if not allowed:
            return jsonify({'error': 'No autorizado'}), 403
        body = json_body()
        new_val = bool(body.get('read', True))
        db.execute("UPDATE email_replies SET is_read=? WHERE id=?", (new_val, reply_id))
        db.commit()
        return jsonify({'message': 'ok', 'is_read': new_val})


    @app.route('/api/email/replies/<int:reply_id>/contacts', methods=['GET'])
    @login_required
    def email_reply_contact_candidates(reply_id):
        """Search visible contacts to manually associate with a reply.

    Without ?q= it returns contacts whose email exactly matches the reply
    sender (the auto-match candidates). With q= it searches name/phone/email.
    """
        db = get_db()
        row, err = _reply_visible_or_404(db, g.user, reply_id)
        if err:
            return err
        q = request.args.get('q', '').strip()
        where, params = _contact_visible_where("c")
        if q:
            where += " AND (c.name LIKE ? OR c.phone LIKE ? OR c.email LIKE ?)"
            params += [f'%{q}%'] * 3
        else:
            sender = (row['sender_email'] or '').strip().lower()
            where += " AND c.email<>'' AND LOWER(c.email)=?"
            params.append(sender)
        cands = db.execute(
            "SELECT c.id, c.name, c.phone, c.email, c.app_name "
            "FROM contacts c WHERE " + where + " ORDER BY c.id DESC LIMIT 50",
            params).fetchall()
        return jsonify({'contacts': [dict(c) for c in cands]})


    @app.route('/api/email/replies/<int:reply_id>/contact', methods=['POST', 'DELETE'])
    @login_required
    def email_reply_link_contact(reply_id):
        """Link (POST body {contact_id}) or unlink (DELETE) the reply's contact."""
        db = get_db()
        row, err = _reply_visible_or_404(db, g.user, reply_id)
        if err:
            return err
        if request.method == 'DELETE':
            db.execute("UPDATE email_replies SET contact_id=NULL WHERE id=?", (reply_id,))
            db.commit()
            return jsonify({'message': 'ok', 'contact_id': None})
        body = json_body()
        contact_id = body.get('contact_id')
        if contact_id in (None, ''):
            return jsonify({'error': 'contact_id requerido'}), 400
        try:
            contact_id = int(contact_id)
        except (TypeError, ValueError):
            return jsonify({'error': 'contact_id invalido'}), 400
        cwhere, cparams = _contact_visible_where("c")
        contact = db.execute(
            "SELECT c.id, c.name, c.phone, c.email, c.app_name FROM contacts c WHERE c.id=? AND "
            + cwhere, [contact_id] + cparams).fetchone()
        if not contact:
            return jsonify({'error': 'Contacto no encontrado o no autorizado'}), 404
        db.execute("UPDATE email_replies SET contact_id=? WHERE id=?", (contact_id, reply_id))
        db.commit()
        return jsonify({'message': 'ok', 'contact': dict(contact)})


    @app.route('/api/email/replies/<int:reply_id>/panel-contact', methods=['GET'])
    @login_required
    def email_reply_contact_panel(reply_id):
        """Return the full contact card for a reply (auto-resolved by id or by
    sender email), including group name and activity stats — so the SPA can
    render the entire contact block inline (no navigation). Returns
    {contact: {...}} or {contact: null}."""
        db = get_db()
        row, err = _reply_visible_or_404(db, g.user, reply_id)
        if err:
            return err
        row = dict(row)
        # Resolve: use the stored link if present, else auto by sender email.
        cid = row.get('contact_id')
        resolved_by_email = None
        if not cid and row.get('sender_email'):
            eml = row['sender_email'].strip().lower()
            if eml:
                visible, params = _contact_visible_where('c')
                cands = db.execute(
                    "SELECT id, name, phone, email, app_name FROM contacts c "
                    f"WHERE {visible} AND LOWER(TRIM(email))=? ORDER BY id", params + [eml]).fetchall()
                pref = row.get('original_app') or (row.get('original_app_name') or '')
                if cands:
                    pick = cands[0]
                    for c in cands:
                        if pref and (c['app_name'] or '') == pref:
                            pick = c
                            break
                    cid = pick['id']
                    resolved_by_email = pick
        if not cid:
            return jsonify({'contact': None})
        # Fetch the contact with its group.
        cwhere, cparams = _contact_visible_where("c")
        c = db.execute(
            "SELECT c.*, cg.name AS group_name FROM contacts c "
            "LEFT JOIN contact_groups cg ON c.group_id = cg.id "
            "WHERE c.id=? AND " + cwhere, [cid] + cparams).fetchone()
        if not c:
            return jsonify({'contact': None})
        cd = dict(c)
        stats = _contact_stats_map([cd])
        key = _phone_digits_tail(cd.get('phone'))
        s = stats.get(key, {})
        cd['sms_count'] = int(s.get('sms') or 0)
        cd['call_count'] = int(s.get('calls') or 0)
        cd['talk_time'] = int(s.get('talk_time') or 0)
        cd['email_count'] = int(s.get('emails') or 0)
        cd['resolved_by_email'] = bool(resolved_by_email)
        return jsonify({'contact': _row_with_dates(cd, ('created_at', 'next_follow_up_at'))})


    @app.route('/api/email/records', methods=['GET'])
    @login_required
    def email_records_api():
        return _record_list('email')
