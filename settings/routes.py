from core.http_utils import json_body
from core.http_utils import pagination_params
from flask import Response
from flask import g
from flask import jsonify
from flask import request
from types import SimpleNamespace
import json
import os
import requests as http_requests


def install(app, deps):
    _log_error = deps._log_error
    admin_required = deps.admin_required
    get_db = deps.get_db
    get_global_daily_email_limit = deps.get_global_daily_email_limit
    get_sms_config_for_country = deps.get_sms_config_for_country
    get_sms_unit_price = deps.get_sms_unit_price
    log_send = deps.log_send
    login_required = deps.login_required
    manager_required = deps.manager_required
    set_global_daily_email_limit = deps.set_global_daily_email_limit
    set_sms_unit_price = deps.set_sms_unit_price

    @app.route('/api/settings/billing', methods=['GET'])
    @login_required
    def get_billing_settings():
        """Precio por SMS (configurado por el admin). Cualquier usuario puede leerlo."""
        db = get_db()
        return jsonify({'sms_unit_price': get_sms_unit_price(db)})

    @app.route('/api/settings/billing', methods=['PUT'])
    @admin_required
    def update_billing_settings():
        """El administrador define el coste por SMS enviado (se cobra por intento)."""
        db = get_db()
        data = request.get_json() or {}
        raw = data.get('sms_unit_price')
        try:
            price = float(raw)
        except (TypeError, ValueError):
            return jsonify({'error': 'El precio por SMS debe ser un numero valido'}), 400
        if price < 0:
            return jsonify({'error': 'El precio por SMS no puede ser negativo'}), 400
        price = round(price, 6)
        set_sms_unit_price(price, db)
        log_send('billing_update', json.dumps({'sms_unit_price': price}, ensure_ascii=False), 'success')
        return jsonify({'message': 'Precio por SMS actualizado', 'sms_unit_price': price})


    # ==================== Configuracion de limite diario ====================

    @app.route('/api/config/daily-limit', methods=['GET'])
    @manager_required
    def get_daily_limit():
        # Solo lectura: el lock de fila (lock_user_row) NO va aqui sino en el envío.
        if request.args.get('type') != 'email':
            return jsonify(error='SMS: Usuarios → Permisos → Servicios'), 410
        db = get_db()
        user = g.user
        g_limit = get_global_daily_email_limit(db)
        if user['role'] == 'admin':
            return jsonify({'daily_limit': g_limit, 'global_limit': g_limit})
        else:
            col = 'daily_email_limit'
            row = db.execute(
                "SELECT %s FROM team_config WHERE team_admin_id=?" % col,
                (user['id'],)
            ).fetchone()
            team_limit = int(row[col]) if row and row[col] else 0
            return jsonify({'daily_limit': team_limit, 'global_limit': g_limit})

    @app.route('/api/config/daily-limit', methods=['POST'])
    @manager_required
    def set_daily_limit():
        db = get_db()
        user = g.user
        data = request.get_json()
        if data.get('type') != 'email':
            return jsonify(error='SMS: Usuarios → Permisos → Servicios'), 410
        limit = data.get('limit')

        if limit is None or not isinstance(limit, int) or limit < 0:
            return jsonify({'error': 'Proporcione un valor valido (entero no negativo)'}), 400

        if user['role'] == 'admin':
            set_global_daily_email_limit(db, limit)
            return jsonify({'message': 'Limite global actualizado', 'daily_limit': limit})

        team_admin_id = user['id']
        col = 'daily_email_limit'
        existing = db.execute(
            "SELECT id FROM team_config WHERE team_admin_id=?",
            (team_admin_id,)
        ).fetchone()
        if existing:
            db.execute(
                "UPDATE team_config SET %s=? WHERE team_admin_id=?" % col,
                (limit, team_admin_id)
            )
        else:
            db.execute(
                "INSERT INTO team_config (team_admin_id, %s) VALUES (?, ?)" % col,
                (team_admin_id, limit)
            )
        db.commit()
        return jsonify({'message': 'Limite diario actualizado', 'daily_limit': limit})

    @app.route('/api/config/team-api-config', methods=['GET'])
    @admin_required
    def get_team_api_configs():
        """Get all teams with their daily email limit and the country-derived API.

    Since API config now follows each team admin's country automatically, this
    returns for each team its ADMIN COUNTRY and the SMS config row derived from
    it (if any). No manual api_config_id assignment is exposed.
    """
        db = get_db()
        user_rows = {r['id']: dict(r) for r in db.execute(
            "SELECT id, username, full_name, role, team_creator_id, country FROM users WHERE role<>'staff_member'"
        ).fetchall()}
        teams = db.execute('''
        SELECT tc.id, tc.team_admin_id, tc.daily_email_limit,
               u.username as team_admin_name, u.full_name as team_admin_full_name,
               u.country as admin_country
        FROM team_config tc
        JOIN users u ON tc.team_admin_id = u.id
        WHERE u.role = 'team_admin' AND u.deleted_at IS NULL
        ORDER BY u.username
    ''').fetchall()
        team_list = []
        for t in teams:
            admin_row = user_rows.get(t['team_admin_id']) or {}
            derived = get_sms_config_for_country(admin_row.get('country') or '')
            team_list.append({
                'id': t['id'],
                'team_admin_id': t['team_admin_id'],
                'team_admin_name': t['team_admin_name'],
                'team_admin_full_name': t['team_admin_full_name'] or '',
                'admin_country': (admin_row.get('country') or '').upper() or '',
                'api_config_id': derived['id'] if derived else None,
                'api_config_name': (derived['name'] if derived else 'No configurado'),
                'api_config_country': (derived['country'] or '').upper() if derived else '',
                'configured': derived is not None,
                'daily_email_limit': t['daily_email_limit']
            })
        configs = db.execute("SELECT id, name, country FROM sms_api_configs WHERE is_active=1 ORDER BY name").fetchall()
        config_list = [{'id': c['id'], 'name': c['name'], 'country': c['country']} for c in configs]
        g_email_limit = get_global_daily_email_limit(db)
        return jsonify({
            'teams': team_list,
            'configs': config_list,
            'global_daily_email_limit': g_email_limit
        })

    @app.route('/api/config/team-api-config', methods=['PUT'])
    @admin_required
    def update_team_api_config():
        db = get_db()
        data = request.get_json()
        if 'daily_sms_limit' in data:
            return jsonify(error='SMS: Usuarios → Permisos → Servicios'), 410
        team_admin_id = data.get('team_admin_id')
        daily_email_limit = data.get('daily_email_limit')
        if not team_admin_id or type(daily_email_limit) is not int or daily_email_limit < 0:
            return jsonify(error='Equipo o límite de correo inválido'), 400
        if not db.execute("SELECT id FROM users WHERE id=? AND role='team_admin' AND deleted_at IS NULL",
                          (team_admin_id,)).fetchone():
            return jsonify({'error': 'Equipo no encontrado'}), 404
        existing = db.execute(
            "SELECT id FROM team_config WHERE team_admin_id=?",
            (team_admin_id,)
        ).fetchone()
        if existing:
            db.execute("UPDATE team_config SET daily_email_limit=? WHERE team_admin_id=?",
                       (daily_email_limit, team_admin_id))
        else:
            db.execute("INSERT INTO team_config (team_admin_id, daily_email_limit) VALUES (?, ?)",
                       (team_admin_id, daily_email_limit))
        db.commit()
        return jsonify({'message': 'Configuracion actualizada'})

    @app.route('/api/config/logs', methods=['GET'])
    @admin_required
    def get_send_logs():
        db = get_db()
        page, per_page, offset = pagination_params()
        total = db.execute("SELECT COUNT(*) as count FROM send_logs").fetchone()['count']
        logs = db.execute("SELECT * FROM send_logs ORDER BY created_at DESC LIMIT ? OFFSET ?", (per_page, offset)).fetchall()
        return jsonify({
            'logs': [dict(l) for l in logs],
            'total': total,
            'page': page,
            'per_page': per_page
        })

    # ============================================================
    # ============================================================
    # Query delivery status
    # ============================================================



    # ============================================================
    # AI Assist (ChatGPT via OpenAI-compatible Chat Completions API)
    # ------------------------------------------------------------
    # Flow: the browser opens POST /api/ai/assist and reads an SSE stream.
    # The server relays OpenAI's chat-completions stream tokens 1:1 with a "needle"
    # line terminator so the client can stop mid-stream. The API key is read from
    # OPENAI_API_KEY (never stored, never logged). The model is OPTIONAL on the
    # client request, defaulting to deps.OPENAI_MODEL() or gpt-4o-mini, so payloads stay
    # model-agnostic and work against any OpenAI-compatible endpoint (Azure, proxies).
    # Responses are NOT persisted — this is a stateless review/tooling endpoint.
    # ============================================================

    def ai_config_status():
        """Public-ish status: whether an API key is configured (never leaks the key)."""
        return bool(deps.OPENAI_API_KEY())


    @app.route('/api/ai/status', methods=['GET'])
    @login_required
    def ai_status():
        """Whether the AI endpoint is configured (never exposes the key itself)."""
        return jsonify({
            'configured': bool(deps.OPENAI_API_KEY()),
            'model': deps.OPENAI_MODEL(),
            'base_url_configured': bool(os.environ.get('OPENAI_BASE_URL', '').strip()),
        })


    @app.route('/api/ai/assist', methods=['POST'])
    @login_required
    def ai_assist():
        """Stream answers from ChatGPT (SSE). Body: {model?, prompt, system?}.
    Errors that happen BEFORE streaming start are returned as JSON so the
    client can show them cleanly; once the stream starts it is SSE-only."""
        data = json_body()
        prompt = (data.get('prompt') or '').strip()
        if not deps.OPENAI_API_KEY():
            return jsonify({'error': 'OpenAI no configurado: pide al administrador ' +
                                     'definir OPENAI_API_KEY en el entorno del servidor.'}), 503
        if not prompt:
            return jsonify({'error': 'El prompt es obligatorio'}), 400
        max_chars = 12000
        if len(prompt) > max_chars:
            return jsonify({'error': f'Prompt demasiado largo (maximo {max_chars} caracteres)'}), 400
        system_msg = (data.get('system') or '').strip() or (
            'Eres un asistente senior de desarrollo para una plataforma de SMS/email marketing '
            '(Python Flask + JavaScript SPA). Responde de forma concreta, en espanol salvo que '
            'el usuario pida otro idioma, citando archivo y linea cuando analices codigo.')
        model = (data.get('model') or '').strip() or deps.OPENAI_MODEL()
        # Upstream request body — mirror OpenAI streaming chat completions.
        payload = {
            'model': model,
            'messages': [
                {'role': 'system', 'content': system_msg},
                {'role': 'user', 'content': prompt},
            ],
            'stream': True,
            'temperature': 0.4,
        }
        url = deps.OPENAI_BASE_URL() + '/chat/completions'
        headers = {
            'Authorization': 'Bearer ' + deps.OPENAI_API_KEY(),
            'Content-Type': 'application/json',
        }
        try:
            upstream = http_requests.post(url, json=payload, headers=headers, stream=True, timeout=(10, 180))
        except Exception as e:
            return jsonify({'error': 'No se pudo conectar con OpenAI', 'error_id': _log_error(e)}), 502

        # SSE is defined as UTF-8. requests' iter_lines(decode_unicode=True) below
        # falls back to ISO-8859-1 when the upstream omits a charset on the
        # Content-Type header, which garbles Chinese/Spanish accented text into
        # mojibake. Force the decoder to UTF-8 before reading any body so both the
        # error snippet and the token stream decode correctly.
        upstream.encoding = 'utf-8'

        if upstream.status_code != 200:
            # Drain a bit of the body for the error message (do not log the key).
            snippet = ''
            try:
                snippet = upstream.text[:500]
            except Exception:
                pass
            app.logger.error('ai_assist upstream HTTP %s', upstream.status_code)
            return jsonify({'error': 'OpenAI devolvio HTTP %s: %s' % (upstream.status_code, snippet[:300])}), 502

        def generate():
            try:
                # First line: meta (JSON) so the client knows it may start rendering.
                yield 'event: meta\ndata: {"ok":true,"model":"%s"}\n\n' % model.replace('"', '')
                for raw in upstream.iter_lines(decode_unicode=True):
                    if not raw:
                        continue
                    line = raw.strip()
                    if not line.startswith('data:'):
                        continue
                    data_str = line[len('data:'):].strip()
                    if data_str == '[DONE]':
                        break
                    try:
                        chunk = json.loads(data_str)
                    except Exception:
                        continue
                    choices = chunk.get('choices') or []
                    if not choices:
                        continue
                    delta = choices[0].get('delta') or {}
                    text = delta.get('content') or ''
                    if text:
                        # JSON-encode so any text is safe inside the SSE data frame.
                        yield 'data: ' + json.dumps({'text': text}) + '\n\nNEEDLE\n'
            finally:
                try:
                    upstream.close()
                except Exception:
                    pass

        return Response(generate(), mimetype='text/event-stream', headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
        })

    return SimpleNamespace(
        get_billing_settings=get_billing_settings,
        update_billing_settings=update_billing_settings, get_daily_limit=get_daily_limit,
        set_daily_limit=set_daily_limit, get_team_api_configs=get_team_api_configs,
        update_team_api_config=update_team_api_config, get_send_logs=get_send_logs,
        ai_config_status=ai_config_status, ai_status=ai_status, ai_assist=ai_assist
    )
