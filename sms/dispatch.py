from datetime import datetime, timedelta
from flask import g, request, jsonify
from core.time_utils import _today_range_sql
from database import provider_secrets
import secrets
import time
import json
import hashlib
import re
import unicodedata
import sms_audit
import sms_numbers
import work_watch
import business_policy
import requests as http_requests
from types import SimpleNamespace


def install(app, deps, shortlinks):
    _COUNTRY_CALLING_CODES = deps._COUNTRY_CALLING_CODES
    _contact_scope_for_group = deps._contact_scope_for_group
    _fmt_money = deps._fmt_money
    _job_wait = deps._job_wait
    _log_error = deps._log_error
    get_db = deps.get_db
    get_sms_unit_price = deps.get_sms_unit_price
    lock_user_row = deps.lock_user_row
    log_send = deps.log_send
    login_required = deps.login_required
    normalize_country = deps.normalize_country
    normalize_phone = deps.normalize_phone
    shorten_payment_link = shortlinks.shorten_payment_link

    # Commercial billing rule (reseller/end-customer), independent of the carrier's
    # low-level charset:
    #   * English / Indonesian (Latin, no CJK and not Spanish) -> 160 chars / SMS,
    #     long messages split every 153.
    #   * Chinese (any CJK char) and Spanish                    ->  70 chars / SMS,
    #     long messages split every 67.
    #   * Any Chinese+Latin mixed content is billed at the 70-char (CJK) rate.
    # Billing language detection (business rule, per product owner):
    # A message is billed at the 70-char rate ONLY when it contains Spanish-specific
    # glyphs (accented vowels, diaeresis, n-tilde, inverted marks) or CJK chars.
    # Plain-ASCII Spanish text is billed as ordinary Latin (160 chars / SMS).
    # Billing uses the actual per-recipient message after normalization.

    _CJK_RE = re.compile(r'[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\u3000-\u303F\uFF00-\uFFEF]')
    _SPANISH_ACCENT_RE = re.compile(
        '[áéíóúüñ¿¡ÁÉÍÓÚÜÑ]'
    )

    def sms_billing_class(content):
        """Return 'cjk' (70), 'spanish' (70), or 'latin' (160) for billing.

        'spanish' is assigned solely from Spanish-specific symbols (accented
        vowels, u-diaeresis, n-tilde, inverted ?/!); ordinary Latin text without
        those marks, including ASCII-only Spanish, is billed at the 160-char
        Latin rate. Detection is NFC-composed to also catch decomposed (NFD)
        combining accents produced by some mobile keyboards."""
        if not content:
            return 'latin'
        text = unicodedata.normalize('NFC', content)
        if _CJK_RE.search(text):
            return 'cjk'
        if _SPANISH_ACCENT_RE.search(text):
            return 'spanish'
        return 'latin'


    def sms_billing_segments(content):
        """Number of billable SMS parts under the commercial billing rule:
        Chinese/Spanish (and Chinese-mixed) 70 chars single / 67 concat;
        English/Indonesian 160 single / 153 concat."""
        if content is None:
            return 0
        n = len(content)
        if n == 0:
            return 0
        if sms_billing_class(content) == 'latin':
            return 1 if n <= 160 else -(-n // 153)
        return 1 if n <= 70 else -(-n // 67)


    def sms_billing_segments_short(sent_msg, raw_msg=None):
        """Bill on the ACTUAL wire text (shortened payment links), and rate the
        LANGUAGE CLASS on that same sent text too.

        The per-recipient delivered body is `sent_msg` (payment links already
        shortened, GSM-normalized to ASCII). Since the carrier is actually charged
        for this text, both the length and the language class come from it: if the
        wire text is plain ASCII (accents transliterated away at send time), it is
        billed at the 160-char Latin rate even when the operator typed an accent;
        genuine non-ASCII that survives normalization (e.g. CJK, which cannot be
        mapped and is only dropped when unrepresentable) keeps the 70-char rate.
        `raw_msg` is accepted for call-site compatibility but no longer affects the
        class. See DATA_SPEC 1.4/1.5."""
        return sms_billing_segments(sent_msg)


    # Authoritative GSM-only normalization (single source of truth on the server).
    # Mirrors the web textarea mapping (static/js/app.js SMS_ASCII_MAP): accented
    # vowels and Spanish-specific glyphs are transliterated to plain ASCII; any
    # other non-ASCII char that cannot be mapped is dropped. Applied again at send
    # time so requests that bypass the web UI (mobile app, direct API) cannot push
    # accented/UCS-2 content to the provider.
    _SMS_ASCII_MAP = {
        'á': 'a', 'à': 'a', 'ä': 'a', 'â': 'a', 'ã': 'a', 'å': 'a', 'ª': 'a',
        'é': 'e', 'è': 'e', 'ë': 'e', 'ê': 'e',
        'í': 'i', 'ì': 'i', 'ï': 'i', 'î': 'i',
        'ó': 'o', 'ò': 'o', 'ö': 'o', 'ô': 'o', 'õ': 'o', 'º': 'o',
        'ú': 'u', 'ù': 'u', 'ü': 'u', 'û': 'u',
        'Á': 'A', 'À': 'A', 'Ä': 'A', 'Â': 'A', 'Ã': 'A', 'Å': 'A',
        'É': 'E', 'È': 'E', 'Ë': 'E', 'Ê': 'E',
        'Í': 'I', 'Ì': 'I', 'Ï': 'I', 'Î': 'I',
        'Ó': 'O', 'Ò': 'O', 'Ö': 'O', 'Ô': 'O', 'Õ': 'O',
        'Ú': 'U', 'Ù': 'U', 'Ü': 'U', 'Û': 'U',
        'ñ': 'n', 'Ñ': 'N', 'ç': 'c', 'Ç': 'C',
        '¿': '?', '¡': '!',
        '«': '"', '»': '"', '“': '"', '”': '"', '‘': "'", '’': "'",
        '–': '-', '—': '-', '…': '...', '\u00a0': ' ',
    }
    _NON_ASCII_RE = re.compile(r'[^\x00-\x7F]')


    def normalize_sms_text(content):
        """NFC-compose (folds e + combining accent), transliterate Spanish/accented
        glyphs to ASCII, drop any remaining non-ASCII. Server-side enforcement of
        the GSM-only rule used by the web UI."""
        if content is None:
            return ''
        text = unicodedata.normalize('NFC', str(content))

        def _sub(m):
            return _SMS_ASCII_MAP.get(m.group(0), '')

        return _NON_ASCII_RE.sub(_sub, text)


    # ============================================================
    # SMS API Integration (infin8linx)
    # ============================================================

    # Status code mapping from API docs
    SMS_STATUS_CODES = sms_audit.REQUEST

    # Delivery report (DR) state returned by /sms/state
    SMS_DR_STATE_NAMES = {0: 'En proceso', 1: 'Entregado', 2: 'Fallido'}

    def str_to_hex(s):
        """Convert a string to hex encoding (UTF-8)."""
        return s.encode('utf-8').hex()

    def generate_api_pwd(spid, api_pwd, timestamp):
        """Generate encrypted password: MD5(spid + '00000000' + pwd + timestamp), lowercase."""
        raw = f"{spid}00000000{api_pwd}{timestamp}"
        return hashlib.md5(raw.encode('utf-8')).hexdigest()

    def get_sms_api_config(config_id=None):
        """Get SMS API configuration from database. If config_id given, get that config; otherwise get first active config."""
        db = get_db()
        if config_id:
            config = db.execute("SELECT * FROM sms_api_configs WHERE id = ?", (config_id,)).fetchone()
        else:
            # Prefer a fully-configured active record (domain/spid/api_pwd all present)
            config = db.execute(
                "SELECT * FROM sms_api_configs WHERE is_active = 1 "
                "AND domain IS NOT NULL AND domain != '' "
                "AND spid IS NOT NULL AND spid != '' "
                "AND api_pwd IS NOT NULL AND api_pwd != '' "
                "ORDER BY id LIMIT 1"
            ).fetchone()
            # Fallback: if no fully-configured record, return the first active one
            if not config:
                config = db.execute(
                    "SELECT * FROM sms_api_configs WHERE is_active = 1 ORDER BY id LIMIT 1"
                ).fetchone()
        if not config:
            return None
        try:
            uprice = float(config['unit_price']) if config['unit_price'] is not None else 0.0
        except (ValueError, TypeError):
            uprice = 0.0
        return {
            'is_active': bool(config['is_active']),
            'id': config['id'],
            'name': config['name'] or '',
            'country': config['country'] or '',
            'domain': config['domain'] or '',
            'spid': config['spid'] or '',
            'api_pwd': provider_secrets.reveal('sms_api_configs.api_pwd', config['api_pwd']) or '',
            'sender_name': config['sender_name'] or '',
            'sms_format': config['sms_format'], 'sms_prefix': config['sms_prefix'],
            'unit_price': uprice,
        }

    # Country-name normalisation for legacy SMS config rows. Mirrors the JS
    # helper _countryFromNameOrCode used by the unified config page: rows that
    # stored a non-ISO value in `country` (e.g. empty, "Mexico", "Colombia ") are
    # displayed under the right country block there, so the server-side lookup
    # must accept the same forms to avoid "No hay configuracion SMS para el pais".
    def _sms_row_matches_country(config, cc):
        return bool(cc) and sms_numbers.channel_country(config) == cc


    def get_sms_config_for_country(country, channel_id=None):
        """Return the sms_api_configs row (as dict) matching `country`, or None.

        Only ACTIVE channels are returned: a channel that was toggled off in the
        admin panel must never be used for sending (P0-2: "disabled channel still
        sends"). Rows with a mismatched `is_active` are invisible to the send
        path so the caller rejects (404/503) instead of silently falling back.
        """
        db = get_db()
        cc = normalize_country(country)
        if not cc:
            return None
        rows = db.execute(
            "SELECT * FROM sms_api_configs WHERE is_active=1 ORDER BY id"
        ).fetchall()
        config = next((c for c in rows if (channel_id is None or (c['id'] == channel_id and (normalize_country(c['country']) or cc) == cc))
                       and _sms_row_matches_country(c, cc)), None)
        if not config:
            return None
        try:
            uprice = float(config['unit_price']) if config['unit_price'] is not None else 0.0
        except (ValueError, TypeError):
            uprice = 0.0
        return {
            'id': config['id'],
            'name': config['name'] or '',
            'country': cc,
            'domain': config['domain'] or '',
            'spid': config['spid'] or '',
            'api_pwd': provider_secrets.reveal('sms_api_configs.api_pwd', config['api_pwd']) or '',
            'sender_name': config['sender_name'] or '',
            'sms_format': config['sms_format'], 'sms_prefix': config['sms_prefix'],
            'unit_price': uprice,
        }


    def get_team_sms_config(user_id):
        """Employees may only use their explicitly assigned active channel."""
        db = get_db()
        user = db.execute(
            "SELECT id, role, team_creator_id, country FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if not user:
            return None
        if user['role'] == 'admin':
            return get_sms_api_config()
        route = business_policy.member(db, dict(user))
        if not route['sms'] or not route.get('channel_id'):
            return None
        return get_sms_config_for_country(route['sms_country'], route['channel_id'])


    def _route_phone(phone, country):
        """Respect explicit international prefixes and route domestic numbers locally."""
        if country not in ('co', 'ar', 'pe'):
            return normalize_phone(phone)
        raw = re.sub(r'[\s\-()]+', '', str(phone or ''))
        if not raw.isdigit() or raw.startswith('00') or len(raw) >= 11 and not raw.startswith('0'):
            return normalize_phone(raw)
        return '+' + _COUNTRY_CALLING_CODES[country] + raw.lstrip('0')


    def _routed_recipients(phones, names, country):
        # Use the same address for template substitution, retry checks and delivery.
        routed = [_route_phone(raw, country) for raw in phones]
        names = names if isinstance(names, dict) else {}
        return routed, {number: names.get(raw.strip()) or names.get(number, '')
                        for raw, number in zip(phones, routed)}


    def phone_to_das(phone):
        """Convert a normalized phone (+52...) to the API 'das' format (0052...)."""
        p = normalize_phone(phone)
        if p.startswith('+'):
            return '00' + p[1:]
        return p


    def _sms_dial_country(user):
        if user['role'] == 'admin':
            cfg = get_sms_api_config()
            if not cfg:
                return 'mx'
            return next((cc for cc in sms_numbers.CODES if _sms_row_matches_country(cfg, cc)), '')
        return business_policy.member(get_db(), user)['sms_country']


    def apply_template_vars(text, phone, contact_names=None, contact_cache=None, shorten_links=False, shorten_db=None, shorten_commit=True):
        """Replace {nombre}/{telefono}/{app_name}/{amount}/{discount}/{payment_link} placeholders.

        shorten_db/shorten_commit: when shorten_links is enabled AND the call runs
        inside a send transaction that holds a user row lock, pass the transaction's
        connection with shorten_commit=False so the short-link upsert joins that
        transaction instead of committing/rolling it back early (P0-02)."""
        if not text:
            return text
        raw_phone = (phone or '').strip()
        norm_phone = normalize_phone(raw_phone)
        name = ''
        if contact_names:
            name = contact_names.get(raw_phone, '') or contact_names.get(norm_phone, '') or ''
        app_name = ''
        amount = 0
        discount_amount = 0
        payment_link = ''
        if contact_cache:
            entry = contact_cache.get(norm_phone) or contact_cache.get(norm_phone.lstrip('+'))
            if entry:
                if not name:
                    name = entry.get('name', '')
                app_name = entry.get('app_name', '')
                amount = entry.get('amount', 0)
                discount_amount = entry.get('discount_amount', 0)
                payment_link = entry.get('payment_link', '')
        if shorten_links and payment_link:
            payment_link = shorten_payment_link(payment_link, db=shorten_db, auto_commit=shorten_commit)
        msg = text.replace('{nombre}', name).replace('{telefono}', norm_phone)
        msg = msg.replace('{app_name}', app_name)
        msg = msg.replace('{amount}', _fmt_money(amount))
        msg = msg.replace('{discount}', _fmt_money(discount_amount))
        msg = msg.replace('{payment_link}', payment_link)
        return msg


    def build_sms_message(text, phone, contact_names=None, contact_cache=None, shorten_links=True, shorten_db=None, shorten_commit=True):
        """Resolve template variables for one recipient and THEN enforce GSM-only
        normalization. Variable values ({nombre}/{app_name} from contacts) can
        reintroduce accented characters even when the base template was clean."""
        msg = apply_template_vars(text, phone, contact_names, contact_cache, shorten_links=shorten_links,
                                  shorten_db=shorten_db, shorten_commit=shorten_commit)
        return normalize_sms_text(msg)


    # ---------------------------------------------------------------------------
    # Short links
    # ---------------------------------------------------------------------------


    def is_sms_api_configured(user_id=None):
        """Check if SMS API is properly configured."""
        if user_id:
            config = deps.get_team_sms_config(user_id)
        else:
            config = get_sms_api_config()
        if not config:
            return False
        return sms_audit.ready(config)

    def _sms_provider_result(resp):
        # Reserve negative codes for local transport outcomes. A JSON "-2" from
        # an error page must not be confused with our own response timeout.
        status = getattr(resp, 'status_code', 200)
        if isinstance(status, int) and not 200 <= status < 300:
            return {'code': -4, 'msg': 'HTTP %s' % status, 'not_submitted': True}
        data = resp.json()
        if not isinstance(data, dict) or _sms_code(data.get('code')) < 0:
            return {'code': -4, 'msg': 'Respuesta inválida / 接口返回异常', 'not_submitted': True}
        return data


    def _sms_connection_error(exc):
        # requests may wrap a timeout while reading the response body in
        # ConnectionError, after headers have already arrived.
        from urllib3.exceptions import ReadTimeoutError
        if exc.args and isinstance(exc.args[0], ReadTimeoutError):
            return {'code': -2, 'msg': 'Tiempo de espera agotado', 'data': None}
        return {'code': -3, 'msg': 'Error de conexion con el proveedor', 'data': None, 'not_submitted': True}


    def sms_api_send_single(phone, content, config=None):
        """Send a single SMS via the API.
        GET /sms/send?spid=xx&pwd=xx&das=xx&timestamp=xx&sm=xx
        Returns: dict with code, msg, data (msgid, parts, state)
        """
        if config is None:
            config = get_sms_api_config()
        if not config or not (config.get('domain') and config.get('spid') and config.get('api_pwd')):
            return {'code': -1, 'msg': 'API SMS no configurada', 'data': None, 'not_submitted': True}

        timestamp = str(int(time.time()))
        pwd = generate_api_pwd(config['spid'], config['api_pwd'], timestamp)
        sm_hex = str_to_hex(content)

        # Apply the channel format only at the provider boundary.
        das = sms_numbers.wire(phone, config)

        params = {
            'spid': config['spid'],
            'pwd': pwd,
            'timestamp': timestamp,
            'das': das,
            'sm': sm_hex,
        }
        if config['sender_name']:
            params['senderid'] = config['sender_name']

        # Build full URL with query string
        from urllib.parse import urlencode
        url = f"https://{config['domain']}/sms/send?{urlencode(params)}"

        try:
            resp = http_requests.get(url, timeout=15)
            return _sms_provider_result(resp)
        except http_requests.exceptions.ConnectTimeout:
            # ConnectTimeout also inherits Timeout. No connection was established.
            return {'code': -3, 'msg': 'Tiempo de conexion agotado', 'data': None, 'not_submitted': True}
        except http_requests.exceptions.Timeout:
            # Waiting for a response after submitting is billable.
            return {'code': -2, 'msg': 'Tiempo de espera agotado', 'data': None}
        except http_requests.exceptions.ConnectionError as exc:
            return _sms_connection_error(exc)
        except Exception:
            # Unexpected error: submission cannot be proven either way -> never bill.
            return {'code': -4, 'msg': 'Respuesta inválida / 接口返回异常', 'data': None, 'not_submitted': True}

    def sms_api_send_batch(phone_content_pairs, config=None):
        """Send multiple SMS via the API (max 200 per request).
        POST /sms/rsend Content-Type: application/x-www-form-urlencoded
        phone_content_pairs: list of (phone, content) tuples
        Returns: dict with code, msg, data (list of {das, msgid, parts, state})
        """
        if config is None:
            config = get_sms_api_config()
        if not config or not (config.get('domain') and config.get('spid') and config.get('api_pwd')):
            return {'code': -1, 'msg': 'API SMS no configurada', 'data': None, 'not_submitted': True}

        timestamp = str(int(time.time()))
        pwd = generate_api_pwd(config['spid'], config['api_pwd'], timestamp)

        # Build dasm: phone,hex_content/phone,hex_content...
        parts = []
        for phone, content in phone_content_pairs:
            hex_content = str_to_hex(content)
            # Apply the channel format only at the provider boundary.
            das = sms_numbers.wire(phone, config)
            parts.append(f"{das},{hex_content}")
        dasm = '/'.join(parts)

        payload = {
            'spid': config['spid'],
            'pwd': pwd,
            'timestamp': timestamp,
            'dasm': dasm,
        }
        if config['sender_name']:
            payload['senderid'] = config['sender_name']

        url = f"https://{config['domain']}/sms/rsend"

        try:
            resp = http_requests.post(url, data=payload, timeout=30)
            return _sms_provider_result(resp)
        except http_requests.exceptions.ConnectTimeout:
            # ConnectTimeout also inherits Timeout. No connection was established.
            return {'code': -3, 'msg': 'Tiempo de conexion agotado', 'data': None, 'not_submitted': True}
        except http_requests.exceptions.Timeout:
            # Waiting for a response after submitting is billable.
            return {'code': -2, 'msg': 'Tiempo de espera agotado', 'data': None}
        except http_requests.exceptions.ConnectionError as exc:
            return _sms_connection_error(exc)
        except Exception:
            # Unexpected error: submission cannot be proven either way -> never bill.
            return {'code': -4, 'msg': 'Respuesta inválida / 接口返回异常', 'data': None, 'not_submitted': True}

    def sms_api_query_status(msgids, config=None):
        """Query SMS delivery status.
        GET /sms/state?spid=xx&pwd=xx&timestamp=xx&msgid=xx
        msgids: list of msgid strings (max 100)
        Returns: dict with code, msg, data (list of {msgid, state})
        state: 0=no receipt, 1=success, 2=failed
        """
        if config is None:
            config = get_sms_api_config()
        if not config or not (config.get('domain') and config.get('spid') and config.get('api_pwd')):
            return {'code': -1, 'msg': 'API SMS no configurada', 'data': None}

        timestamp = str(int(time.time()))
        pwd = generate_api_pwd(config['spid'], config['api_pwd'], timestamp)
        msgid_str = ','.join(msgids[:100])

        url = f"https://{config['domain']}/sms/state"
        params = {
            'spid': config['spid'],
            'pwd': pwd,
            'timestamp': timestamp,
            'msgid': msgid_str,
        }

        try:
            resp = http_requests.get(url, params=params, timeout=15)
            result = resp.json()
            return result
        except http_requests.exceptions.Timeout:
            return {'code': -2, 'msg': 'Tiempo de espera agotado', 'data': None}
        except http_requests.exceptions.ConnectionError:
            return {'code': -3, 'msg': 'Error de conexion con el proveedor', 'data': None}
        except Exception as e:
            return {'code': -4, 'msg': f'Error: {str(e)}', 'data': None}

    def sms_api_check_charset(content, config=None):
        """Check SMS content charset and billing parts.
        GET /sms/charset?spid=xx&pwd=xx&sm=xx&timestamp=xx
        Returns: dict with code, msg, data (charset, parts, single, detail)
        """
        if config is None:
            config = get_sms_api_config()
        if not config or not (config.get('domain') and config.get('spid') and config.get('api_pwd')):
            return {'code': -1, 'msg': 'API SMS no configurada', 'data': None}

        timestamp = str(int(time.time()))
        pwd = generate_api_pwd(config['spid'], config['api_pwd'], timestamp)
        sm_hex = str_to_hex(content)

        url = f"https://{config['domain']}/sms/charset"
        params = {
            'spid': config['spid'],
            'pwd': pwd,
            'timestamp': timestamp,
            'sm': sm_hex,
        }

        try:
            started = time.time()
            resp = http_requests.get(url, params=params, timeout=15)
            finished = time.time()
            result = resp.json()
            if not isinstance(result,dict):
                return {'code':-4,'msg':'Respuesta inválida'}
            result['clock_delta'] = None
            try:
                from email.utils import parsedate_to_datetime
                stamp = parsedate_to_datetime(resp.headers['Date'])
                if stamp.tzinfo is not None:
                    result['clock_delta'] = round(stamp.timestamp()-(started+finished)/2,2)
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                pass
            return result
        except http_requests.exceptions.Timeout:
            return {'code': -2, 'msg': 'Tiempo de espera agotado', 'data': None}
        except http_requests.exceptions.ConnectionError:
            return {'code': -3, 'msg': 'Error de conexion con el proveedor', 'data': None}
        except Exception as e:
            return {'code': -4, 'msg': f'Error: {str(e)}', 'data': None}


    # ============================================================
    # SMS API
    # ============================================================

    def effective_daily_sms_limit(db, user):
        """Per-member shared ceiling from the team Services editor only."""
        return business_policy.limit(db, user, 'sms')


    def count_today_sms(db, user_id):
        """Shared VE daily count, including in-flight reservations."""
        row = db.execute(
            "SELECT COUNT(*) as cnt FROM sms_attempts "
            "WHERE created_by=? AND " + _today_range_sql('quota_at', db) +
            " AND quota_used=1",
            (user_id,)
        ).fetchone()
        return int(row['cnt']) if row and row['cnt'] else 0


    def member_sms_quota(db, user):
        """Keep the shared ceiling and the active route's ceiling independent."""
        cc = business_policy.member(db, user)['sms_country']
        policy = business_policy.load(db, user.get('team_creator_id'))
        cap = policy.get('sms_cap_' + cc, 0)
        total_limit = policy.get('sms_cap', 0)
        if not cap:
            return dict(country=cc, used=count_today_sms(db, user['id']), limit=total_limit,
                        scope='total')
        rows = db.execute(
            "SELECT quota_country, api_config_id, COUNT(*) AS n FROM sms_attempts "
            "WHERE created_by=? AND " + _today_range_sql('quota_at', db) +
            " AND quota_used=1 "
            "GROUP BY quota_country, api_config_id", (user['id'],)
        ).fetchall()
        total = local = 0
        for row in rows:
            total += row['n']
            country = row['quota_country']
            if not country:
                # Pre-upgrade attempts have no snapshot. Unknown routes count
                # against every active cap rather than opening extra capacity.
                config = db.execute('SELECT country,name FROM sms_api_configs WHERE id=?',
                                    (row['api_config_id'],)).fetchone()
                if config:
                    country = normalize_country(config['country'])
                    if not country:
                        matches = [c for c in business_policy.COUNTRIES if _sms_row_matches_country(config, c)]
                        if len(matches) == 1:
                            country = matches[0]
            if not country or country == cc:
                local += row['n']
        # Old clients use limit - used, so expose the binding pair at top level.
        shared = total_limit > 0 and total_limit - total <= cap - local
        return dict(country=cc, country_limit=cap, country_used=local,
                    total_limit=total_limit, total_used=total,
                    scope='total' if shared else 'country',
                    limit=total_limit if shared else cap, used=total if shared else local)


    # Codes whose outcome is UNKNOWN (the operator may have accepted the message):
    # timeout, connection error, generic exception, or a malformed/empty response.
    SMS_UNKNOWN_CODES = (-2, -3, -4)


    def _retry_payload_check(db, rows, phones, content, contact_names, contact_cache, dial_country=None):
        """Idempotency payload guard (shared by all gate exits).

        A retried request_id must reproduce the EXACT same recipients and wire
        content (incl. short links) of the already-created rows; anything else is a
        NEW task and must be rejected with HTTP 400 instead of being silently
        re-sent or overwritten. Returns (ok, error_msg).
        """
        if len(rows) != len(phones):
            return False, 'La solicitud repetida cambia los destinatarios; crea un nuevo envio.'
        remaining = list(phones)
        for r in rows:
            raw_match = None
            for rf in remaining:
                rfn = (rf or '').strip()
                if rfn and (rfn == r['phone'] or _route_phone(rfn, dial_country) == r['phone']):
                    raw_match = rfn
                    remaining.remove(rf)
                    break
            if raw_match is None:
                return False, 'La solicitud repetida cambia los destinatarios; crea un nuevo envio.'
            wire = build_sms_message(content, raw_match, contact_names, contact_cache,
                                     shorten_links=True, shorten_db=db, shorten_commit=False)
            if wire != r['content']:
                return False, 'La solicitud repetida cambia el contenido; crea un nuevo envio.'
        return True, ''


    def _sms_code(value):
        # JSON booleans, floats, overflows and malformed strings are not refusals.
        if type(value) is int and -2147483648 <= value <= 2147483647:
            return value
        if isinstance(value, str) and re.fullmatch(r'-?[0-9]{1,9}', value.strip()):
            return int(value)
        return -1


    def _sms_mid(value):
        return str(value).strip() if type(value) in (str, int) and value else ''


    def _sms_status_from_code(code=None, msgid='', api_msg='', per_item=None, per_item_missing=False):
        """Map a provider result to the canonical terminal classification.

        Returns (status, msgid, display_msg) with status in
        ('sent'|'failed'|'verifying'):
          sent      - operator explicitly accepted with a message id (msgid)
          verifying - outcome unknown: timeout/connection/exception, accepted
                      without a msgid, or the operator omitted the result for this
                      number. Is NEVER re-sent automatically.
          failed    - operator explicitly refused (business code). per_item_missing
                      forces the batch branch to treat an absent per-number result
                      as 'verifying' instead of falling into the top-level (code
                      based) classification.
        """
        if per_item_missing:
            return 'verifying', '', 'El operador no reporto resultado para este numero; verifique'
        if per_item is None:
            if code == 0:
                if msgid:
                    return 'sent', msgid, api_msg
                return 'verifying', '', api_msg or 'Aceptado sin numero de mensaje; verifique con el operador'
            if code is None or code < 0 or msgid:
                return 'verifying', '', api_msg or 'Resultado no confirmado; verifique con el operador'
            return 'failed', '', api_msg or ('Code %s' % code if code is not None else 'Error desconocido')
        item = per_item
        if item is None or not isinstance(item, dict):
            return 'verifying', '', 'El operador no reporto resultado para este numero; verifique'
        state = _sms_code(item.get('state'))
        mid = _sms_mid(item.get('msgid'))
        if state < 0 or (state and mid):
            return 'verifying', '', 'Estado del operador invalido; verifique'
        if state == 0:
            if mid:
                return 'sent', mid, ''
            return 'verifying', '', 'Aceptado sin numero de mensaje; verifique con el operador'
        return 'failed', '', sms_audit.ITEM.get(state, f'Rechazado / 供应商拒绝 ({state})')


    def _sms_phase2_send(db, pending_rows, api_configured, sms_config):
        """Phase two of the send pipeline: call the provider for already-committed
        'pending' rows and update each row to sent / failed / verifying.

        Every batch is COMMITted right after its provider result so a mid-run crash
        never loses already-persisted rows; rows whose outcome stays unknown become
        'verifying' (quota stays occupied, never auto-resent). Returns (records,
        errors). Used both by send_sms (fresh + retries) and the pending-recovery
        sweep for the crash window between phase-1 COMMIT and the provider call.
        """
        records = []
        errors = []

        tokens = {r['id']:r['token'] for r in pending_rows}

        def _upd(rid, status, msgid, api_code, api_msg, source='request', parts=None):
            if status == 'failed' and source == 'request':
                api_msg = SMS_STATUS_CODES.get(api_code, api_msg)
            changed = db.execute(
                "UPDATE sms_records SET status=?, msgid=?, api_code=?, api_msg=?, dispatch_state=?, "
                "chargeable=CASE WHEN chargeable IS NULL AND ?<>'blocked' THEN NULL ELSE ? END, "
                "sent_at=datetime('now') WHERE id=? AND status='pending' AND dispatch_token=?",
                (status, msgid, api_code, api_msg, 'blocked' if source=='blocked' else 'done',
                 source, int(sms_audit.chargeable(status,api_code,source)), rid, tokens[rid])
            )
            if changed.rowcount:
                sms_audit.finish(db,rid,tokens[rid],status,api_code,source,parts)

        if not pending_rows:
            return records, errors

        def claim(batch):
            # The token fences stale workers even if a rejected row is reused.
            ids = [r['id'] for r in batch]
            marks = ','.join('?' for _ in ids)
            cur = db.execute(
                "UPDATE sms_records SET dispatch_state='dispatching', dispatch_at=datetime('now') "
                f"WHERE id IN ({marks}) AND status='pending' AND dispatch_state='queued' "
                "AND dispatch_token=? AND " + _today_range_sql('quota_reserved_at', db),
                (*ids, batch[0]['token']))
            if cur.rowcount != len(ids):
                db.rollback()
                records.extend({'phone': r['phone'], 'status': 'pending'} for r in batch)
                return False
            db.commit()
            # Recheck between chunks and on recovery. Do not fabricate a provider rejection.
            if sms_audit.blocked(db, sms_config.get('id')):
                for p in batch:
                    _upd(p['id'], 'failed', '', None, sms_audit.PAUSE, 'blocked')
                    records.append({'phone':p['phone'], 'status':'failed', 'msgid':''})
                errors.append(sms_audit.PAUSE)
                db.commit()
                return False
            return True

        def record_submission(batch):
            # This timestamp fixes the attempt day, not the charge decision.
            ids = [r['id'] for r in batch]
            marks = ','.join('?' for _ in ids)
            db.execute(
                "UPDATE sms_records SET submitted_at=dispatch_at "
                f"WHERE id IN ({marks}) AND dispatch_token=? AND submitted_at IS NULL",
                (*ids, batch[0]['token']))
            if request and request.endpoint == 'send_sms':
                work_watch.touch(db, 'sms')
            db.commit()

        if api_configured and len(pending_rows) == 1:
            if not claim(pending_rows):
                return records, errors
            p = pending_rows[0]
            try:
                res = deps.sms_api_send_single(p['phone'], p['msg'], sms_config)
            except Exception as e:  # never lose the row: classify as unknown
                res = {'code': -4, 'msg': 'Error: %s' % str(e), 'not_submitted': True}
            if not (isinstance(res, dict) and res.get('not_submitted')):
                record_submission(pending_rows)
            res = res if isinstance(res, dict) else {}
            code = _sms_code(res.get('code'))
            mid = ''
            source = 'single'
            if isinstance(res.get('data'), dict):
                mid = _sms_mid(res['data'].get('msgid'))
                if code == 0 and _sms_code(res['data'].get('state', 0)) != 0:
                    code = max(-1, _sms_code(res['data']['state']))
                    source = 'item'
            elif res.get('data') and code == 0:
                code = -1
            st, mid2, dmsg = _sms_status_from_code(code, mid, str(res.get('msg') or ''))
            if st == 'failed':
                dmsg = (sms_audit.ITEM if source=='item' else SMS_STATUS_CODES).get(code,dmsg)
            parts = res['data'].get('parts') if isinstance(res.get('data'),dict) else None
            if (source != 'item' or code in sms_audit.ITEM_ERRORS) and sms_audit.trip(db, sms_config.get('id'), code):
                dmsg += ' ' + sms_audit.PAUSE
                errors.append(sms_audit.PAUSE)
            _upd(p['id'], st, mid2, code, dmsg, source, parts)
            db.commit()
            records.append({'phone': p['phone'], 'status': st, 'msgid': mid2})
            if st == 'failed':
                errors.append("%s: %s" % (p['phone'], dmsg))
            return records, errors

        if api_configured and len(pending_rows) > 1:
            for pbatch in [pending_rows[i:i + 200] for i in range(0, len(pending_rows), 200)]:
                if not claim(pbatch):
                    continue
                try:
                    res = deps.sms_api_send_batch([(p['phone'], p['msg']) for p in pbatch], sms_config)
                except Exception as e:
                    res = {'code': -4, 'msg': 'Error: %s' % str(e), 'not_submitted': True}
                if not (isinstance(res, dict) and res.get('not_submitted')):
                    record_submission(pbatch)
                res = res if isinstance(res, dict) else {}
                code = _sms_code(res.get('code'))
                api_msg = str(res.get('msg') or '')
                if sms_audit.trip(db, sms_config.get('id'), code):
                    errors.append(sms_audit.PAUSE)
                if code == 0 and isinstance(res.get('data'), list) and res['data']:
                    result_map = {}
                    aliases = {}
                    for p in pbatch:
                        raw = p['phone']
                        digits = raw.removeprefix('+')
                        for form in (raw, digits, '00' + digits, sms_numbers.wire(raw, sms_config)):
                            aliases.setdefault(form, set()).add(raw)
                    for item in res['data']:
                        if not isinstance(item, dict):
                            continue
                        das_val = str(item.get('das', '') or '').strip()
                        if len(aliases.get(das_val, ())) == 1:
                            key = next(iter(aliases[das_val]))
                            # Multiple results for one recipient are ambiguous.
                            result_map[key] = item if key not in result_map else None
                    # A whole chunk with one route failure should stop subsequent chunks.
                    states = {_sms_code((result_map.get(p['phone']) or {}).get('state')) for p in pbatch}
                    if len(states)==1 and next(iter(states)) in sms_audit.ITEM_ERRORS:
                        if sms_audit.trip(db, sms_config.get('id'), next(iter(states))):
                            errors.append(sms_audit.PAUSE)
                    for p in pbatch:
                        item = result_map.get(p['phone'])
                        st, mid2, dmsg = _sms_status_from_code(None, '', api_msg, per_item=item, per_item_missing=item is None)
                        rcode = max(-1, _sms_code(item.get('state'))) if item else None
                        _upd(p['id'], st, mid2, rcode, dmsg, 'item', item.get('parts') if item else None)
                        records.append({'phone': p['phone'], 'status': st, 'msgid': mid2})
                        if st == 'failed':
                            errors.append("%s: %s" % (p['phone'], dmsg))
                elif code <= 0 or (res.get('data') and code not in SMS_STATUS_CODES):
                    # Whole batch outcome unknown (timeout/connection/exception) or an
                    # accepted but empty answer: never default to success / failure.
                    dmsg = api_msg or ('Tiempo de espera; verifique con el operador' if code in SMS_UNKNOWN_CODES else 'Respuesta del operador sin detalle; verifique')
                    for p in pbatch:
                        _upd(p['id'], 'verifying', '', code, dmsg)
                        records.append({'phone': p['phone'], 'status': 'verifying', 'msgid': ''})
                else:
                    # Operator explicitly refused the whole batch (billing/reject code).
                    dmsg = SMS_STATUS_CODES.get(code, api_msg or 'Error desconocido')
                    for p in pbatch:
                        _upd(p['id'], 'failed', '', code, dmsg)
                        records.append({'phone': p['phone'], 'status': 'failed', 'msgid': ''})
                        errors.append("%s: %s" % (p['phone'], dmsg))
                db.commit()
            return records, errors

        raise RuntimeError('SMS provider missing')


    # ============================================================
    # Pending SMS recovery (crash window between phase-1 COMMIT and
    # the provider call of a two-phase send)
    # ------------------------------------------------------------
    # Only a durable queued marker proves no provider call has started.
    RECOVERY_STALE_MIN = 30
    RECOVERY_INTERVAL_SECONDS = 300


    def _sms_pending_recovery_once():
        db = get_db()
        cutoff = (datetime.utcnow() - timedelta(minutes=RECOVERY_STALE_MIN)).strftime('%Y-%m-%d %H:%M:%S')
        rows = db.execute(
            "SELECT id, created_by, phone, content, api_config_id, dispatch_state, dispatch_token, "
            + _today_range_sql('quota_reserved_at', db) + " AS current_day FROM sms_records "
            "WHERE status='pending' AND COALESCE(dispatch_at,created_at)<=? ORDER BY id", (cutoff,)
        ).fetchall()
        groups = {}
        for r in rows:
            groups.setdefault((r['created_by'], r['api_config_id'], r['dispatch_token']), []).append(r)
        db.commit()
        processed = 0
        for (uid, config_id, token), group in groups.items():
            cfg = deps.get_team_sms_config(uid) if uid and token and config_id else None
            # P1-3: a DEACTIVATED account must never be re-sent by the recovery
            # sweep — users.is_active gates the whole group (no operator call).
            user = get_db().execute("SELECT is_active FROM users WHERE id=?", (uid,)).fetchone()
            user_active = bool(user and user['is_active'])
            valid = user_active and cfg and cfg.get('id') == config_id and deps.is_sms_api_configured(uid)
            queued = []
            for r in group:
                allowed = valid
                if valid and 'country' in cfg:
                    route = next((cc for cc in sms_numbers.CODES if _sms_row_matches_country(cfg, cc)), '')
                    try:
                        allowed = sms_numbers.address(r['phone'],route) == r['phone']
                    except ValueError:
                        allowed = False
                if allowed and (r['content'] or '').strip() and r['dispatch_state'] == 'queued' and r['current_day']:
                    queued.append(dict(id=r['id'], phone=r['phone'], msg=r['content'], token=token))
                    continue
                processed += db.execute(
                    "UPDATE sms_records SET status='verifying', dispatch_state='unknown', "
                    "api_msg='Resultado no confirmado; verifique con el operador' "
                    "WHERE id=? AND status='pending' AND dispatch_state=? AND dispatch_token=? "
                    "AND COALESCE(dispatch_at,created_at)<=?",
                    (r['id'], r['dispatch_state'], token, cutoff)).rowcount
            db.commit()
            if queued:
                try:
                    records, _ = deps._sms_phase2_send(db, queued, True, cfg)
                    processed += sum(r['status'] != 'pending' for r in records)
                except Exception:
                    db.rollback()
                    app.logger.exception('SMS recovery failed')
        return processed


    def _sms_pending_recovery_loop(stop=None):
        while not _job_wait(stop, RECOVERY_INTERVAL_SECONDS):
            try:
                with app.app_context():
                    deps._sms_pending_recovery_once()
            except Exception:
                app.logger.exception('SMS pending recovery sweep failed')


    def _sms_contacts(db, numbers, country):
        """Resolve only visible candidates. A suffix narrows the SQL scan, never proves identity."""
        matches = {n: [] for n in numbers}
        if not numbers:
            return matches
        scope, params = _contact_scope_for_group('c', g.user['id'], g.user['role'], None)
        tails = sorted({n[-6:] for n in numbers})
        digits = 'c.phone'
        for char in (' ', '-', '(', ')', '\t', '\u00a0'):
            digits = f"REPLACE({digits},'{char}','')"
        tail = f'RIGHT({digits},6)' if db.db_type == 'postgres' else f'SUBSTR({digits},-6)'
        rows = db.execute(f"""SELECT c.id,c.name,c.phone,c.app_name,c.amount,c.discount_amount,c.payment_link
            FROM contacts c WHERE ({scope}) AND {tail} IN ({','.join('?' for _ in tails)})
            ORDER BY c.id""", list(params) + tails).fetchall()
        for row in rows:
            try:
                key = sms_numbers.address(row['phone'], country)
            except ValueError:
                continue
            if key in matches:
                matches[key].append(dict(row))
        return matches


    def _sms_selection(db, data, country):
        raw = data['phones']
        ids = data.get('contact_ids', [None] * len(raw))
        names = data.get('contact_names', {})
        if (not isinstance(ids, list) or len(ids) != len(raw) or
                any(i is not None and (type(i) is not int or i <= 0) for i in ids)
                or not isinstance(names, dict) or not all(isinstance(v,str) for v in names.values())):
            raise ValueError('Selección inválida')
        rows, seen = [], set()
        for phone, cid in zip(raw, ids):
            item = dict(raw=phone, contact_id=cid)
            rows.append(item)
            try:
                n = sms_numbers.address(phone, country)
            except ValueError as exc:
                item['error'] = str(exc)
                continue
            item['number'] = n
            if n in seen:
                item['error'] = 'duplicate'
            seen.add(n)
        selected = {n: set() for n in seen}
        for row in rows:
            if row.get('number') and row['contact_id']:
                selected[row['number']].add(row['contact_id'])
        matches = _sms_contacts(db, seen, country)
        cache, confirmed = {}, {}
        for row in rows:
            if 'error' in row:
                continue
            n, cid = row['number'], row['contact_id']
            options = matches[n]
            if (cid is None or len(selected[n]) > 1) and len(options) > 1:
                row.update(error='choose', options=[dict(id=r['id'],name=r['name'],app=r['app_name']) for r in options])
                continue
            if cid is not None:
                options = [r for r in options if r['id'] == cid]
                if not options:
                    row['error'] = 'contact'
                    continue
            if options:
                cache[n] = options[0]
                row['contact_id'] = options[0]['id']
                confirmed[n] = options[0]['name'] or ''
            else:
                confirmed[n] = names.get(row['raw'].strip()) or names.get(n,'')
        return rows, confirmed, cache


    def _route_micros(db, country, config):
        if not config or not country:
            return 0
        row = db.execute("SELECT unit_price FROM sms_billing_prices WHERE UPPER(country)=UPPER(?) "
                         "AND is_active=1 ORDER BY id LIMIT 1", (country,)).fetchone()
        rate = float((row['unit_price'] if row else config.get('unit_price')) or 0)
        return round((rate if rate > 0 else get_sms_unit_price(db)) * 1_000_000)


    def _sms_review(db, data, rows, names, cache, content, country, config, rate):
        import hmac
        g.sms_dry_run = True
        try:
            wire = []
            for row in rows:
                if 'error' in row:
                    continue
                n = row['number']
                msg = build_sms_message(content, n, names, cache, shorten_db=db, shorten_commit=False)
                if not msg.strip():
                    row['error'] = 'empty'
                    continue
                row['segments'] = sms_billing_segments_short(msg)
                if data.get('preview'):
                    row['message'] = msg
                wire.append((n,row['contact_id'],msg))
        finally:
            g.sms_dry_run = False
        fingerprint = json.dumps([g.user['id'], country, config, rate, wire], sort_keys=True, default=str)
        key = app.secret_key
        digest = hmac.new(key.encode() if isinstance(key,str) else key, fingerprint.encode(), hashlib.sha256).hexdigest()
        if not data.get('preview'):
            if any(r.get('error') for r in rows) or data.get('review') != digest:
                return jsonify(error='Cambió la selección o la ruta. Revise el envío.'), 409
            return None
        remaining = None
        if g.user['role'] == 'team_member':
            quota = member_sms_quota(db, g.user)
            if quota['limit']:
                remaining = max(0, quota['limit'] - quota['used'])
        required = len(wire)
        ref = (data.get('client_ref') or '').strip()[:64]
        if ref:
            previous = db.execute('''SELECT phone,content,status,api_code,msgid,dr_state
             FROM sms_records WHERE created_by=? AND request_id=?''',(g.user['id'],ref)).fetchall()
            if previous:
                if sorted((r['phone'],r['content']) for r in previous) != sorted((n,m) for n,_,m in wire):
                    return jsonify(error='La solicitud repetida cambió. Revise los datos.'), 409
                retry = {r['phone'] for r in previous if r['status']=='failed' and (r['api_code'] or 0)>0
                         and not r['msgid'] and not r['dr_state']}
                if any(r['status'] in ('pending','verifying') for r in previous):
                    retry.clear()
                required = len(retry)
                for row in rows:
                    if 'segments' in row and row['number'] not in retry:
                        row.update(segments=0, skipped=True)
        total = sum(row.get('segments',0) for row in rows)
        result = dict(rows=rows, country=country, segments=total, valid=len(wire), remaining=remaining,
                      after=None if remaining is None else max(0,remaining-required), review=digest, required=required,
                      export_allowed=g.user['role']=='admin' or business_policy.allowed(business_policy.load(db,
                          g.user['id'] if g.user['role']=='team_admin' else g.user.get('team_creator_id')), 'export'),
                      ready=sms_audit.ready(config))
        if g.user['role']=='admin' or business_policy.settlement_rights(db,g.user)[0]:
            result['estimated_cost'] = total * rate / 1_000_000
        response = jsonify(result)
        response.headers['Cache-Control'] = 'private, no-store'
        return response


    @app.route('/api/sms/send', methods=['POST'])
    @login_required
    def send_sms():
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get('content', ''), str):
            return jsonify(error='Solicitud inválida'), 400
        phones = data.get('phones', [])

        # ---- Limites de envio (reactivados) ----
        # Tope de numeros por envio (batch).
        SMS_BATCH_CAP = 500
        # Server-side enforcement of the GSM-only rule: transliterate accents /
        # Spanish symbols to ASCII (and drop any other non-ASCII) so requests that
        # bypass the web textarea cannot deliver UCS-2 content. Done before the
        # length check because the provider receives the normalized text.
        #
        # Billing uses the final per-recipient wire text, including template values.
        raw_content = (data.get('content', '') or '')
        content = normalize_sms_text(raw_content).strip()
        contact_names = data.get('contact_names', {})
        if not phones or not content:
            return jsonify({'error': 'Numero(s) y contenido son requeridos'}), 400
        SMS_MAX_LEN = 140
        if len(content) > SMS_MAX_LEN:
            return jsonify({'error': 'El mensaje no puede superar los %s caracteres' % SMS_MAX_LEN}), 400
        if not isinstance(phones, list) or any(not isinstance(p, str) or len(p)>128 for p in phones):
            return jsonify({'error': 'Lista de destinatarios invalida.'}), 400
        if len(phones) > SMS_BATCH_CAP:
            return jsonify({'error': 'Maximo %s numeros por envio' % SMS_BATCH_CAP}), 400
        db = get_db()
        # Tomar lock de fila sobre la cuenta ANTES de leer el contador: asi dos
        # envios concurrentes de la misma cuenta se serializan y no pueden ambos
        # pasar el chequeo del tope diario (evita el rebase del limite por TOCTOU).
        if not data.get('preview'):
            lock_user_row(db, g.user['id'])
        dial_country = _sms_dial_country(g.user)
        if g.user['role'] != 'admin' and data.get('expected_country', dial_country) != dial_country:
            return jsonify(error='Cambió el país de SMS. Actualice la página y revise los números.'), 409
        sms_config = deps.get_team_sms_config(g.user['id'])
        if not isinstance(data.get('client_ref',''), str):
            return jsonify(error='Referencia inválida'), 400
        if not data.get('preview') and g.user['role']!='admin' and not sms_audit.ready(sms_config):
            return jsonify(error='Canal SMS no disponible / 短信通道未配置或已停用'), 503
        if sms_config and (sms_config.get('country') or sms_config.get('name')) and not _sms_row_matches_country(sms_config, dial_country):
            return jsonify(error='País del canal incompatible'), 409
        if sms_config:
            sms_config = dict(sms_config, country=dial_country)
            try:
                sms_numbers.settings(sms_config)
            except ValueError as exc:
                return jsonify(error=str(exc)), 409
        try:
            rows, contact_names, contact_cache = _sms_selection(db, data, dial_country)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        rate = _route_micros(db, dial_country, sms_config)
        if data.get('preview'):
            return _sms_review(db, data, rows, contact_names, contact_cache, content, dial_country, sms_config, rate)
        if any('error' in row for row in rows):
            return jsonify(error='Revise números, país, duplicados y contactos', issues=rows), 400
        phones = [r['number'] for r in rows]
        if 'review' in data:
            invalid = _sms_review(db, data, rows, contact_names, contact_cache, content, dial_country, sms_config, rate)
            if invalid:
                return invalid
        # ---- Idempotency gate (client_ref -> sms_records.request_id) ----
        # Network timeouts / UI retries must NEVER double-send. The gate looks at
        # EVERY row of the request (never LIMIT 1):
        #   any pending/verifying        -> in-flight / unconfirmed: inform, never resend
        #   all terminal & successful    -> completed repeat: idempotent response
        #   mixed sent/delivered+failed  -> retry ONLY explicit refusals (accepted
        #                                   rows stay untouched; rows are REUSED, no
        #                                   each actual retry consumes a new slot)
        #   same request_id, different content/recipients -> HTTP 400 (new task)
        client_ref = (data.get('client_ref') or '').strip()[:64]
        retry_targets = []
        if client_ref:
            past = db.execute(
                "SELECT id, phone, status, content, billed_segments, api_code, api_msg, msgid, dr_state, sent_at, submitted_at, quota_reserved_at, quota_country, api_config_id, billing_country, billing_micros, billing_parts, chargeable, dispatch_state, retry_history FROM sms_records WHERE created_by=? AND request_id=? ORDER BY id",
                (g.user['id'], client_ref)
            ).fetchall()
            if past:
                ok, error = _retry_payload_check(db, past, phones, content, contact_names, contact_cache, dial_country)
                if not ok:
                    db.rollback()
                    return jsonify({'error': error}), 400
                if any(r['status'] in ('pending', 'verifying') for r in past):
                    db.rollback()
                    return jsonify({'message': 'Este envio ya esta en proceso o en verificacion; revisalo en Registros SMS antes de reintentar.', 'records': [], 'errors': [], 'idempotent': True, 'verifying': True}), 200
                # A delivery failure after acceptance is never a submission refusal.
                for r in past:
                    if (r['status'] == 'failed' and (
                            (r['api_code'] or 0) > 0 or r['dispatch_state']=='blocked')
                            and not r['msgid'] and not r['dr_state']):
                        history = json.loads(r['retry_history'])
                        if r['dispatch_state'] != 'blocked':
                            history.append({k: r[k] for k in ('api_code', 'api_msg', 'api_config_id', 'sent_at', 'submitted_at', 'quota_reserved_at', 'quota_country',
                                                              'billing_micros', 'billing_country', 'billing_parts', 'chargeable')})
                        retry_targets.append(dict(id=r['id'], phone=r['phone'], msg=r['content'],
                                                  bill_segments=r['billed_segments'],
                                                  history=json.dumps(history, default=str)))
                if not retry_targets:
                    db.rollback()
                    return jsonify({'message': 'Este envio ya fue completado (solicitud repetida).', 'records': [], 'errors': [], 'idempotent': True}), 200
        if sms_audit.blocked(db, (sms_config or {}).get('id')):
            return jsonify(error=sms_audit.PAUSE), 503
        send_delta = len(retry_targets) if retry_targets else len(phones)
        # Check the team service caps under the account lock, including retries.
        quota_country = None
        if g.user['role'] == 'team_member':
            quota = member_sms_quota(db, g.user)
            quota_country = quota['country']
            if quota['limit'] and quota['used'] + send_delta > quota['limit']:
                scope = quota_country.upper() if quota['scope'] == 'country' else 'total'
                return jsonify(error='Limite diario alcanzado (%s): %s de %s SMS hoy. Este envio requiere %s numero(s).'
                               % (scope, quota['used'], quota['limit'], send_delta)), 429
        api_configured = sms_audit.ready(sms_config)
        if not api_configured:
            return jsonify(error='Canal SMS incompleto o desactivado / 短信通道配置不完整或已停用'), 503
        api_config_id = sms_config.get('id') if sms_config else None

        # ============ PHASE 1 (transaction): lock + short links + pending records -> COMMIT ============
        # Payment short links are created INSIDE this transaction (shorten_db=db,
        # shorten_commit=False) and COMMITted together with the pending records, so
        # by the time the operator receives the SMS the link already resolves (302).
        # The COMMIT releases the user row lock; the pending rows keep the daily
        # quota consumed (count_today_sms includes 'pending') so concurrent requests
        # of the same account can't overshoot.
        pending_records = []  # [{'id', 'phone', 'name', 'msg', 'bill_segments'}]

        if retry_targets:
            # Retry path: reactivate the previously-FAILED rows as 'pending' (their
            # ids, wire content and billed_segments are preserved and stay billed the
            # same way) and COMMIT so the quota is re-occupied before the provider
            # call. Accepted rows of the same request are NOT touched.
            for r in retry_targets:
                db.execute(
                    "UPDATE sms_records SET status='pending', api_code=NULL, api_msg='', msgid='', sent_at=NULL, "
                    "api_config_id=?, retry_history=?, submitted_at=NULL WHERE id=?",
                    (api_config_id, r['history'], r['id'])
                )
            pending_records = retry_targets

        elif api_configured and len(phones) == 1:
            # Single SMS - use /sms/send endpoint
            raw_phone = (phones[0] or '').strip()
            phone = raw_phone
            name = contact_names.get(raw_phone, '') or contact_names.get(phone, '')
            msg = build_sms_message(content, raw_phone, contact_names, contact_cache, shorten_links=True, shorten_db=db, shorten_commit=False)
            # Rate the final wire text after short-link substitution.
            bill_segments = sms_billing_segments_short(msg)
            # A phase-1 row starts with api_code=NULL: it was submitted to the provider
            # only after COMMIT, so it must never count as "accepted" (billing/report)
            # while still pending.
            cur = db.execute(
                "INSERT INTO sms_records (phone, contact_name, content, status, msgid, api_code, api_msg, api_config_id, billed_segments, request_id, created_by, created_at) VALUES (?, ?, ?, 'pending', '', NULL, '', ?, ?, ?, ?, datetime('now'))",
                (phone, name, msg, api_config_id, bill_segments, client_ref, g.user['id'])
            )
            pending_records.append({'id': cur.lastrowid, 'phone': phone, 'name': name, 'msg': msg, 'bill_segments': bill_segments})

        elif api_configured and len(phones) > 1:
            # Multiple SMS - use /sms/rsend endpoint (max 200 per batch)
            phone_content_pairs = []
            phone_name_map = {}
            phone_bill_segments = {}
            for raw in phones:
                raw = (raw or '').strip()
                if not raw:
                    continue
                phone = raw
                name = contact_names.get(raw, '') or contact_names.get(phone, '')
                msg = build_sms_message(content, raw, contact_names, contact_cache, shorten_links=True, shorten_db=db, shorten_commit=False)
                phone_content_pairs.append((phone, msg))
                phone_name_map[phone] = (name, msg)
                # Rate the final wire text after short-link substitution.
                phone_bill_segments[phone] = sms_billing_segments_short(msg)

            for phone, msg in phone_content_pairs:
                name = phone_name_map[phone][0]
                cur = db.execute(
                    "INSERT INTO sms_records (phone, contact_name, content, status, msgid, api_code, api_msg, api_config_id, billed_segments, request_id, created_by, created_at) VALUES (?, ?, ?, 'pending', '', NULL, '', ?, ?, ?, ?, datetime('now'))",
                    (phone, name, msg, api_config_id, phone_bill_segments.get(phone, 1), client_ref, g.user['id'])
                )
                pending_records.append({'id': cur.lastrowid, 'phone': phone, 'name': name, 'msg': msg, 'bill_segments': phone_bill_segments.get(phone, 1)})
        if any(not p['msg'].strip() for p in pending_records):
            db.rollback()
            return jsonify(error='Mensaje vacío tras sustituir variables / 模板替换后内容为空'), 400

        if 'review' in data:
            predicted = {r['number']: r['segments'] for r in rows}
            if any(p['bill_segments'] != predicted[p['phone']] for p in pending_records):
                db.rollback()
                return jsonify(error='Cambió la cantidad de segmentos. Actualice la vista previa.'), 409
        if pending_records:
            token = secrets.token_hex(16)
            for row in pending_records:
                row['token'] = token
            marks = ','.join('?' for _ in pending_records)
            db.execute(
                "UPDATE sms_records SET chargeable=0, dispatch_state=?, dispatch_token=?, billing_country=?, billing_micros=?, billing_parts=billed_segments, "
                "quota_country=?, quota_reserved_at=datetime('now'), dispatch_at=datetime('now') "
                f"WHERE id IN ({marks})",
                ('queued', token, dial_country, rate, quota_country, *(r['id'] for r in pending_records)))
            sms_audit.reserve(db, pending_records, dial_country,
                              rate / 1_000_000, bool(retry_targets))
        # COMMIT phase 1: pending records + short links become visible to other
        # transactions immediately; the daily-quota/user row lock is released.
        db.commit()

        # ============ PHASE 2 (provider): send + UPDATE records to sent/failed ============
        # Every batch/record is COMMITted right after the provider result so a later
        # failure never loses already-persisted rows; rows whose outcome stays
        # unknown become 'verifying' (never auto-resent).
        records = []
        errors = []
        try:
            records, errors = deps._sms_phase2_send(db, pending_records, api_configured, sms_config)
        except Exception as e:
            # Phase-2 failure: already-committed batches stay persisted; the rest
            # remain 'pending' (verifiable in Registros SMS). Never fabricate a
            # success response.
            try:
                db.rollback()
            except Exception:
                pass
            return jsonify({
                'error': 'Error de envio. Las partes ya enviadas fueron guardadas; el resto quedo en estado pendiente (verifica en Registros SMS).',
                'error_id': _log_error(e),
                'records': records,
                'errors': errors,
                'pending': True,
            }), 502

        # Log the action
        log_status = 'success' if not errors else ('partial' if records else 'error')
        log_send('send', json.dumps({'phones_count': len(records), 'user': g.user['username'], 'api_configured': api_configured, 'errors': errors[:5]}), log_status)

        sent_count = sum(1 for r in records if r['status'] == 'sent')
        failed_count = sum(1 for r in records if r['status'] == 'failed')
        verifying_count = sum(1 for r in records if r['status'] in ('pending', 'verifying'))
        result_msg = f'{sent_count} mensaje(s) enviado(s)'
        if verifying_count > 0:
            result_msg += f', {verifying_count} en verificacion'
        if failed_count > 0:
            result_msg += f', {failed_count} fallido(s)'
        if sms_audit.PAUSE in errors:
            result_msg += '. ' + sms_audit.PAUSE
        if retry_targets:
            result_msg = 'Reintento: ' + result_msg


        return jsonify({'message': result_msg, 'records': records, 'errors': errors[:10]})

    return SimpleNamespace(
        _CJK_RE=_CJK_RE,
        _SPANISH_ACCENT_RE=_SPANISH_ACCENT_RE,
        sms_billing_class=sms_billing_class,
        sms_billing_segments=sms_billing_segments,
        sms_billing_segments_short=sms_billing_segments_short,
        _SMS_ASCII_MAP=_SMS_ASCII_MAP,
        _NON_ASCII_RE=_NON_ASCII_RE,
        normalize_sms_text=normalize_sms_text,
        SMS_STATUS_CODES=SMS_STATUS_CODES,
        SMS_DR_STATE_NAMES=SMS_DR_STATE_NAMES,
        str_to_hex=str_to_hex,
        generate_api_pwd=generate_api_pwd,
        get_sms_api_config=get_sms_api_config,
        _sms_row_matches_country=_sms_row_matches_country,
        get_sms_config_for_country=get_sms_config_for_country,
        get_team_sms_config=get_team_sms_config,
        _route_phone=_route_phone,
        _routed_recipients=_routed_recipients,
        phone_to_das=phone_to_das,
        _sms_dial_country=_sms_dial_country,
        apply_template_vars=apply_template_vars,
        build_sms_message=build_sms_message,
        is_sms_api_configured=is_sms_api_configured,
        _sms_provider_result=_sms_provider_result,
        _sms_connection_error=_sms_connection_error,
        sms_api_send_single=sms_api_send_single,
        sms_api_send_batch=sms_api_send_batch,
        sms_api_query_status=sms_api_query_status,
        sms_api_check_charset=sms_api_check_charset,
        effective_daily_sms_limit=effective_daily_sms_limit,
        count_today_sms=count_today_sms,
        member_sms_quota=member_sms_quota,
        SMS_UNKNOWN_CODES=SMS_UNKNOWN_CODES,
        _retry_payload_check=_retry_payload_check,
        _sms_code=_sms_code,
        _sms_mid=_sms_mid,
        _sms_status_from_code=_sms_status_from_code,
        _sms_phase2_send=_sms_phase2_send,
        RECOVERY_STALE_MIN=RECOVERY_STALE_MIN,
        RECOVERY_INTERVAL_SECONDS=RECOVERY_INTERVAL_SECONDS,
        _sms_pending_recovery_once=_sms_pending_recovery_once,
        _sms_pending_recovery_loop=_sms_pending_recovery_loop,
        _sms_contacts=_sms_contacts,
        _sms_selection=_sms_selection,
        _route_micros=_route_micros,
        _sms_review=_sms_review,
        send_sms=send_sms,
    )
