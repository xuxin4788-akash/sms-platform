from datetime import datetime, timedelta, timezone
from flask import g, request
from urllib.parse import urlparse
from core.time_utils import VE_TZ
from database import provider_secrets
import os
import time
import uuid
import hashlib
import re
import threading
import requests as http_requests
from types import SimpleNamespace


def install(app, deps):
    COUNTRY_LABELS = deps.COUNTRY_LABELS
    _COUNTRY_CALLING_CODES = deps._COUNTRY_CALLING_CODES
    get_db = deps.get_db
    normalize_country = deps.normalize_country
    normalize_phone = deps.normalize_phone

    VOICE_STATUS_LABELS = {
        'pending': 'Pendiente',
        'initiated': 'Iniciada',
        'ringing': 'Llamando',
        'answered': 'Contestada',
        'completed': 'Completada',
        'failed': 'Fallida',
        'no-answer': 'Sin respuesta',
        'busy': 'Ocupado',
        'canceled': 'Cancelada',
    }


    def _voice_cfg_to_dict(row, cc=''):
        """Convert a raw voice_configs row to the dict shape used everywhere."""
        d = provider_secrets.read_row('voice_configs', row)
        return {
            'id': d.get('id'),
            'name': d.get('name') or '',
            'country': d.get('country') or cc or '',
            'provider': (d.get('provider') or 'simulation').strip().lower(),
            'api_domain': d.get('api_domain') or '',
            'voice_appid': d.get('voice_appid') or '',
            'voice_accesskey': d.get('voice_accesskey') or '',
            'from_number': d.get('from_number') or '',
            'dest_prefix': (d.get('dest_prefix') or '').strip(),
            'voice_scheme': (d.get('voice_scheme') or 'https').strip().lower() or 'https',
            'voice_token': d.get('voice_token') or '',
            'voice_token_expiry': int(d.get('voice_token_expiry') or 0),
            'is_active': bool(d.get('is_active')),
            'updated_at': d.get('updated_at'),
            '_country': d.get('country') or cc or '',
        }


    def get_voice_config(country=None):
        """Return a voice config row as a dict.

        Voice configs are stored one row per country (like sms_api_configs). When
        a country is given (mx/co/pe) the matching row is returned; for an
        unknown/empty country the first active row is used as a generic default.
        Returns None when no row exists.
        """
        db = get_db()
        cc = normalize_country(country)
        row = None
        if cc:
            row = db.execute(
                "SELECT * FROM voice_configs WHERE country = ? ORDER BY id LIMIT 1", (cc,)
            ).fetchone()
        if not row:
            row = db.execute(
                "SELECT * FROM voice_configs WHERE is_active = 1 ORDER BY id LIMIT 1"
            ).fetchone()
        if not row:
            return None
        return _voice_cfg_to_dict(row, cc)


    def _real_infin8linx_rows():
        """All active voice_configs rows that are REAL Infinity integrations
        (provider=infin8linx AND api_domain/appid/accesskey all populated),
        ordered by id. Simulation/placeholder rows never qualify."""
        db = get_db()
        return db.execute(
            "SELECT * FROM voice_configs WHERE is_active = 1 "
            "AND LOWER(TRIM(provider)) = 'infin8linx' "
            "AND TRIM(COALESCE(api_domain, '')) <> '' "
            "AND TRIM(COALESCE(voice_appid, '')) <> '' "
            "AND TRIM(COALESCE(voice_accesskey, '')) <> '' "
            "ORDER BY id"
        ).fetchall()


    def voice_cdr_countries():
        """Countries available for the public CDR / extension-stats pages:
        every active REAL Infinity config, plus a label. Ordered by id so the
        first entry doubles as the default country when the UI has no selection."""
        out = []
        for row in deps._real_infin8linx_rows():
            d = dict(row)
            cc = (d.get('country') or '').strip()
            out.append({
                'country': cc,
                'label': COUNTRY_LABELS.get(cc, cc or ('Global' if not cc else cc.upper())),
                'name': d.get('name') or '',
            })
        return out


    def _voice_cdr_callback_url(country='', path='/api/voice/cdr'):
        """Public per-country provider callback URLs.

        Each Infinity account (one row per country) gets its own callback address
        so the provider can be configured per account; the endpoint reads the
        ?country= query for correlation/validation. ``path`` selects the final CDR
        endpoint (default) or the realtime STATUS endpoint (/api/voice/cdr/status).
        """
        base = os.environ.get('COZE_PROJECT_DOMAIN_DEFAULT', '').strip().rstrip('/')
        if not base:
            try:
                base = request.host_url.rstrip('/')
            except RuntimeError:
                base = ''
        if base and not base.startswith(('http://', 'https://')):
            base = 'https://' + base
        cc = normalize_country(country)
        if cc:
            return '%s%s?country=%s' % (base, path, cc)
        return '%s%s' % (base, path)


    def list_voice_configs():
        """Return all voice config rows (one per country) for the admin UI."""
        db = get_db()
        rows = db.execute("SELECT * FROM voice_configs ORDER BY id").fetchall()
        out = []
        for d in rows:
            d = dict(d)
            out.append({
                'id': d.get('id'),
                'name': d.get('name') or '',
                'country': d.get('country') or '',
                'provider': (d.get('provider') or 'simulation').strip().lower(),
                'api_domain': d.get('api_domain') or '',
                'voice_appid': d.get('voice_appid') or '',
                'from_number': d.get('from_number') or '',
                'dest_prefix': (d.get('dest_prefix') or '').strip(),
                'voice_scheme': (d.get('voice_scheme') or 'https').strip().lower() or 'https',
                'has_accesskey': bool(d.get('voice_accesskey')),
                'is_active': bool(d.get('is_active')),
                'callback_url': _voice_cdr_callback_url(d.get('country') or ''),
                'status_callback_url': _voice_cdr_callback_url(
                    d.get('country') or '', path='/api/voice/cdr/status'),
                'configured': _infinity_ready(_voice_cfg_to_dict(d)),
                'updated_at': d.get('updated_at'),
            })
        return out


    def resolve_voice_config(country=None):
        """Return the voice config to use for a call from an agent of `country`.

        Mirrors the SMS resolution: pick the row for the agent's country; if the
        agent has no country, fall back to the first active config. The returned
        dict already carries the generic keys (api_domain/voice_appid/...) used by
        the infin8linx_* helpers.
        """
        return deps.get_voice_config(country)


    def _infinity_ready(cfg):
        return bool(cfg and cfg.get('is_active') and cfg.get('provider') == 'infin8linx'
                    and all((cfg.get(key) or '').strip()
                            for key in ('api_domain', 'voice_appid', 'voice_accesskey')))


    def is_voice_configured(country=None):
        return _infinity_ready(deps.resolve_voice_config(country))


    # in-memory cache for Infinity auth tokens (one per gunicorn worker, per config row)
    # Keyed by voice_configs.id so each country's token is independent.
    _INFIN_TOKEN_CACHE = {}


    def _token_cache_key(config):
        return 'vcfg:%s' % ((config or {}).get('id') or (config or {}).get('_country') or 'default')


    def _token_db_columns(config):
        """Voice configs store the token directly on the config row."""
        return 'voice_token', 'voice_token_expiry'


    def _voice_api_url(config, scheme=None):
        """Build the Infinity base URL. Honors a detected/stored scheme
        (config['voice_scheme'] = 'http'|'https') so the test connection can
        persist whichever protocol the provider actually answers on.
        """
        raw = ((config or {}).get('api_domain') or '').strip()
        if not raw:
            return ''
        raw = re.sub(r'^https?://', '', raw)
        sch = scheme or (config or {}).get('voice_scheme') or 'https'
        return (sch or 'https').lower() + '://' + raw.rstrip('/')


    def _voice_probe_host(config, appid, accesskey, timeout=10):
        """Try the Infinity Login endpoint over https then http.

        Returns (working_scheme, response_or_none, error_message). Used by the
        connection test to distinguish a wrong protocol (http vs https) from a
        network/firewall block.
        """
        raw = ((config or {}).get('api_domain') or '').strip()
        if not raw:
            return None, None, 'URL de la API vacia'
        host = re.sub(r'^https?://', '', raw).rstrip('/')
        last_err = ''
        for scheme in ('https', 'http'):
            url = scheme + '://' + host
            try:
                resp = http_requests.post(url, data={
                    'service': 'App.Sip_Auth.Login',
                    'appid': appid,
                    'accesskey': accesskey,
                }, timeout=timeout)
                return scheme, resp, ''
            except http_requests.exceptions.ConnectTimeout:
                last_err = 'Tiempo de espera agotado al conectar (%s://%s)' % (scheme, host)
            except http_requests.exceptions.ReadTimeout:
                # Connected but the server did not answer in time; treat as reachable
                return scheme, None, 'El servidor respondio lento (%s://%s)' % (scheme, host)
            except http_requests.exceptions.SSLError as e:
                last_err = 'Error SSL/TLS en %s://%s: %s' % (scheme, host, str(e)[:120])
            except http_requests.exceptions.ConnectionError as e:
                last_err = 'No se pudo conectar a %s://%s: %s' % (scheme, host, str(e)[:120])
            except Exception as e:  # noqa: BLE001
                last_err = '%s en %s://%s' % (type(e).__name__, scheme, host)
        return None, None, (last_err or 'No se pudo conectar al servidor')


    def _parse_infin_login_response(resp):
        """Parse an App.Sip_Auth.Login response. Returns (token, error)."""
        try:
            data = resp.json()
        except Exception:
            return '', 'Respuesta no JSON del servidor (revisar que la URL apunte al API de voz)'
        if resp.status_code >= 300 or int(data.get('ret', 0)) != 200:
            return '', str(data.get('msg') or ('HTTP %s - revisar URL/puerto' % resp.status_code))[:300]
        body = data.get('data') or {}
        if int(body.get('status', 1)) != 0:
            errs = body.get('errors') or {}
            return '', str(body.get('desc') or errs.get('codemsg') or 'No se pudo obtener el token')[:300]
        result = body.get('result') or {}
        token = (result.get('token') or '').strip()
        if not token:
            return '', 'El servidor no devolvio token'
        return token, ''


    def _persist_voice_scheme_and_token(config, scheme, token, expiry):
        _INFIN_TOKEN_CACHE[_token_cache_key(config)] = {'token': token, 'expiry': expiry}
        if not os.getenv('PROVIDER_SECRET_KEY'):
            return  # Legacy read-only mode. Cache new tokens in this process only.
        db = get_db()
        try:
            tok_col, exp_col = _token_db_columns(config)
            db.execute(
                "UPDATE voice_configs SET voice_scheme=?, %s=?, %s=? WHERE id=?" % (tok_col, exp_col),
                (scheme, provider_secrets.seal('voice_configs.voice_token', token), expiry, config.get('id')))
            db.commit()
        except Exception:
            db.rollback()
            app.logger.warning('Voice token persistence unavailable')


    def infin8linx_get_token(config, force=False):
        """Obtain an auth token from Infinity (service App.Sip_Auth.Login).

        Tokens last 12h per docs; we refresh 10 minutes early. The token is also
        persisted on the voice_configs row so multiple workers share it.
        """
        import time as _time
        now = int(time.time())
        cache_key = _token_cache_key(config)
        if not force:
            # Prefer the value freshly read from DB (shared across workers)
            db_token = (config or {}).get('voice_token') or ''
            db_expiry = int((config or {}).get('voice_token_expiry') or 0)
            if db_token and db_expiry - 600 > now:
                return db_token, None
            entry = _INFIN_TOKEN_CACHE.get(cache_key) or {}
            cached = entry.get('token') or ''
            if cached and int(entry.get('expiry') or 0) - 600 > now:
                return cached, None
        api_url = _voice_api_url(config or {})
        appid = (config or {}).get('voice_appid') or ''
        accesskey = (config or {}).get('voice_accesskey') or ''
        if not (api_url and appid and accesskey):
            return '', 'Faltan datos de acceso (URL, AppID o AccessKey)'

        # First attempt with the stored (or default https) scheme.
        t0 = _time.time()
        try:
            app.logger.warning('[voice-token] trying %s (scheme=%s)', api_url, (config or {}).get('voice_scheme'))
            resp = http_requests.post(api_url, data={
                'service': 'App.Sip_Auth.Login',
                'appid': appid,
                'accesskey': accesskey,
            }, timeout=15)
            token, err = _parse_infin_login_response(resp)
            if token:
                app.logger.warning('[voice-token] OK via %s in %.2fs', api_url, _time.time() - t0)
                expiry = now + 12 * 3600
                _persist_voice_scheme_and_token(
                    config, (config or {}).get('voice_scheme') or 'https', token, expiry)
                return token, None
            # Business-level error (bad credentials etc.) — re-probing schemes
            # won't help; surface the provider message.
            if err and not err.startswith('Respuesta no JSON'):
                app.logger.warning('[voice-token] business error via %s: %s', api_url, err[:200])
                return '', err
        except Exception as e:
            msg = str(e)
            app.logger.warning('[voice-token] exception via %s in %.2fs: %s', api_url, _time.time() - t0, msg[:200])
            # If the stored scheme cannot even connect / fails SSL (e.g. config
            # saved as https but the gateway speaks plain http like port 4434),
            # fall through to probing both schemes and persist the one that works.
            if not ('timed out' in msg.lower() or 'NewConnectionError' in msg
                    or 'Failed to establish a new connection' in msg
                    or 'SSLError' in type(e).__name__ or 'wrong version number' in msg.lower()
                    or 'ConnectionError' in type(e).__name__):
                return '', 'Error de conexion: ' + msg[:200]

        # Auto-detect http/https and persist the working scheme (self-healing).
        app.logger.warning('[voice-token] probing both http/https schemes...')
        scheme, resp, err = _voice_probe_host(config or {}, appid, accesskey, timeout=10)
        if not scheme or resp is None:
            app.logger.warning('[voice-token] probe failed: %s', (err or '')[:200])
            return '', err or 'No se pudo conectar con la URL de la API (revisar IP/puerto/firewall)'
        token, perr = _parse_infin_login_response(resp)
        if not token:
            app.logger.warning('[voice-token] parse error after probe: %s', (perr or err or '')[:200])
            return '', perr or err or 'No se pudo obtener el token'
        app.logger.warning('[voice-token] OK via probe scheme=%s in %.2fs', scheme, _time.time() - t0)
        expiry = now + 12 * 3600
        _persist_voice_scheme_and_token(config, scheme, token, expiry)
        return token, None


    def _parse_extension_pool(raw):
        """Parse a comma/whitespace separated extension pool into a clean list."""
        if not raw:
            return []
        parts = re.split(r'[,\s;|/]+', str(raw))
        return [p.strip() for p in parts if p.strip()]


    def infin8linx_pick_extension(config):
        """Pick a random extension from the configured pool.

        voice_extnumber may hold a single extension or a pool separated by
        commas/spaces/semicolons. Returns the chosen extension or '' if empty.
        """
        import random as _random
        pool = _parse_extension_pool((config or {}).get('voice_extnumber'))
        if not pool:
            return ''
        return _random.choice(pool)


    def infin8linx_make_call(phone, config, extnumber=None, forced_ext='', customuuid=''):
        """Send MakeCall command to infin8linx. Returns (ok, call_sid, error_msg, extnumber).

        infin8linx MakeCall triggers a click-to-call between a SIP extension and
        the destination number. It returns only a command-ack (no call id); status
        is later obtained from the CDR/callback interface. We synthesise a local
        reference so the call can be tracked in voice_records.

        Selection order for the extension:
          1. forced_ext: fixed extension of the calling agent (when assigned)
          2. extnumber argument (explicit)
          3. one randomly chosen from the configured pool (voice_extnumber)
        """
        # Resolve the extension FIRST so that, even if the API/token call fails,
        # the record shows which extension would have been used.
        resolved_ext = ''
        if forced_ext and forced_ext.strip():
            resolved_ext = forced_ext.strip()
        elif extnumber:
            resolved_ext = str(extnumber).strip()
        else:
            resolved_ext = infin8linx_pick_extension(config)
        if not resolved_ext:
            return False, '', 'Falta el numero de extension (extnumber)', ''
        token, err = deps.infin8linx_get_token(config)
        if err:
            return False, '', err, resolved_ext
        # Re-read the row so we use the scheme/extension the token call may have
        # just auto-detected and persisted (e.g. plain http on a custom port).
        try:
            db = get_db()
            fresh = db.execute(
                'SELECT * FROM voice_configs WHERE id=?', (config.get('id'),)).fetchone()
            if fresh:
                config = provider_secrets.read_row('voice_configs', fresh)
        except Exception:
            pass
        extnumber = resolved_ext
        # Infinity expects plain digits (no '+', spaces or separators) for both the
        # destination and the caller id. "+52722..." -> "52722...".
        def _digits(value):
            return ''.join(ch for ch in str(value or '') if ch.isdigit())

        dest_digits = _digits(phone)
        if not dest_digits:
            return False, '', f'Numero de destino invalido: {phone}', extnumber
        # Apply the per-country dial plan prefix. Many SIP trunks require a
        # specific international format (e.g. Mexico mobile: 52 1 + 10 digits).
        # dest_prefix is configured per voice config; we strip the config's own
        # country code first so the prefix is not doubled (521 + 52...).
        dest_prefix = _digits((config or {}).get('dest_prefix') or '')
        if dest_prefix:
            cc = _COUNTRY_CALLING_CODES.get((config or {}).get('country') or '', '')
            nat = dest_digits
            if cc and nat.startswith(cc) and len(nat) > len(cc):
                nat = nat[len(cc):]
                # Mexico mobile numbers are sometimes stored as 52 1 + 10 digits;
                # drop a leftover leading '1' so the configured prefix is not doubled.
                if (config or {}).get('country') == 'mx' and nat.startswith('1') and len(nat) > 10:
                    nat = nat[1:]
            dest_digits = dest_prefix + nat
        disnumber = (config or {}).get('from_number') or ''
        dis_digits = _digits(disnumber)
        payload = {
            'service': 'App.Sip_Call.MakeCall',
            'token': token,
            'extnumber': extnumber,
            'destnumber': dest_digits,
        }
        if dis_digits:
            payload['disnumber'] = dis_digits
        cid = str(customuuid or '').strip()
        if cid:
            payload['customuuid'] = cid

        def _post_makecall(scheme):
            url = _voice_api_url({**(config or {}), 'voice_scheme': scheme})
            return http_requests.post(url, data=payload, timeout=20)

        schemes_to_try = []
        stored_scheme = (config or {}).get('voice_scheme') or 'https'
        schemes_to_try.append(stored_scheme)
        for alt in ('http', 'https'):
            if alt not in schemes_to_try:
                schemes_to_try.append(alt)

        last_err = ''
        safe_payload = {k: ('***' if k == 'token' else v) for k, v in payload.items()}
        for idx, scheme in enumerate(schemes_to_try):
            try:
                call_url = _voice_api_url({**(config or {}), 'voice_scheme': scheme})
                app.logger.warning('[voice-makecall] POST %s ext=%s dest=%s scheme=%s payload=%s',
                                call_url, extnumber, dest_digits, scheme, safe_payload)
                resp = _post_makecall(scheme)
                app.logger.warning('[voice-makecall] resp status=%s body=%s',
                                resp.status_code, (resp.text or '')[:800])
                try:
                    data = resp.json()
                except Exception:
                    # Endpoint replied but not JSON — could be wrong scheme/port;
                    # try the alternate scheme before giving up.
                    last_err = 'Respuesta no JSON del servidor (revisar URL/puerto)'
                    continue
                if int(data.get('ret', 0)) != 200:
                    msg = str(data.get('msg') or ('HTTP %s' % resp.status_code))
                    # token expired/invalid -> force refresh once (same scheme)
                    if idx == 0 and ('600' in str(data.get('ret')) or 'token' in msg.lower()):
                        token2, err2 = deps.infin8linx_get_token(config, force=True)
                        if token2 and not err2:
                            payload['token'] = token2
                            resp = _post_makecall(scheme)
                            app.logger.warning('[voice-makecall] retry resp status=%s body=%s',
                                            resp.status_code, (resp.text or '')[:800])
                            data = resp.json()
                            if int(data.get('ret', 0)) == 200:
                                body = data.get('data') or {}
                                if int(body.get('status', 1)) == 0:
                                    ref = 'INF' + hashlib.sha1((phone + str(time.time())).encode()).hexdigest()[:16].upper()
                                    app.logger.warning('[voice-makecall] success(ext retry) ref=%s ext=%s', ref, extnumber)
                                    return True, ref, '', extnumber
                                return False, '', str(body.get('desc') or 'Error al iniciar llamada')[:300], extnumber
                    return False, '', msg[:300], extnumber
                body = data.get('data') or {}
                if int(body.get('status', 1)) != 0:
                    errs = body.get('errors') or {}
                    return False, '', str(body.get('desc') or errs.get('codemsg') or 'Error al iniciar llamada')[:300], extnumber
                # Persist the scheme that worked for future calls.
                if scheme != stored_scheme:
                    try:
                        db = get_db()
                        db.execute("UPDATE voice_configs SET voice_scheme=? WHERE id=?",
                                   (scheme, config.get('id')))
                        db.commit()
                    except Exception:
                        pass
                ref = 'INF' + hashlib.sha1((phone + str(time.time())).encode()).hexdigest()[:16].upper()
                app.logger.warning('[voice-makecall] success ref=%s ext=%s dest=%s', ref, extnumber, dest_digits)
                return True, ref, '', extnumber
            except Exception as e:
                msg = str(e)
                if 'NewConnectionError' in msg or 'Failed to establish a new connection' in msg:
                    last_err = 'No se pudo conectar con la URL de la API (%s) (revisar IP/puerto)' % scheme
                elif 'timed out' in msg.lower():
                    last_err = 'Tiempo de espera agotado al conectar por %s' % scheme
                elif 'wrong version number' in msg.lower() or 'SSLError' in type(e).__name__:
                    last_err = 'El puerto habla HTTP plano, no HTTPS (%s)' % scheme
                else:
                    last_err = 'Error de conexion (%s): %s' % (scheme, msg[:160])
                app.logger.warning('[voice-makecall] %s ext=%s: %s', scheme, extnumber, last_err)
                continue
        return False, '', last_err or 'No se pudo conectar con la URL de la API', extnumber


    # Candidate key names for the Infinity GetBill response. The provider has
    # shipped at least one response shape with a different key than `bills`, so we
    # probe several common spellings and fall back to the first non-empty list.
    _CDR_LIST_KEYS = ('bills', 'bill', 'rows', 'row', 'list', 'records',
                      'record', 'items', 'cdr', 'data', 'calls')


    _CDR_TOTAL_KEYS = ('totalitems', 'total', 'totalCount', 'count',
                       'rowsNumber', 'recordCount', 'allCount', 'num')


    def _parse_cdr_result(body, logger=None):
        """Robustly extract (bills, totalitems, error) from a GetBill `data` body.

        Accepts several plausible Infinity response shapes:
          - {'status':0, 'result': {'bills': [...], 'totalitems': N}}
          - {'status':0, 'result': {'bill': [...], 'total': N}}
          - {'status':0, 'result': [...]}                 (result IS the list)
          - {'status':0, 'bills': [...], 'totalitems': N}  (flattened body)
          - {'status':0, 'result': {'rows': [...], ...}, 'total': N}
        When status != 0 an error describing the failure is returned. When the
        body looks successful but no list/total could be located, the available
        keys are logged (and surfaced via the returned error) so the provider's
        real schema is the next diagnosis step, never a silent empty page.
        """
        if not isinstance(body, dict):
            # `data` itself may be the records array
            if isinstance(body, list):
                return [b for b in body if isinstance(b, dict) and b], len(body), ''
            return [], 0, 'La respuesta no contiene un resultado valido'
        try:
            status = int(body.get('status', 1) if isinstance(body, dict) else 1)
        except (TypeError, ValueError):
            status = 1
        if status != 0:
            errs = body.get('errors') or {}
            return [], 0, str(body.get('desc') or (errs.get('codemsg') if isinstance(errs, dict) else None)
                              or 'Error al consultar registros')[:300]
        result = body.get('result')
        total = 0
        bills = []
        list_key_found = False

        if isinstance(result, list):
            # result IS the records array
            bills = result
            list_key_found = True
            total = len(result)
            for k in _CDR_TOTAL_KEYS:
                if k in body:
                    try:
                        total = max(total, int(body.get(k)))
                    except (TypeError, ValueError):
                        continue
        elif isinstance(result, dict):
            for k in _CDR_LIST_KEYS:
                v = result.get(k)
                if isinstance(v, list):
                    bills = v
                    list_key_found = True
                    break
            for k in _CDR_TOTAL_KEYS:
                if k in result:
                    try:
                        total = max(total, int(result.get(k)))
                    except (TypeError, ValueError):
                        continue
            # also honour a body-level total (some providers flatten it)
            for k in _CDR_TOTAL_KEYS:
                if k in body:
                    try:
                        total = max(total, int(body.get(k)))
                    except (TypeError, ValueError):
                        continue
        else:
            # no `result` wrapper at all: maybe body itself holds the list
            for k in _CDR_LIST_KEYS:
                v = body.get(k)
                if isinstance(v, list):
                    bills = v
                    list_key_found = True
                    break
            for k in _CDR_TOTAL_KEYS:
                if k in body:
                    try:
                        total = max(total, int(body.get(k)))
                    except (TypeError, ValueError):
                        continue
        bills = [b for b in bills if isinstance(b, dict) and b] if bills else []
        if not list_key_found:
            # Provider answered OK (status=0) but none of our candidate keys held
            # a list — log the real schema so the next fix is precise.
            if logger is not None:
                keys = {}
                if isinstance(body, dict):
                    keys['body_keys'] = sorted(k for k in body.keys()
                                               if not k.lower().endswith(('token', 'key', 'secret', 'pwd', 'password')))
                    keys['result_type'] = type(result).__name__ if result is not None else 'none'
                    keys['result_keys'] = sorted(k for k in result.keys()) if isinstance(result, dict) else []
                logger.warning('[voice-getbill] respuesta status=0 sin lista de registros; esquema=%s', keys)
            return [], 0, ('La API respondio OK pero no se encontro la lista de registros '
                           '(esquema inesperado: %s) — revisar app.log'
                           % (keys.get('result_keys') or keys.get('body_keys')))
        return bills, total, ''


    def infin8linx_get_records(config, starttime, endtime, page=1, perpage=50,
                               syncflag=1, direction=3, callmethod=3,
                               extnumber='', destnumber='', customuuid=''):
        """Pull call records (CDR) from Infinity (service App.Sip_Cdr.GetBill).

        Per the Infinity voice API docs:
          - starttime/endtime: 'yyyy-mm-dd hh:mm:ss' (both required)
          - syncflag: 1=unfetched, 2=fetched, 3=all
          - direction: 1=inbound, 2=outbound, 3=all
          - callmethod: 0=any, 1=ext-to-ext, 2=manual, 3=API, 4=double-call,
                        5=predictive, 6=IVR/group
          - extnumber/destnumber/customuuid filter when given (empty = all)

        Returns (bills, totalitems, error): bills is a list of raw record dicts,
        totalitems int, error '' on success. Mirrors infin8linx_make_call error/
        scheme/token-refresh handling (12h token, http/https self-heal, ret 600).
        """
        token, terr = deps.infin8linx_get_token(config)
        if terr:
            return [], 0, terr
        try:
            db = get_db()
            fresh = db.execute(
                'SELECT * FROM voice_configs WHERE id=?', (config.get('id'),)).fetchone()
            if fresh:
                config = provider_secrets.read_row('voice_configs', fresh)
        except Exception:
            pass

        def _fmt(ts):
            s = str(ts or '').strip()
            return s[:19] if s else ''

        try:
            itpp = int(perpage or 50)
        except (TypeError, ValueError):
            itpp = 50
        itpp = min(max(itpp, 1), 1000)  # docs: min 1, max 1000
        try:
            curr = int(page or 1)
        except (TypeError, ValueError):
            curr = 1
        payload = {
            'service': 'App.Sip_Cdr.GetBill',
            'token': token,
            'starttime': _fmt(starttime),
            'endtime': _fmt(endtime),
            'syncflag': int(syncflag or 1),
            'direction': int(direction or 3),
            'callmethod': int(3 if callmethod in (None, '') else callmethod),  # 0 includes manual calls
            'currentpage': curr,
            'itemsperpage': itpp,
            'extnumber': str(extnumber or ''),
            'destnumber': str(destnumber or ''),
            'userid': '',
            'memberid': '',
        }
        cu = str(customuuid or '').strip()
        if cu:
            payload['customuuid'] = cu

        def _post(scheme):
            url = _voice_api_url({**(config or {}), 'voice_scheme': scheme})
            return http_requests.post(url, data=payload, timeout=20)

        schemes = [(config or {}).get('voice_scheme') or 'https']
        for alt in ('http', 'https'):
            if alt not in schemes:
                schemes.append(alt)

        def _ok_result(data):
            body = data.get('data') if isinstance(data, dict) else {}
            return _parse_cdr_result(body, logger=app.logger)

        def _persist_scheme(scheme):
            # Remember which protocol actually worked so subsequent calls (CDR
            # pages, token refresh) start from the right scheme instead of
            # guessing https first (many VoIP gateways speak plain http on 443x).
            try:
                db2 = get_db()
                db2.execute("UPDATE voice_configs SET voice_scheme=? WHERE id=?",
                            (scheme, (config or {}).get('id')))
                db2.commit()
                _INFIN_TOKEN_CACHE[_token_cache_key(config)] = dict(
                    _INFIN_TOKEN_CACHE.get(_token_cache_key(config)) or {},
                    scheme=scheme)
            except Exception:
                pass

        last_err = ''
        attempts = []
        for idx, scheme in enumerate(schemes):
            try:
                resp = _post(scheme)
                app.logger.warning('[voice-getbill] resp status=%s size=%s scheme=%s',
                                resp.status_code, len((resp.content or b'')), scheme)
                attempts.append('%s:%s' % (scheme, resp.status_code))
                try:
                    data = resp.json()
                except Exception:
                    last_err = 'Respuesta no JSON en %s://%s (revisar URL/puerto)' % (
                        scheme, re.sub(r'^https?://', '', str((config or {}).get('api_domain') or '')))
                    continue
                if int(data.get('ret', 0)) != 200:
                    msg = str(data.get('msg') or ('HTTP %s' % resp.status_code))
                    # Token expired/invalid -> force refresh once (same scheme).
                    if idx == 0 and ('600' in str(data.get('ret')) or 'token' in msg.lower()):
                        token2, err2 = deps.infin8linx_get_token(config, force=True)
                        if token2 and not err2:
                            payload['token'] = token2
                            resp = _post(scheme)
                            try:
                                data = resp.json()
                            except Exception:
                                last_err = 'Respuesta no JSON (reintento con token nuevo)'
                                continue
                            if int(data.get('ret', 0)) == 200:
                                _persist_scheme(scheme)
                                return _ok_result(data)
                    return [], 0, msg[:300]
                _persist_scheme(scheme)
                return _ok_result(data)
            except Exception as e:
                msg = str(e)
                if 'NewConnectionError' in msg or 'Failed to establish a new connection' in msg:
                    last_err = 'No se pudo conectar con la URL de la API (%s)' % scheme
                elif 'timed out' in msg.lower():
                    last_err = 'Tiempo de espera agotado al consultar registros por %s' % scheme
                elif 'wrong version number' in msg.lower() or 'SSLError' in type(e).__name__:
                    last_err = 'El puerto habla HTTP plano, no HTTPS (%s)' % scheme
                else:
                    last_err = 'Error de conexion (%s): %s' % (scheme, msg[:160])
                attempts.append('%s:ERR:%s' % (scheme, type(e).__name__))
                continue
        diag = '; '.join(attempts) if attempts else 'sin intentos'
        return [], 0, (last_err or 'No se pudo consultar los registros') + ' [intentos: %s]' % diag


    _VOICE_CDR_DIR_LABEL = {'1': '呼入', '2': '呼出'}


    _VOICE_CDR_HANGUP_LABEL = {'10040': '主叫挂机', '10041': '被叫挂机'}


    _VOICE_CDR_METHOD_LABEL = {'0': '任意', '1': '内部分机', '2': '手拨',
                               '3': 'API呼叫', '4': '双呼', '5': '预测外呼', '6': 'IVR/群呼'}


    _VOICE_CDR_MAX_ROWS = 50000


    # In-process short cache for identical GetBill walks (same country domain +
    # window + extension within TTL). The three CDR pages (table / extension stats
    # / extension summary) frequently re-request the same span, and each walk can
    # re-pull thousands of rows. A callback (/api/voice/cdr POST) invalidates the
    # matching country's cache.
    _voice_cdr_cache = {}


    _voice_cdr_cache_lock = threading.Lock()


    VOICE_CDR_CACHE_TTL = 30  # seconds; hit TTL kept short so refreshes stay fresh


    # Bound the in-process cache by BOTH entry count and total raw-row count:
    # VOICE_CDR_CACHE_MAX limits distinct (country, window, ext) keys, while
    # VOICE_CDR_CACHE_ROWS_MAX caps aggregate memory (64 entries × 50k rows would
    # otherwise reach 3.2M bills in-process). Extra-large walks are never cached at
    # all (VOICE_CDR_CACHE_SKIP_ROWS) so a single huge window cannot monopolise the
    # cap. Production can swap in Redis for cross-worker consistency.
    VOICE_CDR_CACHE_MAX = 64


    VOICE_CDR_CACHE_ROWS_MAX = 200000      # aggregate raw-bill rows across entries


    VOICE_CDR_CACHE_SKIP_ROWS = 20000      # single walk bigger than this → no cache





    def _voice_cache_total_rows():
        return sum(len(v['bills']) for v in _voice_cdr_cache.values())


    def _voice_cache_set(cache_key, now, bills, total, truncated):
        """Insert a cache entry under BOTH capacity caps with thread safety.
        Evicts expired entries opportunistically (once per 10s), then drops the
        oldest when the entry-count cap is hit and the row-count cap when the new
        aggregate would exceed VOICE_CDR_CACHE_ROWS_MAX."""
        bills = list(bills or [])
        # 超大查询结果不入缓存：单次 walk 已有 2 万行时，缓存收益低而内存代价高，
        # 直接跳过（页面仍可正常返回，只是下一次同窗口会重新拉取）。
        if len(bills) > VOICE_CDR_CACHE_SKIP_ROWS:
            return
        with _voice_cdr_cache_lock:
            if time.time() - deps.last_gc() >= 10:
                expired = [k for k, v in _voice_cdr_cache.items() if (now - v['ts']) >= VOICE_CDR_CACHE_TTL]
                for k in expired:
                    _voice_cdr_cache.pop(k, None)
                deps.set_last_gc(time.time())
            if len(_voice_cdr_cache) >= VOICE_CDR_CACHE_MAX:
                oldest = min(_voice_cdr_cache.items(), key=lambda kv: kv[1]['ts'])[0]
                _voice_cdr_cache.pop(oldest, None)
            # Row-count cap: evict the largest entry (not just the oldest) so a few
            # fat windows cannot starve the whole cache.
            while _voice_cdr_cache and _voice_cache_total_rows() + len(bills) > deps.cache_rows_max():
                biggest = max(_voice_cdr_cache.items(), key=lambda kv: len(kv[1]['bills']))[0]
                _voice_cdr_cache.pop(biggest, None)
            _voice_cdr_cache[cache_key] = {'ts': now, 'bills': bills, 'total': total, 'truncated': truncated}


    def _voice_cache_get(cache_key, now):
        with _voice_cdr_cache_lock:
            hit = _voice_cdr_cache.get(cache_key)
            if hit and (now - hit['ts']) < VOICE_CDR_CACHE_TTL:
                return hit
        return None


    def _voice_invalidate_cdr_cache(country=None):
        """Drop cached GetBill walks for a country (or all when country is None).
        Called by the CDR callback so a pushed record surfaces immediately."""
        with _voice_cdr_cache_lock:
            if country is None:
                _voice_cdr_cache.clear()
                return
            cc = normalize_country(country)
            if not cc or not hasattr(cc, 'lower'):
                _voice_cdr_cache.clear()
                return
            cc = cc.lower()
            for k in [k for k in _voice_cdr_cache if k[0] == cc]:
                _voice_cdr_cache.pop(k, None)


    def _infinity_walk_records(config, start, end, extnumber='', force_refresh=False):
        """Pull every CDR bill in the [start, end] window from Infinity by paging
        through App.Sip_Cdr.GetBill until totalitems is covered.
        Returns (bills, error, meta): bills is the flat list of raw record dicts,
        meta carries {'total': provider_total_items, 'fetched': len(bills),
        'truncated': bool, 'cached': bool} so callers can surface truncation.
        force_refresh=True skips the cache read (manual refresh buttons) but still
        updates the cache so the fresh walk serves subsequent requests."""
        cfg_key = (config or {}).get('api_domain') or (config or {}).get('domain') or (config or {}).get('name') or 'default'
        cache_key = (normalize_country((config or {}).get('country')), str(cfg_key), start, end, extnumber)
        now = time.time()
        if not force_refresh:
            hit = _voice_cache_get(cache_key, now)
            if hit is not None:
                return hit['bills'], '', {'total': hit['total'], 'fetched': len(hit['bills']),
                                          'truncated': hit['truncated'], 'cached': True}
        bills, total, err = deps.infin8linx_get_records(
            config, start, end, page=1, perpage=1000, syncflag=3,
            direction=3, callmethod=0, extnumber=extnumber)
        if err:
            return [], err, {}
        if not bills or total <= 0:
            # provider_total>0 但首个分页为空（运营商异常返回）→ 数据不完整，必须
            # 标记 truncated=true（P1-01：此前固定写 False，2/0 场景被误判为完整）。
            provider_total = int(total or 0)
            fetched = len(bills or [])
            truncated = bool(provider_total > 0 and fetched < provider_total)
            meta = {'total': provider_total, 'fetched': fetched, 'truncated': truncated, 'cached': False}
            _voice_cache_set(cache_key, now, bills or [], provider_total, truncated)
            return bills or [], '', meta
        items = list(bills or [])
        page = 1
        # Walk until the provider's totalitems is covered, bounded by the system
        # cap. The cap must never be the loop *target*: the old
        # `while len(items) < min(total, MAX)` exited at exactly 50,000 rows for a
        # 50,001-total walk with truncated=False (boundary bug), and a
        # `len(items) >= MAX: truncated=True` break wrongly flagged
        # truncated=True when total == MAX exactly (50,000 rows are complete, not
        # truncated). Loop condition keeps MAX as a hard stop; the unified flag
        # below derives truncation solely from fetched < provider_total.
        while len(items) < total and len(items) < _VOICE_CDR_MAX_ROWS:
            page += 1
            more, _, e2 = deps.infin8linx_get_records(
                config, start, end, page=page, perpage=1000, syncflag=3,
                direction=3, callmethod=0, extnumber=extnumber)
            if e2:
                return items, e2, {}
            if not more:
                break
            items.extend(more)
        provider_total = int(total or 0)
        fetched = len(items)
        # Unified truncation flag covering BOTH cases (boundary-correct):
        # 1) provider's total exceeds the system cap (fetched capped at MAX),
        # 2) paging ended early (operator stopped returning rows) so fetched < total.
        # 49,999/50,000 total → false; 50,001/100,000 or early-empty page → true.
        truncated = (provider_total > 0 and fetched < provider_total)
        meta = {'total': provider_total, 'fetched': fetched, 'truncated': truncated, 'cached': False}
        _voice_cache_set(cache_key, now, items, provider_total, truncated)
        return items, '', meta


    def _voice_cdr_csv(filename, headers, rows, meta=None):
        import io as _io
        import csv as _csv
        from flask import Response as _FlaskResponse
        buf = _io.StringIO()
        buf.write('\ufeff')
        writer = _csv.writer(buf)
        writer.writerow(headers)
        for r in rows:
            cells = ['' if v is None else str(v) for v in r]
            if getattr(g,'agent_members',None):
                cells = ["'"+v if v.lstrip().startswith(('=','+','-','@')) else v for v in cells]
            writer.writerow(cells)
        resp = _FlaskResponse(buf.getvalue(), mimetype='text/csv; charset=utf-8')
        meta = meta or {}
        if meta.get('partial'):
            resp.headers['X-Archive-Until'] = meta['until']
            filename = filename.removesuffix('.csv') + '_PARCIAL_' + meta['until'].translate(str.maketrans(' ', '_', ':-'))
        if meta.get('truncated'):
            # Never hand out a truncated export as if it were the full report:
            # mark the file name and expose the actual totals in headers.
            base, dot, ext = filename.rpartition('.')
            filename = '%s_INCOMPLETO_%s' % (base, ('%s_%s' % (meta.get('fetched', 0), meta.get('total', 0))) if meta.get('total') else 'TRUNCADO')
            resp.headers['X-Export-Truncated'] = '1'
            resp.headers['X-Provider-Total'] = str(meta.get('total', 0))
            resp.headers['X-Exported-Rows'] = str(meta.get('fetched', len(rows)))
        resp.headers['Content-Disposition'] = 'attachment; filename="%s.csv"' % filename
        resp.headers['X-Total-Rows'] = str(len(rows))
        return resp


    def _voice_server_tz_hours():
        """Infinity server timezone offset (hours east of UTC). The provider box
        is conventionally China-hosted (UTC+8, same baseline as the system's
        'carrier' report timezone); override via INFINITY_CDR_TZ_HOURS if a given
        deployment runs the box in another timezone."""
        try:
            return int(os.environ.get('INFINITY_CDR_TZ_HOURS') or 8)
        except (TypeError, ValueError):
            return 8


    def parse_infinity_time(value, tz_hours=None):
        """Parse an Infinity timestamp into an aware UTC datetime.

        Accepted formats (the provider box and callbacks may mix them):
          - naive           '2026-12-14 07:17:23'  -> interpreted as server-local
                                                        (INFINITY_CDR_TZ_HOURS, +8)
          - ISO with 'T'    '2026-12-14T07:17:23'  -> same naive rule
          - explicit offset '2026-12-14 07:17:23+00:00' -> taken literally
          - 'Z' suffix      '2026-12-14T07:17:23Z' -> treated as UTC

        Returns None when the value is empty or cannot be parsed."""
        if not value:
            return None
        s = str(value).strip()
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            # tolerate a trailing 'Z' (fromisoformat rejects it pre-3.11)
            if s.endswith(('Z', 'z')):
                try:
                    dt = datetime.fromisoformat(s[:-1] + '+00:00')
                except ValueError:
                    return None
            else:
                try:
                    dt = datetime.fromisoformat(s[:19])
                except ValueError:
                    return None
        if dt.tzinfo is None:
            if tz_hours is None:
                tz_hours = _voice_server_tz_hours()
            dt = dt.replace(tzinfo=timezone(timedelta(hours=int(tz_hours or 0))))
        return dt.astimezone(timezone.utc)


    def _voice_ts_to_ve(ts, tz_hours=None):
        """Convert an Infinity timestamp (naive in the server's +8 offset, or
        explicit tz) to a Venezuela local (America/Caracas, UTC-4) naive string
        'YYYY-MM-DD HH:MM:SS' for display. Returns '' when unparseable."""
        dt = parse_infinity_time(ts, tz_hours)
        if dt is None:
            return ''
        return dt.astimezone(VE_TZ).strftime('%Y-%m-%d %H:%M:%S')


    def _utc_to_ve(ts):
        """Convert a DB-stored naive UTC timestamp to Venezuela local naive string.
        DB timestamps are naive UTC (datetime.utcnow / datetime('now')); legacy
        rows may be empty strings."""
        s = str(ts or '').strip()
        if not s or len(s) < 19:
            return s or ''
        try:
            dt = datetime.strptime(s[:19], '%Y-%m-%d %H:%M:%S')
        except ValueError:
            return s
        return dt.replace(tzinfo=timezone.utc).astimezone(VE_TZ).strftime('%Y-%m-%d %H:%M:%S')


    def _voice_espera_seg(b):
        """等待时长：优先应答时间−呼叫时间；未接通时使用结束时间−呼叫时间。
        Falls back to the provider-supplied `duration` when timestamps are absent."""
        t0 = parse_infinity_time(b.get('starttime'))
        if t0 is not None:
            t1 = parse_infinity_time(b.get('answertime'))
            if t1 is not None:
                return max(0, int((t1 - t0).total_seconds()))
            t2 = parse_infinity_time(b.get('endtime'))
            if t2 is not None:
                return max(0, int((t2 - t0).total_seconds()))
        try:
            return max(0, int(b.get('duration') or 0))
        except (TypeError, ValueError):
            return 0


    def _voice_cdr_window(date_from, date_to):
        """Convert a user-selected [date_from, date_to] (Venezuela calendar days,
        America/Caracas UTC-4) into the exact query window for the Infinity server.

        Infinity interprets starttime/endtime in ITS server-local timezone
        (default +8, override INFINITY_CDR_TZ_HOURS). We translate the full VE
        calendar day [00:00:00, 24:00:00) into server-local timestamps so exactly
        one VE day is fetched — no blind ±1 day widening.

        Both bounds accept 'YYYY-MM-DD' (whole day) or 'YYYY-MM-DD HH:MM:SS'
        (second precision). Records are additionally filtered by their Venezuela
        calendar day in `voice_cdr_export` (VE-tz conversion + date string
        compare), so even if the operator timezone setting is off the displayed
        rows stay correct; a wrong INFINITY_CDR_TZ_HOURS only widens/narrows what
        is returned. Returns (start, end) naive strings for App.Sip_Cdr.GetBill."""
        start, end = _voice_ve_bounds(date_from, date_to)
        server_tz = timezone(timedelta(hours=_voice_server_tz_hours()))
        # A bare date means the WHOLE calendar day: _voice_ve_bounds already pushed
        # end to next-midnight, so snap it to the last second (23:59:59). For a
        # second-precision end the bound IS inclusive — keep it exactly.
        end_is_bare_date = len((date_to or '').strip()) == 10
        end_k = (end - timedelta(seconds=1)) if end_is_bare_date else end
        return (
            start.astimezone(server_tz).strftime('%Y-%m-%d %H:%M:%S'),
            end_k.astimezone(server_tz).strftime('%Y-%m-%d %H:%M:%S')
        )


    def _voice_ve_bounds(date_from, date_to):
        """Parse [date_from, date_to] (VE calendar) into aware VE datetimes.
        Accepts 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM:SS' / 'YYYY-MM-DDTHH:MM[:SS]'
        (seconds optional, matches browser <input type=datetime-local>). For a bare
        date the range covers the whole calendar day. Returns (start_aware,
        end_exclusive); raises ValueError on unparseable input."""
        def _parse(v, is_start):
            s = (v or '').strip()
            if len(s) == 10:
                dt = datetime.strptime(s, '%Y-%m-%d')
                if is_start:
                    return dt.replace(tzinfo=VE_TZ)
                return dt.replace(tzinfo=VE_TZ) + timedelta(days=1)
            try:
                dt = datetime.fromisoformat(s)  # 兼容 '2026-12-14T00:00'（无秒）/空格分隔/Z/+00:00
            except ValueError:
                return None
            if dt.tzinfo is not None:
                dt = dt.astimezone(VE_TZ)  # 显式时区按字面换算到 VE
            else:
                dt = dt.replace(tzinfo=VE_TZ)
            return dt
        start = _parse(date_from, True)
        end = _parse(date_to, False)
        if start is None or end is None:
            raise ValueError('Formato de fecha/hora invalido')
        return start, end


    def voice_filter_bounds(date_from, date_to):
        """统一记录过滤边界（三个 CDR 接口共用）。

        把 [date_from, date_to]（VE 日历，YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS）转成
        两个 'YYYY-MM-DD HH:MM:SS' 字符串用于逐行比较（含端点）：
        - 裸日期 date_to 视为整日 [00:00:00, 23:59:59]，end 回踩 1 秒，避免
          字符串比较时整日（如 '2026-12-14'）短于完整时间导致当天数据全被过滤；
        - 秒级 date_to 为精确终值，保持含该秒（不做 -1s）；
        - date_to 早于 date_from 时抛 ValueError。
        """
        start, end = _voice_ve_bounds(date_from, date_to)
        # _voice_ve_bounds 对裸日期 end 返回次日 00:00（开区间），回踩 1 秒 → 23:59:59
        if len((date_to or '').strip()) == 10:
            end -= timedelta(seconds=1)
        if end < start:
            raise ValueError('Rango de fechas invalido (date_to >= date_from)')
        return (
            start.strftime('%Y-%m-%d %H:%M:%S'),
            end.strftime('%Y-%m-%d %H:%M:%S')
        )


    def infin8linx_hangup(config, extnumber):
        """Hang up the active call on an Infinity extension.

        Uses App.Sip_Call.HangupCall per the Infinity voice API docs.
        Reuses the cached 12h token and the same https/http auto-detection
        (and persistence) as MakeCall.
        Returns (ok: bool, error_msg: str).
        """
        ext = re.sub(r'[^0-9]', '', str(extnumber or ''))
        if not ext:
            return False, 'No hay extension para colgar'

        token, err = deps.infin8linx_get_token(config)
        if err or not token:
            return False, err or 'No se pudo obtener el token'

        base = _voice_api_url(config)
        stored_scheme = (config.get('voice_scheme') or urlparse(base).scheme or 'https').lower()
        if stored_scheme not in ('https', 'http'):
            stored_scheme = 'https'
        schemes = [stored_scheme] + ([s for s in ('https', 'http') if s != stored_scheme])
        last_err = ''

        def _post(scheme):
            url = base
            if base.startswith('https://') or base.startswith('http://'):
                url = scheme + '://' + base.split('://', 1)[1]
            return http_requests.post(url, data={
                'service': 'App.Sip_Call.HangupCall',
                'token': token,
                'extnumber': ext,
            }, timeout=15)

        for idx, scheme in enumerate(schemes):
            try:
                resp = _post(scheme)
                if resp.status_code != 200:
                    last_err = 'HTTP %s' % resp.status_code
                    continue
                try:
                    data = resp.json()
                except Exception:
                    last_err = 'Respuesta no JSON del servidor (revisar URL/puerto)'
                    continue
                if int(data.get('ret', 0)) != 200:
                    msg = str(data.get('msg') or ('HTTP %s' % resp.status_code))
                    if idx == 0 and ('600' in str(data.get('ret')) or 'token' in msg.lower()):
                        token2, err2 = deps.infin8linx_get_token(config, force=True)
                        if token2 and not err2:
                            resp2 = _post(scheme)
                            try:
                                data2 = resp2.json()
                            except Exception:
                                data2 = {}
                            if int(data2.get('ret', 0)) == 200:
                                body2 = data2.get('data') or {}
                                if int(body2.get('status', 1)) == 0:
                                    return True, ''
                                return False, str(body2.get('desc') or 'No se pudo colgar')[:300]
                    return False, msg[:300]
                body = data.get('data') or {}
                if int(body.get('status', 1)) != 0:
                    return False, str(body.get('desc') or 'No se pudo colgar')[:300]
                if scheme != stored_scheme:
                    try:
                        db = get_db()
                        db.execute("UPDATE voice_configs SET voice_scheme=? WHERE id=?",
                                   (scheme, config.get('id')))
                        db.commit()
                    except Exception:
                        pass
                return True, ''
            except Exception as e:
                msg = str(e)
                if 'NewConnectionError' in msg or 'Failed to establish a new connection' in msg:
                    last_err = 'No se pudo conectar con la URL de la API (%s)' % scheme
                elif 'timed out' in msg.lower():
                    last_err = 'Tiempo de espera agotado al conectar por %s' % scheme
                elif 'wrong version number' in msg.lower() or 'SSLError' in type(e).__name__:
                    last_err = 'El puerto habla HTTP plano, no HTTPS (%s)' % scheme
                else:
                    last_err = 'Error de conexion (%s): %s' % (scheme, msg[:160])
                continue
        return False, last_err or 'No se pudo conectar con la URL de la API'


    def infin8linx_get_record_url(config, record_file):
        """Fetch a short-lived download URL for a call recording.

        Calls App.Sip_Cdr.GetRecodeFile with the filename received in the CDR
        callback. Reuses token caching and http/https auto-detection.
        Returns (url, error_msg).
        """
        fname = str(record_file or '').strip()
        if not fname:
            return '', 'Nombre de grabacion vacio'
        token, err = deps.infin8linx_get_token(config)
        if err or not token:
            return '', err or 'No se pudo obtener el token'
        base = _voice_api_url(config)
        stored_scheme = (config.get('voice_scheme') or urlparse(base).scheme or 'https').lower()
        if stored_scheme not in ('https', 'http'):
            stored_scheme = 'https'
        schemes = [stored_scheme] + [s for s in ('https', 'http') if s != stored_scheme]
        last_err = ''

        def _post(scheme):
            url = scheme + '://' + base.split('://', 1)[1] if '://' in base else base
            return http_requests.post(url, data={
                'service': 'App.Sip_Cdr.GetRecodeFile',
                'token': token,
                'filename': fname,
            }, timeout=15)

        for idx, scheme in enumerate(schemes):
            try:
                resp = _post(scheme)
                if resp.status_code != 200:
                    last_err = 'HTTP %s' % resp.status_code
                    continue
                try:
                    data = resp.json()
                except Exception:
                    last_err = 'Respuesta no JSON del servidor'
                    continue
                if int(data.get('ret', 0)) != 200:
                    msg = str(data.get('msg') or 'Error')
                    if idx == 0 and ('600' in str(data.get('ret')) or 'token' in msg.lower()):
                        token2, err2 = deps.infin8linx_get_token(config, force=True)
                        if token2 and not err2:
                            resp2 = _post(scheme)
                            try:
                                data = resp2.json()
                            except Exception:
                                data = {}
                            if int(data.get('ret', 0)) == 200:
                                result = data.get('data', {}).get('result') or {}
                                down = result.get('downurl') or ''
                                if down:
                                    return down, ''
                    return '', msg[:300]
                result = data.get('data', {}).get('result') or {}
                down = result.get('downurl') or ''
                if not down:
                    return '', 'El proveedor no devolvio URL de grabacion'
                return down, ''
            except Exception as e:
                msg = str(e)
                if 'wrong version number' in msg.lower() or 'SSLError' in type(e).__name__:
                    last_err = 'El puerto habla HTTP plano, no HTTPS (%s)' % scheme
                elif 'timed out' in msg.lower():
                    last_err = 'Tiempo de espera agotado (%s)' % scheme
                else:
                    last_err = 'Error de conexion (%s): %s' % (scheme, msg[:160])
                continue
        return '', last_err or 'No se pudo obtener la grabacion'


    def voice_place_call(phone, config, forced_ext, customuuid=''):
        """Connect the assigned extension to the contact and correlate the CDR by customuuid."""
        normalized = normalize_phone(phone)
        forced_ext = (forced_ext or '').strip()
        if not customuuid:
            customuuid = 'VC' + uuid.uuid4().hex[:24]
        result = {
            'ok': False, 'call_sid': '', 'status': 'failed',
            'error_msg': '', 'price': 0.0, 'duration': 0, 'extnumber': forced_ext,
            'customuuid': customuuid,
        }

        if forced_ext and _infinity_ready(config):
            ok, ref, err, used_ext = deps.infin8linx_make_call(
                normalized, config, forced_ext=forced_ext, customuuid=customuuid)
            if ok:
                result.update(ok=True, call_sid=ref, status='initiated',
                              extnumber=used_ext)
            else:
                result['error_msg'] = err or 'Error al iniciar la llamada'
                result['extnumber'] = used_ext
            return result

        result['error_msg'] = 'Infinity o extension no configurada'
        return result

    return SimpleNamespace(
        VOICE_STATUS_LABELS=VOICE_STATUS_LABELS,
        _voice_cfg_to_dict=_voice_cfg_to_dict,
        get_voice_config=get_voice_config,
        _real_infin8linx_rows=_real_infin8linx_rows,
        voice_cdr_countries=voice_cdr_countries,
        _voice_cdr_callback_url=_voice_cdr_callback_url,
        list_voice_configs=list_voice_configs,
        resolve_voice_config=resolve_voice_config,
        _infinity_ready=_infinity_ready,
        is_voice_configured=is_voice_configured,
        _INFIN_TOKEN_CACHE=_INFIN_TOKEN_CACHE,
        _token_cache_key=_token_cache_key,
        _token_db_columns=_token_db_columns,
        _voice_api_url=_voice_api_url,
        _voice_probe_host=_voice_probe_host,
        _parse_infin_login_response=_parse_infin_login_response,
        _persist_voice_scheme_and_token=_persist_voice_scheme_and_token,
        infin8linx_get_token=infin8linx_get_token,
        _parse_extension_pool=_parse_extension_pool,
        infin8linx_pick_extension=infin8linx_pick_extension,
        infin8linx_make_call=infin8linx_make_call,
        _CDR_LIST_KEYS=_CDR_LIST_KEYS,
        _CDR_TOTAL_KEYS=_CDR_TOTAL_KEYS,
        _parse_cdr_result=_parse_cdr_result,
        infin8linx_get_records=infin8linx_get_records,
        _VOICE_CDR_DIR_LABEL=_VOICE_CDR_DIR_LABEL,
        _VOICE_CDR_HANGUP_LABEL=_VOICE_CDR_HANGUP_LABEL,
        _VOICE_CDR_METHOD_LABEL=_VOICE_CDR_METHOD_LABEL,
        _VOICE_CDR_MAX_ROWS=_VOICE_CDR_MAX_ROWS,
        _voice_cdr_cache=_voice_cdr_cache,
        _voice_cdr_cache_lock=_voice_cdr_cache_lock,
        VOICE_CDR_CACHE_TTL=VOICE_CDR_CACHE_TTL,
        VOICE_CDR_CACHE_MAX=VOICE_CDR_CACHE_MAX,
        VOICE_CDR_CACHE_ROWS_MAX=VOICE_CDR_CACHE_ROWS_MAX,
        VOICE_CDR_CACHE_SKIP_ROWS=VOICE_CDR_CACHE_SKIP_ROWS,
        _voice_cache_total_rows=_voice_cache_total_rows,
        _voice_cache_set=_voice_cache_set,
        _voice_cache_get=_voice_cache_get,
        _voice_invalidate_cdr_cache=_voice_invalidate_cdr_cache,
        _infinity_walk_records=_infinity_walk_records,
        _voice_cdr_csv=_voice_cdr_csv,
        _voice_server_tz_hours=_voice_server_tz_hours,
        parse_infinity_time=parse_infinity_time,
        _voice_ts_to_ve=_voice_ts_to_ve,
        _utc_to_ve=_utc_to_ve,
        _voice_espera_seg=_voice_espera_seg,
        _voice_cdr_window=_voice_cdr_window,
        _voice_ve_bounds=_voice_ve_bounds,
        voice_filter_bounds=voice_filter_bounds,
        infin8linx_hangup=infin8linx_hangup,
        infin8linx_get_record_url=infin8linx_get_record_url,
        voice_place_call=voice_place_call,
    )
