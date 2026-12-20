from datetime import datetime, timedelta
from flask import g, request, jsonify
from core.http_utils import json_body, parse_unit_price
from core.time_utils import ve_day_utc_bounds
from database import provider_secrets
import json
import re
import sms_audit
import sms_numbers
import business_policy
from types import SimpleNamespace


def install(app, deps, dispatch, dr):
    SMS_STATUS_CODES = dispatch.SMS_STATUS_CODES
    _ensure_sms_pricing_table = deps._ensure_sms_pricing_table
    _log_error = deps._log_error
    _poll_sms_receipts = dr._poll_sms_receipts
    _scope_where = deps._scope_where
    _sms_code = dispatch._sms_code
    admin_required = deps.admin_required
    db_error = deps.db_error
    get_db = deps.get_db
    get_sms_api_config = dispatch.get_sms_api_config
    get_team_sms_config = deps.get_team_sms_config
    log_send = deps.log_send
    login_required = deps.login_required
    normalize_sms_text = dispatch.normalize_sms_text
    sms_api_check_charset = deps.sms_api_check_charset
    sms_billing_class = dispatch.sms_billing_class
    sms_billing_segments = dispatch.sms_billing_segments

    # ============================================================
    # Templates API
    # ============================================================

    @app.route('/api/templates', methods=['GET'])
    @login_required
    def list_templates():
        db = get_db()
        search = request.args.get('search', '').strip()
        category = request.args.get('category', '').strip()
        query = "SELECT * FROM templates WHERE 1=1"
        params = []
        if search:
            query += " AND (name LIKE ? OR content LIKE ?)"
            params.extend([f'%{search}%', f'%{search}%'])
        if category:
            query += " AND category = ?"
            params.append(category)
        query += " ORDER BY updated_at DESC, id DESC"
        templates = db.execute(query, params).fetchall()
        return jsonify({'templates': [dict(t) for t in templates]})

    @app.route('/api/templates', methods=['POST'])
    @login_required
    def create_template():
        data = request.get_json()
        name = data.get('name', '').strip()
        content = data.get('content', '').strip()
        category = data.get('category', 'general').strip()
        if not name or not content:
            return jsonify({'error': 'Nombre y contenido son requeridos'}), 400
        db = get_db()
        db.execute(
            "INSERT INTO templates (name, content, category) VALUES (?, ?, ?)",
            (name, content, category)
        )
        db.commit()
        return jsonify({'message': 'Plantilla creada'}), 201

    @app.route('/api/templates/<int:template_id>', methods=['PUT'])
    @login_required
    def update_template(template_id):
        data = request.get_json()
        db = get_db()
        template = db.execute("SELECT * FROM templates WHERE id=?", (template_id,)).fetchone()
        if not template:
            return jsonify({'error': 'Plantilla no encontrada'}), 404
        name = data.get('name', template['name'])
        content = data.get('content', template['content'])
        category = data.get('category', template['category'])
        db.execute(
            "UPDATE templates SET name=?, content=?, category=?, updated_at=datetime('now') WHERE id=?",
            (name, content, category, template_id)
        )
        db.commit()
        return jsonify({'message': 'Plantilla actualizada'})

    @app.route('/api/templates/<int:template_id>', methods=['DELETE'])
    @login_required
    def delete_template(template_id):
        db = get_db()
        template = db.execute("SELECT * FROM templates WHERE id=?", (template_id,)).fetchone()
        if not template:
            return jsonify({'error': 'Plantilla no encontrada'}), 404
        db.execute("DELETE FROM templates WHERE id=?", (template_id,))
        db.commit()
        return jsonify({'message': 'Plantilla eliminada'})


    @app.route('/api/config/sms', methods=['GET'])
    @admin_required
    def get_sms_configs():
        db = get_db()
        configs = db.execute("SELECT * FROM sms_api_configs ORDER BY id").fetchall()
        config_list = []
        for c in configs:
            config_list.append({
                'id': c['id'],
                'name': c['name'] or '',
                'country': c['country'] or '',
                'domain': c['domain'] or '',
                'spid': c['spid'] or '',
                'api_pwd': provider_secrets.reveal('sms_api_configs.api_pwd', c['api_pwd']) or '',
                'sender_name': c['sender_name'] or '',
                'sms_format': c['sms_format'], 'sms_prefix': c['sms_prefix'],
                'ready': sms_audit.ready(dict(c)),
                'unit_price': float(c['unit_price']) if 'unit_price' in c.keys() and c['unit_price'] is not None else 0.0,
                'is_active': bool(c['is_active']),
                'updated_at': c['updated_at']
            })
        return jsonify({'configs': config_list})

    @app.route('/api/config/sms/reconciliation')
    @admin_required
    def sms_carrier_report():
        today = (datetime.utcnow() - timedelta(hours=4)).date().isoformat()
        start = request.args.get('from',today)
        end = request.args.get('to',today)
        try:
            lo, hi = ve_day_utc_bounds(start,end)
            if not lo or not hi or lo >= hi:
                raise ValueError()
        except (ValueError,OverflowError):
            return jsonify(error='Fechas no válidas / 日期无效'),400
        response = jsonify(**sms_audit.report(get_db(),lo,hi), from_day=start,to_day=end)
        response.headers['Cache-Control'] = 'private, no-store'
        return response


    @app.route('/api/config/sms', methods=['POST'])
    @admin_required
    def create_sms_config():
        data = request.get_json()
        db = get_db()
        name = data.get('name', '').strip()
        country = data.get('country', '').strip()
        domain = data.get('domain', '').strip()
        spid = data.get('spid', '').strip()
        api_pwd = provider_secrets.seal('sms_api_configs.api_pwd', data.get('api_pwd', '').strip())
        sender_name = data.get('sender_name', '').strip()
        if not name:
            return jsonify({'error': 'Nombre es requerido'}), 400
        try:
            mode, prefix = sms_numbers.settings(data)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        unit_price, price_err = parse_unit_price(data, 'por SMS')
        if price_err:
            return jsonify({'error': price_err}), 400
        try:
            cursor = db.execute(
                "INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name, unit_price, sms_format, sms_prefix) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, country, domain, spid, api_pwd, sender_name, unit_price, mode, prefix)
            )
            db.commit()
            return jsonify({'message': 'Configuracion creada', 'id': cursor.lastrowid})
        except Exception as e:
            return jsonify({'error': 'Error de configuración', 'error_id': _log_error(e)}), 400

    @app.route('/api/config/sms/<int:config_id>', methods=['PUT'])
    @admin_required
    def update_sms_config(config_id):
        data = request.get_json()
        db = get_db()
        existing = db.execute('SELECT * FROM sms_api_configs WHERE id=?',(config_id,)).fetchone()
        if not existing:
            return jsonify(error='Canal no encontrado'), 404
        is_active = data.get('is_active', existing['is_active'])
        existing = provider_secrets.read_row('sms_api_configs', existing)
        api_pwd = provider_secrets.for_update('sms_api_configs.api_pwd', existing['api_pwd'], data.get('api_pwd'))
        data = {**existing, **data}
        name = data.get('name', '').strip()
        country = data.get('country', '').strip()
        domain = data.get('domain', '').strip()
        spid = data.get('spid', '').strip()
        sender_name = data.get('sender_name', '').strip()
        try:
            mode, prefix = sms_numbers.settings(data)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        unit_price, price_err = parse_unit_price(data, 'por SMS')
        if price_err:
            return jsonify({'error': price_err}), 400
        db.execute(
            "UPDATE sms_api_configs SET name=?, country=?, domain=?, spid=?, api_pwd=?, sender_name=?, unit_price=?, sms_format=?, sms_prefix=?, is_active=?, updated_at=datetime('now') WHERE id=?",
            (name, country, domain, spid, api_pwd, sender_name, unit_price, mode, prefix, 1 if is_active else 0, config_id)
        )
        db.commit()
        return jsonify({'message': 'Configuracion actualizada'})

    @app.route('/api/config/sms/<int:config_id>', methods=['DELETE'])
    @admin_required
    def delete_sms_config(config_id):
        db = get_db()
        db.execute("DELETE FROM sms_api_configs WHERE id=?", (config_id,))
        db.commit()
        return jsonify({'message': 'Configuracion eliminada'})

    @app.route('/api/config/sms/test', methods=['POST'])
    @admin_required
    def test_sms_config():
        data = request.get_json()
        config_id = data.get('config_id')
        db = get_db()
        config = get_sms_api_config(config_id)
        if not sms_audit.ready(config):
            return jsonify({'error': 'Configure el Dominio, SPID y Contrasena API primero'}), 400

        # Test connection by calling charset check with a simple text
        result = sms_api_check_charset("Test", config)
        api_code = _sms_code(result.get('code'))

        if api_code == 0:
            charset_info = result.get('data', {})
            log_send('test_connection', json.dumps({
                    'domain': config['domain'],
                    'spid': config['spid'],
                    'charset': charset_info.get('charset', 'N/A'),
                    'result': 'success'
                }), 'success')
            return jsonify({
                'clock_delta':result.get('clock_delta'),
                'message': f'Conexion exitosa. Codificacion detectada: {charset_info.get("charset", "N/A")}. '
                           f'Longitud por SMS: {charset_info.get("single", "N/A")} caracteres.'
            })
        else:
            error_msg = SMS_STATUS_CODES.get(api_code, result.get('msg', 'Error desconocido'))
            log_send('test_connection', json.dumps({
                    'domain': config['domain'],
                    'spid': config['spid'],
                    'error_code': api_code,
                    'error_msg': error_msg,
                    'result': 'failed'
                }), 'error')
            return jsonify({'error': f'Error de conexion (codigo {api_code}): {error_msg}'}), 400

    # ---------- Configuracion de facturacion ----------


    @app.route('/api/sms/query-status', methods=['POST'])
    @login_required
    def query_sms_status_endpoint():
        data = request.get_json(silent=True)
        ids = data.get('record_ids') if isinstance(data,dict) else None
        if not isinstance(ids,list) or not 1 <= len(ids) <= 500 or any(
                not re.fullmatch(r'[1-9][0-9]{0,9}',str(i)) or int(i)>2147483647 for i in ids):
            return jsonify(error='Seleccione entre 1 y 500 registros'),400
        ids = sorted(set(map(int,ids)))
        db = get_db()
        scope,params = _scope_where('r',g.user['id'],g.user['role'])
        records = db.execute(f"""SELECT r.id,r.api_config_id,r.msgid,r.status
            FROM sms_records r WHERE ({scope}) AND r.id IN ({','.join('?' for _ in ids)})""",
            [*params,*ids]).fetchall()
        if len(records)!=len(ids):
            return jsonify(error='Acceso denegado'),403
        if any(not r['api_config_id'] or not r['msgid'] for r in records):
            return jsonify(error='Falta canal o ID de mensaje / 缺少原通道或消息 ID'),409
        pending = [r for r in records if r['status']=='sent']
        summary = dict(checked=0,delivered=0,failed=0,channels=0,errors=[])
        updates = _poll_sms_receipts(db,pending,summary,manual=True)
        changed = summary['delivered'] + summary['failed']
        if summary['errors'] and not updates:
            return jsonify(error='; '.join(summary['errors'])),502
        return jsonify(message=f'{changed} estado(s) actualizado(s)',updates=updates,**summary)


    @app.route('/api/sms/check-charset', methods=['POST'])
    @login_required
    def check_sms_charset():
        """Check charset and billing info for SMS content."""
        data = request.get_json()
        content = data.get('content', '').strip()
        if not content:
            return jsonify({'error': 'Contenido es requerido'}), 400

        content = normalize_sms_text(content).strip()
        if not content:
            return jsonify(error='Contenido vacío / 内容为空'), 400
        config = get_team_sms_config(g.user['id'])
        if g.user['role'] != 'admin' and not business_policy.channel_enabled(get_db(),g.user,'sms'):
            return jsonify(error='Canal no autorizado'),403
        if not sms_audit.ready(config):
            # Estimate on the normalized text, as in the actual send path.
            normalized = normalize_sms_text(content)
            billing_class = sms_billing_class(normalized)
            char_count = len(normalized)
            parts = sms_billing_segments(normalized)
            if billing_class == 'cjk':
                charset, single, lang = 'UCS2', 70, 'Chino / mixto (70 caracteres)'
            elif billing_class == 'spanish':
                charset, single, lang = 'GSM', 70, 'Espanol con acentos/n (70 caracteres)'
            else:
                charset, single, lang = 'GSM', 160, 'Latin / ingles (160 caracteres)'
            return jsonify({
                'charset': charset,
                'parts': parts,
                'single': single,
                'char_count': char_count,
                'billing_class': billing_class,
                'billing_rule': lang,
                'detail': f'Contenido con {char_count} caracteres. {lang}. Se factura como {parts} SMS.',
                'api_configured': False
            })

        result = sms_api_check_charset(content,config)
        api_code = _sms_code(result.get('code'))
        if api_code == 0:
            data = result.get('data', {})
            normalized = normalize_sms_text(content)
            data['carrier_parts'] = data.get('parts')
            data['parts'] = sms_billing_segments(normalized)
            data['billing_class'] = sms_billing_class(normalized)
            data['char_count'] = len(normalized)
            data['api_configured'] = True
            return jsonify(data)
        else:
            error_msg = SMS_STATUS_CODES.get(api_code, result.get('msg', 'Error'))
            return jsonify({'error': f'Error al verificar codificacion (codigo {api_code}): {error_msg}'}), 400


    @app.route('/api/config/sms/pricing', methods=['GET'])
    @admin_required
    def list_sms_pricing():
        try:
            _ensure_sms_pricing_table()
            db = get_db()
            rows = db.execute(
                "SELECT id, country, country_name, unit_price, is_active, updated_at "
                "FROM sms_billing_prices ORDER BY country"
            ).fetchall()
        except Exception as e:
            return db_error(e)
        configs = []
        for r in rows:
            up = r['updated_at']
            upd = up.strftime('%Y-%m-%d %H:%M:%S') if hasattr(up, 'strftime') else str(up or '')
            configs.append({
                'id': r['id'],
                'country': r['country'],
                'country_name': r['country_name'] or '',
                'unit_price': float(r['unit_price'] or 0),
                'is_active': bool(r['is_active']),
                'updated_at': upd
            })
        return jsonify({'configs': configs})


    @app.route('/api/config/sms/pricing', methods=['POST'])
    @admin_required
    def add_sms_pricing():
        data = json_body()
        country = str(data.get('country') or '').strip().upper()
        country_name = str(data.get('country_name') or '').strip()
        if not country:
            return jsonify({'error': 'Debe seleccionar un pais'}), 400
        unit_price, price_err = parse_unit_price(data)
        if price_err:
            return jsonify({'error': price_err}), 400
        try:
            _ensure_sms_pricing_table()
            db = get_db()
            dup = db.execute(
                "SELECT id FROM sms_billing_prices WHERE UPPER(country)=UPPER(?)",
                (country,)).fetchone()
        except Exception as e:
            return db_error(e)
        if dup:
            return jsonify({'error': 'Ya existe un precio para ese pais'}), 409
        now = datetime.utcnow()
        try:
            db.execute(
                "INSERT INTO sms_billing_prices (country, country_name, unit_price, is_active, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (country, country_name, unit_price, True, now))
            db.commit()
        except Exception as e:
            return db_error(e)
        return jsonify({'message': 'Precio creado'})


    @app.route('/api/config/sms/pricing/<int:pid>', methods=['PUT'])
    @admin_required
    def update_sms_pricing(pid):
        data = json_body()
        try:
            _ensure_sms_pricing_table()
            db = get_db()
            row = db.execute("SELECT id FROM sms_billing_prices WHERE id=?", (pid,)).fetchone()
        except Exception as e:
            return db_error(e)
        if not row:
            return jsonify({'error': 'No encontrado'}), 404
        if 'is_active' in data:
            is_active = 1 if data.get('is_active') else 0
            db.execute("UPDATE sms_billing_prices SET is_active=?, updated_at=? WHERE id=?",
                       (is_active, datetime.utcnow(), pid))
            db.commit()
            return jsonify({'message': 'Estado actualizado'})
        unit_price, price_err = parse_unit_price(data)
        if price_err:
            return jsonify({'error': price_err}), 400
        country = str(data.get('country') or '').strip().upper()
        country_name = str(data.get('country_name') or '').strip()
        db.execute(
            "UPDATE sms_billing_prices SET unit_price=?, country_name=?, updated_at=? WHERE id=?",
            (unit_price, country_name, datetime.utcnow(), pid))
        db.commit()
        return jsonify({'message': 'Precio actualizado'})


    @app.route('/api/config/sms/pricing/<int:pid>', methods=['DELETE'])
    @admin_required
    def delete_sms_pricing(pid):
        try:
            _ensure_sms_pricing_table()
            db = get_db()
            row = db.execute("SELECT id FROM sms_billing_prices WHERE id=?", (pid,)).fetchone()
        except Exception as e:
            return db_error(e)
        if not row:
            return jsonify({'error': 'No encontrado'}), 404
        db.execute("DELETE FROM sms_billing_prices WHERE id=?", (pid,))
        db.commit()
        return jsonify({'message': 'Precio eliminado'})

    return SimpleNamespace(
        list_templates=list_templates,
        create_template=create_template,
        update_template=update_template,
        delete_template=delete_template,
        get_sms_configs=get_sms_configs,
        sms_carrier_report=sms_carrier_report,
        create_sms_config=create_sms_config,
        update_sms_config=update_sms_config,
        delete_sms_config=delete_sms_config,
        test_sms_config=test_sms_config,
        query_sms_status_endpoint=query_sms_status_endpoint,
        check_sms_charset=check_sms_charset,
        list_sms_pricing=list_sms_pricing,
        add_sms_pricing=add_sms_pricing,
        update_sms_pricing=update_sms_pricing,
        delete_sms_pricing=delete_sms_pricing,
    )
