import os
import re
import sqlite3
import hashlib
import sms_numbers
import mail_guard
import ses_feedback
import sms_audit
import sms_billing
import extension_keys
import secrets
import string
import csv
import io
import json
import time
import threading
import unicodedata
import uuid
import requests as http_requests
import urllib.request
from urllib.parse import urlparse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from functools import wraps
import access_policy
from staff import api as staff_api
from staff import schema as staff_schema
import work_watch
import business_policy
import infinity_archive
import report_refresh
import sys
from flask import Flask, request, jsonify, render_template, session, g, send_from_directory, send_file, redirect, Response
from flask_cors import CORS
from flask_compress import Compress
from werkzeug.utils import secure_filename
try:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    OPENPYXL_AVAILABLE = True
except ImportError:
    Workbook = None
    Font = PatternFill = Alignment = get_column_letter = None
    OPENPYXL_AVAILABLE = False

app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET_KEY', secrets.token_hex(32))
app.config['DATABASE'] = os.path.join(app.instance_path, 'sms_platform.db')
app.config['DATABASE_URL'] = os.environ.get('DATABASE_URL', '')
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16MB max upload
# Deployment environment label. Use APP_ENVIRONMENT=test on the test server to
# show a persistent warning ribbon so users do not mistake it for production.
app.config['APP_ENVIRONMENT'] = (os.environ.get('APP_ENVIRONMENT') or 'production').strip().lower()
app.config['APP_LABEL'] = os.environ.get('APP_LABEL') or (
    'ENTORNO DE PRUEBAS' if app.config['APP_ENVIRONMENT'] == 'test' else '')


# Enable Gzip compression
Compress(app)
app.config['COMPRESS_MIMETYPES'] = ['text/html', 'text/css', 'text/xml', 'application/json', 'application/javascript', 'text/javascript']
app.config['COMPRESS_LEVEL'] = 6
app.config['COMPRESS_MIN_SIZE'] = 500

CORS(app, resources={r'^/(?!api/(?:my-extension|users/refill-extensions|extensions|staff(?:/.*)?)$).*': {}}, supports_credentials=True, origins=[
    r"^https?://localhost(:\d+)?$",
    r"^https?://127\.0\.0\.1(:\d+)?$",
    r"^capacitor://localhost$",
    r"^http://localhost$",
    r"^https?://.*$",
])

# Ensure instance folder exists
os.makedirs(app.instance_path, exist_ok=True)

# Return real error details as JSON for API routes so the SPA toast can show the
# actual cause (missing column, type error, ...) instead of a generic 500 page.
@app.errorhandler(500)
def internal_error(exc):
    import traceback as _tb
    tb = _tb.format_exc()
    # Log the full traceback server-side.
    app.logger.error("Unhandled 500:\n%s", tb)
    # Last line of the traceback ("ErrorType: message") is compact but informative.
    last = [ln for ln in tb.strip().splitlines() if ln.strip()]
    summary = last[-1] if last else repr(exc)
    path = request.path if request else ''
    return jsonify({
        'error': 'Error interno: ' + summary,
        'path': path,
    }), 500

# ============================================================
# Database abstraction (SQLite + PostgreSQL)
# ============================================================

def get_db_type():
    """Return 'postgres' or 'sqlite' based on DATABASE_URL."""
    url = app.config.get('DATABASE_URL', '')
    if url and url.startswith(('postgresql://', 'postgres://')):
        return 'postgres'
    return 'sqlite'


# ---------------------------------------------------------------------------
# Shared request/db helpers (deduplicated across ~17000 lines)
# ---------------------------------------------------------------------------
def json_body():
    """Parse the JSON request body (empty dict when absent/invalid)."""
    return request.get_json(silent=True) or {}


def pagination_params(default_per_page=20, max_per_page=500):
    """Return (page, per_page, offset) from query args, clamped to sane bounds."""
    page = max(1, request.args.get('page', 1, type=int) or 1)
    per_page = request.args.get('per_page', default_per_page, type=int) or default_per_page
    per_page = max(1, min(per_page, max_per_page))
    return page, per_page, (page - 1) * per_page


def date_range_params():
    """Stripped (date_from, date_to) query args ('' when absent)."""
    from flask import abort
    start, end = (request.args.get(k, '').strip() for k in ('date_from', 'date_to'))
    try:
        for day in (start, end):
            if day and (datetime.strptime(day, '%Y-%m-%d').date().isoformat() != day or day == '9999-12-31'):
                raise ValueError
        if start and end and start > end:
            raise ValueError
    except ValueError:
        abort(app.make_response((jsonify(error='Rango de fechas inválido'), 400)))
    return start, end


def db_error(exc, db=None):
    """Uniform 500 DB-error response with best-effort rollback."""
    try:
        (db or get_db()).rollback()
    except Exception:
        pass
    return jsonify({'error': 'Error de base de datos: ' + str(exc)}), 500


def log_send(action, details, status='success'):
    """Append a row to the send_logs audit table and commit."""
    db = get_db()
    db.execute(
        "INSERT INTO send_logs (action, details, status) VALUES (?, ?, ?)",
        (action, details, status)
    )
    db.commit()


def parse_unit_price(data, label=''):
    """Parse a non-negative unit price from request data. Returns (value, error).
    label (e.g. 'por SMS') customizes the error messages for channel-specific rows."""
    noun = (' ' + label) if label else ''
    try:
        value = round(float(data.get('unit_price') or 0), 6)
    except (TypeError, ValueError):
        return 0.0, f'El precio{noun} debe ser un numero valido'
    if value < 0:
        return 0.0, f'El precio{noun} no puede ser negativo'
    return value, None


def table_columns(table):
    """Return the ordered column names of a table on the current backend."""
    db = get_db()
    if db.db_type == 'postgres':
        rows = db.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND table_name=? ORDER BY ordinal_position", (table,)).fetchall()
        return [r['column_name'] if isinstance(r, dict) else r[0] for r in rows]
    return [r[1] for r in db.execute(f"PRAGMA table_info({table})").fetchall()]


# Business timezone: the operations team is Venezuela-based. Stats are
# bucketed by local day (UTC-4, America/Caracas, no DST since 2007).
REPORT_TZ = 'America/Caracas'


def ve_day_utc_bounds(date_from, date_to):
    """Convert a Venezuela calendar-day range (YYYY-MM-DD) into naive-UTC
    timestamp bounds that cover exactly that local day. Because Venezuela is
    UTC-4, local 00:00 == UTC 04:00 and local day END = next-day UTC 04:00.
    Used by record lists whose storage is naive UTC (string comparison).

    The upper bound is EXCLUSIVE (`<`), never `<= '23:59:59'`: a record stored
    at 23:59:59.500 (microseconds, PG timestamp) must still belong to the local
    day, while `<= 23:59:59` would silently drop it."""
    if not date_from and not date_to:
        return None, None
    lo = None
    hi = None
    if date_from:
        lo = (datetime.strptime(date_from, '%Y-%m-%d') + timedelta(hours=4)
              ).strftime('%Y-%m-%d %H:%M:%S')
    if date_to:
        hi = (datetime.strptime(date_to, '%Y-%m-%d') + timedelta(hours=4)
              + timedelta(days=1)).strftime('%Y-%m-%d %H:%M:%S')
    return lo, hi


def tz_date_expr(col, offset_hours=None):
    """SQL expression returning the local calendar date of a stored UTC
    timestamp, for both PostgreSQL and SQLite.

    offset_hours: fixed integer hours offset from UTC (e.g. 8 for the
    carrier's Beijing-time export, -4 for Venezuela). When None, uses the
    business timezone (REPORT_TZ) with proper named-zone handling.
    Stored columns are naive UTC (TIMESTAMP / ISO strings)."""
    if offset_hours is not None:
        if get_db_type() == 'postgres':
            return f"({col} AT TIME ZONE 'UTC' + INTERVAL '{int(offset_hours)} hours')::date"
        mod = f"{int(offset_hours):+d} hours"
        return f"date({col}, '{mod}')"
    if get_db_type() == 'postgres':
        return f"({col} AT TIME ZONE 'UTC' AT TIME ZONE '{REPORT_TZ}')::date"
    # SQLite stores ISO UTC strings; Venezuela is UTC-4 (no DST).
    return f"date({col}, '-4 hours')"


def _halfhour_bucket_expr(col, offset_hours=None):
    """SQL expression returning the half-hour bucket (0..47) of a stored UTC
    timestamp in the selected report timezone, for the per-half-hour line
    chart. 0 = 00:00-00:29, 47 = 23:30-23:59. Works on PostgreSQL and SQLite."""
    if offset_hours is not None:
        if get_db_type() == 'postgres':
            t = f"{col} AT TIME ZONE 'UTC' + INTERVAL '{int(offset_hours)} hours'"
            return (f"(EXTRACT(HOUR FROM {t})::int * 2 + EXTRACT(MINUTE FROM {t})::int / 30)")
        mod = f'{int(offset_hours):+d} hours'
        return (f"(CAST(strftime('%H', {col}, '{mod}') AS INTEGER)*2 + "
                f"CAST(strftime('%M', {col}, '{mod}') AS INTEGER)/30)")
    if get_db_type() == 'postgres':
        t = f"{col} AT TIME ZONE 'UTC' AT TIME ZONE '{REPORT_TZ}'"
        return (f"(EXTRACT(HOUR FROM {t})::int * 2 + EXTRACT(MINUTE FROM {t})::int / 30)")
    return (f"(CAST(strftime('%H', {col}, '-4 hours') AS INTEGER)*2 + "
            f"CAST(strftime('%M', {col}, '-4 hours') AS INTEGER)/30)")


# Reconciliation report bases the carrier dashboard can export in.
REPORT_TZ_CHOICES = {
    'carrier': 8,    # Rileci export uses Beijing time (UTC+8)
    'local': None,   # business local time (America/Caracas, Venezuela)
    'utc': 0,
}


import re as _re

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

_CJK_RE = _re.compile(r'[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\u3000-\u303F\uFF00-\uFFEF]')
_SPANISH_ACCENT_RE = _re.compile(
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
_NON_ASCII_RE = _re.compile(r'[^\x00-\x7F]')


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



# ---------------------------------------------------------------------------
# Stats response cache (15 minutes, DB-backed, shared across Gunicorn workers)
# Only read-only aggregate panels are cached; list/CRUD endpoints (contacts,
# groups, records management) always hit the database and stay real-time.
# ---------------------------------------------------------------------------
STATS_CACHE_TTL_SECONDS = 15 * 60


def _now_ts():
    return int(time.time())


def _stats_cache_get(cache_key):
    """Return cached payload dict if fresh, else None. Best-effort: any DB
    error simply disables caching for this request (never breaks the panel)."""
    try:
        db = get_db()
        row = db.execute(
            "SELECT payload, expires_at FROM stats_cache WHERE cache_key=?",
            (cache_key,),
        ).fetchone()
        if not row:
            return None
        expires = row['expires_at']
        if int(expires or 0) < _now_ts():
            return None
        return json.loads(row['payload'])
    except Exception:
        return None


def _stats_cache_set(cache_key, payload):
    try:
        db = get_db()
        body = json.dumps(payload, ensure_ascii=False, default=str)
        expires = _now_ts() + STATS_CACHE_TTL_SECONDS
        if get_db_type() == 'postgres':
            db.execute(
                "INSERT INTO stats_cache (cache_key, payload, expires_at, created_at) "
                "VALUES (?, ?, ?, NOW()) ON CONFLICT (cache_key) DO UPDATE SET "
                "payload=EXCLUDED.payload, expires_at=EXCLUDED.expires_at, created_at=NOW()",
                (cache_key, body, expires),
            )
        else:
            db.execute(
                "INSERT INTO stats_cache (cache_key, payload, expires_at, created_at) "
                "VALUES (?, ?, ?, datetime('now')) ON CONFLICT(cache_key) DO UPDATE SET "
                "payload=excluded.payload, expires_at=excluded.expires_at, "
                "created_at=datetime('now')",
                (cache_key, body, expires),
            )
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def invalidate_stats_cache():
    """Clear all cached stats (e.g. after a forced DR sync or billing change).
    Next request to each panel repopulates its entry."""
    try:
        db = get_db()
        db.execute("DELETE FROM stats_cache")
        db.commit()
    except Exception:
        try:
            get_db().rollback()
        except Exception:
            pass


def stats_cache_namespace(namespace):
    """Decorator: cache a GET stats view for STATS_CACHE_TTL_SECONDS.
    Cache key = namespace + user id + role + sorted query string. ?refresh=1
    forces a recompute. The cached payload gains a `cached`/`cached_at` marker.
    The wrapped function must return a plain dict (it will be jsonified)."""
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            force_refresh = request.args.get('refresh') in ('1', 'true', 'yes')
            qs = '&'.join(
                f"{k}={v}" for k, v in sorted(request.args.items()) if k != 'refresh'
            )
            uid = getattr(g, 'user', None)
            uid = uid['id'] if uid else 0
            role = (getattr(g, 'user', None) or {}).get('role', 'anon')
            cache_key = f"{namespace}|u{uid}|{role}|{qs}"
            if not force_refresh:
                hit = _stats_cache_get(cache_key)
                if hit is not None:
                    hit['cached'] = True
                    return jsonify(hit)
            result = fn(*args, **kwargs)
            # Accept either a plain dict or a Flask Response (jsonify). Only
            # successful JSON object payloads are cached.
            status = 200
            if isinstance(result, tuple):
                resp, status = result[0], result[1]
            else:
                resp = result
            payload = None
            if isinstance(resp, dict):
                payload = resp
            elif isinstance(resp, Response) and status == 200 and resp.is_json:
                try:
                    payload = resp.get_json()
                except Exception:
                    payload = None
            if not isinstance(payload, dict):
                return result
            payload['cached'] = False
            payload['cache_ttl_minutes'] = STATS_CACHE_TTL_SECONDS // 60
            _stats_cache_set(cache_key, payload)
            return jsonify(payload)
        return wrapper
    return decorator


class DBWrapper:
    """Unified database wrapper that works with both SQLite and PostgreSQL."""
    def __init__(self, conn, db_type):
        self.conn = conn
        self.db_type = db_type
        self.binding_change = False

    def execute(self, query, params=None):
        if params is None:
            params = ()
        # Capture the final state once per application transaction, never an
        # intermediate unbind/rebind. Ignore login/session and quota writes.
        if re.match(r'\s*(?:INSERT\s+INTO|DELETE\s+FROM|UPDATE)\s+(?:extensions|business_access)\b',query,re.I) or (
                re.match(r'\s*(?:INSERT\s+INTO|DELETE\s+FROM|UPDATE)\s+users\b',query,re.I)
                and re.search(r'\b(extnumber|role|team_creator_id|country|is_active|deleted_at|username)\b',
                              re.split(r'\bWHERE\b',query,1,flags=re.I)[0],re.I)):
            self.binding_change = True
        if self.db_type == 'postgres':
            # Convert SQLite placeholders to PostgreSQL.
            # IMPORTANT: psycopg2 treats '%' as a format character whenever params
            # are passed. Any literal '%' already present in the SQL (e.g. an
            # inline LIKE '%simulado%') must be doubled to '%%' FIRST, otherwise a
            # sequence like '%s' is mistaken for an extra placeholder ->
            # "IndexError: tuple index out of range" (PG only; SQLite ignores it).
            pg_query = query.replace('%', '%%')
            pg_query = pg_query.replace('?', '%s')
            pg_query = pg_query.replace("datetime('now')", "NOW()")
            # PostgreSQL BOOLEAN columns: SQLite uses 1/0 integers, PG needs TRUE/FALSE
            pg_query = re.sub(r'\bis_active\s*=\s*1\b', 'is_active = TRUE', pg_query, flags=re.IGNORECASE)
            pg_query = re.sub(r'\bis_active\s*=\s*0\b', 'is_active = FALSE', pg_query, flags=re.IGNORECASE)
            # Convert params: if query touches is_active via placeholder, coerce int to bool
            if isinstance(params, (list, tuple)):
                params = list(params)
                # Detect is_active=? in the ORIGINAL query to map corresponding param
                for m in re.finditer(r'is_active\s*=\s*\?', query, flags=re.IGNORECASE):
                    # The '?' is at m.end()-1. Count '?' before it = zero-based param index.
                    qmark_pos = m.end() - 1
                    p_idx = query[:qmark_pos].count('?')
                    if p_idx < len(params):
                        v = params[p_idx]
                        if isinstance(v, int) and not isinstance(v, bool):
                            params[p_idx] = bool(v)
                params = tuple(params)
            # Always use RealDictCursor so rows behave like sqlite3.Row
            import psycopg2.extras
            cur = self.conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute(pg_query, params)
            return CursorWrapper(cur, self.db_type)
        else:
            cur = self.conn.execute(query, params)
            return CursorWrapper(cur, self.db_type)

    def executescript(self, script):
        if self.db_type == 'postgres':
            # PostgreSQL doesn't have executescript, execute as single statement
            self.conn.cursor().execute(script)
        else:
            self.conn.executescript(script)

    def commit(self):
        if self.binding_change:
            infinity_archive.capture(sys.modules[__name__],self)
        self.conn.commit()
        self.binding_change = False

    def rollback(self):
        self.binding_change = False
        try:
            self.conn.rollback()
        except Exception:
            pass

    def close(self):
        self.conn.close()

class CursorWrapper:
    """Unified cursor wrapper that returns dict-like rows for both backends."""
    def __init__(self, cursor, db_type):
        self.cursor = cursor
        self.db_type = db_type

    @property
    def lastrowid(self):
        if self.db_type == 'postgres':
            # RETURNING id was not added; query for the last inserted OID fallback
            try:
                self.cursor.execute("SELECT LASTVAL()")
                row = self.cursor.fetchone()
                return row['lastval'] if isinstance(row, dict) else row[0]
            except Exception:
                return None
        return self.cursor.lastrowid

    def fetchone(self):
        row = self.cursor.fetchone()
        if row is None:
            return None
        # RealDictRow is already dict-like; sqlite3.Row supports both indexing and keys
        return row

    def fetchall(self):
        rows = self.cursor.fetchall()
        return rows

    @property
    def rowcount(self):
        # Both psycopg2 and sqlite3 cursors report affected rows for
        # UPDATE/DELETE/INSERT. Expose it so callers can count bulk changes.
        try:
            return self.cursor.rowcount
        except Exception:
            return -1

# Per-process PostgreSQL connection pool. Each gunicorn worker is its own
# process, so a module-level pool is safe and avoids opening a fresh TCP
# connection (DNS + handshake + backend startup) on every request.
_pg_pool = None
_pg_init_lock = threading.Lock()


def _get_pg_pool():
    global _pg_pool
    with _pg_init_lock:
        if _pg_pool is None:
            import psycopg2.pool
            # A sync worker also runs queue, delivery status and maintenance
            # threads. Keep one idle connection and allow four concurrent loans.
            _pg_pool = psycopg2.pool.ThreadedConnectionPool(1, 4, app.config['DATABASE_URL'])
        return _pg_pool


def get_db():
    if 'db' not in g:
        db_type = get_db_type()
        if db_type == 'postgres':
            pool = _get_pg_pool()
            conn = pool.getconn()
            # Discard any aborted transaction left by a previous request so a
            # pooled connection starts clean.
            try:
                if conn.closed:
                    pool.putconn(conn, close=True)
                    conn = pool.getconn()
                conn.rollback()
            except Exception:
                try:
                    pool.putconn(conn, close=True)
                except Exception:
                    pass
                conn = pool.getconn()
                conn.rollback()
            # CRITICAL: storage must be naive UTC on every backend. SQLite
            # datetime('now') is always UTC, but PG NOW() follows the server
            # session timezone — force UTC per connection so the two backends
            # behave identically regardless of where the DB host runs.
            # (Re-applied on every borrow; SET is session-scoped and cheap.)
            #
            # ORDER MATTERS (P0-01): with autocommit=False (psycopg2 default)
            # ANY statement — including the SET itself — opens an implicit
            # transaction, and toggling autocommit afterwards raises
            # "set_session cannot be used inside a transaction". The safe dance
            # is: autocommit=True → SET TIME ZONE (committed immediately as its
            # own statement) → autocommit=False. Because the SET is autocommitted
            # it survives later rollbacks, keeping the session pinned to UTC for
            # the whole borrow.
            try:
                conn.autocommit = True
                with conn.cursor() as pcur:
                    pcur.execute("SET TIME ZONE 'UTC'")
                conn.autocommit = False
            except Exception:
                # Never leak a half-initialized connection back to the pool:
                # close it and surface the error so the request fails loudly.
                try:
                    pool.putconn(conn, close=True)
                except Exception:
                    pass
                raise
            g.db = DBWrapper(conn, db_type)
            g._db_from_pool = True
        else:
            conn = sqlite3.connect(app.config['DATABASE'])
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            # P1-03: single-writer serialization for quota checks. The default
            # busy timeout is 0 (immediate SQLITE_BUSY); BEGIN IMMEDIATE in
            # lock_user_row must be able to WAIT for the other connection's
            # transaction to finish instead of failing instantly.
            conn.execute("PRAGMA busy_timeout=5000")
            g.db = DBWrapper(conn, db_type)
            g._db_from_pool = False
    return g.db

@app.teardown_appcontext
def close_db(exception):
    db = g.pop('db', None)
    if db is not None:
        if g.pop('_db_from_pool', False) and get_db_type() == 'postgres':
            # Return the connection to the pool instead of closing it. Roll back
            # any uncommitted work so the next borrower gets a clean session.
            try:
                db.conn.rollback()
                _get_pg_pool().putconn(db.conn)
            except Exception:
                try:
                    _get_pg_pool().putconn(db.conn, close=True)
                except Exception:
                    pass
        else:
            db.close()

def _sms_dispatch_schema(execute, columns):
    execute(sms_audit.GUARD)
    execute(sms_audit.SCHEMA)
    execute(sms_audit.INDEX)
    # Historical pending rows carry no proof that submission never started.
    for name, definition in (
        ('dispatch_state', "TEXT NOT NULL DEFAULT 'legacy'"),
        ('dispatch_token', "TEXT NOT NULL DEFAULT ''"),
        ('dispatch_at', 'TIMESTAMP'),
        ('submitted_at', 'TIMESTAMP'),
        ('quota_reserved_at', 'TIMESTAMP'),
        ('quota_country', 'TEXT'),
        ('retry_history', "TEXT NOT NULL DEFAULT '[]'"),
        *sms_billing.COLUMNS,
    ):
        if name not in columns:
            execute(f"ALTER TABLE sms_records ADD COLUMN {name} {definition}")
    execute("CREATE INDEX IF NOT EXISTS idx_sms_request ON sms_records(created_by,request_id)")
    execute("CREATE INDEX IF NOT EXISTS idx_sms_quota ON sms_records(created_by,COALESCE(quota_reserved_at,created_at))")
    execute("CREATE INDEX IF NOT EXISTS idx_sms_pending ON sms_records(COALESCE(dispatch_at,created_at)) WHERE status='pending'")


def _sms_report_source():
    """Filterable subset of sms_attempts. Retrieve full billing fields only after paging."""
    previous, number, _, _, retry_from = sms_billing._attempt_history_sql(True)
    return f"""(SELECT id,created_by,phone,contact_name,content,status,
                 COALESCE(submitted_at,sent_at,created_at) AS created_at,0::bigint AS retry_index
                 FROM sms_records
                 UNION ALL
                 SELECT s.id,s.created_by,s.phone,s.contact_name,s.content,'failed',
                        {previous},{number} {retry_from})"""


def _init_mail_billing(db):
    # Runtime deployments apply the same additive migration in runtime-grants.sql.
    if db.db_type == 'postgres':
        db.execute("ALTER TABLE email_records ADD COLUMN IF NOT EXISTS billed_micros BIGINT")
    elif 'billed_micros' not in [r[1] for r in db.execute("PRAGMA table_info(email_records)").fetchall()]:
        db.execute("ALTER TABLE email_records ADD COLUMN billed_micros BIGINT")
    db.execute("""CREATE TABLE IF NOT EXISTS mail_billing_baseline (
        id INTEGER PRIMARY KEY CHECK (id=1), micros BIGINT NOT NULL CHECK (micros>=0))""")
    db.execute("""INSERT INTO mail_billing_baseline(id,micros)
        VALUES (1,CAST(ROUND(COALESCE((SELECT unit_price FROM email_config ORDER BY id LIMIT 1),0)*1000000) AS BIGINT))
        ON CONFLICT(id) DO NOTHING""")
    db.commit()


def _sqlite_login_index(db):
    """Replace the legacy inline UNIQUE without changing IDs or foreign keys."""
    db.commit()
    fk = db.execute("PRAGMA foreign_keys").fetchone()[0]
    db.execute("PRAGMA foreign_keys=OFF")
    try:
        db.execute("BEGIN IMMEDIATE")
        ddl = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'").fetchone()[0]
        updated = re.sub(r'\busername\s+TEXT\s+UNIQUE\s+NOT\s+NULL\b',
                         'username TEXT NOT NULL', ddl, flags=re.I)
        if updated != ddl:
            objects = db.execute("""SELECT sql FROM sqlite_master WHERE tbl_name='users'
                AND type IN ('index','trigger') AND sql IS NOT NULL""").fetchall()
            seq = db.execute("SELECT seq FROM sqlite_sequence WHERE name='users'").fetchone()
            db.execute('CREATE TABLE users_rebuild_login ' + updated[updated.index('('):])
            db.execute('INSERT INTO users_rebuild_login SELECT * FROM users')
            db.execute('DROP TABLE users')
            db.execute('ALTER TABLE users_rebuild_login RENAME TO users')
            if seq:
                db.execute("UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name='users'", (seq[0],))
            for item in objects:
                db.execute(item[0])
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS users_live_username
                      ON users(username) WHERE deleted_at IS NULL""")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        if fk:
            db.execute("PRAGMA foreign_keys=ON")


def init_db():
    """Initialize database schema. Supports both SQLite and PostgreSQL."""
    db_type = get_db_type()

    if db_type == 'postgres':
        import psycopg2
        conn = psycopg2.connect(app.config['DATABASE_URL'])
        conn.autocommit = True
        cur = conn.cursor()
        # Same UTC session rule as get_db(): the schema backfills and any
        # DEFAULT NOW() value written during bootstrap must be naive UTC.
        cur.execute("SET TIME ZONE 'UTC'")
        # Serialize the whole bootstrap across the many Gunicorn workers that
        # boot simultaneously. Workers queue on a session-level advisory lock;
        # the first one performs CREATE/migration/backfill, the rest wait and,
        # once they enter, find every column/index already present and skip the
        # expensive one-time work (guarded by column-existence checks). This is
        # safe on a brand-new empty DB and prevents concurrent DDL/backfill from
        # saturating the single-CPU Postgres during every restart.
        cur.execute("SET lock_timeout = '120000'")
        cur.execute("SELECT pg_advisory_lock(hashtext('sms_platform_init_db'))")
        _got_init_lock = True
        # Full schema matching SQLite version
        cur.execute("""
            CREATE TABLE IF NOT EXISTS user_categories (
                id SERIAL PRIMARY KEY,
                name VARCHAR(100) UNIQUE NOT NULL,
                retention_days INTEGER NOT NULL DEFAULT 0,
                is_default BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                username VARCHAR(255) NOT NULL,
                password_hash VARCHAR(255) NOT NULL,
                full_name VARCHAR(255) NOT NULL DEFAULT '',
                role VARCHAR(20) NOT NULL DEFAULT 'team_member',
                team_creator_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                category_id INTEGER REFERENCES user_categories(id) ON DELETE SET NULL,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                daily_limit INTEGER DEFAULT 0,
                permissions TEXT DEFAULT '',
                extnumber VARCHAR(50) DEFAULT NULL,
                country VARCHAR(5) DEFAULT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS contact_groups (
                id SERIAL PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                description TEXT DEFAULT '',
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS contacts (
                id SERIAL PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                phone VARCHAR(50) NOT NULL,
                notes TEXT DEFAULT '',
                remark TEXT DEFAULT '',
                group_id INTEGER REFERENCES contact_groups(id) ON DELETE SET NULL,
                app_name VARCHAR(255) DEFAULT '',
                amount NUMERIC(14,2) DEFAULT 0,
                discount_amount NUMERIC(14,2) DEFAULT 0,
                payment_link TEXT DEFAULT '',
                email VARCHAR(255) DEFAULT '',
                next_follow_up_at TIMESTAMP DEFAULT NULL,
                follow_up_note TEXT DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS templates (
                id SERIAL PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                content TEXT NOT NULL,
                category VARCHAR(50) DEFAULT 'general',
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS email_config (
                id SERIAL PRIMARY KEY,
                provider VARCHAR(40) DEFAULT 'custom',
                host VARCHAR(255) DEFAULT '',
                port INTEGER DEFAULT 587,
                use_ssl BOOLEAN DEFAULT FALSE,
                use_tls BOOLEAN DEFAULT TRUE,
                username VARCHAR(255) DEFAULT '',
                password VARCHAR(255) DEFAULT '',
                from_email VARCHAR(255) DEFAULT '',
                from_name VARCHAR(255) DEFAULT '',
                unit_price NUMERIC(14,4) NOT NULL DEFAULT 0,
                is_active BOOLEAN DEFAULT TRUE,
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS email_fixed_template (
                id INTEGER PRIMARY KEY,
                subject VARCHAR(500) NOT NULL DEFAULT '',
                body TEXT NOT NULL DEFAULT '',
                enabled BOOLEAN NOT NULL DEFAULT FALSE,
                updated_by VARCHAR(255) DEFAULT '',
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS sms_billing_prices (
                id SERIAL PRIMARY KEY,
                country VARCHAR(20) NOT NULL UNIQUE,
                country_name VARCHAR(40) DEFAULT '',
                unit_price NUMERIC(14,4) NOT NULL DEFAULT 0,
                is_active BOOLEAN DEFAULT TRUE,
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS email_records (
                id SERIAL PRIMARY KEY,
                recipient_email VARCHAR(255) NOT NULL,
                contact_name VARCHAR(255) DEFAULT '',
                subject VARCHAR(500) DEFAULT '',
                body TEXT DEFAULT '',
                from_email VARCHAR(255) DEFAULT '',
                app_name VARCHAR(255) DEFAULT '',
                status VARCHAR(20) NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'sent', 'failed', 'simulated', 'suppressed')),
                error_msg TEXT DEFAULT '',
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                job_id VARCHAR(40) DEFAULT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                sent_at TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS email_app_senders (
                id SERIAL PRIMARY KEY,
                app_name VARCHAR(255) NOT NULL,
                from_email VARCHAR(255) NOT NULL DEFAULT '',
                from_name VARCHAR(255) DEFAULT '',
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS email_replies (
                id SERIAL PRIMARY KEY,
                sender_email VARCHAR(255) NOT NULL,
                sender_name VARCHAR(255) DEFAULT '',
                recipient_email VARCHAR(255) DEFAULT '',
                subject VARCHAR(500) DEFAULT '',
                body TEXT DEFAULT '',
                original_record_id INTEGER REFERENCES email_records(id) ON DELETE SET NULL,
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                contact_id INTEGER REFERENCES contacts(id) ON DELETE SET NULL,
                is_read BOOLEAN NOT NULL DEFAULT FALSE,
                message_id VARCHAR(500) DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS sms_records (
                id SERIAL PRIMARY KEY,
                phone VARCHAR(50) NOT NULL,
                contact_name VARCHAR(255) DEFAULT '',
                content TEXT NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'sent', 'failed', 'scheduled', 'delivered', 'verifying')),
                msgid VARCHAR(255) DEFAULT '',
                api_code INTEGER DEFAULT 0,
                api_msg TEXT DEFAULT '',
                api_config_id INTEGER,
                dr_state INTEGER DEFAULT 0,
                dr_checked_at TIMESTAMP,
                delivered_at TIMESTAMP,
                billed_segments INTEGER NOT NULL DEFAULT 1,
                scheduled_at TIMESTAMP,
                sent_at TIMESTAMP,
                request_id VARCHAR(64) DEFAULT '',
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS system_settings (
                key VARCHAR(100) PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS stats_cache (
                cache_key VARCHAR(255) PRIMARY KEY,
                payload TEXT NOT NULL,
                expires_at BIGINT NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_stats_cache_expires ON stats_cache(expires_at);

            CREATE TABLE IF NOT EXISTS sms_api_configs (
                id SERIAL PRIMARY KEY,
                name VARCHAR(255) NOT NULL UNIQUE,
                country VARCHAR(10) NOT NULL DEFAULT '',
                domain VARCHAR(500) DEFAULT '',
                spid VARCHAR(255) DEFAULT '',
                api_pwd VARCHAR(255) DEFAULT '',
                sender_name VARCHAR(255) DEFAULT '',
                unit_price NUMERIC(14,4) DEFAULT 0,
                is_active BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS sms_config (
                id SERIAL PRIMARY KEY,
                domain VARCHAR(500) DEFAULT '',
                spid VARCHAR(255) DEFAULT '',
                api_pwd VARCHAR(255) DEFAULT '',
                sender_name VARCHAR(255) DEFAULT '',
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS send_logs (
                id SERIAL PRIMARY KEY,
                action VARCHAR(100) NOT NULL,
                details TEXT DEFAULT '',
                status VARCHAR(20) NOT NULL DEFAULT 'info',
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS role_permissions (
                role VARCHAR(40) PRIMARY KEY,
                permissions TEXT NOT NULL DEFAULT '',
                label VARCHAR(120) NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS short_links (
                id SERIAL PRIMARY KEY,
                code VARCHAR(16) NOT NULL UNIQUE,
                original_url TEXT NOT NULL,
                hit_count INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                last_hit_at TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS team_config (
                id SERIAL PRIMARY KEY,
                team_admin_id INTEGER NOT NULL UNIQUE REFERENCES users(id),
                daily_sms_limit INTEGER DEFAULT 100,
                global_daily_sms_limit INTEGER DEFAULT 0,
                daily_email_limit INTEGER DEFAULT 0,
                global_daily_email_limit INTEGER DEFAULT 0,
                api_config_id INTEGER REFERENCES sms_api_configs(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS voice_config (
                id SERIAL PRIMARY KEY,
                provider VARCHAR(50) NOT NULL DEFAULT 'simulation',
                account_sid VARCHAR(255) DEFAULT '',
                auth_token VARCHAR(255) DEFAULT '',
                from_number VARCHAR(100) DEFAULT '',
                api_domain VARCHAR(500) DEFAULT '',
                voice_appid VARCHAR(255) DEFAULT '',
                voice_accesskey VARCHAR(255) DEFAULT '',
                voice_extnumber VARCHAR(100) DEFAULT '',
                ext_pool_mx VARCHAR(500) DEFAULT '',
                ext_pool_co VARCHAR(500) DEFAULT '',
                ext_pool_pe VARCHAR(500) DEFAULT '',
                api_domain_mx VARCHAR(500) DEFAULT '',
                appid_mx VARCHAR(255) DEFAULT '',
                accesskey_mx VARCHAR(255) DEFAULT '',
                from_number_mx VARCHAR(100) DEFAULT '',
                api_domain_co VARCHAR(500) DEFAULT '',
                appid_co VARCHAR(255) DEFAULT '',
                accesskey_co VARCHAR(255) DEFAULT '',
                from_number_co VARCHAR(100) DEFAULT '',
                api_domain_pe VARCHAR(500) DEFAULT '',
                appid_pe VARCHAR(255) DEFAULT '',
                accesskey_pe VARCHAR(255) DEFAULT '',
                from_number_pe VARCHAR(100) DEFAULT '',
                voice_token VARCHAR(255) DEFAULT '',
                voice_token_expiry BIGINT DEFAULT 0,
                token_mx VARCHAR(255) DEFAULT '',
                token_mx_expiry BIGINT DEFAULT 0,
                token_co VARCHAR(255) DEFAULT '',
                token_co_expiry BIGINT DEFAULT 0,
                token_pe VARCHAR(255) DEFAULT '',
                token_pe_expiry BIGINT DEFAULT 0,
                country VARCHAR(5) DEFAULT '',
                extra TEXT DEFAULT '',
                is_active BOOLEAN DEFAULT TRUE,
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS voice_configs (
                id SERIAL PRIMARY KEY,
                name VARCHAR(100) NOT NULL,
                country VARCHAR(5) NOT NULL DEFAULT '',
                provider VARCHAR(50) NOT NULL DEFAULT 'infin8linx',
                api_domain VARCHAR(500) DEFAULT '',
                voice_appid VARCHAR(255) DEFAULT '',
                voice_accesskey VARCHAR(255) DEFAULT '',
                from_number VARCHAR(100) DEFAULT '',
                dest_prefix VARCHAR(20) DEFAULT '',
                voice_scheme VARCHAR(10) NOT NULL DEFAULT 'https',
                voice_token VARCHAR(255) DEFAULT '',
                voice_token_expiry BIGINT DEFAULT 0,
                is_active BOOLEAN DEFAULT TRUE,
                updated_at TIMESTAMP NOT NULL DEFAULT NOW(),
                UNIQUE(country)
            );

            CREATE TABLE IF NOT EXISTS voice_records (
                id SERIAL PRIMARY KEY,
                phone VARCHAR(50) NOT NULL,
                contact_name VARCHAR(255) DEFAULT '',
                script TEXT NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','initiated','ringing','answered','completed','failed','no-answer','busy','canceled')),
                call_sid VARCHAR(255) DEFAULT '',
                provider VARCHAR(50) DEFAULT '',
                extnumber VARCHAR(100) DEFAULT '',
                country VARCHAR(5) DEFAULT '',
                customuuid VARCHAR(64) DEFAULT '',
                provider_uuid VARCHAR(64) DEFAULT '',
                record_file VARCHAR(255) DEFAULT '',
                hangupcause INTEGER DEFAULT 0,
                answer_at TIMESTAMP,
                duration INTEGER DEFAULT 0,
                price NUMERIC(12,4) DEFAULT 0,
                error_msg TEXT DEFAULT '',
                initiated_at TIMESTAMP,
                finished_at TIMESTAMP,
                callback_received_at TIMESTAMP,
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            );
        """)

        # extensions catalog (per-country extension numbers)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS extensions (
                id SERIAL PRIMARY KEY,
                extnumber VARCHAR(100) NOT NULL,
                country VARCHAR(5) NOT NULL DEFAULT '',
                assigned_to INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                UNIQUE(extnumber, country)
            );
        """)

        # Migrations for existing databases - add missing columns
        def pg_column_exists(table, column):
            cur.execute("SELECT 1 FROM information_schema.columns WHERE table_schema=current_schema() "
                        "AND table_name=%s AND column_name=%s", (table, column))
            return cur.fetchone() is not None

        def pg_table_exists(table):
            cur.execute("SELECT 1 FROM information_schema.tables WHERE table_name=%s" , (table,))
            return cur.fetchone() is not None


        # user_categories (clasificacion de empleados + retencion de contactos)
        if not pg_table_exists('user_categories'):
            cur.execute("""
                CREATE TABLE user_categories (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(100) UNIQUE NOT NULL,
                    retention_days INTEGER NOT NULL DEFAULT 0,
                    is_default BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
                )
            """)
        if not pg_column_exists('users', 'category_id'):
            cur.execute("ALTER TABLE users ADD COLUMN category_id INTEGER REFERENCES user_categories(id) ON DELETE SET NULL")

        # email queue: job linkage + attempt counter; queue/jobs/suppression tables
        if not pg_column_exists('email_records', 'job_id'):
            cur.execute("ALTER TABLE email_records ADD COLUMN job_id VARCHAR(40) DEFAULT NULL")
        if not pg_column_exists('email_records', 'attempts'):
            cur.execute("ALTER TABLE email_records ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
        # per-APP sender address: which mailbox sent each record + the contact's APP
        if not pg_column_exists('email_records', 'from_email'):
            cur.execute("ALTER TABLE email_records ADD COLUMN from_email VARCHAR(255) DEFAULT ''")
        if not pg_column_exists('email_records', 'app_name'):
            cur.execute("ALTER TABLE email_records ADD COLUMN app_name VARCHAR(255) DEFAULT ''")
        cur.execute("""CREATE TABLE IF NOT EXISTS email_app_senders (
                id SERIAL PRIMARY KEY,
                app_name VARCHAR(255) NOT NULL,
                from_email VARCHAR(255) NOT NULL DEFAULT '',
                from_name VARCHAR(255) DEFAULT '',
                team_creator_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            )""")
        if not pg_column_exists('email_app_senders', 'team_creator_id'):
            cur.execute("ALTER TABLE email_app_senders ADD COLUMN team_creator_id INTEGER REFERENCES users(id) ON DELETE SET NULL")
        cur.execute("""CREATE UNIQUE INDEX IF NOT EXISTS email_sender_team_app ON email_app_senders(team_creator_id,lower(trim(app_name))) WHERE team_creator_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS email_sender_global_app ON email_app_senders(lower(trim(app_name))) WHERE team_creator_id IS NULL;
ALTER TABLE email_app_senders DROP CONSTRAINT IF EXISTS email_app_senders_app_name_key;
ALTER TABLE email_records ADD COLUMN IF NOT EXISTS sender_display_name TEXT;""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_email_records_job ON email_records(job_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_email_records_status ON email_records(status)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_email_records_creator ON email_records(created_by, created_at)")
        # email_config: global email unit price (facturacion global, no por pais).
        if not pg_column_exists('email_config', 'unit_price'):
            cur.execute("ALTER TABLE email_config ADD COLUMN unit_price NUMERIC(14,4) NOT NULL DEFAULT 0")
        cur.execute("""CREATE TABLE IF NOT EXISTS email_jobs (
                job_id VARCHAR(40) PRIMARY KEY,
                status VARCHAR(30) NOT NULL DEFAULT 'queued',
                total INTEGER NOT NULL DEFAULT 0,
                sent INTEGER NOT NULL DEFAULT 0,
                failed INTEGER NOT NULL DEFAULT 0,
                suppressed INTEGER NOT NULL DEFAULT 0,
                simulated BOOLEAN NOT NULL DEFAULT FALSE,
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                error_msg TEXT DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                started_at TIMESTAMP,
                finished_at TIMESTAMP
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_email_jobs_creator ON email_jobs(created_by, created_at)")
        cur.execute("""CREATE TABLE IF NOT EXISTS email_suppressions (
                id SERIAL PRIMARY KEY,
                email VARCHAR(255) NOT NULL UNIQUE,
                reason VARCHAR(20) NOT NULL DEFAULT 'bounce',
                detail TEXT DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            )""")
        # Broaden the status check constraint to include pending/suppressed on pre-existing tables.
        cur.execute("""DO $$ BEGIN
                ALTER TABLE email_records DROP CONSTRAINT IF EXISTS email_records_status_check;
                ALTER TABLE email_records ADD CONSTRAINT email_records_status_check
                    CHECK (status IN ('pending','sent','failed','simulated','suppressed'));
            EXCEPTION WHEN OTHERS THEN NULL; END $$;""")
        # 'completed_with_errors' is 21 chars; the original VARCHAR(20) truncated it on PostgreSQL.
        cur.execute("ALTER TABLE email_jobs ALTER COLUMN status TYPE VARCHAR(30)")

        # email_replies: optional link to the contact who wrote back.
        if not pg_column_exists('email_replies', 'contact_id'):
            cur.execute("ALTER TABLE email_replies ADD COLUMN contact_id INTEGER REFERENCES contacts(id) ON DELETE SET NULL")

        cur.execute("""ALTER TABLE sms_api_configs ADD COLUMN IF NOT EXISTS sms_format TEXT NOT NULL DEFAULT '00';
ALTER TABLE sms_api_configs ADD COLUMN IF NOT EXISTS sms_prefix TEXT NOT NULL DEFAULT '';
""")
        # sms_api_configs: per-country SMS unit price (facturacion por pais).
        if not pg_column_exists('sms_api_configs', 'unit_price'):
            cur.execute("ALTER TABLE sms_api_configs ADD COLUMN unit_price NUMERIC(14,4) DEFAULT 0")
        # team_config: team default country for SMS routing/pricing (mx/co/pe).
        if not pg_column_exists('team_config', 'country'):
            cur.execute("ALTER TABLE team_config ADD COLUMN country VARCHAR(5) DEFAULT ''")
        # team_config: global daily SMS limit (system-wide cap on members)
        if not pg_column_exists('team_config', 'global_daily_sms_limit'):
            cur.execute("ALTER TABLE team_config ADD COLUMN global_daily_sms_limit INTEGER DEFAULT 0")
        # team_config: per-team daily EMAIL limit + global daily EMAIL cap
        if not pg_column_exists('team_config', 'daily_email_limit'):
            cur.execute("ALTER TABLE team_config ADD COLUMN daily_email_limit INTEGER DEFAULT 0")
        if not pg_column_exists('team_config', 'global_daily_email_limit'):
            cur.execute("ALTER TABLE team_config ADD COLUMN global_daily_email_limit INTEGER DEFAULT 0")

        # sms_records: delivery-receipt reconciliation columns + status 'delivered'.
        if not pg_column_exists('sms_records', 'api_config_id'):
            cur.execute("ALTER TABLE sms_records ADD COLUMN api_config_id INTEGER")
        if not pg_column_exists('sms_records', 'dr_state'):
            cur.execute("ALTER TABLE sms_records ADD COLUMN dr_state INTEGER DEFAULT 0")
        if not pg_column_exists('sms_records', 'dr_checked_at'):
            cur.execute("ALTER TABLE sms_records ADD COLUMN dr_checked_at TIMESTAMP")
        if not pg_column_exists('sms_records', 'delivered_at'):
            cur.execute("ALTER TABLE sms_records ADD COLUMN delivered_at TIMESTAMP")
        if not pg_column_exists('sms_records', 'request_id'):
            cur.execute("ALTER TABLE sms_records ADD COLUMN request_id VARCHAR(64) DEFAULT ''")
        cur.execute("SELECT * FROM sms_records LIMIT 0")
        _sms_dispatch_schema(cur.execute, {c[0] for c in cur.description})
        cur.execute(extension_keys.SCHEMA)
        if not pg_column_exists('sms_records', 'billed_segments'):
            cur.execute("ALTER TABLE sms_records ADD COLUMN billed_segments INTEGER NOT NULL DEFAULT 1")
            # One-time backfill: re-rate historical rows with the commercial rule.
            # Do it in ONE short transaction with executemany (instead of thousands
            # of auto-committed round trips) to minimize lock/CPU while other
            # Gunicorn workers queue on the advisory lock.
            cur.execute("SELECT id, content FROM sms_records")
            _backfill = [(sms_billing_segments(content or ''), rid) for rid, content in cur.fetchall()]
            if _backfill:
                cur.execute("BEGIN")
                try:
                    cur.executemany(
                        "UPDATE sms_records SET billed_segments=%s WHERE id=%s", _backfill)
                    cur.execute("COMMIT")
                except Exception:
                    cur.execute("ROLLBACK")
                    raise
            # Speed up dashboard SUM / group-by aggregation.
            cur.execute("CREATE INDEX IF NOT EXISTS idx_sms_records_creator_segments ON sms_records(created_by, billed_segments)")
        # Bounded contact-list aggregation: index the aggregation columns so the
        # 180-day window GROUP BY on the large history tables stays cheap.
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sms_records_created_at ON sms_records(created_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sms_records_phone ON sms_records(phone)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_voice_records_phone ON voice_records(phone)")
        # Widen the status CHECK constraint to allow 'delivered' (final delivery).
        cur.execute("""
            SELECT conname FROM pg_constraint
            WHERE conrelid='sms_records'::regclass AND contype='c'
              AND pg_get_constraintdef(oid) LIKE '%status%'
            LIMIT 1
        """)
        row = cur.fetchone()
        conname = row[0] if row else None
        if conname:
            cur.execute("""
                SELECT pg_get_constraintdef(oid) FROM pg_constraint
                WHERE conrelid='sms_records'::regclass AND conname=%s
            """, (conname,))
            defn = cur.fetchone()[0]
            if ('delivered' not in defn) or ('verifying' not in defn):
                cur.execute(f'ALTER TABLE sms_records DROP CONSTRAINT "{conname}"')
                cur.execute("ALTER TABLE sms_records ADD CONSTRAINT sms_records_status_check CHECK(status IN ('pending','sent','failed','scheduled','delivered','verifying'))")
        cur.execute("SELECT id FROM user_categories WHERE is_default=TRUE LIMIT 1")
        if cur.fetchone() is None:
            cur.execute(
                "INSERT INTO user_categories (name, retention_days, is_default) VALUES (%s, %s, TRUE)",
                ('General', 7)
            )

        # Migration: retention days must be within 1..7. Clamp existing rows.
        try:
            cur.execute(
                "UPDATE user_categories SET retention_days = 7 WHERE retention_days > 7 "
                "OR retention_days < 1 OR retention_days IS NULL"
            )
        except Exception as _e:
            print(f"Clamp retention_days (PG) warning: {_e}")
            try:
                conn.rollback()
            except Exception:
                pass

        # users migrations
        if not pg_column_exists('users', 'team_creator_id'):
            cur.execute("ALTER TABLE users ADD COLUMN team_creator_id INTEGER REFERENCES users(id) ON DELETE SET NULL")
        if not pg_column_exists('users', 'daily_limit'):
            cur.execute("ALTER TABLE users ADD COLUMN daily_limit INTEGER DEFAULT 0")
        if not pg_column_exists('users', 'permissions'):
            cur.execute("ALTER TABLE users ADD COLUMN permissions TEXT DEFAULT ''")
        if not pg_column_exists('users', 'last_login_ip'):
            cur.execute("ALTER TABLE users ADD COLUMN last_login_ip TEXT DEFAULT ''")
        if not pg_column_exists('users', 'last_login_at'):
            cur.execute("ALTER TABLE users ADD COLUMN last_login_at TEXT DEFAULT NULL")
        if not pg_column_exists('users', 'session_token'):
            cur.execute("ALTER TABLE users ADD COLUMN session_token TEXT DEFAULT ''")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMP")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS deleted_by INTEGER")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_live_username ON users(username) WHERE deleted_at IS NULL")
        cur.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS users_username_key")
        # role_permissions: add display label (custom roles created by admin)
        if not pg_column_exists('role_permissions', 'label'):
            cur.execute("ALTER TABLE role_permissions ADD COLUMN label VARCHAR(120) NOT NULL DEFAULT ''")
        # Update role check constraint - allow custom roles (e.g. data analysts)
        # created by the system admin. Drop the legacy 3-role CHECK so custom
        # role keys (like 'data_specialist') can be stored.
        try:
            cur.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check")
            cur.execute("UPDATE users SET role='team_member' WHERE role='employee'")
        except Exception:
            pass

        # contacts migrations
        if not pg_column_exists('contacts', 'remark'):
            cur.execute("ALTER TABLE contacts ADD COLUMN remark TEXT DEFAULT ''")
        if not pg_column_exists('contacts', 'created_by'):
            cur.execute("ALTER TABLE contacts ADD COLUMN created_by INTEGER")
        if not pg_column_exists('contacts', 'app_name'):
            cur.execute("ALTER TABLE contacts ADD COLUMN app_name VARCHAR(255) DEFAULT ''")
        if not pg_column_exists('contacts', 'amount'):
            cur.execute("ALTER TABLE contacts ADD COLUMN amount NUMERIC(14,2) DEFAULT 0")
        if not pg_column_exists('contacts', 'discount_amount'):
            cur.execute("ALTER TABLE contacts ADD COLUMN discount_amount NUMERIC(14,2) DEFAULT 0")
        if not pg_column_exists('contacts', 'payment_link'):
            cur.execute("ALTER TABLE contacts ADD COLUMN payment_link TEXT DEFAULT ''")
        if not pg_column_exists('contacts', 'email'):
            cur.execute("ALTER TABLE contacts ADD COLUMN email VARCHAR(255) DEFAULT ''")
        if not pg_column_exists('contacts', 'next_follow_up_at'):
            cur.execute("ALTER TABLE contacts ADD COLUMN next_follow_up_at TIMESTAMP DEFAULT NULL")
        if not pg_column_exists('contacts', 'follow_up_note'):
            cur.execute("ALTER TABLE contacts ADD COLUMN follow_up_note TEXT DEFAULT ''")

        # contact_groups migrations: created_by lets members validate ownership of a group.
        if not pg_column_exists('contact_groups', 'created_by'):
            cur.execute("ALTER TABLE contact_groups ADD COLUMN created_by INTEGER REFERENCES users(id) ON DELETE SET NULL")

        # sms_records migrations
        if not pg_column_exists('sms_records', 'msgid'):
            cur.execute("ALTER TABLE sms_records ADD COLUMN msgid VARCHAR(255) DEFAULT ''")
        if not pg_column_exists('sms_records', 'api_code'):
            cur.execute("ALTER TABLE sms_records ADD COLUMN api_code INTEGER DEFAULT 0")
        if not pg_column_exists('sms_records', 'api_msg'):
            cur.execute("ALTER TABLE sms_records ADD COLUMN api_msg TEXT DEFAULT ''")
        sms_billing.install_views(cur.execute, True)

        # voice_config migrations (infin8linx provider fields).
        # Each entry is (column, base SQL type). The DEFAULT is appended below
        # (BIGINT -> 0, everything else -> '') so the type must NOT already
        # contain a DEFAULT clause (that would yield "TYPE DEFAULT x DEFAULT y",
        # invalid SQL, which crashes worker startup on existing PostgreSQL DBs).
        for _col, _type in (
            ('voice_appid', 'VARCHAR(255)'),
            ('voice_accesskey', 'VARCHAR(255)'),
            ('voice_extnumber', 'VARCHAR(100)'),
            ('ext_pool_mx', 'VARCHAR(500)'),
            ('ext_pool_co', 'VARCHAR(500)'),
            ('ext_pool_pe', 'VARCHAR(500)'),
            ('voice_token', 'VARCHAR(255)'),
            ('voice_token_expiry', 'BIGINT'),
            # Per-country Infinity credentials/pools
            ('api_domain_mx', 'VARCHAR(500)'),
            ('appid_mx', 'VARCHAR(255)'),
            ('accesskey_mx', 'VARCHAR(255)'),
            ('from_number_mx', 'VARCHAR(100)'),
            ('api_domain_co', 'VARCHAR(500)'),
            ('appid_co', 'VARCHAR(255)'),
            ('accesskey_co', 'VARCHAR(255)'),
            ('from_number_co', 'VARCHAR(100)'),
            ('api_domain_pe', 'VARCHAR(500)'),
            ('appid_pe', 'VARCHAR(255)'),
            ('accesskey_pe', 'VARCHAR(255)'),
            ('from_number_pe', 'VARCHAR(100)'),
            ('token_mx', 'VARCHAR(255)'),
            ('token_mx_expiry', 'BIGINT'),
            ('token_co', 'VARCHAR(255)'),
            ('token_co_expiry', 'BIGINT'),
            ('token_pe', 'VARCHAR(255)'),
            ('token_pe_expiry', 'BIGINT'),
            ('country', 'VARCHAR(5)'),
        ):
            if not pg_column_exists('voice_config', _col):
                _default = '0' if _type.upper().startswith('BIGINT') else "''"
                cur.execute(f"ALTER TABLE voice_config ADD COLUMN {_col} {_type} DEFAULT {_default}")
        if not pg_column_exists('voice_records', 'extnumber'):
            cur.execute("ALTER TABLE voice_records ADD COLUMN extnumber VARCHAR(100) DEFAULT ''")
        if not pg_column_exists('voice_records', 'country'):
            cur.execute("ALTER TABLE voice_records ADD COLUMN country VARCHAR(5) DEFAULT ''")
        # voice_records: CDR/callback correlation and call outcome fields
        if not pg_column_exists('voice_records', 'customuuid'):
            cur.execute("ALTER TABLE voice_records ADD COLUMN customuuid VARCHAR(64) DEFAULT ''")
        if not pg_column_exists('voice_records', 'provider_uuid'):
            cur.execute("ALTER TABLE voice_records ADD COLUMN provider_uuid VARCHAR(64) DEFAULT ''")
        if not pg_column_exists('voice_records', 'record_file'):
            cur.execute("ALTER TABLE voice_records ADD COLUMN record_file VARCHAR(255) DEFAULT ''")
        if not pg_column_exists('voice_records', 'hangupcause'):
            cur.execute("ALTER TABLE voice_records ADD COLUMN hangupcause INTEGER DEFAULT 0")
        if not pg_column_exists('voice_records', 'answer_at'):
            cur.execute("ALTER TABLE voice_records ADD COLUMN answer_at TIMESTAMP")
        if not pg_column_exists('voice_records', 'callback_received_at'):
            cur.execute("ALTER TABLE voice_records ADD COLUMN callback_received_at TIMESTAMP")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_voice_records_customuuid ON voice_records(customuuid)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_voice_records_provider_uuid ON voice_records(provider_uuid)")
        # voice_configs: detected protocol (https by default; test connection
        # may persist 'http' if the provider answers plaintext on the port).
        if not pg_column_exists('voice_configs', 'voice_scheme'):
            cur.execute("ALTER TABLE voice_configs ADD COLUMN voice_scheme VARCHAR(10) NOT NULL DEFAULT 'https'")
        if not pg_column_exists('voice_configs', 'dest_prefix'):
            cur.execute("ALTER TABLE voice_configs ADD COLUMN dest_prefix VARCHAR(20) DEFAULT ''")

        # users: per-user fixed extension (asignacion de telefono/ext fija)
        if not pg_column_exists('users', 'extnumber'):
            cur.execute("ALTER TABLE users ADD COLUMN extnumber VARCHAR(50) DEFAULT NULL")
        if not pg_column_exists('users', 'country'):
            cur.execute("ALTER TABLE users ADD COLUMN country VARCHAR(5) DEFAULT NULL")
        if not pg_column_exists('users', 'category_id'):
            cur.execute("ALTER TABLE users ADD COLUMN category_id INTEGER REFERENCES user_categories(id) ON DELETE SET NULL")

        # Create default admin
        cur.execute("SELECT id FROM users WHERE username='admin'")
        if cur.fetchone() is None:
            pw_hash = hashlib.sha256('admin123'.encode()).hexdigest()
            cur.execute(
                "INSERT INTO users (username, password_hash, full_name, role) VALUES (%s, %s, %s, %s)",
                ('admin', pw_hash, 'Administrador', 'admin')
            )
        # Create default sms_config
        cur.execute("SELECT id FROM sms_config LIMIT 1")
        if cur.fetchone() is None:
            cur.execute("INSERT INTO sms_config (domain, spid, api_pwd, sender_name) VALUES ('', '', '', '')")
        # Create default sms_api_configs
        cur.execute("SELECT id FROM sms_api_configs LIMIT 1")
        if cur.fetchone() is None:
            # Try to migrate from sms_config
            cur.execute("SELECT domain, spid, api_pwd, sender_name FROM sms_config LIMIT 1")
            old = cur.fetchone()
            if old:
                cur.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Mexico', 'MX', %s, %s, %s, %s)",
                            (old[0] or '', old[1] or '', old[2] or '', old[3] or ''))
            else:
                cur.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Mexico', 'MX', '', '', '', '')")
            cur.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Colombia', 'CO', '', '', '', '')")
        # Create default role_permissions. Seed team_admin/team_member with
        # sensible defaults so fresh installs do not show a blank sidebar;
        # admin permissions are hard-coded in /api/auth/me.
        cur.execute("SELECT role FROM role_permissions LIMIT 1")
        if cur.fetchone() is None:
            cur.execute("INSERT INTO role_permissions (role, permissions) VALUES (%s, %s)",
                        ('admin', '[]'))
            cur.execute("INSERT INTO role_permissions (role, permissions) VALUES (%s, %s)",
                        ('team_admin', json.dumps(DEFAULT_ROLE_PERMISSIONS['team_admin'])))
            cur.execute("INSERT INTO role_permissions (role, permissions) VALUES (%s, %s)",
                        ('team_member', json.dumps(DEFAULT_ROLE_PERMISSIONS['team_member'])))
        # Create default voice_config
        cur.execute("SELECT id FROM voice_config LIMIT 1")
        if cur.fetchone() is None:
            cur.execute("INSERT INTO voice_config (provider, account_sid, auth_token, from_number, is_active) VALUES ('simulation', '', '', '', TRUE)")

        # Seed voice_configs (one row per country, like sms_api_configs) and
        # migrate any per-country values from the legacy single voice_config row.
        cur.execute("SELECT COUNT(*) AS cnt FROM voice_configs")
        _cnt_row = cur.fetchone()
        _cnt = _cnt_row['cnt'] if isinstance(_cnt_row, dict) else (_cnt_row[0] if _cnt_row else 0)
        if _cnt == 0:
            cur.execute(
                "SELECT api_domain_mx, appid_mx, accesskey_mx, from_number_mx, token_mx, token_mx_expiry,"
                " api_domain_co, appid_co, accesskey_co, from_number_co, token_co, token_co_expiry,"
                " api_domain_pe, appid_pe, accesskey_pe, from_number_pe, token_pe, token_pe_expiry"
                " FROM voice_config ORDER BY id LIMIT 1"
            )
            legacy = cur.fetchone()
            defaults = [
                ('Mexico', 'mx'), ('Colombia', 'co'), ('Peru', 'pe'),
            ]
            offsets = {'mx': 0, 'co': 6, 'pe': 12}
            for name, cc in defaults:
                off = offsets[cc]
                domain = (legacy[off + 0] if legacy else '') or ''
                appid = (legacy[off + 1] if legacy else '') or ''
                accesskey = (legacy[off + 2] if legacy else '') or ''
                from_num = (legacy[off + 3] if legacy else '') or ''
                token = (legacy[off + 4] if legacy else '') or ''
                token_exp = int(legacy[off + 5] or 0) if legacy else 0
                provider = 'infin8linx' if (domain and appid and accesskey) else 'simulation'
                cur.execute(
                    "INSERT INTO voice_configs (name, country, provider, api_domain, voice_appid, voice_accesskey,"
                    " from_number, voice_token, voice_token_expiry, is_active) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,TRUE)",
                    (name, cc, provider, domain, appid, accesskey, from_num, token, token_exp)
                )

        # Performance indexes (idempotent). Critical for large teams:
        # the send_logs page and SMS records/statistics pages sort/filter by
        # these columns. Without indexes every request does a full table scan
        # and sort, which degrades linearly with row count.
        index_statements = [
            # Activity logs (admin log page): ORDER BY created_at DESC
            "CREATE INDEX IF NOT EXISTS idx_send_logs_created_at ON send_logs(created_at DESC)",
            # SMS records: list filtering by owner + time range, plus scheduling
            "CREATE INDEX IF NOT EXISTS idx_sms_records_created_by ON sms_records(created_by)",
            "CREATE INDEX IF NOT EXISTS idx_sms_records_creator_segments ON sms_records(created_by, billed_segments)",
            "CREATE INDEX IF NOT EXISTS idx_sms_records_created_at ON sms_records(created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_sms_records_status_created_at ON sms_records(status, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_sms_records_status_sent_at ON sms_records(status, sent_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_sms_records_scheduled ON sms_records(status, scheduled_at)",
            # Contacts/groups lookups used by team-scoped queries
            "CREATE INDEX IF NOT EXISTS idx_contacts_created_by ON contacts(created_by)",
            "CREATE INDEX IF NOT EXISTS idx_contacts_group_id ON contacts(group_id)",
            "CREATE INDEX IF NOT EXISTS idx_voice_records_created_by ON voice_records(created_by)",
            "CREATE INDEX IF NOT EXISTS idx_voice_records_created_at ON voice_records(created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_voice_records_status_created_at ON voice_records(status, created_at DESC)",
        ]
        # Use a session-level advisory lock so that multiple Gunicorn workers
        # booting at the same time do not race to create identically named
        # indexes (CREATE INDEX IF NOT EXISTS is not concurrency-safe under
        # concurrent DDL). Only one worker proceeds; others block here then
        # find all indexes already present.
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('sms_platform_init_indexes'))")
        for stmt in index_statements:
            try:
                cur.execute(stmt)
            except Exception as e:
                # A missing table/column shouldn't block startup.
                print(f"Index warning: {e}")
        conn.commit()
        staff_schema.init(DBWrapper(conn, "postgres"))
        access_policy.init_policy(DBWrapper(conn, "postgres"))
        _init_mail_billing(DBWrapper(conn, "postgres"))
        infinity_archive.init(DBWrapper(conn, "postgres"))
        mail_guard.init(DBWrapper(conn, "postgres"))
        work_watch.init(DBWrapper(conn, "postgres"))
        # Release the bootstrap session-level advisory lock so the next worker
        # waiting on it can proceed (the connection close would also release it).
        try:
            cur.execute("SELECT pg_advisory_unlock(hashtext('sms_platform_init_db'))")
        except Exception:
            pass
        # Migration (legacy SMS country): normalise any sms_api_configs.country
        # that stored a display name / empty value instead of the ISO code, so
        # the country-driven lookup (get_sms_config_for_country) can always
        # resolve them. Idempotent; only touches rows whose value is not an
        # ISO code. Mirrors the JS _countryFromNameOrCode inference.
        _sms_country_norm_pg = (
            "UPDATE sms_api_configs SET country = CASE %s ELSE country END"
            % " ".join(
                "WHEN LOWER(BTRIM(country)) IN (%s) THEN '%s'" % (
                    ','.join("'" + a + "'" for a in aliases), iso
                ) for iso, aliases in (
                    ('mx', ('mexico', 'mex', 'méx')),
                    ('co', ('colombia', 'col')),
                    ('pe', ('peru', 'per')),
                    ('ar', ('argentina', 'arg')),
                )
            )
        )
        # Only touch rows that actually hold a legacy display name; already-ISO
        # rows (e.g. 'MX') are left untouched (no accidental NULL writes).
        _sms_country_norm_pg += (
            " WHERE LOWER(BTRIM(country)) IN "
            "('mexico','mex','méx','colombia','col','peru','per','argentina','arg')"
        )
        try:
            cur.execute(_sms_country_norm_pg)
            conn.commit()
        except Exception as e:
            print(f"Normalise SMS country (PG) warning: {e}")
            try:
                conn.rollback()
            except Exception:
                pass

        cur.close()
        conn.close()
    else:
        # SQLite
        db = sqlite3.connect(app.config['DATABASE'])
        db.executescript('''
            CREATE TABLE IF NOT EXISTS user_categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                retention_days INTEGER NOT NULL DEFAULT 0,
                is_default INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                full_name TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'team_member',
                team_creator_id INTEGER,
                category_id INTEGER,
                is_active INTEGER NOT NULL DEFAULT 1,
                daily_limit INTEGER DEFAULT 0,
                session_token TEXT DEFAULT '',
                extnumber TEXT DEFAULT NULL,
                country TEXT DEFAULT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (team_creator_id) REFERENCES users(id) ON DELETE SET NULL,
                FOREIGN KEY (category_id) REFERENCES user_categories(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS contact_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT DEFAULT '',
                created_by INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS contacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                notes TEXT DEFAULT '',
                remark TEXT DEFAULT '',
                group_id INTEGER,
                app_name TEXT DEFAULT '',
                amount REAL DEFAULT 0,
                discount_amount REAL DEFAULT 0,
                payment_link TEXT DEFAULT '',
                email TEXT DEFAULT '',
                next_follow_up_at TEXT DEFAULT NULL,
                follow_up_note TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (group_id) REFERENCES contact_groups(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS email_config (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT DEFAULT 'custom',
                host TEXT DEFAULT '',
                port INTEGER DEFAULT 587,
                use_ssl INTEGER DEFAULT 0,
                use_tls INTEGER DEFAULT 1,
                username TEXT DEFAULT '',
                password TEXT DEFAULT '',
                from_email TEXT DEFAULT '',
                from_name TEXT DEFAULT '',
                unit_price REAL NOT NULL DEFAULT 0,
                is_active INTEGER DEFAULT 1,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS email_fixed_template (
                id INTEGER PRIMARY KEY,
                subject TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 0,
                updated_by TEXT DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS sms_billing_prices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                country TEXT NOT NULL UNIQUE,
                country_name TEXT DEFAULT '',
                unit_price REAL NOT NULL DEFAULT 0,
                is_active INTEGER DEFAULT 1,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS email_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recipient_email TEXT NOT NULL,
                contact_name TEXT DEFAULT '',
                subject TEXT DEFAULT '',
                body TEXT DEFAULT '',
                from_email TEXT DEFAULT '',
                app_name TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'sent', 'failed', 'simulated', 'suppressed')),
                error_msg TEXT DEFAULT '',
                created_by INTEGER,
                job_id TEXT DEFAULT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                sent_at TEXT,
                FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS email_app_senders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                app_name TEXT NOT NULL,
                from_email TEXT NOT NULL DEFAULT '',
                from_name TEXT DEFAULT '',
                team_creator_id INTEGER,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS email_replies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_email TEXT NOT NULL,
                sender_name TEXT DEFAULT '',
                recipient_email TEXT DEFAULT '',
                subject TEXT DEFAULT '',
                body TEXT DEFAULT '',
                original_record_id INTEGER,
                created_by INTEGER,
                contact_id INTEGER,
                is_read INTEGER NOT NULL DEFAULT 0,
                message_id TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (original_record_id) REFERENCES email_records(id) ON DELETE SET NULL,
                FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL,
                FOREIGN KEY (contact_id) REFERENCES contacts(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                content TEXT NOT NULL,
                category TEXT DEFAULT 'general',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS sms_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone TEXT NOT NULL,
                contact_name TEXT DEFAULT '',
                content TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'sent', 'failed', 'scheduled', 'delivered', 'verifying')),
                msgid TEXT DEFAULT '',
                api_code INTEGER DEFAULT 0,
                api_msg TEXT DEFAULT '',
                api_config_id INTEGER,
                dr_state INTEGER DEFAULT 0,
                dr_checked_at TEXT,
                delivered_at TEXT,
                billed_segments INTEGER NOT NULL DEFAULT 1,
                scheduled_at TEXT,
                sent_at TEXT,
                request_id TEXT DEFAULT '',
                created_by INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS system_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS stats_cache (
                cache_key TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS idx_stats_cache_expires ON stats_cache(expires_at);

            CREATE TABLE IF NOT EXISTS sms_api_configs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                country TEXT NOT NULL DEFAULT '',
                domain TEXT DEFAULT '',
                spid TEXT DEFAULT '',
                api_pwd TEXT DEFAULT '',
                sender_name TEXT DEFAULT '',
                unit_price REAL DEFAULT 0,
                is_active INTEGER DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS send_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                details TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'info',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS role_permissions (
                role TEXT PRIMARY KEY,
                permissions TEXT NOT NULL DEFAULT '',
                label TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS voice_config (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL DEFAULT 'simulation',
                account_sid TEXT DEFAULT '',
                auth_token TEXT DEFAULT '',
                from_number TEXT DEFAULT '',
                api_domain TEXT DEFAULT '',
                voice_appid TEXT DEFAULT '',
                voice_accesskey TEXT DEFAULT '',
                voice_extnumber TEXT DEFAULT '',
                ext_pool_mx TEXT DEFAULT '',
                ext_pool_co TEXT DEFAULT '',
                ext_pool_pe TEXT DEFAULT '',
                api_domain_mx TEXT DEFAULT '',
                appid_mx TEXT DEFAULT '',
                accesskey_mx TEXT DEFAULT '',
                from_number_mx TEXT DEFAULT '',
                api_domain_co TEXT DEFAULT '',
                appid_co TEXT DEFAULT '',
                accesskey_co TEXT DEFAULT '',
                from_number_co TEXT DEFAULT '',
                api_domain_pe TEXT DEFAULT '',
                appid_pe TEXT DEFAULT '',
                accesskey_pe TEXT DEFAULT '',
                from_number_pe TEXT DEFAULT '',
                voice_token TEXT DEFAULT '',
                voice_token_expiry INTEGER DEFAULT 0,
                token_mx TEXT DEFAULT '',
                token_mx_expiry INTEGER DEFAULT 0,
                token_co TEXT DEFAULT '',
                token_co_expiry INTEGER DEFAULT 0,
                token_pe TEXT DEFAULT '',
                token_pe_expiry INTEGER DEFAULT 0,
                extra TEXT DEFAULT '',
                is_active INTEGER DEFAULT 1,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS voice_configs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                country TEXT NOT NULL DEFAULT '',
                provider TEXT NOT NULL DEFAULT 'infin8linx',
                api_domain TEXT DEFAULT '',
                voice_appid TEXT DEFAULT '',
                voice_accesskey TEXT DEFAULT '',
                from_number TEXT DEFAULT '',
                dest_prefix TEXT DEFAULT '',
                voice_scheme TEXT NOT NULL DEFAULT 'https',
                voice_token TEXT DEFAULT '',
                voice_token_expiry INTEGER DEFAULT 0,
                is_active INTEGER DEFAULT 1,
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(country)
            );
            CREATE TABLE IF NOT EXISTS voice_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone TEXT NOT NULL,
                contact_name TEXT DEFAULT '',
                script TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','initiated','ringing','answered','completed','failed','no-answer','busy','canceled')),
                call_sid TEXT DEFAULT '',
                provider TEXT DEFAULT '',
                extnumber TEXT DEFAULT '',
                country TEXT DEFAULT '',
                customuuid TEXT DEFAULT '',
                provider_uuid TEXT DEFAULT '',
                record_file TEXT DEFAULT '',
                hangupcause INTEGER DEFAULT 0,
                answer_at TEXT,
                duration INTEGER DEFAULT 0,
                price REAL DEFAULT 0,
                error_msg TEXT DEFAULT '',
                initiated_at TEXT,
                finished_at TEXT,
                callback_received_at TEXT,
                created_by INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
            );
            CREATE INDEX IF NOT EXISTS idx_voice_records_created_by ON voice_records(created_by);
            CREATE INDEX IF NOT EXISTS idx_voice_records_created_at ON voice_records(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_voice_records_status_created_at ON voice_records(status, created_at DESC);

            CREATE TABLE IF NOT EXISTS extensions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                extnumber TEXT NOT NULL,
                country TEXT NOT NULL DEFAULT '',
                assigned_to INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(extnumber, country),
                FOREIGN KEY (assigned_to) REFERENCES users(id) ON DELETE SET NULL
            );

        ''')
        # Create default admin if not exists
        cursor = db.execute("SELECT id FROM users WHERE username='admin'")
        if cursor.fetchone() is None:
            pw_hash = hashlib.sha256('admin123'.encode()).hexdigest()
            db.execute(
                "INSERT INTO users (username, password_hash, full_name, role) VALUES (?, ?, ?, ?)",
                ('admin', pw_hash, 'Administrador', 'admin')
            )
        # Create default sms_api_configs if not exists
        cursor = db.execute("SELECT id FROM sms_api_configs LIMIT 1")
        if cursor.fetchone() is None:
            db.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Mexico', 'MX', '', '', '', '')")
            db.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Colombia', 'CO', '', '', '', '')")
        # Create default role_permissions. Seed team_admin/team_member with
        # sensible defaults so fresh installs do not show a blank sidebar.
        cursor = db.execute("SELECT role FROM role_permissions LIMIT 1")
        if cursor.fetchone() is None:
            db.execute("INSERT INTO role_permissions (role, permissions) VALUES (?, ?)",
                       ('admin', '[]'))
            db.execute("INSERT INTO role_permissions (role, permissions) VALUES (?, ?)",
                       ('team_admin', json.dumps(DEFAULT_ROLE_PERMISSIONS['team_admin'])))
            db.execute("INSERT INTO role_permissions (role, permissions) VALUES (?, ?)",
                       ('team_member', json.dumps(DEFAULT_ROLE_PERMISSIONS['team_member'])))
            db.commit()
        # Create default voice_config if not exists
        cursor = db.execute("SELECT id FROM voice_config LIMIT 1")
        if cursor.fetchone() is None:
            db.execute("INSERT INTO voice_config (provider, account_sid, auth_token, from_number, is_active) VALUES ('simulation', '', '', '', 1)")
            db.commit()
        # Seed voice_configs (one row per country, like sms_api_configs) and
        # migrate any per-country values from the legacy single voice_config row.
        cursor = db.execute("SELECT COUNT(*) AS cnt FROM voice_configs")
        _cnt_row = cursor.fetchone()
        _cnt = _cnt_row['cnt'] if isinstance(_cnt_row, dict) else (_cnt_row[0] if _cnt_row else 0)
        if _cnt == 0:
            legacy = db.execute(
                "SELECT api_domain_mx, appid_mx, accesskey_mx, from_number_mx, token_mx, token_mx_expiry,"
                " api_domain_co, appid_co, accesskey_co, from_number_co, token_co, token_co_expiry,"
                " api_domain_pe, appid_pe, accesskey_pe, from_number_pe, token_pe, token_pe_expiry"
                " FROM voice_config ORDER BY id LIMIT 1"
            ).fetchone()
            defaults = [('Mexico', 'mx'), ('Colombia', 'co'), ('Peru', 'pe')]
            offsets = {'mx': 0, 'co': 6, 'pe': 12}
            for name, cc in defaults:
                off = offsets[cc]
                domain = (legacy[off + 0] if legacy else '') or ''
                appid = (legacy[off + 1] if legacy else '') or ''
                accesskey = (legacy[off + 2] if legacy else '') or ''
                from_num = (legacy[off + 3] if legacy else '') or ''
                token = (legacy[off + 4] if legacy else '') or ''
                token_exp = int(legacy[off + 5] or 0) if legacy else 0
                provider = 'infin8linx' if (domain and appid and accesskey) else 'simulation'
                db.execute(
                    "INSERT INTO voice_configs (name, country, provider, api_domain, voice_appid, voice_accesskey,"
                    " from_number, voice_token, voice_token_expiry, is_active) VALUES (?,?,?,?,?,?,?,?,?,1)",
                    (name, cc, provider, domain, appid, accesskey, from_num, token, token_exp)
                )
            db.commit()
        # Migration: add new columns if they don't exist
        try:
            db.execute("ALTER TABLE sms_config ADD COLUMN domain TEXT DEFAULT ''")
        except Exception:
            pass
        try:
            db.execute("ALTER TABLE sms_config ADD COLUMN spid TEXT DEFAULT ''")
        except Exception:
            pass
        try:
            db.execute("ALTER TABLE sms_config ADD COLUMN api_pwd TEXT DEFAULT ''")
        except Exception:
            pass
        try:
            db.execute("ALTER TABLE sms_records ADD COLUMN msgid TEXT DEFAULT ''")
        except Exception:
            pass
        try:
            db.execute("ALTER TABLE sms_records ADD COLUMN api_code INTEGER DEFAULT 0")
        except Exception:
            pass
        try:
            db.execute("ALTER TABLE sms_records ADD COLUMN api_msg TEXT DEFAULT ''")
        except Exception:
            pass
        db.commit()
        # Migration: add remark column to contacts if not exists
        try:
            db.execute("ALTER TABLE contacts ADD COLUMN remark TEXT DEFAULT ''")
            db.commit()
        except Exception:
            pass
        # Migration: add created_by to contacts if missing (older SQLite DBs)
        try:
            db.execute("ALTER TABLE contacts ADD COLUMN created_by INTEGER")
            db.commit()
        except Exception:
            pass
        # Migration: add created_by to contact_groups if missing (older SQLite DBs)
        try:
            db.execute("ALTER TABLE contact_groups ADD COLUMN created_by INTEGER")
            db.commit()
        except Exception:
            pass
        # Migration: contact extra fields (app/amount/discount/payment link)
        for _col, _type in (
            ("app_name", "TEXT DEFAULT ''"),
            ("amount", "REAL DEFAULT 0"),
            ("discount_amount", "REAL DEFAULT 0"),
            ("payment_link", "TEXT DEFAULT ''"),
        ):
            try:
                db.execute(f"ALTER TABLE contacts ADD COLUMN {_col} {_type}")
                db.commit()
            except Exception:
                pass
        # Migration: voice_config extra columns for infin8linx provider
        for _col, _type in (
            ("voice_appid", "TEXT DEFAULT ''"),
            ("voice_accesskey", "TEXT DEFAULT ''"),
            ("voice_extnumber", "TEXT DEFAULT ''"),
            ("ext_pool_mx", "TEXT DEFAULT ''"),
            ("ext_pool_co", "TEXT DEFAULT ''"),
            ("ext_pool_pe", "TEXT DEFAULT ''"),
            ("voice_token", "TEXT DEFAULT ''"),
            ("voice_token_expiry", "INTEGER DEFAULT 0"),
            ("api_domain_mx", "TEXT DEFAULT ''"),
            ("appid_mx", "TEXT DEFAULT ''"),
            ("accesskey_mx", "TEXT DEFAULT ''"),
            ("from_number_mx", "TEXT DEFAULT ''"),
            ("api_domain_co", "TEXT DEFAULT ''"),
            ("appid_co", "TEXT DEFAULT ''"),
            ("accesskey_co", "TEXT DEFAULT ''"),
            ("from_number_co", "TEXT DEFAULT ''"),
            ("api_domain_pe", "TEXT DEFAULT ''"),
            ("appid_pe", "TEXT DEFAULT ''"),
            ("accesskey_pe", "TEXT DEFAULT ''"),
            ("from_number_pe", "TEXT DEFAULT ''"),
            ("token_mx", "TEXT DEFAULT ''"),
            ("token_mx_expiry", "INTEGER DEFAULT 0"),
            ("token_co", "TEXT DEFAULT ''"),
            ("token_co_expiry", "INTEGER DEFAULT 0"),
            ("token_pe", "TEXT DEFAULT ''"),
            ("token_pe_expiry", "INTEGER DEFAULT 0"),
            ("country", "TEXT DEFAULT ''"),
        ):
            try:
                db.execute(f"ALTER TABLE voice_config ADD COLUMN {_col} {_type}")
                db.commit()
            except Exception:
                pass
        # Migration: record the extension used per call
        try:
            db.execute("ALTER TABLE voice_records ADD COLUMN extnumber TEXT DEFAULT ''")
            db.commit()
        except Exception:
            pass
        try:
            db.execute("ALTER TABLE voice_records ADD COLUMN country TEXT DEFAULT ''")
            db.commit()
        except Exception:
            pass
        # Migration: CDR/callback correlation + outcome fields
        for _col, _type in (
            ("customuuid", "TEXT DEFAULT ''"),
            ("provider_uuid", "TEXT DEFAULT ''"),
            ("record_file", "TEXT DEFAULT ''"),
            ("hangupcause", "INTEGER DEFAULT 0"),
            ("answer_at", "TEXT"),
            ("callback_received_at", "TEXT"),
        ):
            try:
                db.execute(f"ALTER TABLE voice_records ADD COLUMN {_col} {_type}")
                db.commit()
            except Exception:
                pass
        try:
            db.execute("CREATE INDEX IF NOT EXISTS idx_voice_records_customuuid ON voice_records(customuuid)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_voice_records_provider_uuid ON voice_records(provider_uuid)")
            db.commit()
        except Exception:
            pass
        # Migration: voice_configs detected protocol (https default)
        try:
            db.execute("ALTER TABLE voice_configs ADD COLUMN voice_scheme TEXT NOT NULL DEFAULT 'https'")
            db.commit()
        except Exception:
            pass
        try:
            db.execute("ALTER TABLE voice_configs ADD COLUMN dest_prefix TEXT DEFAULT ''")
            db.commit()
        except Exception:
            pass
        # Migration: add team_creator_id to users if not exists
        try:
            db.execute("ALTER TABLE users ADD COLUMN team_creator_id INTEGER")
            db.commit()
        except Exception:
            pass
        # Migration: update old 'employee' role to 'team_member'
        try:
            db.execute("UPDATE users SET role='team_member' WHERE role='employee'")
            db.commit()
        except Exception:
            pass
        # Migration: add daily_limit to users if not exists
        try:
            db.execute("ALTER TABLE users ADD COLUMN daily_limit INTEGER DEFAULT 0")
            db.commit()
        except Exception:
            pass
        # Migration: add permissions column to users if not exists
        try:
            db.execute("ALTER TABLE users ADD COLUMN permissions TEXT DEFAULT ''")
            db.commit()
        except Exception:
            pass
        # Migration: add extnumber (fixed phone/extension) to users if not exists
        try:
            db.execute("ALTER TABLE users ADD COLUMN extnumber TEXT DEFAULT NULL")
            db.commit()
        except Exception:
            pass
        # Migration: add country (mx/co/pe) tag to users
        try:
            db.execute("ALTER TABLE users ADD COLUMN country TEXT DEFAULT NULL")
            db.commit()
        except Exception:
            pass
        # user_categories: clasificacion de empleados + retencion de contactos
        try:
            db.execute("""
                CREATE TABLE IF NOT EXISTS user_categories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    retention_days INTEGER NOT NULL DEFAULT 0,
                    is_default INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
            """)
            db.execute("ALTER TABLE users ADD COLUMN category_id INTEGER")
            db.commit()
        except Exception:
            db.rollback()
        try:
            row = db.execute("SELECT id FROM user_categories WHERE is_default=1 LIMIT 1").fetchone()
            if not row:
                db.execute("INSERT INTO user_categories (name, retention_days, is_default) VALUES (?, ?, 1)", ('General', 7))
            db.commit()
        except Exception:
            db.rollback()
        # Migration: retention days must be within 1..7. Clamp existing rows.
        try:
            db.execute(
                "UPDATE user_categories SET retention_days = 7 "
                "WHERE retention_days > 7 OR retention_days < 1 OR retention_days IS NULL"
            )
            db.commit()
        except Exception:
            db.rollback()
        # Migration: recreate users table with new role CHECK constraint
        try:
            cursor = db.execute("SELECT sql FROM sqlite_master WHERE name='users'")
            schema_sql = cursor.fetchone()[0]
            if "'admin', 'employee'" in schema_sql:
                db.execute("PRAGMA foreign_keys=OFF")
                db.execute("DROP TABLE IF EXISTS users_old")
                db.execute("ALTER TABLE users RENAME TO users_old")
                db.execute("""CREATE TABLE users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    full_name TEXT NOT NULL DEFAULT '',
                    role TEXT NOT NULL DEFAULT 'team_member' CHECK(role IN ('admin', 'team_admin', 'team_member')),
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                    team_creator_id INTEGER,
                    permissions TEXT DEFAULT '',
                    extnumber TEXT DEFAULT NULL,
                    country TEXT DEFAULT NULL
                )""")
                db.execute("INSERT INTO users (id, username, password_hash, full_name, role, is_active, created_at, updated_at, team_creator_id, extnumber, country) SELECT id, username, password_hash, full_name, CASE WHEN role='employee' THEN 'team_member' ELSE role END, is_active, created_at, updated_at, team_creator_id, extnumber, country FROM users_old")
                db.execute("DROP TABLE users_old")
                db.execute("PRAGMA foreign_keys=ON")
                db.commit()
        except Exception as e:
            print(f"Migration users table error: {e}")
            db.execute("PRAGMA foreign_keys=ON")
        except Exception:
            pass
        # Migration: create short_links table
        try:
            db.execute("""
                CREATE TABLE IF NOT EXISTS short_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE,
                    original_url TEXT NOT NULL,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now')),
                    last_hit_at TEXT
                )
            """)
            db.commit()
        except Exception as e:
            db.rollback()
            app.logger.warning(f"[shortlink] table migration warning: {e}")

        # Migration: create team_config table
        try:
            db.execute("""
                CREATE TABLE IF NOT EXISTS team_config (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    team_admin_id INTEGER NOT NULL UNIQUE,
                    daily_sms_limit INTEGER DEFAULT 100,
                    global_daily_sms_limit INTEGER DEFAULT 0,
                    api_config_id INTEGER DEFAULT NULL,
                    FOREIGN KEY (team_admin_id) REFERENCES users(id),
                    FOREIGN KEY (api_config_id) REFERENCES sms_api_configs(id) ON DELETE SET NULL
                )
            """)
            db.commit()
        except Exception:
            pass

        # Migration: create sms_api_configs table and migrate from sms_config
        try:
            cursor = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sms_api_configs'")
            if cursor.fetchone() is None:
                db.execute('''CREATE TABLE sms_api_configs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    country TEXT NOT NULL DEFAULT '',
                    domain TEXT DEFAULT '',
                    spid TEXT DEFAULT '',
                    api_pwd TEXT DEFAULT '',
                    sender_name TEXT DEFAULT '',
                    unit_price REAL DEFAULT 0,
                    is_active INTEGER DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )''')
                # Migrate existing sms_config data
                old_cursor = db.execute("SELECT * FROM sms_config LIMIT 1")
                old_config = old_cursor.fetchone()
                if old_config:
                    db.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Mexico', 'MX', ?, ?, ?, ?)",
                        (old_config['domain'] or '', old_config['spid'] or '', old_config['api_pwd'] or '', old_config['sender_name'] or ''))
                    db.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Colombia', 'CO', '', '', '', '')")
                else:
                    db.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Mexico', 'MX', '', '', '', '')")
                    db.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Colombia', 'CO', '', '', '', '')")
                db.commit()
        except Exception:
            pass

        # Migration: add api_config_id to team_config
        try:
            cols = table_columns('team_config')
            if 'api_config_id' not in cols:
                db.execute("ALTER TABLE team_config ADD COLUMN api_config_id INTEGER DEFAULT NULL REFERENCES sms_api_configs(id) ON DELETE SET NULL")
                db.commit()
        except Exception:
            pass

        # Migration: add country to team_config (pais por defecto del equipo)
        try:
            cols = table_columns('team_config')
            if 'country' not in cols:
                db.execute("ALTER TABLE team_config ADD COLUMN country TEXT DEFAULT ''")
                db.commit()
        except Exception:
            pass

        # Migration: add global daily SMS limit to team_config
        try:
            cols = table_columns('team_config')
            if 'global_daily_sms_limit' not in cols:
                db.execute("ALTER TABLE team_config ADD COLUMN global_daily_sms_limit INTEGER DEFAULT 0")
                db.commit()
        except Exception:
            pass

        # Migration: add daily email limits to team_config
        try:
            cols = table_columns('team_config')
            if 'daily_email_limit' not in cols:
                db.execute("ALTER TABLE team_config ADD COLUMN daily_email_limit INTEGER DEFAULT 0")
            if 'global_daily_email_limit' not in cols:
                db.execute("ALTER TABLE team_config ADD COLUMN global_daily_email_limit INTEGER DEFAULT 0")
            db.commit()
        except Exception:
            pass

        # Migration: add email to contacts
        try:
            cols = table_columns('contacts')
            if 'email' not in cols:
                db.execute("ALTER TABLE contacts ADD COLUMN email TEXT DEFAULT ''")
                db.commit()
        except Exception:
            pass

        # Migration: add follow-up commitment fields to contacts
        try:
            cols = table_columns('contacts')
            if 'next_follow_up_at' not in cols:
                db.execute("ALTER TABLE contacts ADD COLUMN next_follow_up_at TEXT DEFAULT NULL")
            if 'follow_up_note' not in cols:
                db.execute("ALTER TABLE contacts ADD COLUMN follow_up_note TEXT DEFAULT ''")
            db.commit()
        except Exception:
            pass

        for column, default in [('sms_format', '00'), ('sms_prefix', '')]:
            if column not in table_columns('sms_api_configs'):
                db.execute(f"ALTER TABLE sms_api_configs ADD COLUMN {column} TEXT NOT NULL DEFAULT '{default}'")
        db.commit()
        # Migration: add unit_price to sms_api_configs (precio por SMS por pais)
        try:
            cols = table_columns('sms_api_configs')
            if 'unit_price' not in cols:
                db.execute("ALTER TABLE sms_api_configs ADD COLUMN unit_price REAL DEFAULT 0")
                db.commit()
        except Exception:
            pass

        # Migration: sms_records delivery-receipt columns + allow status 'delivered'.
        # SQLite cannot ALTER a CHECK constraint, so when needed rebuild the table.
        try:
            cols = table_columns('sms_records')
            need_cols = [c for c in ('api_config_id', 'dr_state', 'dr_checked_at', 'delivered_at', 'request_id') if c not in cols]
            sql_src = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='sms_records'"
            ).fetchone()
            sql_text = (sql_src[0] if sql_src else '') or ''
            # Plain ALTER-able columns are added in place, so a historical database
            # that only lacks 'request_id' is NOT rebuilt: already-confirmed
            # billing values (billed_segments) must never be recomputed by an
            # ordinary upgrade.
            for c in need_cols:
                if c in ('api_config_id', 'dr_state'):
                    default = "INTEGER DEFAULT 0"
                elif c == 'request_id':
                    default = "TEXT DEFAULT ''"
                else:
                    default = "TEXT"
                db.execute(f"ALTER TABLE sms_records ADD COLUMN {c} {default}")
            # Only the CHECK-TEXT is not ALTER-able: rebuild is required ONLY when
            # the live CHECK forbids 'delivered' or 'verifying'. The rebuild
            # preserves every column, including billed_segments, verbatim.
            need_rebuild = "'delivered'" not in sql_text or "'verifying'" not in sql_text
            if need_rebuild:
                db.execute("PRAGMA foreign_keys=OFF")
                db.execute("ALTER TABLE sms_records RENAME TO sms_records_old")
                db.execute('''
                    CREATE TABLE sms_records (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        phone TEXT NOT NULL,
                        contact_name TEXT DEFAULT '',
                        content TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','sent','failed','scheduled','delivered','verifying')),
                        msgid TEXT DEFAULT '',
                        api_code INTEGER DEFAULT 0,
                        api_msg TEXT DEFAULT '',
                        api_config_id INTEGER,
                        dr_state INTEGER DEFAULT 0,
                        dr_checked_at TEXT,
                        delivered_at TEXT,
                        billed_segments INTEGER NOT NULL DEFAULT 1,
                        scheduled_at TEXT,
                        sent_at TEXT,
                        request_id TEXT DEFAULT '',
                        created_by INTEGER,
                        created_at TEXT NOT NULL DEFAULT (datetime('now'))
                    )
                ''')
                old_cols = set(table_columns('sms_records_old'))
                new_cols_list = ['id','phone','contact_name','content','status','msgid','api_code','api_msg',
                                 'api_config_id','dr_state','dr_checked_at','delivered_at','billed_segments',
                                 'scheduled_at','sent_at','request_id','created_by','created_at']
                sel_expr = []
                for c in new_cols_list:
                    if c in old_cols:
                        sel_expr.append(c)
                    elif c == 'billed_segments':
                        sel_expr.append('1')
                    elif c == 'request_id':
                        sel_expr.append("''")
                    elif c in ('api_config_id', 'dr_state'):
                        sel_expr.append('0')
                    else:
                        sel_expr.append("''")
                db.execute(
                    "INSERT INTO sms_records (" + ','.join(new_cols_list) + ") "
                    "SELECT " + ','.join(sel_expr) + " FROM sms_records_old"
                )
                db.execute("DROP TABLE sms_records_old")
                db.commit()
                db.execute("PRAGMA foreign_keys=ON")
            _sms_dispatch_schema(db.execute, table_columns('sms_records'))
            db.execute(extension_keys.SCHEMA)
            db.commit()
        except Exception:
            db.rollback()
            raise

        # Migration: billed_segments (commercial billing parts stored at send time).
        # Plain INTEGER column -> no table rebuild needed; backfill historical rows once.
        try:
            cols = table_columns('sms_records')
            if 'billed_segments' not in cols:
                db.execute("ALTER TABLE sms_records ADD COLUMN billed_segments INTEGER NOT NULL DEFAULT 1")
                rows = db.execute("SELECT id, content FROM sms_records").fetchall()
                # Single batch update instead of one round trip per row.
                if rows:
                    db.executemany("UPDATE sms_records SET billed_segments=? WHERE id=?",
                                   [(sms_billing_segments(r[1] or ''), r[0]) for r in rows])
                db.execute("CREATE INDEX IF NOT EXISTS idx_sms_records_creator_segments ON sms_records(created_by, billed_segments)")
                db.commit()
        except Exception as e:
            print(f"Migration billed_segments error: {e}")

        sms_billing.install_views(db.execute, False)
        db.commit()

        # Migration: email queue (job linkage + attempts) and queue/suppression tables.
        # The pre-existing email_records table has a CHECK(status) that does not
        # include 'pending'/'suppressed', so when columns/constraint are missing we
        # rebuild the table (same approach as sms_records). Queue tables/indexes are
        # created here (not in the bootstrap executescript) so they are added AFTER
        # job_id exists on pre-existing databases.
        try:
            er_cols = table_columns('email_records')
            need_cols = ('job_id' not in er_cols) or ('attempts' not in er_cols) or ('from_email' not in er_cols) or ('app_name' not in er_cols)
            sql_text = ''
            if er_cols:
                ddl = db.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='email_records'").fetchone()
                sql_text = (ddl[0] or '') if ddl else ''
            rebuild = need_cols or ("'suppressed'" not in sql_text)
            if rebuild and er_cols:
                db.execute("PRAGMA foreign_keys=OFF")
                db.execute('''
                    CREATE TABLE email_records_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        recipient_email TEXT NOT NULL,
                        contact_name TEXT DEFAULT '',
                        subject TEXT DEFAULT '',
                        body TEXT DEFAULT '',
                        from_email TEXT DEFAULT '',
                        app_name TEXT DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','sent','failed','simulated','suppressed')),
                        error_msg TEXT DEFAULT '',
                        created_by INTEGER,
                        job_id TEXT DEFAULT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL DEFAULT (datetime('now')),
                        sent_at TEXT,
                        FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
                    )''')
                common = ['id','recipient_email','contact_name','subject','body','status','error_msg','created_by','created_at','sent_at']
                sel = common + (['job_id'] if 'job_id' in er_cols else ["NULL"]) + (['attempts'] if 'attempts' in er_cols else ['0'])
                cols_new = ['id','recipient_email','contact_name','subject','body','from_email','app_name','status','error_msg','created_by','created_at','sent_at','job_id','attempts']
                sel_full = (['id','recipient_email','contact_name','subject','body']
                            + (['from_email'] if 'from_email' in er_cols else ["''"])
                            + (['app_name'] if 'app_name' in er_cols else ["''"])
                            + ['status','error_msg','created_by','created_at','sent_at']
                            + (['job_id'] if 'job_id' in er_cols else ["NULL"])
                            + (['attempts'] if 'attempts' in er_cols else ['0']))
                db.execute(
                    "INSERT INTO email_records_new (" + ','.join(cols_new) + ") "
                    "SELECT " + ','.join(sel_full) + " FROM email_records")
                db.execute("DROP TABLE email_records")
                db.execute("ALTER TABLE email_records_new RENAME TO email_records")
                db.execute("PRAGMA foreign_keys=ON")
            # Non-rebuild case: table exists but the per-sender columns are missing.
            er_cols = table_columns('email_records')
            if 'from_email' not in er_cols:
                db.execute("ALTER TABLE email_records ADD COLUMN from_email TEXT DEFAULT ''")
            if 'app_name' not in er_cols:
                db.execute("ALTER TABLE email_records ADD COLUMN app_name TEXT DEFAULT ''")
            db.execute('''
                CREATE TABLE IF NOT EXISTS email_app_senders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    app_name TEXT NOT NULL,
                    from_email TEXT NOT NULL DEFAULT '',
                    from_name TEXT DEFAULT '',
                    team_creator_id INTEGER,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )''')
            _eap_cols = table_columns('email_app_senders')
            if 'team_creator_id' not in _eap_cols:
                db.execute("ALTER TABLE email_app_senders ADD COLUMN team_creator_id INTEGER")
            # email_config: global email unit price (facturacion global, no por pais).
            db.execute("""
                CREATE TABLE IF NOT EXISTS email_config (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT DEFAULT 'custom',
                    host TEXT DEFAULT '',
                    port INTEGER DEFAULT 587,
                    use_ssl INTEGER DEFAULT 0,
                    use_tls INTEGER DEFAULT 1,
                    username TEXT DEFAULT '',
                    password TEXT DEFAULT '',
                    from_email TEXT DEFAULT '',
                    from_name TEXT DEFAULT '',
                    unit_price REAL NOT NULL DEFAULT 0,
                    is_active INTEGER DEFAULT 1,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )""")
            db.execute("""
                CREATE TABLE IF NOT EXISTS email_fixed_template (
                    id INTEGER PRIMARY KEY,
                    subject TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 0,
                    updated_by TEXT DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )""")
            ec_cols = table_columns('email_config')
            if 'unit_price' not in ec_cols:
                db.execute("ALTER TABLE email_config ADD COLUMN unit_price REAL NOT NULL DEFAULT 0")
            # email_replies table (created for new DBs above; ensure it exists on old DBs too).
            db.execute('''
                CREATE TABLE IF NOT EXISTS email_replies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sender_email TEXT NOT NULL,
                    sender_name TEXT DEFAULT '',
                    recipient_email TEXT DEFAULT '',
                    subject TEXT DEFAULT '',
                    body TEXT DEFAULT '',
                    original_record_id INTEGER,
                    created_by INTEGER,
                    contact_id INTEGER,
                    is_read INTEGER NOT NULL DEFAULT 0,
                    message_id TEXT DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    FOREIGN KEY (original_record_id) REFERENCES email_records(id) ON DELETE SET NULL,
                    FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL,
                    FOREIGN KEY (contact_id) REFERENCES contacts(id) ON DELETE SET NULL
                )''')
            rp_cols = table_columns('email_replies')
            if 'contact_id' not in rp_cols:
                db.execute("ALTER TABLE email_replies ADD COLUMN contact_id INTEGER")
            db.execute('''
                CREATE TABLE IF NOT EXISTS email_jobs (
                    job_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'queued',
                    total INTEGER NOT NULL DEFAULT 0,
                    sent INTEGER NOT NULL DEFAULT 0,
                    failed INTEGER NOT NULL DEFAULT 0,
                    suppressed INTEGER NOT NULL DEFAULT 0,
                    simulated INTEGER NOT NULL DEFAULT 0,
                    created_by INTEGER,
                    error_msg TEXT DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    started_at TEXT,
                    finished_at TEXT,
                    FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
                )''')
            db.execute('''
                CREATE TABLE IF NOT EXISTS email_suppressions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT NOT NULL UNIQUE,
                    reason TEXT NOT NULL DEFAULT 'bounce',
                    detail TEXT DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                )''')
            db.execute("CREATE INDEX IF NOT EXISTS idx_email_records_job ON email_records(job_id)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_email_records_status ON email_records(status)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_email_records_creator ON email_records(created_by, created_at)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_email_jobs_creator ON email_jobs(created_by, created_at)")
            db.commit()
        except Exception as e:
            print(f"Migration email queue error: {e}")

        # Migration: add last_login_ip and last_login_at to users
        try:
            if db_type == 'postgres':
                cursor = db.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'users'")
                cols = [(row['column_name'] if isinstance(row, dict) else row[0]) for row in cursor.fetchall()]
                if 'last_login_ip' not in cols:
                    db.execute("ALTER TABLE users ADD COLUMN last_login_ip TEXT DEFAULT ''")
                if 'last_login_at' not in cols:
                    db.execute("ALTER TABLE users ADD COLUMN last_login_at TEXT DEFAULT NULL")
                if 'session_token' not in cols:
                    db.execute("ALTER TABLE users ADD COLUMN session_token TEXT DEFAULT ''")
            else:
                cols = table_columns('users')
                if 'last_login_ip' not in cols:
                    db.execute("ALTER TABLE users ADD COLUMN last_login_ip TEXT DEFAULT ''")
                if 'last_login_at' not in cols:
                    db.execute("ALTER TABLE users ADD COLUMN last_login_at TEXT DEFAULT NULL")
                if 'session_token' not in cols:
                    db.execute("ALTER TABLE users ADD COLUMN session_token TEXT DEFAULT ''")
            db.commit()
        except Exception as e:
            print(f"Migration error: {e}")

        # role_permissions: add display label (custom roles created by admin)
        try:
            rp_cols = table_columns('role_permissions')
            if 'label' not in rp_cols:
                db.execute("ALTER TABLE role_permissions ADD COLUMN label TEXT NOT NULL DEFAULT ''")
                db.commit()
        except Exception as e:
            print(f"Migration role_permissions.label error: {e}")

        # Rebuild users table without the 3-role CHECK constraint so custom
        # roles (created by the system admin, e.g. data analysts) can be stored.
        # Use an explicit, fixed schema to avoid dynamic-DDL bugs. Handles both
        # (a) the original live users table having the legacy CHECK and
        # (b) a half-migrated state where users_old exists but users is missing.
        def _users_has_role_check(conn):
            try:
                row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
                s = (row[0] or '') if row else ''
                return 'role' in s and 'CHECK' in s
            except Exception:
                return False

        def users_ddl_no_check():
            return (
                'CREATE TABLE users ('
                'id INTEGER PRIMARY KEY AUTOINCREMENT,'
                'username TEXT NOT NULL,'
                'password_hash TEXT NOT NULL,'
                'full_name TEXT NOT NULL DEFAULT \'\','
                'role TEXT NOT NULL DEFAULT \'team_member\','
                'team_creator_id INTEGER,'
                'category_id INTEGER,'
                'is_active INTEGER NOT NULL DEFAULT 1,'
                'daily_limit INTEGER DEFAULT 0,'
                'permissions TEXT DEFAULT \'\','
                'extnumber TEXT DEFAULT NULL,'
                + ('webphone_ext TEXT DEFAULT NULL,' if 'webphone_ext' in table_columns('users_old') else '') +
                'country TEXT DEFAULT NULL,'
                'last_login_ip TEXT DEFAULT \'\','
                'last_login_at TEXT DEFAULT NULL,'
                'session_token TEXT DEFAULT \'\','
                'created_at TEXT NOT NULL DEFAULT (datetime(\'now\')),'
                'updated_at TEXT NOT NULL DEFAULT (datetime(\'now\')),'
                'FOREIGN KEY (team_creator_id) REFERENCES users(id) ON DELETE SET NULL,'
                'FOREIGN KEY (category_id) REFERENCES user_categories(id) ON DELETE SET NULL'
                ')'
            )
        try:
            has_users = any(r[0] == 'users' for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())
            if not has_users:
                # Recover: a previous rebuild renamed users -> users_old but failed.
                db.execute("PRAGMA foreign_keys=OFF")
                db.execute(users_ddl_no_check())
                old_cols = table_columns('users_old')
                cols = [c for c in ['id','username','password_hash','full_name','role','team_creator_id','category_id','is_active','daily_limit','permissions','extnumber','webphone_ext','country','last_login_ip','last_login_at','session_token','created_at','updated_at'] if c in old_cols]
                sel = ','.join('"' + c + '"' if c != 'role' else "CASE WHEN role='employee' THEN 'team_member' ELSE role END" for c in cols)
                db.execute("INSERT INTO users (" + ','.join('"' + c + '"' for c in cols) + ") SELECT " + sel + " FROM users_old")
                db.execute("DROP TABLE users_old")
                db.execute("PRAGMA foreign_keys=ON")
                db.commit()
                print("Recovered users table from users_old")
            elif _users_has_role_check(db):
                # Normal case: live users table still has the 3-role CHECK.
                db.execute("PRAGMA foreign_keys=OFF")
                db.execute("DROP TABLE IF EXISTS users_old")
                db.execute("ALTER TABLE users RENAME TO users_old")
                db.execute(users_ddl_no_check())
                old_cols = table_columns('users_old')
                cols = [c for c in ['id','username','password_hash','full_name','role','team_creator_id','category_id','is_active','daily_limit','permissions','extnumber','webphone_ext','country','last_login_ip','last_login_at','session_token','created_at','updated_at'] if c in old_cols]
                sel = ','.join('"' + c + '"' if c != 'role' else "CASE WHEN role='employee' THEN 'team_member' ELSE role END" for c in cols)
                db.execute("INSERT INTO users (" + ','.join('"' + c + '"' for c in cols) + ") SELECT " + sel + " FROM users_old")
                db.execute("DROP TABLE users_old")
                db.execute("PRAGMA foreign_keys=ON")
                db.commit()
                print("Rebuilt users table without role CHECK (custom roles enabled)")
        except Exception as e:
            print(f"Migration users rebuild (drop role CHECK) error: {e}")
            try:
                db.execute("PRAGMA foreign_keys=ON")
            except Exception:
                pass

        # Apply after the legacy users rebuild, including on upgraded databases.
        user_cols = {r[1] for r in db.execute("PRAGMA table_info(users)").fetchall()}
        if 'deleted_at' not in user_cols:
            db.execute("ALTER TABLE users ADD COLUMN deleted_at TIMESTAMP")
        if 'deleted_by' not in user_cols:
            db.execute("ALTER TABLE users ADD COLUMN deleted_by INTEGER")
        db.commit()

        # Replace the SQLite inline constraint without changing sender IDs.
        ddl = db.execute("SELECT sql FROM sqlite_master WHERE name='email_app_senders' AND type='table'").fetchone()[0]
        db.execute('BEGIN IMMEDIATE')
        if 'app_name TEXT NOT NULL UNIQUE' in ddl:
            db.execute('ALTER TABLE email_app_senders RENAME TO legacy_app_senders')
            db.execute(ddl.replace('app_name TEXT NOT NULL UNIQUE','app_name TEXT NOT NULL'))
            db.execute('INSERT INTO email_app_senders SELECT * FROM legacy_app_senders')
            db.execute('DROP TABLE legacy_app_senders')
        if 'sender_display_name' not in table_columns('email_records'):
            db.execute("ALTER TABLE email_records ADD COLUMN sender_display_name TEXT")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS email_sender_team_app ON email_app_senders(team_creator_id,lower(trim(app_name))) WHERE team_creator_id IS NOT NULL;")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS email_sender_global_app ON email_app_senders(lower(trim(app_name))) WHERE team_creator_id IS NULL;")
        _sqlite_login_index(db)

        # Self-healing: a failed users rebuild from an older migration could
        # leave several tables' FKs pointing at the dropped `users_old` table
        # (voice_records, extensions, email_jobs, email_replies, email_records,
        # team_config, ...). Rebuild each affected table with the FK retargeted
        # back to `users`, preserving all rows.
        try:
            affected = db.execute(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type='table' AND sql LIKE '%users_old%'"
            ).fetchall()
        except Exception:
            affected = []
        for tbl_row in affected:
            tname = tbl_row[0]
            new_sql = (tbl_row[1] or '').replace('users_old', 'users') if len(tbl_row) > 1 else ''
            try:
                db.execute("PRAGMA foreign_keys=OFF")
                tmp = tname + '_fkfix'
                db.execute("DROP TABLE IF EXISTS " + tmp)
                db.execute("ALTER TABLE " + tname + " RENAME TO " + tmp)
                db.execute(new_sql)
                db.execute("INSERT INTO " + tname + " SELECT * FROM " + tmp)
                db.execute("DROP TABLE " + tmp)
                db.commit()
                print("Rebuilt " + tname + " FK (users_old -> users)")
            except Exception as e:
                db.rollback()
                print(f"Migration FK repair {tname} error: {e}")
                try:
                    db.execute("PRAGMA foreign_keys=ON")
                except Exception:
                    pass

        # Performance indexes (idempotent). Critical for large teams:
        # the send_logs page and SMS records/statistics pages sort/filter by
        # these columns. Without indexes every request does a full table scan
        # and sort, which degrades linearly with row count.
        index_statements = [
            # Activity logs (admin log page): ORDER BY created_at DESC
            "CREATE INDEX IF NOT EXISTS idx_send_logs_created_at ON send_logs(created_at DESC)",
            # SMS records: list filtering by owner + time range, plus scheduling
            "CREATE INDEX IF NOT EXISTS idx_sms_records_created_by ON sms_records(created_by)",
            "CREATE INDEX IF NOT EXISTS idx_sms_records_creator_segments ON sms_records(created_by, billed_segments)",
            "CREATE INDEX IF NOT EXISTS idx_sms_records_created_at ON sms_records(created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_sms_records_status_created_at ON sms_records(status, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_sms_records_status_sent_at ON sms_records(status, sent_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_sms_records_scheduled ON sms_records(status, scheduled_at)",
            # Contacts/groups lookups used by team-scoped queries
            "CREATE INDEX IF NOT EXISTS idx_contacts_created_by ON contacts(created_by)",
            "CREATE INDEX IF NOT EXISTS idx_contacts_group_id ON contacts(group_id)",
        ]
        for stmt in index_statements:
            try:
                db.execute(stmt)
            except Exception as e:
                # A missing table (e.g. older schema) shouldn't block startup;
                # the CREATE TABLE statements above run before this.
                print(f"Index warning: {e}")
        try:
            db.commit()
        except Exception:
            pass

        # Migration (legacy SMS country, SQLite): normalise any
        # sms_api_configs.country that stored a display name / empty value
        # instead of the ISO code (see PG branch above). Idempotent.
        try:
            db.execute("""
                UPDATE sms_api_configs SET country = CASE
                    WHEN LOWER(TRIM(country)) IN ('mexico','mex','méx') THEN 'mx'
                    WHEN LOWER(TRIM(country)) IN ('colombia','col')       THEN 'co'
                    WHEN LOWER(TRIM(country)) IN ('peru','per')           THEN 'pe'
                    WHEN LOWER(TRIM(country)) IN ('argentina','arg')      THEN 'ar'
                    ELSE country
                END
                WHERE LOWER(TRIM(country)) IN ('mexico','mex','méx','colombia','col','peru','per','argentina','arg')
            """)
            db.commit()
        except Exception as e:
            print(f"Normalise SMS country (SQLite) warning: {e}")
            db.rollback()

        staff_schema.init(DBWrapper(db, "sqlite"))
        access_policy.init_policy(DBWrapper(db, "sqlite"))
        _init_mail_billing(DBWrapper(db, "sqlite"))
        infinity_archive.init(DBWrapper(db, "sqlite"))
        mail_guard.init(DBWrapper(db, "sqlite"))
        work_watch.init(DBWrapper(db, "sqlite"))
        db.close()

# ============================================================
# Auth helpers
# ============================================================

def hash_password(password):
    return hashlib.sha256(password.encode()).hexdigest()

def generate_password(length=10):
    alphabet = string.ascii_letters + string.digits
    while True:
        pwd = ''.join(secrets.choice(alphabet) for _ in range(length))
        # Asegurar que contenga al menos una mayuscula, una minuscula y un digito
        if (any(c.islower() for c in pwd) and any(c.isupper() for c in pwd)
                and any(c.isdigit() for c in pwd)):
            return pwd

# ---------- Configuracion de facturacion ----------
# Coste por SMS enviado (se cobra por intento/envio, exitoso o fallido).
BILLING_PRICE_KEY = 'sms_unit_price'
# Precio por defecto si el administrador aun no lo configura.
DEFAULT_SMS_UNIT_PRICE = 0.0

def get_sms_unit_price(db=None):
    """Devuelve el precio por SMS configurado por el administrador (float)."""
    own = db is None
    if own:
        db = get_db()
    try:
        row = db.execute(
            "SELECT value FROM system_settings WHERE key=?", (BILLING_PRICE_KEY,)
        ).fetchone()
        if row and row['value'] not in (None, ''):
            return round(float(row['value']), 6)
    except (ValueError, TypeError):
        pass
    return DEFAULT_SMS_UNIT_PRICE

def get_country_sms_unit_price(country, db=None):
    """Precio por SMS del pais. Prioridad: sms_billing_prices (pestaña Facturacion)
    > sms_api_configs.unit_price (config de API por pais). 0 si no esta configurado."""
    if not country:
        return 0.0
    own = db is None
    if own:
        db = get_db()
    row = db.execute(
        "SELECT unit_price FROM sms_billing_prices WHERE UPPER(country) = UPPER(?) "
        "AND is_active = 1 ORDER BY id LIMIT 1", (str(country),)
    ).fetchone()
    if row and row['unit_price'] is not None:
        try:
            return round(float(row['unit_price']), 6)
        except (ValueError, TypeError):
            pass
    row = db.execute(
        "SELECT unit_price FROM sms_api_configs WHERE UPPER(country) = UPPER(?) "
        "ORDER BY id LIMIT 1", (str(country),)
    ).fetchone()
    if row and row['unit_price'] is not None:
        try:
            return round(float(row['unit_price']), 6)
        except (ValueError, TypeError):
            return 0.0
    return 0.0

def get_agent_country(user_id, db=None):
    """Etiqueta de pais del propio agente (mx/co/pe)."""
    own = db is None
    if own:
        db = get_db()
    row = db.execute("SELECT country FROM users WHERE id = ? AND country IS NOT NULL AND country != ''", (user_id,)).fetchone()
    return ((row['country'] if row else '') or '').strip()

def get_effective_sms_country(user_id, db=None):
    """Pais para precios/ruta de una cuenta.
    Prioridad: pais propio del agente (users.country) > pais por defecto del equipo
    (team_config.country, si existe). Devuelve '' si no hay ninguno."""
    own = db is None
    if own:
        db = get_db()
    c = get_agent_country(user_id, db=db)
    if c:
        return c.upper()
    try:
        cols = {r[1] for r in db.execute("PRAGMA table_info(team_config)").fetchall()} if getattr(db, 'db_type', 'sqlite') != 'postgres' else None
        if cols is None or 'country' in cols:
            team = db.execute("SELECT country FROM team_config WHERE id = 1").fetchone()
            if team and (team['country'] or '').strip():
                return team['country'].strip().upper()
    except Exception:
        pass
    return ''

def get_sms_unit_price_for(user_id, db=None):
    """Precio por SMS de una cuenta: precio del pais efectivo; si no, precio global."""
    own = db is None
    if own:
        db = get_db()
    price = get_country_sms_unit_price(get_effective_sms_country(user_id, db=db), db=db)
    if price > 0:
        return price
    return get_sms_unit_price(db=db)

def sms_segments_for_scope(where, params, db=None, group=False):
    """Total billable SMS segments for a scope. Reads the stored
    `billed_segments` column (computed once at send time and backfilled for
    historical rows) via SUM, so dashboards stay fast even on large tables.
    When group=True returns {created_by: segments}."""
    own = db is None
    if own:
        db = get_db()
    # Billing/cost never counts simulated sends (provider was not configured);
    # this keeps segment totals aligned with the carrier reconciliation panel.
    _BILLING_REAL_ONLY = "LOWER(COALESCE(api_msg,'')) NOT LIKE '%simulado%'"

    if group:
        rows = db.execute(
            f"SELECT created_by, COALESCE(SUM(billed_segments),0) AS segs "
            f"FROM sms_attempts WHERE ({where}) AND {_BILLING_REAL_ONLY} GROUP BY created_by",
            params
        ).fetchall()
        return {r['created_by']: int(r['segs'] or 0) for r in rows}
    row = db.execute(
        f"SELECT COALESCE(SUM(billed_segments),0) AS segs FROM sms_attempts "
        f"WHERE ({where}) AND {_BILLING_REAL_ONLY}",
        params
    ).fetchone()
    return int(row['segs'] or 0)


def _unassigned_sms_price(db):
    # Historical pool, provider config 1 (Rileci), no account to charge.
    cfg = db.execute("SELECT country FROM sms_api_configs WHERE id=1").fetchone()
    if cfg and (cfg['country'] or '').strip():
        price = get_country_sms_unit_price(cfg['country'].strip().upper(), db=db)
        if price > 0:
            return price
    return get_sms_unit_price(db)


def sms_cost_for_scope(where, params, db=None):
    db = db or get_db()
    rows = db.execute(f"""SELECT created_by, {sms_billing.aggregates(False)}
        FROM sms_billed_attempts WHERE ({where})
        AND LOWER(COALESCE(api_msg,'')) NOT LIKE '%simulado%' GROUP BY created_by""", params).fetchall()
    price = _make_sms_price_resolver(db)
    return round(sum(sms_billing.amounts(r, price(r['created_by']) if r['created_by']
                     else _unassigned_sms_price(db), False)['total'] for r in rows), 2)


def sms_segment_breakdown_grouped(user_ids, date_filter_sql, date_params, db=None):
    """Return {uid: {'total':n,'sent':n,'failed':n}} billable segments per user."""
    own = db is None
    if own:
        db = get_db()
    result = {}
    if not user_ids:
        return result
    ph = ','.join('?' * len(user_ids))
    rows = db.execute(
        f"SELECT created_by, "
        f"COALESCE(SUM(billed_segments),0) AS total, "
        f"COALESCE(SUM(CASE WHEN status IN ('sent','delivered') THEN billed_segments ELSE 0 END),0) AS sent, "
        f"COALESCE(SUM(CASE WHEN status='failed' THEN billed_segments ELSE 0 END),0) AS failed, {sms_billing.aggregates()} "
        f"FROM sms_billed_attempts WHERE created_by IN ({ph}) {date_filter_sql} "
        f"AND LOWER(COALESCE(api_msg,'')) NOT LIKE '%simulado%' GROUP BY created_by",
        list(user_ids) + list(date_params)
    ).fetchall()
    for r in rows:
        result[r['created_by']] = {
            **{k: int(v) for k,v in dict(r).items() if k.startswith(('fixed_', 'legacy_'))},
            'total': int(r['total'] or 0),
            'sent': int(r['sent'] or 0),
            'failed': int(r['failed'] or 0),
        }
    return result


def _date_range_sql(column, date_from, date_to):
    """Sargable date-window predicate usable on both SQLite (created_at stored
    as ISO TEXT) and PostgreSQL (TIMESTAMP): `column >= from` / `column < to+1d`.

    The old `date(column) >= ?` form wraps the column in a function, which
    defeats the created_at index and forces a full table scan per stats query.
    On production-size sms_records the Todos los Equipos page ran ~7 such scans
    PER team unit and blew past nginx's proxy timeout (HTTP 504).

    Bounds are expressed in Venezuela local days (UTC-4): a caller-provided
    YYYY-MM-DD means that local calendar day, converted to naive-UTC window
    [day 04:00, next day 04:00). Falls back to the date() form for unparseable
    input (previous behavior: the DB would raise on a bad date string)."""
    sql, params = '', []
    _lo_ru, _hi_ru = ve_day_utc_bounds(date_from, date_to)
    if date_from:
        try:
            datetime.strptime(date_from, '%Y-%m-%d')
            sql += f' AND {column} >= ?'
            params.append(_lo_ru)
        except (ValueError, TypeError):
            sql += f' AND date({column}) >= ?'
            params.append(date_from)
    if date_to:
        try:
            nxt = (datetime.strptime(date_to, '%Y-%m-%d')
                   + timedelta(hours=4) + timedelta(days=1)).strftime('%Y-%m-%d %H:%M:%S')
            sql += f' AND {column} < ?'
            params.append(nxt)
        except (ValueError, TypeError):
            sql += f' AND date({column}) <= ?'
            params.append(date_to)
    return sql, params


def _today_range_sql(column, db):
    """Sargable 'today' predicate: `column >= today AND column < tomorrow`,
    using Venezuela local day (UTC-4). The `date(column) = today` form wraps
    the column in a function and forces a full scan of sms_records on every
    stats request (production-size table), defeating idx_sms_records_created_at."""
    _ve_now = datetime.utcnow() - timedelta(hours=4)
    _lo_t = (_ve_now.replace(hour=0, minute=0, second=0, microsecond=0)
             + timedelta(hours=4)).strftime('%Y-%m-%d %H:%M:%S')
    _hi_t = (_ve_now.replace(hour=0, minute=0, second=0, microsecond=0)
             + timedelta(hours=28)).strftime('%Y-%m-%d %H:%M:%S')
    return f"{column} >= '{_lo_t}' AND {column} < '{_hi_t}'"


def _make_sms_price_resolver(db):
    """Request-scoped per-account SMS unit-price resolver.

    Same semantics as get_sms_unit_price_for() (own users.country, else the
    team_config default country, else the global price), but bulk-loads
    users.country once and memoizes per-country + global prices, turning
    ~4 SQL queries per account into ~2 + 2 x (#distinct countries) total."""
    users_country = {}
    for r in db.execute("SELECT id, country FROM users").fetchall():
        c = (r['country'] or '').strip()
        if c:
            users_country[r['id']] = c.upper()
    team_default = ''
    try:
        t = db.execute("SELECT country FROM team_config WHERE id = 1").fetchone()
        if t and (t['country'] or '').strip():
            team_default = t['country'].strip().upper()
    except Exception:
        pass
    country_price = {}
    global_price = [None]

    def price_for(uid):
        c = users_country.get(uid, '') or team_default
        if c:
            if c not in country_price:
                country_price[c] = get_country_sms_unit_price(c, db=db)
            if country_price[c] > 0:
                return country_price[c]
        if global_price[0] is None:
            global_price[0] = get_sms_unit_price(db=db)
        return global_price[0]
    return price_for


def set_sms_unit_price(price, db=None):
    own = db is None
    if own:
        db = get_db()
    is_pg = getattr(db, 'db_type', 'sqlite') == 'postgres'
    ts = "CURRENT_TIMESTAMP" if is_pg else "datetime('now')"
    if is_pg:
        db.execute(
            "INSERT INTO system_settings(key, value, updated_at) VALUES(?, ?, CURRENT_TIMESTAMP) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = CURRENT_TIMESTAMP",
            (BILLING_PRICE_KEY, str(price))
        )
    else:
        db.execute(
            "INSERT INTO system_settings(key, value, updated_at) VALUES(?, ?, datetime('now')) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')",
            (BILLING_PRICE_KEY, str(price))
        )
    if own:
        db.commit()
        invalidate_stats_cache()

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({'error': 'No autorizado'}), 401
        user_row = work_watch.session_user(get_db(),session['user_id'])
        if not user_row:
            session.clear()
            return jsonify({'error': 'Sesion expirada'}), 401
        user = dict(user_row)
        # Estrategia B: solo la ultima sesion iniciada es valida.
        # Si el token de la cookie no coincide con el de la base, se invalida.
        if not user.get('session_token') or session.get('session_token') != user.get('session_token'):
            session.clear()
            return jsonify({'error': 'Sesion invalidada. Se ha iniciado sesion en otro dispositivo.'}), 401
        if user['role']=='team_member':
            issued = session.get('login_ms')
            if issued is None:
                # Sessions issued before this release have a UTC login in users.
                issued = work_watch.epoch(user['last_login_at']) if user.get('last_login_at') else g.watch_now
                session['login_ms'] = issued
            if issued < g.logout_at - work_watch.DAY:
                session.clear()
                return jsonify(error='Sesión vencida a las 02:00 / 已于凌晨 2 点下线'),401
        session['role'] = user['role']
        if user['role'] == 'data_agent' and request.endpoint not in ('get_me', 'agent_report', 'agent_voice', 'lead_password', 'work_watch', 'staff_directory'):
            return jsonify(error='Acceso de solo lectura restringido'), 403
        if request.headers.get('X-Work-User',str(user['id']))!=str(user['id']):
            return jsonify(error='Cuenta cambiada'),409
        g.user = user
        denial = work_watch.guard() or business_policy.guard(get_db(), user)
        if denial:
            return denial
        return f(*args, **kwargs)
    return decorated

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({'error': 'No autorizado'}), 401
        user_row = get_db().execute("SELECT * FROM users WHERE id=? AND is_active=1 AND deleted_at IS NULL", (session['user_id'],)).fetchone()
        if not user_row:
            session.clear()
            return jsonify({'error': 'Sesion expirada'}), 401
        user = dict(user_row)
        if not user.get('session_token') or session.get('session_token') != user.get('session_token'):
            session.clear()
            return jsonify({'error': 'Sesion invalidada. Se ha iniciado sesion en otro dispositivo.'}), 401
        if user['role'] != 'admin':
            return jsonify({'error': 'Permisos insuficientes'}), 403
        g.user = user
        denial = business_policy.guard(get_db(), user)
        if denial:
            return denial
        return f(*args, **kwargs)
    return decorated

def manager_required(f):
    """Require admin or team_admin role."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({'error': 'No autorizado'}), 401
        user_row = get_db().execute("SELECT * FROM users WHERE id=? AND is_active=1 AND deleted_at IS NULL", (session['user_id'],)).fetchone()
        if not user_row:
            session.clear()
            return jsonify({'error': 'Sesion expirada'}), 401
        user = dict(user_row)
        if not user.get('session_token') or session.get('session_token') != user.get('session_token'):
            session.clear()
            return jsonify({'error': 'Sesion invalidada. Se ha iniciado sesion en otro dispositivo.'}), 401
        if user['role'] not in ('admin', 'team_admin'):
            return jsonify({'error': 'Permisos insuficientes'}), 403
        g.user = user
        denial = business_policy.guard(get_db(), user)
        if denial:
            return denial
        return f(*args, **kwargs)
    return decorated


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
        # Failsafe: fall back to default role membership rather than blocking.
        role = (user or {}).get('role')
        try:
            return page in DEFAULT_ROLE_PERMISSIONS.get(role, [])
        except Exception:
            return True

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
        'api_pwd': config['api_pwd'] or '',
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
        'api_pwd': config['api_pwd'] or '',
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


def normalize_phone(phone, default_country='+52'):
    """Normalize a phone number to E.164-ish form: +<digits>.

    Rules:
    - Strip spaces, dashes, parentheses.
    - If it already starts with '+' or '00', keep it (00 converted to +).
    - If it starts with the country code without '+' (e.g. '52155...' with 12+ digits),
      prepend '+'.
    - Otherwise prepend the default country (Mexico +52 by default), removing any
      leading domestic '0'/'1' long-distance prefix.
    Returns the normalized string; invalid (empty/too short) input returned as-is.
    """
    if not phone:
        return phone
    p = re.sub(r'[\s\-\(\)]+', '', str(phone))
    if not p:
        return phone
    if p.startswith('+'):
        digits = p[1:]
        return '+' + digits
    if p.startswith('00'):
        return '+' + p[2:]
    digits = p
    # Already has country code (>=12 digits for MX 52+10, or generic 11+ with 52 prefix)
    if len(digits) == 12 and digits.startswith('52'):
        return '+' + digits
    if len(digits) >= 11 and not digits.startswith('0') and not digits.startswith('1'):
        # Looks like it already includes a country code
        return '+' + digits
    # Domestic number: strip leading 0/1 prefix for MX, prepend default country
    if digits.startswith('0') or digits.startswith('1'):
        digits = digits.lstrip('01') or digits
    return default_country + digits


def _contact_phone(phone, country):
    # Contacts can include landlines and foreign numbers. Never coerce an
    # ambiguous input to another destination. SMS admission is stricter.
    raw = str(phone or '').strip()
    try:
        return sms_numbers.address(raw, country, mobile=False)
    except ValueError:
        return raw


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


def _contact_country(user):
    # Contact entry (including non-senders) does not authorize any delivery.
    return _sms_dial_country(user) or normalize_country(user.get('country'))


def _fmt_money(value):
    try:
        v = float(value or 0)
    except (TypeError, ValueError):
        v = 0.0
    return f"{v:.2f}"


def build_contact_template_cache(db, phones):
    """Bulk-load contact fields needed for template variable substitution.

    Returns a dict keyed by normalized phone with keys:
    name, app_name, amount, discount_amount, payment_link.
    """
    cache = {}
    norm_phones = []
    for raw in phones or []:
        p = normalize_phone((raw or '').strip())
        if p:
            norm_phones.append(p)
    if not norm_phones:
        return cache
    stripped = [p.lstrip('+') for p in norm_phones]
    placeholders = ','.join('?' for _ in stripped)
    scope, params = _contact_scope_for_group('c', g.user['id'], g.user['role'], None)
    rows = db.execute(
        "SELECT phone, name, app_name, amount, discount_amount, payment_link FROM contacts c "
        "WHERE (" + scope + ") AND REPLACE(REPLACE(REPLACE(phone, ' ', ''), '-', ''), '+', '') IN ("
        + placeholders + ") ORDER BY c.id", params + stripped
    ).fetchall()
    for row in rows:
        r = dict(row)
        key = normalize_phone(r.get('phone') or '')
        entry = {
            'name': r.get('name') or '',
            'app_name': r.get('app_name') or '',
            'amount': r.get('amount') if r.get('amount') is not None else 0,
            'discount_amount': r.get('discount_amount') if r.get('discount_amount') is not None else 0,
            'payment_link': r.get('payment_link') or '',
        }
        cache[key] = entry
        cache[key.lstrip('+')] = entry
    return cache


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


_SUPPORTED_COUNTRIES = ('mx', 'co', 'pe', 'ar')


def normalize_country(country):
    """Normalize a country code to one of mx/co/pe/ar or ''."""
    c = (country or '').strip().lower()
    return c if c in _SUPPORTED_COUNTRIES else ''


# International calling codes used to strip a leading country code before
# applying a per-trunk dial-plan prefix (see infin8linx_make_call).
_COUNTRY_CALLING_CODES = {'mx': '52', 'co': '57', 'pe': '51', 'ar': '54'}


def allocate_extension(exclude_id=None, country=None, catalog_only=False):
    """Auto-assign a free extension for a country.

    Prefers the extensions catalog (managed from the Extensiones page); when
    the catalog is empty (older installs that only configured pool strings),
    falls back to the voice_config pool strings. Returns the chosen extension
    or '' if none is available. The caller must invoke
    _extensions_mark_assigned(ext, user_id, country) after the user is created.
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


# ---------------------------------------------------------------------------
# Extensions catalog (separate management page)
# ---------------------------------------------------------------------------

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
SHORT_ALPHABET = 'abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789'


def _short_code_for_url(url):
    """Derive a short code from the URL so the same long link reuses one code."""
    import hashlib
    import base64
    digest = hashlib.sha256(url.strip().encode('utf-8')).digest()
    num = int.from_bytes(digest[:8], 'big')
    code = ''
    while num > 0 and len(code) < 8:
        code += SHORT_ALPHABET[num % len(SHORT_ALPHABET)]
        num //= len(SHORT_ALPHABET)
    return (code or 'x0') + ('a' * (6 - len(code)) if len(code) < 6 else '')


def _short_link_base():
    """Absolute base URL for short links. env overrides; else the request host."""
    override = (os.environ.get('SHORT_LINK_BASE_URL') or '').strip().rstrip('/')
    if override:
        return override
    try:
        return request.host_url.rstrip('/')
    except Exception:
        return ''


def _random_short_code(length):
    """Cryptographically random collision-resistant short code (no 0/O/1/l/I)."""
    return ''.join(secrets.choice(SHORT_ALPHABET) for _ in range(length))


def create_or_get_short_link(original_url, db=None, auto_commit=True):
    """Return a full short URL for an original http(s) link (reused if exists).

    P0-02: the send flows hold a row lock on the sender account across the whole
    request and must NOT release it early. The historical implementation called
    db.commit()/db.rollback() here, which COMMITTED the surrounding send
    transaction (releasing the lock) or rolled it back entirely — two concurrent
    sends with a payment link could both pass the quota check. New contract:
    - `db` = the caller's connection to JOIN its transaction (None → fresh
      request-scoped connection),
    - `auto_commit=False` keeps the caller's transaction open; the unique-key
      race on `code` is isolated with a SAVEPOINT so only this INSERT rewinds.

    P1 (collision / phantom codes):
    - The lookup reads `code, original_url`; a code already mapped to a
      DIFFERENT original_url is never reused (no cross-customer redirects).
    - Candidates: the deterministic URL-derived code first (historical codes
      stay valid), then cryptographically random 12-16 char codes on collision.
    - Bounded retries; on persistent failure the ORIGINAL url is returned
      (safe degradation) — never a code that does not exist in the table.
    """
    url = (original_url or '').strip()
    if not url or not url.lower().startswith(('http://', 'https://')):
        return url  # nothing to shorten
    base = _short_link_base()
    if not base:
        return url  # cannot build absolute link
    if db is None:
        db = get_db()
    try:
        # --- Candidate 1: deterministic code derived from the URL. ---
        candidate = _short_code_for_url(url)
        row = db.execute(
            "SELECT code, original_url FROM short_links WHERE code=?", (candidate,)
        ).fetchone()
        if row and row['original_url'] == url:
            return f"{base}/l/{row['code']}"
        if getattr(g, 'sms_dry_run', False):
            # No inserts during preview. A true collision is rechecked at commit.
            return f"{base}/l/{candidate if not row else 'x' * 12}"
        if not row:
            # Code free: try to insert it (unique race isolated by a SAVEPOINT).
            in_sp = False
            try:
                db.execute("SAVEPOINT sp_shortlink")
                in_sp = True
            except Exception:
                in_sp = False
            try:
                db.execute(
                    "INSERT INTO short_links (code, original_url, hit_count) VALUES (?, ?, 0)",
                    (candidate, url)
                )
                if in_sp:
                    try:
                        db.execute("RELEASE sp_shortlink")
                    except Exception:
                        pass
                if auto_commit:
                    db.commit()
                return f"{base}/l/{candidate}"
            except Exception:
                # A concurrent request created this code while we were inserting.
                if not in_sp:
                    # Without a savepoint the caller's transaction may be aborted;
                    # never keep issuing statements on it. Safe fallback: url.
                    app.logger.warning('[shortlink] unique conflict without savepoint; returning url as-is')
                    return url
                try:
                    db.execute("ROLLBACK TO sp_shortlink")
                except Exception:
                    pass
                # Same URL may have been committed by the racing request.
                r2 = db.execute(
                    "SELECT code FROM short_links WHERE original_url=?", (url,)
                ).fetchone()
                if r2:
                    if auto_commit:
                        db.commit()
                    return f"{base}/l/{r2['code']}"
                # The deterministic code is genuinely taken by another URL: fall
                # through to the random long-code path below.
        # --- Candidate 2+: random long codes (12-16 chars), bounded retries. ---
        for attempt in range(5):
            candidate = _random_short_code(12 + (attempt % 5))
            row = db.execute(
                "SELECT code, original_url FROM short_links WHERE code=?", (candidate,)
            ).fetchone()
            if row:
                if row['original_url'] == url:
                    return f"{base}/l/{row['code']}"
                continue  # code occupied by a different URL -> try the next one
            in_sp = False
            try:
                db.execute("SAVEPOINT sp_shortlink")
                in_sp = True
            except Exception:
                in_sp = False
            try:
                db.execute(
                    "INSERT INTO short_links (code, original_url, hit_count) VALUES (?, ?, 0)",
                    (candidate, url)
                )
                if in_sp:
                    try:
                        db.execute("RELEASE sp_shortlink")
                    except Exception:
                        pass
                if auto_commit:
                    db.commit()
                return f"{base}/l/{candidate}"
            except Exception:
                if not in_sp:
                    app.logger.warning('[shortlink] unique conflict without savepoint; returning url as-is')
                    return url
                try:
                    db.execute("ROLLBACK TO sp_shortlink")
                except Exception:
                    pass
                # Race lost; loop retries with another random code.
        # Bounded attempts exhausted: never return a code that isn't in the table.
        app.logger.warning(
            '[shortlink] could not allocate a unique code for %s; returning original url (safe fallback)', url)
        return url
    except Exception as e:
        app.logger.warning(f"[shortlink] create failed: {e}")
        return url


def shorten_payment_link(value, db=None, auto_commit=True):
    """Shorten only real http(s) links; pass through anything else."""
    v = (value or '').strip()
    if v.lower().startswith(('http://', 'https://')):
        return create_or_get_short_link(v, db=db, auto_commit=auto_commit)
    return v


def is_sms_api_configured(user_id=None):
    """Check if SMS API is properly configured."""
    if user_id:
        config = get_team_sms_config(user_id)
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
# Frontend route
# ============================================================

@app.before_request
def mark_report_read():
    if request.method == 'GET' and request.headers.get('X-Report-Refresh') in ('start', 'check'):
        g.report_began = time.time()


@app.after_request
def refresh_current_report(response):
    # Authorized screen reads, including a current-day gap before the first sync.
    # Never launch from downloads, historical reports, audits or detail dialogs.
    if (hasattr(g, 'report_began') and hasattr(g, 'report_country')
            and (response.status_code == 200 or (response.status_code == 502 and getattr(g,'archive_gap',False)))
            and response.is_json and 'export' not in request.args):
        try:
            status, finished = report_refresh.request_update(
                sys.modules[__name__], request.headers['X-Report-Refresh'] == 'start',
                g.report_country, g.report_began)
            if finished:
                response.headers['X-Report-Finished'] = str(int(finished * 1000))
        except Exception:
            app.logger.exception('Cannot schedule Infinity refresh')
            status = 'unavailable'
        response.headers['X-Report-Sync'] = status
    return response


@app.after_request
def add_cache_headers(response):
    """Add cache headers: HTML must not be cached (so asset version bumps take effect);
    static files under /static/ use 1 hour cache with ETag validation."""
    if request.path in ('/', '/home', '/login', '/panel') or request.path.startswith('/api/'):
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    elif request.path.startswith('/static/'):
        response.headers['Cache-Control'] = 'public, max-age=3600'
    return response

@app.route('/')
def index():
    if request.host.partition(':')[0].lower() in ('pagoserve.com', 'www.pagoserve.com'):
        query = '?' + request.query_string.decode('latin1') if request.query_string else ''
        return redirect('/home' + query, code=302)
    return render_template(
        'index.html',
        app_environment=app.config['APP_ENVIRONMENT'],
        app_label=app.config['APP_LABEL'],
    )


@app.route('/panel')
@app.route('/login')
def panel():
    return render_template(
        'index.html',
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
    data = request.get_json()
    username = data.get('username', '').strip()
    password = data.get('password', '')
    if not username or not password:
        return jsonify({'error': 'Usuario y contrasena son requeridos'}), 400
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE username=? AND deleted_at IS NULL", (username,)).fetchone()
    if not user or user['password_hash'] != hash_password(password):
        return jsonify({'error': 'Credenciales invalidas'}), 401
    if not user['is_active']:
        return jsonify({'error': 'Cuenta desactivada. Contacte al administrador.'}), 403

    # Single-session policy: generate a new token for this login.
    # Any older session with a different token is invalidated.
    session_token = secrets.token_urlsafe(32)
    session['user_id'] = user['id']
    session['role'] = user['role']
    session['session_token'] = session_token
    session['login_ms'] = work_watch.now_ms()

    # Record login IP and rotate session token
    login_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
    changed = db.execute(
        "UPDATE users SET last_login_ip=?, last_login_at=datetime('now'), session_token=? WHERE id=? AND deleted_at IS NULL",
        (login_ip, session_token, user['id'])
    )
    if not changed.rowcount:
        session.clear()
        return jsonify({'error': 'Credenciales invalidas'}), 401
    work_watch.pulse(db, user, work_watch.now_ms(), login=True)
    db.commit()
    return jsonify({
        'user': {
            'id': user['id'],
            'username': user['username'],
            'full_name': user['full_name'],
            'role': user['role'],
            'role_label': ROLE_LABELS.get(user['role'], user['role'])
        }
    })

@app.route('/api/auth/logout', methods=['POST'])
def logout():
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
    if g.user['role'] == 'data_agent':
        is_lead = _is_group_lead(g.user['id'])
        menu = _role_menu('group-lead' if is_lead else 'data_agent')
        pages = _agent_pages(is_lead)
        return jsonify(user=dict(id=g.user['id'], username=g.user['username'],
                            full_name=g.user['full_name'], role='data_agent',
                            group_lead=is_lead, work_inbox=work_watch.inbox_allowed(g.user,is_lead,pages),
                            role_label='Líder de grupo' if is_lead else 'Data Agent', permissions=pages, permsConfigured=True,
                            agent_voice=(not is_lead or 'voice-cdr' in menu) and bool(
                                access_policy.voice_members(get_db(), g.user['id'])),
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
        'user': {
            'id': g.user['id'],
            'username': g.user['username'],
            'full_name': g.user['full_name'],
            'role': g.user['role'],
            'role_label': ROLE_LABELS.get(g.user['role'], g.user['role']),
            'permissions': [p for p in permissions if p not in RETIRED_PAGE_IDS],
            'permsConfigured': perms_configured,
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
            "SELECT id, username, full_name FROM users WHERE role='team_admin' AND is_active=1 ORDER BY COALESCE(NULLIF(full_name,''), username)"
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
    for r in rows:
        if not r:
            continue
        label = (r['full_name'] or '').strip() or r['username']
        teams.append({'id': r['id'], 'username': r['username'], 'label': label})
    return jsonify({'teams': teams})


_DIRECTORY_LEAD = """EXISTS(SELECT 1 FROM access_grants a WHERE a.subject_id=u.id AND a.team_id=u.team_creator_id
                      AND a.capability='group_lead' AND a.resource='' AND u.role='data_agent')"""


def _directory_filter(current):
    clauses = ["u.deleted_at IS NULL", "u.id != ?"]
    params = [current['id']]
    if current['role'] != 'admin':
        clauses.extend(["u.team_creator_id = ?", "u.role NOT IN ('admin','team_admin')"])
        params.append(current['id'])
    role = request.args.get('role', '').strip()
    search = request.args.get('search', '').strip()
    if role in ('group-lead', 'data_agent'):
        clauses.append("u.role = 'data_agent'")
        clauses.append(_DIRECTORY_LEAD if role == 'group-lead' else 'NOT ' + _DIRECTORY_LEAD)
    elif role:
        clauses.append("u.role = ?")
        params.append(role)
    if search:
        clauses.append("(LOWER(u.username) LIKE LOWER(?) OR LOWER(u.full_name) LIKE LOWER(?))")
        params.extend([f'%{search}%'] * 2)
    return " WHERE " + " AND ".join(clauses) + " ORDER BY u.created_at DESC, u.id DESC", params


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
    for u in users:
        ud = dict(u)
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
    return jsonify(users=result, actions=business_policy.user_actions(db,current),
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


def _team_available_for_assignment(db, leader_id):
    # Serialize new memberships with the last-member check during archival.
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
        if not rp:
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
        if role not in ('team_member', 'data_agent'):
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
    if team_creator_id and not _team_available_for_assignment(db, team_creator_id):
        return jsonify({'error': 'El equipo seleccionado no existe'}), 400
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
        denial = _lock_batch(db,[user_id])
        if denial:
            return denial
    else:
        lock_user_row(db, user_id)
    user = db.execute("SELECT * FROM users WHERE id=? AND deleted_at IS NULL", (user_id,)).fetchone()
    if not user:
        return jsonify({'error': 'Usuario no encontrado'}), 404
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
            if not _team_available_for_assignment(db, new_team):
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
    lock_user_row(db, user_id)
    user = db.execute("SELECT * FROM users WHERE id=? AND deleted_at IS NULL", (user_id,)).fetchone()
    if not user:
        return jsonify({'error': 'Usuario no encontrado'}), 404
    # Permission checks
    if current['role'] == 'admin':
        # System admin can delete team_admins (but not other system admins)
        if user['role'] == 'admin':
            return jsonify({'error': 'No puede eliminar a otro Administrador del Sistema'}), 403
    elif current['role'] == 'team_admin':
        # Team admin can only delete their own team members
        if user['team_creator_id'] != current['id']:
            return jsonify({'error': 'Solo puede eliminar miembros de su propio equipo'}), 403
        if user['role'] not in ('team_member', 'data_agent'):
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

def _bulk_create_users_core(current_user, users, default_api_config_id, default_password=None, assign_extensions=False, default_country=None, default_category_id=None):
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

    if current_user['role'] == 'admin':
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
                                                     False,assign_row)
            if err:
                errors.append(dict(index=idx,username=username,error=err[0]))
                continue
        # Las extensiones nunca se leen del archivo: se asignan automaticamente.
        extnumber = None

        if not username:
            errors.append({'index': idx, 'username': username, 'error': 'Usuario requerido'})
            continue

        # Solo el usuario es obligatorio. Si no hay contrasena (ni por fila ni por defecto),
        # se genera una combinacion irregular de 10 caracteres alfanumericos.
        password = (u.get('password') or '').strip() or (default_password or '').strip()
        generated_password = False
        if not password:
            password = generate_password(10)
            generated_password = True
        elif len(password) < 6:
            errors.append({'index': idx, 'username': username, 'error': 'Contrasena minimo 6 caracteres'})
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
        if team_creator_id and not _team_available_for_assignment(db, team_creator_id):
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
                (username, hash_password(password), full_name, role, team_creator_id, extnumber, country or None, row_cat)
            ).fetchone()
            new_user_id = new_user_row['id']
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
        for row in rows[1:]:
            if row is None or all(c is None or str(c).strip() == '' for c in row):
                continue
            def get(key):
                ci = col_index.get(key)
                if ci is None or ci >= len(row):
                    return ''
                return '' if row[ci] is None else str(row[ci])
            users.append({
                'username': get('username'),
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


def _batch_result(kind, rows, errors, export=True):
    db = get_db()
    try:
        payload = {kind: [{k: v for k, v in row.items() if k != 'password'} for row in rows],
                   kind + '_count': len(rows), 'errors': errors, 'error_count': len(errors)}
        if export and rows:
            payload['xlsx'] = _password_file(rows)
        response = jsonify(payload)
        response.headers['Cache-Control'] = 'private, no-store'
        db.commit()
    except Exception:
        db.rollback()
        app.logger.error('Account batch failed actor=%s operation=%s', g.user['id'], kind)
        return jsonify(error='Error al preparar el lote. Verifique las cuentas antes de repetir.'), 500
    app.logger.warning('Account batch actor=%s operation=%s excel=%s ids=%s',
                       g.user['id'], kind, 'xlsx' in payload, [r['id'] for r in rows])
    return response


def _lock_batch(db, targets=()):
    # Policy writes also lock the manager. Recheck session and role after waiting.
    if targets and db.db_type == 'postgres':
        # Acquire the same locks in ascending ID order in one round trip.
        ids = sorted(set(targets) | {g.user['id']})
        marks = ','.join('?' for _ in ids)
        db.execute(f"SELECT id FROM users WHERE id IN ({marks}) ORDER BY id FOR UPDATE", ids).fetchall()
    else:
        # SQLite BEGIN IMMEDIATE covers the transaction, including every target.
        lock_user_row(db, g.user['id'])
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


def _create_batch(users, defaults, assign_extensions):
    db = get_db()
    default = defaults.get('default_password') or ''
    if not isinstance(default, str) or not isinstance(defaults.get('country') or '',str) or any(not isinstance(u, dict) or
            any(not isinstance(u.get(k) or '', str) for k in ('username','password','full_name','country'))
            for u in users):
        return jsonify(error='Formato inválido'), 400
    # SQLite SAVEPOINTs must have an outer transaction.
    denial = _lock_batch(db)
    if denial:
        return denial
    export = business_policy.user_actions(db, g.user).get('export', True) is True
    if not export and not default.strip() and any(not (u.get('password') or '').strip() for u in users):
        db.rollback()
        return jsonify(error='Sin permiso de exportación, indique todas las contraseñas.'), 403
    created, errors, _ = _bulk_create_users_core(
        g.user, users, defaults.get('api_config_id'), default, assign_extensions=assign_extensions,
        default_country=defaults.get('country'), default_category_id=defaults.get('category_id'))
    if created is None:
        db.rollback()
        return jsonify(error=errors[0]['error']), 409
    for item in created:
        item['team'] = item['username'] if g.user['role'] == 'admin' else g.user['username']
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
    if not preview:
        denial = _lock_batch(db, ids)
        if denial:
            return denial
    marks = ','.join('?' for _ in ids)
    rows = [dict(r) for r in db.execute(f"""
        SELECT u.id,u.username,u.full_name,u.role,u.team_creator_id,u.password_hash,
               CASE WHEN u.role='team_admin' THEN u.username ELSE t.username END AS team
          FROM users u LEFT JOIN users t ON t.id=u.team_creator_id
         WHERE u.id IN ({marks}) AND u.deleted_at IS NULL ORDER BY u.id""", ids).fetchall()]
    if len(rows) != len(ids) or any(
            r['id'] == g.user['id'] or r['role'] == 'admin' or
            (g.user['role'] == 'team_admin' and
             (r['role'] != 'team_member' or r['team_creator_id'] != g.user['id'])) for r in rows):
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
    updates = []
    for row in rows:
        del row['password_hash']
        row['password'] = generate_password(10)
        updates.append((hash_password(row['password']), row['id']))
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
        where, params = _directory_filter(current_user) if directory else (' WHERE u.deleted_at IS NULL ORDER BY u.id', ())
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
            WHERE u.deleted_at IS NULL AND (u.id=? OR (u.team_creator_id=? AND u.role NOT IN ('admin','team_admin')))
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
        lock_user_row(db, uid)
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
            if user['team_creator_id'] != current['id']:
                errors.append({'id': uid, 'username': user['username'], 'error': 'No es miembro de su equipo'})
                continue
            if user['role'] not in ('team_member', 'data_agent'):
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

# ============================================================
# Permissions API (admin manages menu access for each user)
# ============================================================

# Available menu pages that can be assigned
AVAILABLE_PAGES = [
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
    'settlement', 'work-quality', 'activity', 'role-permissions', 'team-api-select', 'ai-assist']
ROLE_MENU_KEY = 'sidebar.role.'


def _sidebar_key(role):
    return 'sidebar.v2.' + role if role in ('admin','data_agent') else ROLE_MENU_KEY + role


def _is_group_lead(uid):
    return bool(get_db().execute(
        "SELECT 1 FROM access_grants WHERE subject_id=? AND capability='group_lead' AND resource=''",
        (uid,)).fetchone())


def _agent_pages(is_lead=False):
    menu = _role_menu('group-lead' if is_lead else 'data_agent')
    return ['agent-report'] if menu is None or 'agent-report' in menu else []


def _role_menu(role):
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
                                    for p in AVAILABLE_PAGES], roles=role_perms)

@app.route('/api/role-permissions/<role>', methods=['PUT'])
@admin_required
def update_role_permissions(role):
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
    if role in ('admin', 'team_admin', 'team_member', 'data_agent'):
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
    if target['role'] in ('admin', 'data_agent'):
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

# ============================================================
# Contacts API
# ============================================================

def _contact_visible_where(alias: str = "c") -> tuple[str, list]:
    """Return (WHERE clause fragment, params) for contacts visible to current user.

    admin          -> all contacts
    team_admin     -> own + team members' contacts
    custom role    -> the team of the team_admin who created this user
    team_member    -> own contacts only
    """
    return _scope_where(alias, g.user['id'], g.user['role'])


def _group_shared_owner(uid: int, role) -> int | None:
    """Resolve the team-admin id that a group should be shared under, for
    team-shared group visibility.

    - team_admin     -> uid (their whole team shares the group)
    - member/custom  -> their own team_admin (via team_creator_id), so a normal
                        "agent" can see and use groups created by their team
                        admin / teammates; falls back to None (own-only) when
                        the user belongs to no team.
    """
    if role == 'team_admin':
        return uid
    db = get_db()
    row = db.execute("SELECT team_creator_id FROM users WHERE id=?", (uid,)).fetchone()
    return (row['team_creator_id'] if row and row['team_creator_id'] is not None else None)


def _group_visible_where(alias: str, uid: int, role) -> tuple[str, list]:
    """Return (WHERE fragment, params) for contact_groups visible to the current
    user. Groups are team-shared resources:
      admin          -> all groups
      team_admin     -> own + their members' groups
      member/custom  -> the team of their team_admin (incl. the admin and the
                        partner members); no team -> own only
    """
    if role == 'admin':
        return "1=1", []
    owner = _group_shared_owner(uid, role)
    if owner is not None:
        return (f"({alias}.created_by = ? OR {alias}.created_by IN "
                f"(SELECT id FROM users WHERE team_creator_id = ?))", [owner, owner])
    return f"{alias}.created_by = ?", [uid]


def _group_assignable(uid: int, role, group_id) -> bool:
    """Whether the user may assign a contact to the given group.

    Mirrors the group dropdown visibility (_group_visible_where): any group
    the user can SEE in their dropdown is also a valid assignment target.
    Replaces the older 'own groups only' checks that silently dropped a
    team-shared group chosen by a member (contact got saved with no group,
    so the group looked empty afterwards).
    """
    try:
        gid = int(group_id)
    except (TypeError, ValueError):
        return False
    db = get_db()
    where, params = _group_visible_where('cg', uid, role)
    row = db.execute(
        "SELECT cg.id FROM contact_groups cg WHERE cg.id=? AND (" + where + ")",
        [gid] + params
    ).fetchone()
    return row is not None


def _contact_scope_for_group(alias: str, uid: int, role, group_id) -> tuple[str, list]:
    """Contact-visibility WHERE for a selected group.

    Contacts are ALWAYS account-isolated and never shared via a group, no
    matter which (even team-shared) group is selected. A group is only a
    container/filter for the rows the current account is already allowed to
    see; putting a contact into a group must NEVER widen its visibility to the
    rest of the team. So this returns the normal per-role scope:

      admin        -> 1=1 (all)
      team_admin   -> own + their team members (their managed scope)
      member/custom-> own only

    The selected group_id is intentionally ignored for scoping purposes (it is
    still applied as a plain `group_id = ?` filter by the caller).
    """
    return _scope_where(alias, uid, role)


def _can_manage_contact(contact: sqlite3.Row | None) -> bool:
    """Whether the current user is allowed to edit/delete the given contact."""
    if contact is None:
        return False
    role = session.get('role')
    if role == 'admin':
        return True
    owner = contact['created_by']
    if role == 'team_admin':
        return owner == session['user_id'] or owner in _team_member_ids(session['user_id'])
    # custom role scoped to its team_admin's team
    tmo = _team_scope_owner_id(session.get('user_id'), role)
    if tmo is not None:
        return owner == session['user_id'] or owner == tmo or owner in _team_member_ids(tmo)
    return owner == session['user_id']


def _team_member_ids(team_admin_id: int) -> list[int]:
    db = get_db()
    return [r['id'] for r in db.execute(
        "SELECT id FROM users WHERE team_creator_id=?", (team_admin_id,)
    ).fetchall()]


# Built-in roles that own system-level scope; anything else is a custom role
# (e.g. data agent) that must be treated like a member of the team that created it.
_BUILTIN_ROLES = ('admin', 'team_admin', 'team_member')


def _is_custom_role(role) -> bool:
    """True when role is not one of the three built-in roles."""
    return role is not None and role not in _BUILTIN_ROLES


def _team_scope_owner_id(uid: int, role) -> int | None:
    """Resolve the team-admin id whose team the given user belongs to, for
    data-scoping purposes.

    - admin          -> None  (all data, scope not restricted)
    - team_admin     -> uid   (own team)
    - team_member    -> None  (own data only)
    - custom role    -> the team_admin who created this user (via team_creator_id),
                        so a data agent sees the whole team; if none, None
    """
    if role == 'team_admin':
        return uid
    if role == 'data_agent':
        return None
    if not _is_custom_role(role):
        return None
    db = get_db()
    row = db.execute("SELECT team_creator_id FROM users WHERE id=?", (uid,)).fetchone()
    return (row['team_creator_id'] if row and row['team_creator_id'] is not None else None)


def _scope_where(alias: str, uid: int, role, mode: str = 'auto') -> tuple[str, list]:
    """Return (WHERE fragment, params) for data rows owned by users in the
    current user's scope, mirroring SMS/voice/contact visibility:

    admin       -> 1=1 (always, regardless of mode; no data restriction)
    mode='own'  -> the current user's own rows only
    mode='team' -> the current user's managed scope (team_admin: own + members;
                   custom role/data agent: the team that created it)
    mode='auto' -> normal per-role rule:
                   team_admin  -> own + own team members
                   custom role -> the team of the team_admin who created this user
                   team_member -> own only
    """
    if mode == 'own':
        return f"{alias}.created_by = ?", [uid]
    if role == 'admin':
        return "1=1", []
    if role == 'team_admin':
        # team_admin always scopes to their whole team
        owner = uid
    else:
        # member / custom role: 'auto' and 'team' both resolve the managing
        # team-admin via team_creator_id (data agent sees the whole team),
        # falling back to the user themself when there is no team.
        owner = _team_scope_owner_id(uid, role)
    if owner is not None:
        return (f"({alias}.created_by = ? OR {alias}.created_by IN "
                f"(SELECT id FROM users WHERE team_creator_id = ?))", [owner, owner])
    return f"{alias}.created_by = ?", [uid]


def _record_scope_ids(uid, role):
    """Intersect the authenticated scope with every requested team and account.
    Only None is unrestricted. An empty intersection must produce no rows.
    """
    visible = None if role == 'admin' else set(_scope_user_ids(uid, role))
    for key in ('team', 'sender', 'account'):
        for raw in request.args.getlist(key):
            value = raw.strip()
            if not value:
                continue
            if not re.fullmatch(r'[1-9][0-9]{0,9}', value) or int(value) > 2147483647:
                return []
            ids = set(_team_user_ids(value)) if key == 'team' else {int(value)}
            visible = ids if visible is None else visible & ids
    return None if visible is None else sorted(visible)


def _scope_where_unnamed(uid: int, role, mode: str = 'auto') -> tuple[str, list]:
    """Like _scope_where but for tables queried without an alias (the fragment
    references `created_by` directly). Admin returns ("1=1", []). See _scope_where
    for the semantics of mode ('auto' | 'own' | 'team')."""
    if mode == 'own':
        return "created_by = ?", [uid]
    if role == 'admin':
        return "1=1", []
    if role == 'team_admin':
        # team_admin always scopes to their whole team
        owner = uid
    else:
        # member / custom role: resolve the managing team-admin via
        # team_creator_id; fall back to themself when there is no team.
        owner = _team_scope_owner_id(uid, role)
    if owner is not None:
        return (f"(created_by = ? OR created_by IN "
                f"(SELECT id FROM users WHERE team_creator_id = ?))", [owner, owner])
    return "created_by = ?", [uid]


def _scope_user_ids(uid: int, role) -> list[int]:
    """Return the list of user ids whose data is visible to the current user
    (for `IN (...)` filters). Admin returns [] meaning "all" (caller chooses)."""
    if role == 'admin':
        return []
    db = get_db()
    if role == 'team_admin':
        ids = [uid] + [r['id'] for r in db.execute(
            "SELECT id FROM users WHERE team_creator_id=?", (uid,)).fetchall()]
        return ids
    owner = _team_scope_owner_id(uid, role)
    if owner is not None:
        ids = [owner] + [r['id'] for r in db.execute(
            "SELECT id FROM users WHERE team_creator_id=?", (owner,)).fetchall()]
        if uid not in ids:
            ids.append(uid)
        return ids
    return [uid]


def _parse_money(value):
    """Parse a numeric money field coming from JSON; return float or 0.0."""
    if value is None or value == '':
        return 0.0
    try:
        v = float(str(value).replace(',', '').strip())
        return round(v, 2)
    except (TypeError, ValueError):
        return 0.0


def _parse_dt(value):
    """Parse a datetime coming from JSON into a 'YYYY-MM-DD HH:MM:SS' string.
    Accepts both ISO ('YYYY-MM-DD[T ]HH:MM[:SS]', from datetime-local) and the
    Spanish habit 'DD/MM/YYYY[ HH:MM[:SS]]'. Empty/None or unparseable -> None
    (used to clear a promised follow-up)."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if s.endswith('Z'):
        s = s[:-1]
    s = s.replace('T', ' ')
    out = '%Y-%m-%d %H:%M:%S'
    # ISO first, then Spanish habit (DD/MM/AAAA)
    patterns = (
        # ISO date+time
        (r'(\d{4})-(\d{2})-(\d{2})[ ](\d{1,2}):(\d{2}):(\d{2})', '%Y-%m-%d %H:%M:%S'),
        (r'(\d{4})-(\d{2})-(\d{2})[ ](\d{1,2}):(\d{2})', '%Y-%m-%d %H:%M'),
        (r'(\d{4})-(\d{2})-(\d{2})', '%Y-%m-%d'),
        # Spanish habit DD/MM/AAAA
        (r'(\d{1,2})/(\d{1,2})/(\d{4})[ ](\d{1,2}):(\d{2}):(\d{2})', '%d/%m/%Y %H:%M:%S'),
        (r'(\d{1,2})/(\d{1,2})/(\d{4})[ ](\d{1,2}):(\d{2})', '%d/%m/%Y %H:%M'),
        (r'(\d{1,2})/(\d{1,2})/(\d{4})', '%d/%m/%Y'),
        # Spanish with 4-digit year then time, and dots as separators
        (r'(\d{1,2})\.(\d{1,2})\.(\d{4})[ ](\d{1,2}):(\d{2})', '%d.%m.%Y %H:%M'),
        (r'(\d{1,2})\.(\d{1,2})\.(\d{4})', '%d.%m.%Y'),
    )
    for pat, fmt in patterns:
        m = re.match(pat, s)
        if m:
            try:
                dt = datetime.strptime(m.group(0), fmt)
                # Si solo se indico la fecha, se asume el fin del dia: la promesa
                # es valida durante todo el dia (cualquier contacto ese dia cuenta
                # como cumplido). Evita marcar como vencida al scotar solo fecha.
                if not re.search(r':\d{2}(:\d{2})?', m.group(0)):
                    dt = dt.replace(hour=23, minute=59, second=59)
                return dt.strftime(out)
            except ValueError:
                return None
    return None


def _phone_digits_tail(phone, n=10):
    """Return the last n digits of a phone number for loose matching."""
    digits = re.sub(r'\D', '', str(phone or ''))
    return digits[-n:] if len(digits) >= n else digits


def _contact_stats_map(contacts):
    """Aggregate per-phone SMS count, call count and total talk seconds for the
    given contacts, matching by the last 10 digits (tolerant to +/prefix
    differences). Scoped like SMS/voice records: admin = all, team_admin = own
    + team members, team_member = own.
    Returns {phone_key: {'sms': n, 'calls': n, 'talk_time': seconds}}.
    """
    out = {}
    if not contacts:
        return out
    uid = session.get('user_id')
    role = session.get('role')

    # Build set of candidate phone keys (both full digits and last 10).
    keys = set()
    for c in contacts:
        k = _phone_digits_tail(c['phone'])
        if k:
            keys.add(k)
    if not keys:
        return out
    keylist = sorted(keys)

    # Build a lowercase-email -> set(phone keys) map for email-count matching.
    email_map = {}
    for c in contacts:
        k = _phone_digits_tail(c['phone'])
        eml = (c.get('email') or '').strip().lower()
        if k and eml:
            email_map.setdefault(eml, set()).add(k)

    # Scope clause on records (mirrors sms/voice visibility).
    scope, sparams = _scope_where_unnamed(uid, role)
    if role != 'admin':
        scope = ' AND (' + scope + ')'
    sparams = list(sparams)

    # Coarse SQL pre-filter: match the last 8 digits with a LIKE wildcard, then
    # exact last-10 matching is done in Python (avoids a full table scan).
    tails8 = sorted({re.sub(r'\D', '', str(c['phone']))[-8:]
                     for c in contacts if re.sub(r'\D', '', str(c['phone'] or ''))})
    if not tails8:
        return out
    like_clause = ' OR '.join(['phone LIKE ?'] * len(tails8))
    like_params = [f'%{t}' for t in tails8]

    # SMS counts.
    try:
        rows = get_db().execute(
            "SELECT phone FROM sms_records WHERE (" + like_clause + ")" + scope,
            like_params + sparams).fetchall()
        for r in rows:
            k = _phone_digits_tail(r['phone'])
            if k in keys:
                out.setdefault(k, {'sms': 0, 'calls': 0, 'talk_time': 0, 'emails': 0})['sms'] += 1
    except Exception:
        pass

    # Voice counts + duration (talk time only counts answered/completed calls).
    try:
        rows = get_db().execute(
            "SELECT phone, duration, status FROM voice_records WHERE (" + like_clause + ")" + scope,
            like_params + sparams).fetchall()
        for r in rows:
            k = _phone_digits_tail(r['phone'])
            if k in keys:
                d = out.setdefault(k, {'sms': 0, 'calls': 0, 'talk_time': 0, 'emails': 0})
                d['calls'] += 1
                if str(r['status'] or '').lower() in ('completed', 'answered', 'conectada'):
                    try:
                        d['talk_time'] += int(r['duration'] or 0)
                    except (TypeError, ValueError):
                        pass
    except Exception:
        pass

    # Email counts (matched by the contact's email against recipient_email).
    if email_map:
        eml_keylist = sorted({k for k in email_map if k})
        if eml_keylist:
            try:
                eml_ph = ','.join(['?'] * len(eml_keylist))
                rows = get_db().execute(
                    "SELECT LOWER(recipient_email) AS em FROM email_records "
                    "WHERE LOWER(recipient_email) IN (" + eml_ph + ")" + scope,
                    eml_keylist + sparams).fetchall()
                for r in rows:
                    for k in email_map.get(r['em'], ()):
                        out.setdefault(k, {'sms': 0, 'calls': 0, 'talk_time': 0, 'emails': 0})['emails'] += 1
            except Exception:
                pass

    # Re-key result for convenience callers (they look up by contact phone).
    return out


def _call_result_label(status: str) -> str:
    """Normalize a raw call status/outcome into a short Spanish result label."""
    s = str(status or '').strip().lower()
    return {
        'completed': 'Contestada',
        'answered': 'Contestada',
        'connected': 'Contestada',
        'conectada': 'Contestada',
        'busy': 'Ocupado',
        'no-answer': 'Sin respuesta',
        'failed': 'Fallida',
        'rejected': 'Rechazada',
        'canceled': 'Cancelada',
        'cancelled': 'Cancelada',
        'ringing': 'Timbrando',
        'initiated': 'Iniciada',
        'pending': 'Pendiente',
        'unknown': 'Desconocido',
    }.get(s, 'Desconocido')


def _call_ts(row, *cols) -> str:
    """Return a normalized 'YYYY-MM-DD HH:MM:SS' string for the first non-empty
    timestamp column present on the row (works for PG datetime and SQLite str)."""
    for col in cols:
        try:
            v = row[col]
        except (IndexError, KeyError):
            v = None
        if v in (None, ''):
            continue
        if isinstance(v, datetime):
            return v.strftime('%Y-%m-%d %H:%M:%S')
        sval = str(v)
        return sval.split('.', 1)[0] if len(sval) >= 19 else sval
    return ''


def _last_call_map(contacts) -> dict:
    """For each contact (matched by last-10 phone digits), return the single most
    recent Infinity voice call.
    Same role scope as SMS/voice records.
    Returns {phone_key: {result, status, at, duration, channel}}.
    """
    out: dict = {}
    if not contacts:
        return out
    uid = session.get('user_id')
    role = session.get('role')
    keys = {k for c in contacts
            for k in (_phone_digits_tail(c['phone']),) if k}
    if not keys:
        return out
    scope, sparams = _scope_where_unnamed(uid, role)
    scope = ' AND (' + scope + ')'
    sparams = list(sparams)

    tails8 = sorted({re.sub(r'\D', '', str(c['phone']))[-8:]
                     for c in contacts
                     if re.sub(r'\D', '', str(c['phone'] or ''))})
    if not tails8:
        return out
    like_clause = ' OR '.join(['phone LIKE ?'] * len(tails8))
    like_params = [f'%{t}' for t in tails8]

    def _consider(rows, channel):
        for r in rows:
            k = _phone_digits_tail(r['phone'])
            if k not in keys:
                continue
            at = _call_ts(r, 'finished_at', 'answer_at', 'initiated_at', 'created_at')
            cur = out.get(k)
            if cur is not None and cur.get('at') and (not at or cur['at'] >= at):
                continue
            try:
                dur = int(r['duration'] or 0)
            except (TypeError, ValueError):
                dur = 0
            raw = r['status']
            out[k] = {
                'result': _call_result_label(raw),
                'status': str(raw or ''),
                'at': at,
                'duration': dur,
                'channel': channel,
            }

    # 电呼 (Infinity/simulation)
    try:
        rows = get_db().execute(
            "SELECT phone, status, duration, answer_at, initiated_at, finished_at, created_at "
            "FROM voice_records WHERE (" + like_clause + ")" + scope,
            like_params + sparams).fetchall()
        _consider(rows, 'voice')
    except Exception:
        pass
    return out


@app.route('/api/contacts', methods=['GET'])
@login_required
def list_contacts():
    db = get_db()
    page, per_page, offset = pagination_params()
    search = request.args.get('search', '').strip()
    group_id = request.args.get('group_id', '', type=str)
    # Activity filters (on aggregated SMS / call counts).
    if group_id and (not re.fullmatch(r'[1-9][0-9]{0,9}', group_id) or int(group_id)>2147483647):
        return jsonify(error='Grupo inválido'), 400
    for key in ('sms_min', 'sms_max', 'calls_min', 'calls_max'):
        if request.args.get(key) and not re.fullmatch(r'[0-9]{1,10}', request.args[key]):
            return jsonify(error='Filtro inválido'), 400
    # Pickers need only the recipient fields. Avoid scanning six months of
    # history for each page and avoid silently dropping recipients after #500.
    if request.args.get('picker') in ('sms', 'email'):
        if set(request.args) - {'picker', 'group_id'}:
            return jsonify(error='Filtro inválido'), 400
        where, params = _contact_scope_for_group('c', g.user['id'], g.user['role'], group_id)
        if group_id:
            where += ' AND c.group_id=?'
            params.append(int(group_id))
        if request.args['picker'] == 'email':
            where += " AND TRIM(COALESCE(c.email,''))<>''"
        rows = db.execute("SELECT c.id,c.name,c.phone,c.email FROM contacts c WHERE " +
                          where + " ORDER BY c.created_at DESC,c.id DESC", params).fetchall()
        return jsonify(contacts=[dict(row) for row in rows], total=len(rows))
    sms_min = request.args.get('sms_min', default=None, type=int)
    sms_max = request.args.get('sms_max', default=None, type=int)
    calls_min = request.args.get('calls_min', default=None, type=int)
    calls_max = request.args.get('calls_max', default=None, type=int)
    sort = request.args.get('sort', 'calls_asc')  # calls_asc default

    # Cross-DB "last 10 digits" phone key (contacts) / record phone key.
    if get_db().db_type == 'postgres':
        c_key = "RIGHT(REGEXP_REPLACE(COALESCE(c.phone,''), '[^0-9]', '', 'g'), 10)"
        sms_key = "RIGHT(REGEXP_REPLACE(COALESCE(sr.phone,''), '[^0-9]', '', 'g'), 10)"
        voc_key = "RIGHT(REGEXP_REPLACE(COALESCE(vr.phone,''), '[^0-9]', '', 'g'), 10)"
    else:
        c_key = "substr(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(c.phone,''),'+',''),' ',''),'-',''),'(',''),')',''),'.',''),'#',''),'*',''),'/',''),',',''), -10)"
        sms_key = "substr(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(sr.phone,''),'+',''),' ',''),'-',''),'(',''),')',''),'.',''),'#',''),'*',''),'/',''),',',''), -10)"
        voc_key = "substr(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(vr.phone,''),'+',''),' ',''),'-',''),'(',''),')',''),'.',''),'#',''),'*',''),'/',''),',',''), -10)"

    # Record-visibility scope (same rule as SMS/voice list).
    rec_scope_sms = ""
    rec_scope_voc = ""
    rec_scope_eml = ""
    rec_params: list = []
    if session.get('role') != 'admin':
        rec_scope_sms = " WHERE sr.created_by = ? OR sr.created_by IN (SELECT id FROM users WHERE team_creator_id = ?)"
        rec_scope_voc = " WHERE vr.created_by = ? OR vr.created_by IN (SELECT id FROM users WHERE team_creator_id = ?)"
        rec_scope_eml = " WHERE er.created_by = ? OR er.created_by IN (SELECT id FROM users WHERE team_creator_id = ?)"
        rec_params = [session.get('user_id'), session.get('user_id')]

    if get_db().db_type == 'postgres':
        _win_sms = "sr.created_at >= CURRENT_TIMESTAMP - INTERVAL '180 days'"
        _win_voc = "vr.created_at >= CURRENT_TIMESTAMP - INTERVAL '180 days'"
        _win_eml = "er.created_at >= CURRENT_TIMESTAMP - INTERVAL '180 days'"
    else:
        _win_sms = "sr.created_at >= datetime('now','-180 days')"
        _win_voc = "vr.created_at >= datetime('now','-180 days')"
        _win_eml = "er.created_at >= datetime('now','-180 days')"
    # Bounded aggregation: the 180-day window keeps the GROUP BY on the
    # large history tables indexed/bounded instead of a full-table scan.
    _sms_cond, _voc_cond, _eml_cond = _win_sms, _win_voc, _win_eml
    if rec_scope_sms.strip():
        _sms_cond = "(" + rec_scope_sms.strip().replace("WHERE", "", 1).strip() + ") AND (" + _win_sms + ")"
    if rec_scope_voc.strip():
        _voc_cond = "(" + rec_scope_voc.strip().replace("WHERE", "", 1).strip() + ") AND (" + _win_voc + ")"
    if rec_scope_eml.strip():
        _eml_cond = "(" + rec_scope_eml.strip().replace("WHERE", "", 1).strip() + ") AND (" + _win_eml + ")"

    stats_join = (
        f" LEFT JOIN (SELECT {sms_key} AS k, COUNT(*) AS n FROM sms_records sr WHERE {_sms_cond} GROUP BY k) sms_s "
        f"ON sms_s.k = {c_key}"
        f" LEFT JOIN (SELECT {voc_key} AS k, COUNT(*) AS n, COALESCE(SUM(CASE WHEN vr.status='completed' THEN vr.duration ELSE 0 END),0) AS t FROM voice_records vr WHERE {_voc_cond} GROUP BY k) voc_s "
        f"ON voc_s.k = {c_key}"
        f" LEFT JOIN (SELECT LOWER(TRIM(er.recipient_email)) AS ek, COUNT(*) AS n FROM email_records er WHERE {_eml_cond} GROUP BY ek) eml_s "
        f"ON eml_s.ek = LOWER(TRIM(COALESCE(c.email,'')))"
    )

    where, scope_params = _contact_scope_for_group(
        "c", g.user['id'], g.user['role'], group_id)
    query = ("SELECT c.*, cg.name as group_name, "
             "COALESCE(NULLIF(TRIM(u.full_name), ''), u.username) AS owner_name, "
             "COALESCE(sms_s.n,0) AS sms_count, COALESCE(voc_s.n,0) AS call_count, COALESCE(voc_s.t,0) AS talk_time, "
             "COALESCE(eml_s.n,0) AS email_count "
             "FROM contacts c "
             "LEFT JOIN contact_groups cg ON c.group_id = cg.id "
             "LEFT JOIN users u ON c.created_by = u.id " + stats_join + " WHERE " + where)
    count_query = ("SELECT COUNT(*) as total FROM contacts c " + stats_join + " WHERE " + where)
    # Param order follows SQL placeholder order: the rec-scope ?s live inside
    # the SMS/voice/email aggregation subqueries (which appear BEFORE the outer WHERE),
    # so rec_params must be bound first (once per subquery), then the contact-scope
    # params + group_id.
    params = list(rec_params) + list(rec_params) + list(rec_params) + list(scope_params)
    if 'contact_id' in request.args:
        cid = request.args.get('contact_id', type=int)
        if not cid or not 0 < cid <= 2147483647:
            return jsonify(error='Contacto inválido'), 400
        query += " AND c.id=?"
        count_query += " AND c.id=?"
        params.append(cid)
    if search:
        condition = " AND (c.name LIKE ? OR c.phone LIKE ? OR c.notes LIKE ? OR c.email LIKE ?)"
        query += condition
        count_query += condition
        params.extend([f'%{search}%'] * 4)
    if group_id:
        query += " AND c.group_id = ?"
        count_query += " AND c.group_id = ?"
        params.append(int(group_id))
    remark = request.args.get('remark', '').strip()
    if remark:
        query += " AND c.remark = ?"
        count_query += " AND c.remark = ?"
        params.append(remark)
    # Activity range filters (reference the aggregated join aliases).
    activity_filters = []
    for val, alias, ismax in [(sms_min, 'sms_s', False), (sms_max, 'sms_s', True),
                              (calls_min, 'voc_s', False), (calls_max, 'voc_s', True)]:
        if val is not None:
            op = '<=' if ismax else '>='
            cond = f"COALESCE({alias}.n,0) {op} ?"
            activity_filters.append((cond, int(val)))
    for cond, val in activity_filters:
        query += " AND " + cond
        count_query += " AND " + cond
        params.append(val)
    total = db.execute(count_query, params).fetchone()['total']
    # Ordering (default: call_count ascending, so least-called come first).
    order = {
        'calls_asc': "call_count ASC, sms_count ASC, c.created_at DESC",
        'calls_desc': "call_count DESC, sms_count DESC, c.created_at DESC",
        'sms_asc': "sms_count ASC, call_count ASC, c.created_at DESC",
        'sms_desc': "sms_count DESC, call_count DESC, c.created_at DESC",
        'newest': "c.created_at DESC",
    }.get(sort, "call_count ASC, sms_count ASC, c.created_at DESC")
    query += f" ORDER BY {order}, c.id DESC LIMIT ? OFFSET ?"
    params.extend([per_page, offset])
    contacts = db.execute(query, params).fetchall()
    last_call = _last_call_map(contacts)

    contact_list = []
    for c in contacts:
        d = dict(c)
        d['last_call'] = last_call.get(_phone_digits_tail(d.get('phone')))
        try:
            d['sms_count'] = int(d.get('sms_count') or 0)
            d['call_count'] = int(d.get('call_count') or 0)
            d['talk_time'] = int(d.get('talk_time') or 0)
            d['email_count'] = int(d.get('email_count') or 0)
        except (TypeError, ValueError):
            d['sms_count'] = d['call_count'] = d['talk_time'] = d['email_count'] = 0
        v = d.get('next_follow_up_at')
        if isinstance(v, datetime):
            d['next_follow_up_at'] = v.strftime('%Y-%m-%d %H:%M:%S')
        elif isinstance(v, str) and '.' in v and len(v.split('.', 1)[0]) == 19:
            d['next_follow_up_at'] = v.split('.', 1)[0]
        contact_list.append(d)

    return jsonify({
        'contacts': contact_list,
        'total': total,
        'page': page,
        'per_page': per_page,
        'total_pages': (total + per_page - 1) // per_page
    })

def _contact_apps(db):
    """Use the same team and public names for selection, templates and writes."""
    own_team_id = _sender_scope(g.user)[0]
    clause, params = _sender_team_clause(own_team_id)
    # ORDER BY must use the GROUP BY expression (the alias k): ordering by the
    # bare aggregated column app_name raises a strict-PostgreSQL error ("column
    # must appear in GROUP BY or be used in an aggregate"), which made /api/apps
    # 500 on PG and silently left the contact editor with only "Sin APP".
    rows = db.execute(
        "SELECT LOWER(TRIM(app_name)) AS k, MAX(app_name) AS app_name FROM email_app_senders "
        "WHERE app_name <> '' AND " + clause + " GROUP BY LOWER(TRIM(app_name)) ORDER BY k",
        params
    ).fetchall()
    names = (row['app_name'].strip() for row in rows)
    return {name.lower(): name for name in names if name}


def _contact_app_name(raw, allowed):
    if raw is None:
        return ''
    if not isinstance(raw, str):
        return None
    name = raw.strip()
    if not name:
        return ''
    return allowed.get(name.lower()) if len(name) <= 255 else None


@app.route('/api/contacts', methods=['POST'])
@login_required
def create_contact():
    data = request.get_json() or {}
    name = (data.get('name') or '').strip()
    phone = _contact_phone((data.get('phone') or '').strip(), _contact_country(g.user))
    notes = (data.get('notes') or '').strip()
    remark = (data.get('remark') or '').strip()
    app_name = _contact_app_name(data.get('app_name'), _contact_apps(get_db()))
    if app_name is None:
        return jsonify(error='APP no disponible para esta cuenta'), 403
    amount = _parse_money(data.get('amount'))
    discount_amount = _parse_money(data.get('discount_amount'))
    payment_link = (data.get('payment_link') or '').strip()
    email = (data.get('email') or '').strip()[:255]
    follow_up_note = (data.get('follow_up_note') or '').strip()[:500]
    next_follow_up_at = _parse_dt(data.get('next_follow_up_at'))
    group_id = data.get('group_id', None)
    if not name or not phone:
        return jsonify({'error': 'Nombre y telefono son requeridos'}), 400
    db = get_db()
    user_id = session.get('user_id')
    user_role = session.get('role')
    try:
        if group_id:
            # Any group visible in the user's dropdown (team-shared rule) is a
            # valid target; reject loudly instead of silently dropping it.
            if not _group_assignable(user_id, user_role, group_id):
                return jsonify({'error': 'El grupo seleccionado no existe o no tienes acceso'}), 400
            group_id = int(group_id)
        db.execute(
            "INSERT INTO contacts (name, phone, notes, remark, group_id, app_name, amount, discount_amount, payment_link, email, next_follow_up_at, follow_up_note, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (name, phone, notes, remark, group_id, app_name, amount, discount_amount, payment_link, email,
             next_follow_up_at, follow_up_note, session.get('user_id'))
        )
        work_watch.touch(db, 'contact')
        db.commit()
        return jsonify({'message': 'Contacto creado', 'phone': phone}), 201
    except Exception as e:
        db.rollback()
        import logging
        logging.getLogger('app').exception('create_contact failed')
        return jsonify({'error': 'Error al crear contacto: %s' % str(e)}), 500


def _quick_money(value):
    """Accept unambiguous decimal amounts. Reject ambiguous grouping rather than guessing."""
    raw = re.sub(r'^(?:MXN|PEN|COP|ARS|USD|S/|\$)\s*', '', value, flags=re.I)
    if re.fullmatch(r'[0-9]{1,3}(?:,[0-9]{3})+\.[0-9]{1,2}', raw):
        raw = raw.replace(',', '')
    elif re.fullmatch(r'[0-9]{1,3}(?:\.[0-9]{3})+,[0-9]{1,2}', raw):
        raw = raw.replace('.', '')
    if not re.fullmatch(r'[0-9]{1,12}(?:[.,][0-9]{1,2})?', raw):
        raise ValueError('money')
    return raw.replace(',', '.')


def _quick_phone(raw, country):
    # Explicit international numbers never inherit the employee's domestic prefix.
    digits = re.sub(r'[ ()\t\-\u00a0]', '', raw)
    if digits.startswith(('+', '00')):
        digits = digits[1:] if digits.startswith('+') else digits[2:]
        country = next((cc for cc, prefix in sms_numbers.CODES.items() if digits.startswith(prefix)), '')
    return sms_numbers.address(raw, country, mobile=False)


@app.route('/api/contacts/quick', methods=['POST'])
@login_required
def quick_contacts():
    """Preview by default. Confirm only a fully valid batch for the signed-in owner."""
    data = request.get_json(silent=True)
    rows = data.get('rows') if isinstance(data, dict) else None
    if not isinstance(rows, list) or not 1 <= len(rows) <= 200:
        return jsonify(error='1–200 filas / 每次 1–200 行'), 400
    fields = {'name':255, 'phone':64, 'app_name':255, 'amount':40, 'discount_amount':40,
              'email':255, 'payment_link':2048, 'notes':2000}
    db, uid = get_db(), g.user['id']
    save = data.get('confirm') is True
    if save:
        lock_user_row(db, uid)
    group = data.get('group_id')
    if group is not None and (type(group) is not int or not 0 < group <= 2147483647
                              or not _group_assignable(uid, g.user['role'], group)):
        return jsonify(error='Grupo no disponible / 群组不可用'), 403
    apps, country = _contact_apps(db), _contact_country(g.user)
    # Never disclose another employee's existing contacts through duplicate hints.
    existing = set()
    for r in db.execute('SELECT phone, app_name FROM contacts WHERE created_by=?', (uid,)).fetchall():
        try:
            key = _quick_phone(r['phone'].strip(), country)
        except ValueError:
            continue
        existing.add((key, (r['app_name'] or '').strip().lower()))
    result, seen = [], set()
    for row in rows:
        if not isinstance(row, dict) or row.keys() - fields.keys() or any(
                not isinstance(v, str) or '\x00' in v for v in row.values()):
            return jsonify(error='Formato inválido / 数据格式错误'), 400
        item = {k:row.get(k,'').strip() for k in fields}
        errors = [k for k,n in fields.items() if len(item[k]) > n]
        if not item['name']:
            errors.append('name')
        app_name = _contact_app_name(item['app_name'], apps)
        if app_name is None:
            errors.append('app_name')
        else:
            item['app_name'] = app_name
        try:
            item['phone'] = _quick_phone(item['phone'], country)
        except ValueError:
            errors.append('phone')
        for k in ('amount','discount_amount'):
            if item[k]:
                try:
                    item[k] = _quick_money(item[k])
                except ValueError:
                    errors.append(k)
        if item['email'] and not re.fullmatch(r'[^@\s<>"]+@[^@\s<>"]+\.[^@\s<>"]+', item['email']):
            errors.append('email')
        if item['payment_link'] and not re.fullmatch(r"""https?://[\w.-]+(?::\d+)?(?:[/?#][^\s"'<>\\]*)?""", item['payment_link'], re.I):
            errors.append('payment_link')
        if not errors:
            pair = (item['phone'], item['app_name'].lower())
            if pair in existing:
                errors.append('existing')
            elif pair in seen:
                errors.append('duplicate')
            seen.add(pair)
        result.append(dict(row=item, errors=sorted(set(errors))))
    if not save or any(r['errors'] for r in result):
        if save:
            db.rollback()
        return jsonify(rows=result, created=0)
    for entry in result:
        r = entry['row']
        db.execute("""INSERT INTO contacts
            (name,phone,app_name,amount,discount_amount,email,payment_link,notes,group_id,created_by)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (r['name'],r['phone'],r['app_name'],r['amount'] or '0',r['discount_amount'] or '0',
             r['email'],r['payment_link'],r['notes'],group,uid))
    if result:
        work_watch.touch(db, 'contact')
    db.commit()
    return jsonify(created=len(result)), 201


@app.route('/api/contacts/import-device', methods=['POST'])
@login_required
def import_device_contacts():
    """Bulk import contacts selected from the device address book."""
    payload = json_body()
    contacts = payload.get('contacts')
    group_id = payload.get('group_id')

    if not isinstance(contacts, list) or not contacts:
        return jsonify({'error': 'No se recibieron contactos validos'}), 400
    if len(contacts) > 2000:
        return jsonify({'error': 'Maximo 2000 contactos por importacion'}), 400

    db = get_db()
    if group_id:
        if not _group_assignable(session.get('user_id'), session.get('role'), group_id):
            return jsonify({'error': 'El grupo seleccionado no existe o no tienes acceso'}), 400
        group_id = int(group_id)

    created = 0
    skipped = 0
    seen = set()
    dial_country = _contact_country(g.user)
    for item in contacts:
        if not isinstance(item, dict):
            skipped += 1
            continue
        name = (str(item.get('name') or '').strip())[:100]
        phone = _contact_phone(str(item.get('phone') or '').strip(), dial_country)
        notes = (str(item.get('notes') or '').strip())[:255]
        if not name:
            name = phone or 'Sin nombre'
        if not phone:
            skipped += 1
            continue
        key = phone.lstrip('+').replace(' ', '').replace('-', '')
        if key in seen:
            skipped += 1
            continue
        seen.add(key)
        existing = db.execute(
            "SELECT id FROM contacts WHERE created_by=? AND REPLACE(REPLACE(REPLACE(phone, ' ', ''), '-', ''), '+', '') = ? LIMIT 1",
            (g.user['id'], key.lstrip('+'))
        ).fetchone()
        if existing:
            skipped += 1
            continue
        db.execute(
            "INSERT INTO contacts (name, phone, notes, remark, group_id, created_by) VALUES (?, ?, ?, ?, ?, ?)",
            (name, phone, notes, payload.get('remark', 'Contacto del dispositivo'), group_id, session.get('user_id'))
        )
        created += 1
    if created:
        work_watch.touch(db, 'contact')
    db.commit()
    return jsonify({'message': 'Contactos importados', 'created': created, 'skipped': skipped}), 201

@app.route('/api/contacts/<int:contact_id>', methods=['PUT'])
@login_required
def update_contact(contact_id):
    data = request.get_json()
    db = get_db()
    contact = db.execute("SELECT * FROM contacts WHERE id=?", (contact_id,)).fetchone()
    if not contact:
        return jsonify({'error': 'Contacto no encontrado'}), 404
    if not _can_manage_contact(contact):
        return jsonify({'error': 'No autorizado: solo puedes editar tus contactos o los de tu equipo'}), 403
    name = data.get('name', contact['name'])
    raw_phone = data.get('phone', contact['phone'])
    phone = _contact_phone(raw_phone, _contact_country(g.user)) if raw_phone and raw_phone != contact['phone'] else contact['phone']
    if not phone:
        return jsonify({'error': 'Teléfono inválido'}), 400
    notes = data.get('notes', contact['notes'])
    remark = data.get('remark', contact['remark'])
    group_id = data.get('group_id', contact['group_id'])
    # Validate only when the client explicitly (re)assigns a group; an absent
    # key keeps the current one untouched. Same team-shared visibility rule as
    # the dropdown, so any selectable group passes.
    if 'group_id' in data and data.get('group_id'):
        if not _group_assignable(session.get('user_id'), session.get('role'), data.get('group_id')):
            return jsonify({'error': 'El grupo seleccionado no existe o no tienes acceso'}), 400
    if group_id in ('', 0, '0'):
        group_id = None
    elif group_id is not None:
        try:
            group_id = int(group_id)
        except (TypeError, ValueError):
            group_id = None
    # An unchanged legacy value belongs only to this contact. Never write it back.
    old_app = contact['app_name'] or ''
    keep_app = 'app_name' not in data or data['app_name'] in (old_app, old_app.strip())
    app_name = None if keep_app else _contact_app_name(data['app_name'], _contact_apps(db))
    if not keep_app and app_name is None:
        return jsonify(error='APP no disponible para esta cuenta'), 403
    amount = _parse_money(data.get('amount', contact['amount']))
    discount_amount = _parse_money(data.get('discount_amount', contact['discount_amount']))
    payment_link = (str(data.get('payment_link', contact['payment_link'] or '') or '')).strip()
    email = (str(data.get('email', contact['email'] if 'email' in contact.keys() else '') or '')).strip()[:255]
    ckeys = contact.keys()
    follow_up_note = (str(data.get('follow_up_note', contact['follow_up_note'] if 'follow_up_note' in ckeys else '') or '')).strip()[:500]
    if 'next_follow_up_at' in data:
        next_follow_up_at = _parse_dt(data.get('next_follow_up_at'))
    else:
        raw_fu = contact['next_follow_up_at'] if 'next_follow_up_at' in ckeys else None
        next_follow_up_at = raw_fu.strftime('%Y-%m-%d %H:%M:%S') if hasattr(raw_fu, 'strftime') else raw_fu
    db.execute(
        "UPDATE contacts SET name=?, phone=?, notes=?, remark=?, group_id=?, app_name=CASE WHEN ? THEN app_name ELSE ? END, amount=?, discount_amount=?, payment_link=?, email=?, next_follow_up_at=?, follow_up_note=? WHERE id=?",
        (name, phone, notes, remark, group_id, keep_app, app_name, amount, discount_amount, payment_link, email,
         next_follow_up_at, follow_up_note, contact_id)
    )
    if follow_up_note and follow_up_note != (contact['follow_up_note'] or '').strip():
        work_watch.touch(db, 'note')
    db.commit()
    return jsonify({'message': 'Contacto actualizado'})

@app.route('/api/contacts/<int:contact_id>', methods=['DELETE'])
@login_required
def delete_contact(contact_id):
    db = get_db()
    contact = db.execute("SELECT * FROM contacts WHERE id=?", (contact_id,)).fetchone()
    if not contact:
        return jsonify({'error': 'Contacto no encontrado'}), 404
    if not _can_manage_contact(contact):
        return jsonify({'error': 'No autorizado: solo puedes eliminar tus contactos o los de tu equipo'}), 403
    db.execute("DELETE FROM contacts WHERE id=?", (contact_id,))
    db.commit()
    return jsonify({'message': 'Contacto eliminado'})

@app.route('/api/contacts/template', methods=['GET'])
@login_required
def download_contact_template():
    """Download a CSV template for bulk contact import."""
    import io as _io
    from flask import send_file

    buf = _io.StringIO()
    # Write UTF-8 BOM so Excel opens the file with correct encoding
    buf.write('\ufeff')
    writer = csv.writer(buf)
    writer.writerow(['name', 'phone', 'email', 'notes', 'remark', 'app_name', 'amount', 'discount_amount', 'payment_link', 'group'])
    writer.writerow([
        'Juan Perez',
        '5215512345678',
        'juan.perez@ejemplo.com',
        'Cliente interesado en promo MXN',
        'Dispuesto a pagar sin fondos',
        'App Recargas',
        '150.00',
        '20.00',
        'https://pago.ejemplo.com/juan',
        '',
    ])
    writer.writerow([
        'Maria Lopez',
        '5215587654321',
        'maria.lopez@ejemplo.com',
        'No molestar despues de las 20h',
        'No contactable',
        '',
        '',
        '',
        '',
        '',
    ])
    writer.writerow([
        'Carlos Ruiz',
        '5215511223344',
        'carlos.ruiz@ejemplo.com',
        '',
        'Promesa de pago',
        'App Prestamos',
        '1200.50',
        '100.00',
        'https://pago.ejemplo.com/carlos',
        '',
    ])

    data = buf.getvalue().encode('utf-8')
    return send_file(
        _io.BytesIO(data),
        as_attachment=True,
        download_name='plantilla_contactos.csv',
        mimetype='text/csv; charset=utf-8',
    )


@app.route('/api/contacts/template-xlsx', methods=['GET'])
@login_required
def download_contact_template_xlsx():
    """Download an Excel (.xlsx) template for bulk contact import. The APP column
    carries a data-validation dropdown restricted to the configured apps visible
    to the current user, so uploaders can only pick a valid APP name."""
    from openpyxl import Workbook
    from openpyxl.worksheet.datavalidation import DataValidation
    from flask import send_file
    import io as _io

    wb = Workbook()
    ws = wb.active
    ws.title = 'Contactos'
    # Every field that is a <select>/dropdown in the contact editor has a
    # corresponding data-validation list here: remark (E), app_name (F), group (J).
    headers = ['name', 'phone', 'email', 'notes', 'remark', 'app_name',
               'amount', 'discount_amount', 'payment_link', 'group']
    ws.append(headers)
    ws.append(['Juan Perez', '5215512345678', 'juan.perez@ejemplo.com',
               'Cliente interesado en promo MXN', 'Dispuesto a pagar sin fondos',
               '', '150.00', '20.00', 'https://pago.ejemplo.com/juan', ''])
    ws.append(['Maria Lopez', '', 'maria.lopez@ejemplo.com', '', 'No contactable',
               '', '', '', '', ''])

    # remark dropdown
    dv_remark = DataValidation(type='list', formula1='"No contactable,Promesa de pago,Dispuesto a pagar sin fondos,No dispuesto a pagar"', allow_blank=True, showErrorMessage=True)
    dv_remark.error = 'Valor de nota no valido'
    dv_remark.errorTitle = 'Nota invalida'
    ws.add_data_validation(dv_remark)
    dv_remark.add('E2:E5000')

    db = get_db()

    def _write_list_sheet(sheet_name, values):
        """Write a hidden aux sheet holding a dropdown list and return the
        validation range formula. Lists are read live so they follow add/remove."""
        if not values:
            return None
        wsx = wb.create_sheet(sheet_name)
        wsx.sheet_state = 'hidden'
        for i, v in enumerate(values, start=1):
            wsx.cell(row=i, column=1, value=v)
        return '={}!$A$1:$A${}'.format(sheet_name, len(values))

    # app_name dropdown from configured apps (visible scope), hidden _APPS sheet so
    # it follows app additions/removals and is not limited to Excel's 255-char
    # inline-formula cap.
    apps = list(_contact_apps(db).values())
    app_formula = _write_list_sheet('_APPS', apps)
    if app_formula:
        dv_app = DataValidation(
            type='list', formula1=app_formula, allow_blank=True, showErrorMessage=True)
        dv_app.error = 'APP no configurada. Elija una de la lista.'
        dv_app.errorTitle = 'APP invalida'
        ws.add_data_validation(dv_app)
        dv_app.add('F2:F5000')

    # group dropdown: existing group names (groups are shared globally), hidden
    # _GROUPS sheet so it follows group additions/removals automatically.
    grows = db.execute("SELECT name FROM contact_groups ORDER BY LOWER(name)").fetchall()
    groups = [r['name'] for r in grows if r['name']]
    group_formula = _write_list_sheet('_GROUPS', groups)
    if group_formula:
        dv_group = DataValidation(
            type='list', formula1=group_formula, allow_blank=True, showErrorMessage=True)
        dv_group.error = 'Grupo no existente. Use un grupo de la lista o dejelo vacio.'
        dv_group.errorTitle = 'Grupo invalido'
        ws.add_data_validation(dv_group)
        dv_group.add('J2:J5000')

    for col, w in zip('ABCDEFGHIJ', [20, 18, 24, 30, 26, 18, 12, 16, 28, 22]):
        ws.column_dimensions[col].width = w

    buf = _io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name='plantilla_contactos.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )


@app.route('/api/contacts/import', methods=['POST'])
@login_required
def import_contacts():
    if 'file' not in request.files:
        return jsonify({'error': 'No se ha subido ningun archivo'}), 400
    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': 'Archivo vacio'}), 400
    if not (file.filename.endswith('.csv') or file.filename.endswith('.xlsx')):
        return jsonify({'error': 'Solo se aceptan archivos CSV o Excel (.xlsx)'}), 400
    group_id = (request.form.get('group_id') or '').strip() or None
    if group_id:
        try:
            group_id = int(group_id)
        except (TypeError, ValueError):
            group_id = None
    # Validate the target group is visible to the importing user (same
    # team-shared rule as the group dropdown, not just own groups).
    if group_id:
        if not _group_assignable(session.get('user_id'), session.get('role'), group_id):
            return jsonify({'error': 'El grupo seleccionado no existe o no tienes acceso'}), 400
    try:
        is_xlsx = file.filename.lower().endswith('.xlsx')
        if is_xlsx:
            from openpyxl import load_workbook
            wb = load_workbook(file.stream, data_only=True, read_only=True)
            ws = wb.active
            wb_rows = ws.iter_rows(values_only=True)
            header_row = next(wb_rows, None)
            # Take the first non-empty row as header (tolerate a title row above).
            while header_row is not None and not any((c is not None and str(c).strip() for c in header_row)):
                header_row = next(wb_rows, None)
            headers = [str(c).strip() if c is not None else '' for c in (header_row or [])]
            def _cell_text(v):
                return '' if v is None else str(v).strip()
            reader = ({headers[j]: _cell_text(cell) for j, cell in enumerate(row)}
                      for row in wb_rows)
        else:
            content = file.stream.read().decode('utf-8-sig')
            reader = csv.DictReader(io.StringIO(content))
        db = get_db()
        owner_id = g.user['id']
        imported = 0
        errors = []
        # Legal APP names for data validation: the app_name column must match one
        # of the configured (visible) APP->sender mappings, mirroring the /api/apps
        # dropdown and the Excel template data-validation list.
        legal_apps = _contact_apps(db)
        # Group name -> id map for per-row `group` assignment (groups are global).
        # Mirrors the group dropdown list in the Excel template.
        _grp_rows = db.execute("SELECT id, name FROM contact_groups").fetchall()
        group_by_name = {(r['name'] or '').strip().lower(): r['id'] for r in _grp_rows if r['name']}
        batch_group_id = group_id
        dial_country = _contact_country(g.user)
        for i, row in enumerate(reader, start=2):
            name = (row.get('name') or row.get('nombre') or '').strip()
            phone = _contact_phone((row.get('phone') or row.get('telefono') or row.get('tel') or '').strip(), dial_country)
            notes = (row.get('notes') or row.get('notas') or row.get('observaciones') or '').strip()
            remark = (row.get('remark') or row.get('nota') or '').strip()
            app_name = _contact_app_name(row.get('app_name') or row.get('app'), legal_apps)
            group_name = (row.get('group') or row.get('grupo') or '').strip()
            amount = _parse_money(row.get('amount') or row.get('monto'))
            discount_amount = _parse_money(row.get('discount_amount') or row.get('descuento'))
            payment_link = (row.get('payment_link') or row.get('link_pago') or row.get('url_pago') or '').strip()
            email = (row.get('email') or row.get('correo') or row.get('e-mail') or '').strip()[:255]
            # Per-row group name overrides the batch group dropdown; an unknown
            # group name is reported (validation list keeps it valid upstream).
            row_group_id = batch_group_id
            if group_name:
                if group_name.lower() not in group_by_name:
                    errors.append(f"Fila {i}: grupo '{group_name}' no existe (use un grupo de la lista)")
                    continue
                row_group_id = group_by_name[group_name.lower()]
            if not name or not phone:
                errors.append(f"Fila {i}: nombre y telefono son requeridos")
                continue
            if app_name is None:
                errors.append(f"Fila {i}: APP no disponible para esta cuenta")
                continue
            db.execute(
                "INSERT INTO contacts (name, phone, notes, remark, group_id, app_name, amount, discount_amount, payment_link, email, created_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, phone, notes, remark, row_group_id, app_name, amount, discount_amount, payment_link, email, owner_id)
            )
            imported += 1
        if imported:
            work_watch.touch(db, 'contact')
        db.commit()
        result = {'imported': imported}
        if errors:
            result['errors'] = errors[:10]
        return jsonify(result), 201
    except Exception as e:
        return jsonify({'error': f'Error al procesar el archivo: {str(e)}'}), 400


@app.route('/api/apps', methods=['GET'])
@login_required
def list_apps():
    """List the APP names visible to the current user, for the APP dropdown in
    the contact editor and CSV/Excel templates. Scope mirrors the APP->sender
    mappings: admin sees all apps; team_admin/member sees the apps of their own
    team plus the global (NULL team) system apps."""
    return jsonify(apps=list(_contact_apps(get_db()).values()))



# ============================================================
# Groups API
# ============================================================

@app.route('/api/groups', methods=['GET'])
@login_required
def list_groups():
    db = get_db()
    # Team-scoped visibility (same rule as contacts/sms/email): admin sees all,
    # team_admin sees their own team, member/custom role sees only their own.
    # Note: the WHERE references cg.created_by (not created_by) because the
    # LEFT JOIN to contacts also exposes a `created_by` column -> ambiguity.
    where, scope_params = _group_visible_where('cg', g.user['id'], g.user['role'])
    contact_where, contact_params = _contact_visible_where('c')
    groups = db.execute(
        "SELECT cg.*, COUNT(c.id) as contact_count "
        "FROM contact_groups cg "
        f"LEFT JOIN contacts c ON c.group_id = cg.id AND {contact_where} "
        "WHERE " + where + " "
        "GROUP BY cg.id "
        "ORDER BY cg.created_at DESC, cg.id DESC",
        contact_params + scope_params
    ).fetchall()
    return jsonify({'groups': [dict(gr) for gr in groups]})

@app.route('/api/groups', methods=['POST'])
@login_required
def create_group():
    # Hard-enforce the 'groups' page permission (mirrors the menu editor so an
    # admin revoking "Grupos" genuinely blocks creating groups).
    if not has_page_permission(g.user, 'groups'):
        return jsonify({'error': 'Permisos insuficientes: no tienes acceso al modulo de grupos'}), 403
    data = request.get_json()
    name = data.get('name', '').strip()
    description = data.get('description', '').strip()
    if not name:
        return jsonify({'error': 'El nombre del grupo es requerido'}), 400
    db = get_db()
    db.execute("INSERT INTO contact_groups (name, description, created_by) VALUES (?, ?, ?)",
               (name, description, session['user_id']))
    db.commit()
    return jsonify({'message': 'Grupo creado'}), 201

@app.route('/api/groups/<int:group_id>', methods=['PUT'])
@login_required
def update_group(group_id):
    if not has_page_permission(g.user, 'groups'):
        return jsonify({'error': 'Permisos insuficientes: no tienes acceso al modulo de grupos'}), 403
    data = request.get_json()
    db = get_db()
    where, scope_params = _scope_where_unnamed(session.get('user_id'), session.get('role'))
    group = db.execute(
        "SELECT * FROM contact_groups WHERE id=? AND (" + where + ")",
        [group_id] + scope_params
    ).fetchone()
    if not group:
        return jsonify({'error': 'Grupo no encontrado'}), 404
    name = data.get('name', group['name'])
    description = data.get('description', group['description'])
    db.execute("UPDATE contact_groups SET name=?, description=? WHERE id=?", (name, description, group_id))
    db.commit()
    return jsonify({'message': 'Grupo actualizado'})

@app.route('/api/groups/<int:group_id>', methods=['DELETE'])
@login_required
def delete_group(group_id):
    if not has_page_permission(g.user, 'groups'):
        return jsonify({'error': 'Permisos insuficientes: no tienes acceso al modulo de grupos'}), 403
    db = get_db()
    where, scope_params = _scope_where_unnamed(session.get('user_id'), session.get('role'))
    group = db.execute(
        "SELECT * FROM contact_groups WHERE id=? AND (" + where + ")",
        [group_id] + scope_params
    ).fetchone()
    if not group:
        return jsonify({'error': 'Grupo no encontrado'}), 404
    db.execute("UPDATE contacts SET group_id=NULL WHERE group_id=?", (group_id,))
    db.execute("DELETE FROM contact_groups WHERE id=?", (group_id,))
    db.commit()
    return jsonify({'message': 'Grupo eliminado'})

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


def lock_user_row(db, user_id):
    """Serializa, para un MISMO usuario, la secuencia 'leer contador diario +
    insertar lotes'. En produccion (PostgreSQL, multiples workers de Gunicorn)
    el chequeo de limite era un SELECT sin bloqueo: dos peticiones concurrentes
    podian leer 'quedan cupos' y ambas insertar, superando el tope al confirmar
    (TOCTOU). FOR UPDATE toma un lock de fila sobre users que se libera al
    hacer COMMIT, poniendo en cola el resto de envios de esa misma cuenta.
    En SQLite (P1-03) una escritura ya es serial tras el primer write, pero el
    chequeo de cupo ocurre ANTES de escribir: dos requests pueden leer el mismo
    cuento y ambos superan la validacion. BEGIN IMMEDIATE adquiere el lock de
    escritura ANTES de leer el contador (no lo adquiere un SELECT normal),
    serializando las comprobaciones de cupo entre conexiones.
    """
    if db.db_type == 'postgres':
        db.execute("SELECT id FROM users WHERE id=? FOR UPDATE", (user_id,)).fetchone()
    elif db.db_type == 'sqlite' and not db.conn.in_transaction:
        # BEGIN IMMEDIATE takes the write lock upfront (a deferred/implicit
        # transaction would only lock at the first INSERT — too late). If a
        # transaction is already open on this connection the write lock is
        # already held (or the caller is mid-flow); skip to avoid
        # "cannot start a transaction within a transaction".
        db.execute("BEGIN IMMEDIATE")


# ---- Limites diarios de CORREO (espejo de los de SMS) ----


def _team_email_limit_value(db, team_admin_id):
    """daily_email_limit for a team_admin id (0 = sin limite)."""
    if not team_admin_id:
        return 0
    row = db.execute(
        "SELECT daily_email_limit FROM team_config WHERE team_admin_id=?",
        (team_admin_id,)
    ).fetchone()
    if row and row['daily_email_limit']:
        return int(row['daily_email_limit'])
    return 0


def get_global_daily_email_limit(db):
    """Limite diario global de correos. 0 = sin limite."""
    row = db.execute(
        "SELECT MAX(global_daily_email_limit) AS g FROM team_config"
    ).fetchone()
    if row and row['g']:
        return int(row['g'])
    return 0


def set_global_daily_email_limit(db, limit):
    """Persiste el limite global de correos."""
    existing = db.execute("SELECT COUNT(*) AS c FROM team_config").fetchone()
    if existing and existing['c']:
        db.execute("UPDATE team_config SET global_daily_email_limit=?", (limit,))
    else:
        admin_id = g.user['id'] if g.get('user') else 1
        db.execute(
            "INSERT INTO team_config (team_admin_id, global_daily_email_limit) "
            "VALUES (?, ?)",
            (admin_id, limit)
        )
    db.commit()


def effective_daily_email_limit(db, user):
    """Limite diario de correos efectivo para un miembro: el mas estricto
    (menor positivo) entre el limite del equipo y el global. 0 = sin limite."""
    limits = []
    team_limit = _team_email_limit_value(db, user.get('team_creator_id'))
    if team_limit > 0:
        limits.append(team_limit)
    g_limit = get_global_daily_email_limit(db)
    if g_limit > 0:
        limits.append(g_limit)
    extra = business_policy.limit(db, user, 'mail')
    if extra:
        limits.append(extra)
    return min(limits) if limits else 0


def count_today_emails(db, user_id):
    """Correos contabilizados hoy para un usuario: todo lo encolado hoy que se
    intentara entregar (sent/simulated/pending); se excluyen supresiones y
    fallos terminales para no contar destinatarios que no consumen envio."""
    # created_at se almacena en UTC naive; el cupo diario usa el dia local de
    # Venezuela (UTC-4) con intervalo UTC semiabierto (igual que SMS: fecha UTC
    # vs fecha local romperia el conteo 20:00-23:59 VE).
    row = db.execute(
        "SELECT COUNT(*) as cnt FROM email_records "
        "WHERE created_by=? AND " + _today_range_sql('created_at', db) +
        " AND status IN ('sent','simulated','pending')",
        (user_id,)
    ).fetchone()
    return int(row['cnt']) if row and row['cnt'] else 0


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
            res = sms_api_send_single(p['phone'], p['msg'], sms_config)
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
                res = sms_api_send_batch([(p['phone'], p['msg']) for p in pbatch], sms_config)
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
        cfg = get_team_sms_config(uid) if uid and token and config_id else None
        # P1-3: a DEACTIVATED account must never be re-sent by the recovery
        # sweep — users.is_active gates the whole group (no operator call).
        user = get_db().execute("SELECT is_active FROM users WHERE id=?", (uid,)).fetchone()
        user_active = bool(user and user['is_active'])
        valid = user_active and cfg and cfg.get('id') == config_id and is_sms_api_configured(uid)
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
                records, _ = _sms_phase2_send(db, queued, True, cfg)
                processed += sum(r['status'] != 'pending' for r in records)
            except Exception:
                db.rollback()
                app.logger.exception('SMS recovery failed')
    return processed


def _sms_pending_recovery_loop():
    while True:
        time.sleep(RECOVERY_INTERVAL_SECONDS)
        try:
            with app.app_context():
                _sms_pending_recovery_once()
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
    sms_config = get_team_sms_config(g.user['id'])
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
        records, errors = _sms_phase2_send(db, pending_records, api_configured, sms_config)
    except Exception as e:
        # Phase-2 failure: already-committed batches stay persisted; the rest
        # remain 'pending' (verifiable in Registros SMS). Never fabricate a
        # success response.
        try:
            db.rollback()
        except Exception:
            pass
        app.logger.exception('send_sms phase-2 failure (user=%s)', g.user['username'])
        return jsonify({
            'error': 'Error de envio: %s. Las partes ya enviadas fueron guardadas; el resto quedo en estado pendiente (verifica en Registros SMS).' % str(e),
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

@app.route('/api/records/filters', methods=['GET'])
@login_required
def records_filters_api():
    """Options for the team / account (sender) filter dropdowns used on the
    team-scoped pages. An optional team narrows the caller-visible accounts."""
    db = get_db()
    uid = g.user['id']
    role = g.user['role']
    teams = []
    accounts = []

    if role == 'admin':
        # teams: each team_admin unit (+ the admin account itself), accounts: all users
        team_rows = db.execute(
            "SELECT u.id, u.username, u.full_name FROM users u "
            "WHERE u.role='team_admin' ORDER BY u.full_name, u.username").fetchall()
        for t in team_rows:
            teams.append({'id': t['id'], 'label': (t['full_name'] or t['username'])})
        all_users = db.execute(
            "SELECT id, username, full_name, role FROM users "
            "WHERE is_active=1 ORDER BY full_name, username").fetchall()
    else:
        # non-admin: only their own team unit
        if role == 'team_admin':
            owner = uid
        else:
            owner = _team_scope_owner_id(uid, role)
        if owner is not None:
            owner_row = db.execute(
                "SELECT id, username, full_name FROM users WHERE id=?", (owner,)).fetchone()
            if owner_row:
                teams.append({'id': owner, 'label': (owner_row['full_name'] or owner_row['username'])
                              + (' (Equipo)' if role == 'team_admin' else '')})
            all_users = db.execute(
                "SELECT id, username, full_name, role FROM users WHERE is_active=1 "
                "AND (id=? OR team_creator_id=?)", (owner, owner)).fetchall()
        else:
            all_users = db.execute(
                "SELECT id, username, full_name, role FROM users WHERE id=?", (uid,)).fetchall()

    # Activity keeps the team picker intact and narrows only visible senders.
    selected = request.args.get('team', '').strip()
    if selected:
        members = set(_team_user_ids(selected)) if any(str(t['id']) == selected for t in teams) else set()
        all_users = [u for u in all_users if u['id'] in members]

    for u in all_users:
        accounts.append({
            'id': u['id'],
            'username': u['username'],
            'label': (u['full_name'] or u['username'])
                     + (' [' + (u['role'] or '') + ']' if u['role'] in ('admin', 'team_admin') else ''),
        })
    return jsonify({'teams': teams, 'accounts': accounts, 'role': role})


@app.route('/api/sms/records', methods=['GET'])
@login_required
def list_sms_records():
    return _record_list('sms')


def _record_query(channel):
    """Single filter and sort definition for count, paged rows and full CSV."""
    sms = channel == 'sms'
    uid, role = g.user['id'], g.user['role']
    where, params = _scope_where('r', uid, role, request.args.get('scope', '').strip())
    if any(k in request.args for k in ('team', 'sender', 'account')):
        ids = _record_scope_ids(uid, role)
        if ids is not None:
            placeholders = ','.join('?' * len(ids))
            where += f' AND r.created_by IN ({placeholders})' if ids else ' AND 1=0'
            params.extend(ids)
    lo, hi = ve_day_utc_bounds(*date_range_params())
    for condition, value in [('r.status = ?', request.args.get('status', '').strip()),
                             ('r.created_at >= ?', lo), ('r.created_at < ?', hi)]:
        if value:
            where += ' AND ' + condition
            params.append(value)
    search = request.args.get('search', '').strip()
    if search:
        fields = ['r.contact_name', 'u.username']
        fields.extend(['r.phone', 'r.content'] if sms else ['r.recipient_email', 'r.subject'])
        where += ' AND (' + ' OR '.join(field + ' LIKE ?' for field in fields) + ')'
        params.extend([f'%{search}%'] * len(fields))
    source = f' r LEFT JOIN users u ON u.id=r.created_by WHERE {where}'
    order = ' ORDER BY r.created_at DESC, r.id DESC' + (', r.retry_index DESC' if sms else '')
    return source, params, order


def _pg_sms_page(db, source, params, order, limit, offset):
    """Keep exact page numbers even when a concurrent insert shifts a cursor."""
    matches = f"""SELECT r.created_at,r.id,r.retry_index FROM {_sms_report_source()} {source}"""
    # A cursor is only a hint. Resolve its timestamp (including microseconds)
    # inside the authorized result. Ignore missing, stale and out-of-scope hints.
    hint = re.fullmatch(r'(after|before):(\d{1,10}):(\d{1,10})',
                        request.args.get('sms_cursor', ''), re.ASCII)
    if hint:
        after = hint[1] == 'after'
        key = '(r.created_at,r.id,r.retry_index)'
        boundary = '(b.created_at,b.id,b.retry_index)'
        comparison = '<' if after else '>'
        page_order = order if after else order.replace(' DESC', ' ASC')
        # Number of rows up to (after) or strictly before (before) the anchor.
        rank_op = '>=' if after else '>'
        rank = offset if after else offset + limit
        plan = f"""boundary AS (
                       SELECT * FROM matches WHERE id=? AND retry_index=? LIMIT 1
                   ), totals AS (
                       SELECT count(*) AS n, count(*) FILTER (WHERE {key} {rank_op} {boundary}) = ?
                              AND count(r.created_at)=count(*) AND count(b.created_at)>0 AS valid
                       FROM matches r LEFT JOIN boundary b ON true
                   ), page AS (
                       SELECT r.* FROM matches r CROSS JOIN boundary b
                       WHERE {key} {comparison} {boundary} {page_order} LIMIT ?
                   )"""
        extra = [int(hint[2]), int(hint[3]), rank, limit]
    else:
        plan = ''
    while True:
        if not plan:
            plan = f"""totals AS (SELECT count(*) AS n,true AS valid FROM matches),
                       page AS (SELECT * FROM matches r {order} LIMIT ? OFFSET ?)"""
            extra = [limit, offset]
        sql = f"""WITH matches AS MATERIALIZED ({matches}), {plan}
                  SELECT totals.n AS report_total,totals.valid AS cursor_valid,r.*,
                         u.username AS sender_username,u.full_name AS sender_full_name,u.role AS sender_role
                  FROM totals LEFT JOIN page k ON true
                  LEFT JOIN LATERAL (
                      SELECT * FROM sms_attempts a
                      WHERE a.id=k.id AND a.retry_index=k.retry_index LIMIT 1
                  ) r ON true
                  LEFT JOIN users u ON u.id=r.created_by {order}"""
        rows = db.execute(sql, params + extra).fetchall()
        if rows[0]['cursor_valid']:
            break
        plan = ''
    total = rows[0]['report_total']
    for row in rows:
        row.pop('report_total')
        row.pop('cursor_valid')
    return ([] if rows[0]['id'] is None else rows), total


def _record_list(channel):
    page, per_page, offset = pagination_params(max_per_page=500 if channel == 'sms' else 200)
    source, params, order = _record_query(channel)
    columns = 'SELECT r.*, u.username AS sender_username, u.full_name AS sender_full_name'
    dates = ('created_at', 'sent_at')
    if channel == 'sms':
        columns += ', u.role AS sender_role'
        dates += ('delivered_at', 'scheduled_at', 'dr_checked_at')
    db = get_db()
    if channel == 'sms' and db.db_type == 'postgres':
        rows, total = _pg_sms_page(db, source, params, order, per_page, offset)
    else:
        source = (' FROM sms_attempts' if channel == 'sms' else ' FROM email_records') + source
        total = db.execute('SELECT COUNT(*) AS total' + source, params).fetchone()['total']
        rows = db.execute(columns + source + order + ' LIMIT ? OFFSET ?', params + [per_page, offset]).fetchall()
    can_export = business_policy.user_actions(get_db(), g.user).get('export', True)
    if channel == 'email':
        can_export = (can_export and g.user['role'] in ('admin', 'team_admin')
                      and has_page_permission(g.user, 'email-records-team'))
    return jsonify(records=[_row_with_dates(row, dates) for row in rows], total=total, can_export=can_export,
                   page=page, per_page=per_page, total_pages=(total + per_page - 1) // per_page)


@app.route('/api/sms/records/export', methods=['GET'])
@login_required
def export_sms_records():
    return _export_records('sms')


@app.route('/api/email/records/export', methods=['GET'])
@manager_required
def export_email_records():
    if not has_page_permission(g.user, 'email-records-team'):
        return jsonify(error='Permisos insuficientes'), 403
    return _export_records('email')


def _export_records(channel):
    import io as _io
    import csv as _csv
    from flask import Response

    sms = channel == 'sms'
    source, params, order = _record_query(channel)
    # Large downloads stream the exact projection in one ordered pass. Avoid
    # random lookups for each exported ID and keep the header count in snapshot.
    source = (' FROM sms_attempts' if sms else ' FROM email_records') + source
    columns = ('r.created_at,r.phone,r.contact_name,r.content,r.status,r.billed_segments,'
               'r.msgid,r.api_code,r.api_msg' if sms else
               'r.created_at,r.app_name,r.from_email,r.recipient_email,r.contact_name,r.subject,r.status')
    sql = f'SELECT {columns}, u.username AS sender_username, u.full_name AS sender_full_name' + source + order + ' LIMIT ?'
    export_limit = SMS_EXPORT_MAX_ROWS
    filename = _export_filename('registros_sms' if sms else 'registros_correo')

    def generate():
        pg = get_db_type() == 'postgres'
        if pg:
            import psycopg2 as _pg
            from psycopg2.extras import RealDictCursor
            conn = _pg.connect(app.config['DATABASE_URL'])
        else:
            import sqlite3 as _sqlite
            conn = _sqlite.connect(app.config['DATABASE'])
        try:
            count_sql = 'SELECT count(*)' + source
            if pg:
                conn.set_session(isolation_level='REPEATABLE READ', readonly=True)
                with conn.cursor() as pcur:
                    pcur.execute("SET LOCAL TIME ZONE 'UTC'")
                    pcur.execute(count_sql.replace('?', '%s'), params)
                    count = pcur.fetchone()[0]
                cursor = conn.cursor(name='record_export', cursor_factory=RealDictCursor)
                cursor.execute(sql.replace('?', '%s'), params + [export_limit])
            else:
                conn.row_factory = _sqlite.Row
                conn.execute('BEGIN')
                count = conn.execute(count_sql, params).fetchone()[0]
                cursor = conn.execute(sql, params + [export_limit])
            yield count
            buf = _io.StringIO()
            buf.write('\ufeff')
            writer = _csv.writer(buf)
            writer.writerow(['Fecha', 'Usuario', 'Nombre completo'] + (
                ['Telefono', 'Contacto', 'Contenido', 'Estado', 'Caracteres', 'Segmentos facturados',
                 'Simulado', 'ID Mensaje', 'Codigo API', 'Respuesta API'] if sms else
                ['APP', 'Remitente', 'Correo', 'Nombre', 'Asunto', 'Estado']))
            yield buf.getvalue()
            while True:
                rows = cursor.fetchmany(2000)
                if not rows:
                    break
                buf = _io.StringIO()
                writer = _csv.writer(buf)
                for r in rows:
                    if not sms:
                        values = [r[k] or '' for k in ('sender_username', 'sender_full_name', 'app_name',
                                  'from_email', 'recipient_email', 'contact_name', 'subject', 'status')]
                        writer.writerow([_utc_to_ve(r['created_at'])] + [
                            "'" + v if v.lstrip().startswith(('=', '+', '-', '@')) else v for v in values])
                        continue
                    api_msg = r['api_msg'] or ''
                    simulated = 'simulado' in api_msg.lower()
                    writer.writerow([
                        _utc_to_ve(r['created_at']),
                        r['sender_username'] or '',
                        r['sender_full_name'] or '',
                        r['phone'] or '',
                        r['contact_name'] or '',
                        r['content'] or '',
                        r['status'] or '',
                        len(r['content'] or ''),
                        r['billed_segments'] if r['billed_segments'] is not None else 1,
                        'SI' if simulated else 'NO',
                        r['msgid'] or '',
                        '' if r['api_code'] is None else r['api_code'],
                        api_msg,
                    ])
                yield buf.getvalue()
        finally:
            conn.close()

    stream = generate()
    total = next(stream)
    truncated = total > export_limit
    headers = {
        'Content-Disposition': f"attachment; filename={filename}",
        'X-Total-Rows': str(total),
        'X-Exported-Rows': str(min(total, export_limit)),
        'X-Export-Truncated': '1' if truncated else '0',
    }
    return Response(stream, mimetype='text/csv; charset=utf-8', headers=headers)


@app.route('/api/activity', methods=['GET'])
@login_required
def activity_feed():
    """Use one ordered set for the page, count and export. Never add dial attempts to CDRs."""
    db = get_db()
    kind = request.args.get('kind', '').strip().lower()
    date_from, date_to = date_range_params()
    lo, hi = ve_day_utc_bounds(date_from, date_to)
    search = request.args.get('search', '').strip()
    page, per_page, offset = pagination_params(25, 200)
    export = request.args.get('export', '').strip() == '1'
    uid, role = g.user['id'], g.user['role']
    scope = _record_scope_ids(uid, role)
    parts, params, details = [], [], []
    pg = db.db_type == 'postgres'

    def add(priority, keys, detail, source, owner, at, fields, conditions=(), values=()):
        where = list(conditions)
        params.extend(values)
        if scope is not None:
            where.append(owner + ' IN (' + ','.join('?' * len(scope)) + ')')
            params.extend(scope)
        for op, bound in [(' >= ?', lo), (' < ?', hi)]:
            if bound:
                where.append(at + op)
                params.append(bound)
        if search:
            where.append('(' + ' OR '.join(f + ' LIKE ?' for f in fields) + ')')
            params.extend(['%' + search + '%'] * len(fields))
        if pg:
            # Only keys that passed every scope, source and date predicate can
            # reach the detail lookup, in the very same statement snapshot.
            if priority == 0:
                lookup = 'infinity_cdr v WHERE v.source=k.origin AND v.call_key=k.token'
            elif priority == 1:
                lookup = 'sms_attempts r WHERE r.id=k.seq AND r.retry_index=k.retry'
                source = _sms_report_source() + ' r'
            else:
                lookup = 'email_records r WHERE r.id=k.seq'
            details.append(f'SELECT {detail} FROM {lookup} AND k.priority={priority}')
        select = keys if pg else keys + ',' + detail
        parts.append('SELECT ' + select + ' FROM ' + source + ' WHERE ' + (' AND '.join(where) or '1=1'))

    if scope != [] and kind in ('', 'phone'):
        # A route may have been replaced. Both its identity and synced window must match.
        routes = [(infinity_archive.source(c), c['country']) for c in _real_infin8linx_rows()]
        if routes:
            target = ("v.raw_json::jsonb->>'destnumber'" if db.db_type == 'postgres'
                      else "CAST(json_extract(v.raw_json,'$.destnumber') AS TEXT)")
            status = "CASE WHEN v.answered=1 THEN 'completed' ELSE 'no_answer' END"
            conditions = ["v.binding='matched'", "v.account_id IS NOT NULL", "v.team_id IS NOT NULL",
                          "TRIM(COALESCE(v.account_name,''))<>''", "TRIM(COALESCE(v.team_name,''))<>''",
                          "v.started_at>=p.first_start", "v.started_at<p.through_utc",
                          '(' + ' OR '.join(['(v.source=? AND v.country=?)'] * len(routes)) + ')']
            values = [value for pair in routes for value in pair]
            # Current account visibility alone cannot authorize a previous team's calls.
            for team in request.args.getlist('team') + ([] if role == 'admin' else [
                    _team_scope_owner_id(uid, role) or g.user.get('team_creator_id') or -1]):
                if str(team).strip():
                    conditions.append('v.team_id=?')
                    values.append(int(team))
            add(0, """0 AS priority, v.started_at AS event_at, 0 AS seq, 0 AS retry,
                    v.source AS origin,v.call_key AS token""",
                f"""v.account_id AS owner_id,
                    v.account_name AS actor,v.team_name AS unit,{target} AS target,
                    '' AS contact,{status} AS status,v.seconds AS duration_sec,v.country AS country,
                    v.answered AS answered,'' AS content""",
                'infinity_cdr v JOIN infinity_progress p ON p.source=v.source AND p.country=v.country',
                'v.account_id', 'v.started_at', [target, 'v.extension', status], conditions, values)

    for channel, priority, table, target, content, extra in [
            ('sms', 1, 'sms_attempts', 'r.phone', 'r.content', []),
            ('email', 2, 'email_records', 'r.recipient_email', 'r.subject', ['r.app_name'])]:
        if scope == [] or kind not in ('', channel):
            continue
        retry = 'r.retry_index' if channel == 'sms' else '0'
        # sms_attempts.created_at already includes submitted_at / sent_at
        # and the retry's own timestamp. Keep the indexed expression intact.
        at = 'r.created_at' if channel == 'sms' else 'COALESCE(r.sent_at,r.created_at)'
        add(priority, f"""{priority} AS priority,{at} AS event_at,r.id AS seq,{retry} AS retry,
                '' AS origin,'' AS token""",
            f"""r.created_by AS owner_id,'' AS actor,'' AS unit,
                {target} AS target,r.contact_name AS contact,r.status AS status,0 AS duration_sec,
                '' AS country,0 AS answered,substr({content},1,120) AS content""",
            table + ' r', 'r.created_by', at, [target, 'r.contact_name', content, 'r.status'] + extra)

    total, rows = 0, []
    if parts:
        limit, skip = (_activity_cap(), 0) if export else (per_page, offset)
        source = ' UNION ALL '.join(parts)
        order = 'event_at DESC,priority,seq DESC,retry DESC,origin,token'
        replies = """CASE WHEN priority=2 THEN
                     (SELECT COUNT(*) FROM email_replies rp WHERE rp.original_record_id=a.seq)
                     END AS reply_count"""
        if pg:
            # Avoid COUNT OVER and sorting messages / CDR JSON for discarded rows.
            detail_sql = ' UNION ALL '.join(details)
            sql = f"""WITH matches AS MATERIALIZED ({source}),
                      page AS (SELECT * FROM matches ORDER BY {order} LIMIT ? OFFSET ?)
                      SELECT a.*, {replies} FROM (
                        SELECT totals.n,k.*,d.*
                        FROM (SELECT count(*) AS n FROM matches) totals
                        LEFT JOIN page k ON true
                        LEFT JOIN LATERAL ({detail_sql} LIMIT 1) d ON true
                      ) a ORDER BY {order}"""
        else:
            sql = f"""SELECT a.*, {replies} FROM (
                      SELECT events.*,COUNT(*) OVER() AS n FROM ({source}) events
                      ORDER BY {order} LIMIT ? OFFSET ?
                      ) a ORDER BY {order}"""
        result = db.execute(sql, params+[limit, skip]).fetchall()
        if result:
            total = result[0]['n']
            if result[0]['priority'] is None:
                result = []
        elif skip:
            total = db.execute(f'SELECT COUNT(*) AS n FROM ({source}) events', params).fetchone()['n']
        for r in result:
            phone = r['priority'] == 0
            item = dict(kind=('phone','sms','email')[r['priority']],
                        id=r['origin'] + ':' + r['token'] if phone else r['seq'],
                        at=str(r['event_at'] or ''), account_id=r['owner_id'],
                        account=r['actor'], team_name=r['unit'], target=r['target'] or '',
                        contact=r['contact'] or '', status=r['status'] or '', duration_sec=r['duration_sec'],
                        country=r['country'], reply_count=r['reply_count'], content=r['content'] or '')
            if phone:
                item['answered'] = r['answered']
            elif r['priority'] == 1:
                item['retry_index'] = r['retry']
            rows.append(item)

    # account/team display maps
    acc = {}
    team_map = {}
    acc_ids = list({r['account_id'] for r in rows if r['kind'] != 'phone' and r['account_id']})
    if acc_ids:
        marks = ','.join(['?'] * len(acc_ids))
        for u in db.execute("SELECT id, username, full_name, role, team_creator_id FROM users WHERE id IN (%s)" % marks, acc_ids).fetchall():
            acc[u['id']] = {'username': u['username'], 'full_name': u['full_name'], 'team_creator_id': u['id'] if u['role'] == 'team_admin' else u['team_creator_id']}
        tids = list({u['team_creator_id'] for u in acc.values() if u['team_creator_id']})
        if tids:
            tmarks = ','.join(['?'] * len(tids))
            for u in db.execute("SELECT id, username, full_name FROM users WHERE id IN (%s)" % tmarks, tids).fetchall():
                team_map[u['id']] = u['full_name'] or u['username']
    for x in rows:
        if x['kind'] == 'phone':
            continue
        a = acc.get(x['account_id'])
        tc = a['team_creator_id'] if a else None
        x['account'] = (a['full_name'] or a['username']) if a else ''
        x['team_name'] = team_map.get(tc) or 'Sin equipo'

    if export:
        return _activity_csv(rows, total, kind, date_from, date_to)

    return jsonify({'rows': rows, 'total': total, 'page': page, 'total_pages': (total + per_page - 1) // per_page,
                    'per_page': per_page, 'date_from': date_from, 'date_to': date_to})


def _team_user_ids(team_id):
    """Return ids of one team unit: leader (team_admin) + its members."""
    db = get_db()
    try:
        leader = int(team_id)
    except (TypeError, ValueError):
        return []
    n = db.execute("SELECT COUNT(*) AS n FROM users WHERE id=? AND role='team_admin'", (leader,)).fetchone()['n']
    if not n:
        return []
    ids = [leader] + [r['id'] for r in db.execute(
        "SELECT id FROM users WHERE team_creator_id=?", (leader,)).fetchall()]
    return ids


def _activity_csv(rows, total, kind, date_from, date_to):
    import io as _io, csv as _csv
    from flask import Response
    cap = _activity_cap()
    truncated = total > cap
    shown = rows[:cap]
    filename = 'actividad' + ('_' + kind if kind else '') + '.csv'

    def _label(item):
        b = {'phone': 'Telefono', 'sms': 'SMS', 'email': 'Email'}
        return b.get(item['kind'], item['kind'])

    def generate():
        sdb = None
        buf = _io.StringIO()
        buf.write('\ufeff')
        w = _csv.writer(buf)
        w.writerow(['Tipo', 'Fecha y hora', 'Cuenta', 'Equipo', 'Destino',
                    'Contacto', 'Resultado', 'Duracion(s)', 'Con respuesta'])
        for it in shown:
            w.writerow([_label(it), _utc_to_ve(it['at']), it['account'], it['team_name'],
                        it['target'], it['contact'], it['status'], it['duration_sec'],
                        'SI' if it['reply_count'] else ('NO' if it['reply_count'] is not None else '')])
            if buf.tell() > 512 * 1024:
                yield buf.getvalue()
                buf = _io.StringIO()
                w = _csv.writer(buf)
        yield buf.getvalue()

    headers = {
        'Content-Disposition': "attachment; filename=" + filename,
        'X-Total-Rows': str(total), 'X-Exported-Rows': str(len(shown)),
        'X-Export-Truncated': '1' if truncated else '0',
    }
    return Response(generate(), mimetype='text/csv; charset=utf-8', headers=headers)


def _activity_cap():
    return 100000


@app.route('/api/sms/statistics', methods=['GET'])
@login_required
@stats_cache_namespace('sms_stats')
def sms_statistics():
    db = get_db()
    # Optional filters: date range (inclusive, YYYY-MM-DD) and single account
    date_from, date_to = date_range_params()
    user_id = request.args.get('user_id', '').strip()
    # Reconciliation day boundary: 'carrier' (UTC+8, matches Rileci export),
    # 'local' (Venezuela, UTC-4 — same as the operators team), or 'utc'.
    # Defaults to 'local' so every panel shows Venezuelan local time.
    report_tz = request.args.get('report_tz', 'local').strip() or 'local'
    # Optional: specific day whose per-half-hour send series the dashboard
    # shows ("Envios por Hora"). Falls back to the last day of the selected
    # range / today when omitted.
    hourly_date = request.args.get('hourly_date', '').strip()
    rtz_offset = REPORT_TZ_CHOICES.get(report_tz)
    # 'local' maps to None (named business timezone America/Caracas); SQL
    # side resolves it via tz_date_expr, but Python side needs a concrete hour
    # offset for "today"/"now" math: Venezuela is UTC-4 with no DST since 2007.
    _py_offset = -4 if rtz_offset is None else int(rtz_offset or 0)

    # Normalize dates to YYYY-MM-DD when possible
    def _norm_date(v):
        v = (v or '').strip()
        if not v:
            return ''
        m = re.match(r'^(\d{4})-(\d{2})-(\d{2})', v)
        return m.group(0) if m else ''

    date_from = _norm_date(date_from)
    date_to = _norm_date(date_to)
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from

    # Account filter (role scoped; team members can only be themselves)
    account_filter = ''
    account_params = []
    if user_id and (not re.fullmatch(r'[1-9][0-9]{0,9}', user_id) or int(user_id)>2147483647):
        return jsonify(error='Usuario inválido'), 400
    if user_id and g.user['role'] not in ('admin', 'team_admin') and user_id != str(g.user['id']):
        return jsonify(error='Sin permiso para ver este usuario'), 403
    if g.user['role'] in ('admin', 'team_admin') and user_id:
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            uid = None
        if uid is not None:
            if g.user['role'] == 'team_admin' and uid != g.user['id']:
                # ensure the chosen user belongs to this team
                owner = db.execute(
                    "SELECT COUNT(*) AS c FROM users WHERE id=? AND (id=? OR team_creator_id=?)",
                    [uid, g.user['id'], g.user['id']]
                ).fetchone()['c']
                if not owner:
                    return jsonify({'error': 'Sin permiso para ver este usuario'}), 403
            account_filter = ' AND created_by = ?'
            account_params = [uid]

    # ---------------------------------------------------------------
    # Provider-reconciliation view (carrier-style accounting).
    #  - excludes simulated sends (never reached the provider)
    #  - submitted = api_code=0 AND status NOT IN ('pending','verifying')
    #    (provider accepted the message; pending/verifying rows never counted)
    #  - delivered = status 'delivered' (final DR state=1)
    #  - in_flight = status 'sent' (accepted, DR not yet final)
    #  - pending   = not yet submitted to the provider (or awaiting recovery)
    #  - verifying = outcome unknown (timeout / lost response / missing msgid)
    #  - rejected  = status='failed' AND api_code>0 (provider refused at submit time)
    #  - billing_parts = segments of every evidenced submission, including
    #    refusals, retries and timeouts. Acceptance stays separate. Commercial
    #    language rule (Chinese/Spanish 70/67; English/Indonesian Latin 160/153)
    # Bucketed by business-timezone local day.
    # ---------------------------------------------------------------
    recon = None
    try:
        recon = _sms_reconciliation_block(db, g.user, date_from, date_to, account_filter, account_params, rtz_offset, report_tz)
    except Exception as e:
        app.logger.exception("reconciliation block failed (degraded dashboard): %s", e)
        recon = {'total': 0, 'submitted': 0, 'delivered': 0, 'in_flight': 0, 'rejected': 0,
                 'failed': 0, 'simulated': 0, 'billing_parts': 0, 'delivery_rate': 0.0,
                 'by_day': [], 'report_tz': report_tz, 'error': str(e)}

    # ------------------------------------------------------------------
    # The top KPI cards use the SAME provider-reconciliation numbers as the
    # "Conciliacion con operador" panel, so the dashboard presents one
    # consistent set of figures (previously "Tasa de exito" was in-flight/all
    # and "Total Enviados" dropped delivered rows, giving two contradictory
    # rates on the same screen). "Enviados Hoy" = accepted today in the
    # selected report timezone; without a filter it is today, with a filter it
    # is accepted within that range.
    # ------------------------------------------------------------------
    if date_from or date_to or account_filter:
        top_sent = recon.get('submitted', 0)
        today_total = recon.get('total', 0)
    else:
        tday = (datetime.utcnow() + timedelta(hours=_py_offset)).strftime('%Y-%m-%d')
        today_row = db.execute(
            f"""SELECT
                  COALESCE(SUM(CASE WHEN r.api_code=0 AND r.status NOT IN ('pending','verifying') THEN 1 ELSE 0 END),0) AS accepted,
                  COUNT(*) AS total
                FROM sms_attempts r
                WHERE coalesce(r.api_msg,'') NOT LIKE '%simulado%'
                  AND {tz_date_expr('coalesce(r.sent_at, r.created_at)', rtz_offset)} = ?
                  {_recon_scope_sql(g.user)}{(' AND r.created_by = ?' if account_filter else '')}""",
            [tday] + _recon_scope_params(g.user) + list(account_params)
        ).fetchone()
        top_sent = int(today_row['accepted'] or 0)
        today_total = int(today_row['total'] or 0)

    today_sent = top_sent
    total_sent = recon.get('submitted', 0)
    total_pending = recon.get('in_flight', 0)
    total_failed = recon.get('rejected', 0)
    total_all = recon.get('total', 0)
    success_rate = recon.get('delivery_rate', 0.0)

    # 7-day series on the same reconciliation basis (provider accepted =
    # api_code 0, non-simulated), bucketed by report timezone, so the chart
    # matches the Aceptados card. With an explicit range the recon block
    # already returns every day in it; otherwise show the last 7 days.
    _recon_days = {str(x['date']): int(x['submitted'] or 0) for x in recon.get('by_day', [])}
    if date_from and date_to:
        try:
            _start = datetime.strptime(date_from, '%Y-%m-%d')
            _end = datetime.strptime(date_to, '%Y-%m-%d')
            _span = (_end - _start).days
            if _span > 60:
                _span, _start = 6, datetime.utcnow() + timedelta(hours=_py_offset) - timedelta(days=6)
            last_7_days = [{'date': (_start + timedelta(days=i)).strftime('%Y-%m-%d'), 'count': 0}
                           for i in range(_span + 1)]
        except ValueError:
            last_7_days = []
    elif date_from or date_to:
        _anchor = datetime.strptime(date_to or date_from, '%Y-%m-%d')
        last_7_days = [{'date': (_anchor - timedelta(days=i)).strftime('%Y-%m-%d'), 'count': 0}
                       for i in range(6, -1, -1)]
    else:
        _now_tz = datetime.utcnow() + timedelta(hours=_py_offset)
        last_7_days = [{'date': (_now_tz - timedelta(days=i)).strftime('%Y-%m-%d'), 'count': 0}
                       for i in range(6, -1, -1)]
    last_7_days = [
        {'date': d['date'], 'count': int(_recon_days.get(d['date'], 0) or 0)}
        for d in last_7_days
    ]

    # Contacts are role-scoped (team_admin: whole team, member: own). Templates
    # are shared across every account, so that total stays global.
    if g.user['role'] == 'team_member':
        total_contacts = db.execute(
            "SELECT COUNT(*) as count FROM contacts WHERE created_by=?", [g.user['id']]
        ).fetchone()['count']
    elif g.user['role'] == 'team_admin':
        total_contacts = db.execute(
            "SELECT COUNT(*) as count FROM contacts WHERE created_by IN "
            "(SELECT id FROM users WHERE id=? OR team_creator_id=?)",
            [g.user['id'], g.user['id']]
        ).fetchone()['count']
    else:
        total_contacts = db.execute("SELECT COUNT(*) as count FROM contacts").fetchone()['count']

    # Per-half-hour send series for one business day (the line chart below the
    # 7-day bars). Default target day = last non-empty day in last_7_days, else
    # the last day shown (or today). Uses the same reconciliation basis
    # (provider accepted = api_code 0, non-simulated) so the two charts agree.
    hourly = None
    try:
        hday = _norm_date(hourly_date)
        if not hday:
            _with_data = [d['date'] for d in last_7_days if int(d.get('count') or 0) > 0]
            hday = _with_data[-1] if _with_data else last_7_days[-1]['date']
        hourly = _sms_hourly_series(db, g.user, hday, rtz_offset,
                                    account_filter, account_params, report_tz)
    except Exception as e:
        app.logger.exception("hourly series failed (degraded dashboard): %s", e)
        hourly = {'date': None, 'slots': [], 'report_tz': report_tz}

    return jsonify(
        {
        'today_sent': today_sent,
        'today_total': today_total,
        'total_sent': total_sent,
        'total_failed': total_failed,
        'total_pending': total_pending,
        'total_all': total_all,
        'success_rate': round(success_rate, 1),
        'last_7_days': last_7_days,
        'hourly': hourly,
        'reconciliation': recon,
        'filters': {'date_from': date_from, 'date_to': date_to, 'user_id': user_id if account_filter else ''},
        'total_contacts': total_contacts,
        'total_templates': db.execute("SELECT COUNT(*) as count FROM templates").fetchone()['count']
    })


def _sms_hourly_series(db, user, day, rtz_offset, account_filter='', account_params=None, report_tz='carrier'):
    """48 half-hour buckets (00:00-23:30) of provider-accepted sends for one
    business day, in the requested report timezone. Mirrors the reconciliation
    scope (role scope + optional account filter; simulated rows excluded)."""
    account_params = account_params or []
    scope_sql = _recon_scope_sql(user)
    scope_params = _recon_scope_params(user)
    dtcol = 'coalesce(r.sent_at, r.created_at)'
    rows = db.execute(
        f"""SELECT {_halfhour_bucket_expr(dtcol, rtz_offset)} AS bucket,
                   COUNT(*) AS total,
                   COALESCE(SUM(CASE WHEN r.api_code=0 AND r.status NOT IN ('pending','verifying') THEN 1 ELSE 0 END),0) AS submitted
            FROM sms_attempts r
            WHERE coalesce(r.api_msg,'') NOT LIKE '%simulado%'
              AND {tz_date_expr(dtcol, rtz_offset)} = ?
              {scope_sql}{account_filter}
            GROUP BY 1 ORDER BY 1""",
        [day] + scope_params + list(account_params)
    ).fetchall()
    by_bucket = {int(x['bucket']): (int(x['total'] or 0), int(x['submitted'] or 0)) for x in rows}
    slots = []
    for i in range(48):
        h, m = divmod(i * 30, 60)
        total, submitted = by_bucket.get(i, (0, 0))
        slots.append({'slot': '%02d:%02d' % (h, m), 'total': total, 'count': submitted})
    return {'date': day, 'slots': slots, 'report_tz': report_tz}


def _recon_scope_sql(user):
    """Role-scoped WHERE fragment over sms_records r for reconciliation cards."""
    if user['role'] == 'team_member':
        return ' AND r.created_by = ?'
    if user['role'] == 'team_admin':
        return ' AND (r.created_by IN (SELECT id FROM users WHERE id=? OR team_creator_id=?))'
    return ''


def _recon_scope_params(user):
    if user['role'] == 'team_member':
        return [user['id']]
    if user['role'] == 'team_admin':
        return [user['id'], user['id']]
    return []


def _sms_reconciliation_block(db, user, date_from, date_to, account_filter, account_params, rtz_offset, report_tz):
    """Provider-style reconciliation aggregate. Isolated so a failure here
    degrades only this card and never the whole dashboard response."""
    recon_scope = ''
    recon_acct = ''
    # Some historical rows have sent_at NULL but a valid created_at; fall back
    # so they still bucket onto a real day instead of becoming "None".
    dtcol = "coalesce(r.sent_at, r.created_at)"
    rwhere = ["coalesce(r.api_msg,'') NOT LIKE '%simulado%'"]
    rparams = []
    if date_from:
        rwhere.append(f"{tz_date_expr(dtcol, rtz_offset)} >= ?")
        rparams.append(date_from)
    if date_to:
        rwhere.append(f"{tz_date_expr(dtcol, rtz_offset)} <= ?")
        rparams.append(date_to)
    scope_r_params = []
    if user['role'] == 'team_admin':
        recon_scope = ' AND (r.created_by IN (SELECT id FROM users WHERE id=? OR team_creator_id=?))'
        scope_r_params = [user['id'], user['id']]
    elif user['role'] == 'team_member':
        recon_scope = ' AND r.created_by = ?'
        scope_r_params = [user['id']]
    acct_r_params = list(account_params)
    if account_filter:
        recon_acct = ' AND r.created_by = ?'

    recon_sql = f"""
        SELECT
          count(*) AS total,
          count(CASE WHEN r.billed_segments>0 THEN 1 END) AS billable_attempts,
          count(CASE WHEN r.status='verifying' AND r.billed_segments=0 THEN 1 END) AS unproven,
          coalesce(sum(r.billed_segments),0) AS billing_parts,
          coalesce(sum(CASE WHEN r.api_code=0 AND r.status NOT IN ('pending','verifying') THEN 1 ELSE 0 END),0) AS submitted,
          coalesce(sum(CASE WHEN r.status='delivered' THEN 1 ELSE 0 END),0) AS delivered,
          coalesce(sum(CASE WHEN r.status='sent' THEN 1 ELSE 0 END),0) AS in_flight,
          coalesce(sum(CASE WHEN r.status='failed' AND r.api_code>0 THEN 1 ELSE 0 END),0) AS rejected,
          coalesce(sum(CASE WHEN r.status='failed' THEN 1 ELSE 0 END),0) AS failed,
          coalesce(sum(CASE WHEN r.status='pending' THEN 1 ELSE 0 END),0) AS pending,
          coalesce(sum(CASE WHEN r.status='verifying' THEN 1 ELSE 0 END),0) AS verifying,
          coalesce(sum(CASE WHEN coalesce(r.api_msg,'') LIKE '%simulado%' THEN 1 ELSE 0 END),0) AS simulated
        FROM sms_attempts r
        WHERE {' AND '.join(rwhere)} {recon_scope}{recon_acct}
    """
    recon_row = db.execute(recon_sql, rparams + scope_r_params + acct_r_params).fetchone()
    recon = {
        'billable_attempts': recon_row['billable_attempts'],
        'unproven': recon_row['unproven'],
        'total': recon_row['total'],
        'submitted': recon_row['submitted'],
        'delivered': recon_row['delivered'],
        'in_flight': recon_row['in_flight'],
        'rejected': recon_row['rejected'],
        'failed': recon_row['failed'],
        'pending': recon_row['pending'],
        'verifying': recon_row['verifying'],
        'simulated': recon_row['simulated'],
        'billing_parts': int(recon_row['billing_parts']),
    }
    # Carrier-style success rate = delivered / submitted
    recon['delivery_rate'] = round(recon['delivered'] / recon['submitted'] * 100, 1) if recon['submitted'] else 0.0

    recon_series = db.execute(
        f"""
        SELECT {tz_date_expr(dtcol, rtz_offset)} AS dia,
          count(*) AS total,
          coalesce(sum(CASE WHEN r.api_code=0 AND r.status NOT IN ('pending','verifying') THEN 1 ELSE 0 END),0) AS submitted,
          coalesce(sum(CASE WHEN r.status='delivered' THEN 1 ELSE 0 END),0) AS delivered,
          coalesce(sum(CASE WHEN r.status='sent' THEN 1 ELSE 0 END),0) AS in_flight,
          coalesce(sum(CASE WHEN r.status='failed' AND r.api_code>0 THEN 1 ELSE 0 END),0) AS rejected,
          coalesce(sum(CASE WHEN r.status='pending' THEN 1 ELSE 0 END),0) AS pending,
          coalesce(sum(CASE WHEN r.status='verifying' THEN 1 ELSE 0 END),0) AS verifying,
          coalesce(sum(r.billed_segments),0) AS billing_parts
        FROM sms_attempts r
        WHERE {' AND '.join(rwhere)} {recon_scope}{recon_acct}
        GROUP BY 1 ORDER BY 1
        """,
        rparams + scope_r_params + acct_r_params
    ).fetchall()
    recon['by_day'] = [
        {'date': (None if x['dia'] is None else str(x['dia'])), 'total': x['total'], 'submitted': x['submitted'],
         'delivered': x['delivered'], 'in_flight': x['in_flight'],
         'rejected': x['rejected'], 'pending': x['pending'], 'verifying': x['verifying'],
         'billing_parts': int(x['billing_parts'] or 0)}
        for x in recon_series
    ]
    recon['report_tz'] = report_tz
    return recon

# ============================================================
# SMS Config API (admin)
# ============================================================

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
            'api_pwd': c['api_pwd'] or '',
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
    api_pwd = data.get('api_pwd', '').strip()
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
        return jsonify({'error': str(e)}), 400

@app.route('/api/config/sms/<int:config_id>', methods=['PUT'])
@admin_required
def update_sms_config(config_id):
    data = request.get_json()
    db = get_db()
    existing = db.execute('SELECT * FROM sms_api_configs WHERE id=?',(config_id,)).fetchone()
    if not existing:
        return jsonify(error='Canal no encontrado'), 404
    is_active = data.get('is_active', existing['is_active'])
    data = {**dict(existing), **data}
    name = data.get('name', '').strip()
    country = data.get('country', '').strip()
    domain = data.get('domain', '').strip()
    spid = data.get('spid', '').strip()
    api_pwd = data.get('api_pwd', '').strip()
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


@app.route('/api/admin/user-usage', methods=['GET'])
@manager_required
@stats_cache_namespace('user_usage')
def get_user_usage():
    """Get per-user SMS Usage statistics. System admin sees all; team admin sees own team."""
    db = get_db()
    date_from, date_to = date_range_params()
    # Build date filter: sargable range form (uses the created_at index).
    # Two variants -- joined queries alias sms_attempts as r; the summary query
    # below is single-table (previously it reused the r.-aliased filter and
    # raised "no such column: r.created_at" whenever a date was passed).
    date_filter, params = _date_range_sql('r.created_at', date_from, date_to)
    date_filter_s, date_params_s = _date_range_sql('created_at', date_from, date_to)
    _price_for = _make_sms_price_resolver(db)
    # Build user filter
    user_filter = ''
    if g.user['role'] == 'team_admin':
        user_filter = ' AND (u.id = ? OR u.team_creator_id = ?)'
        params.extend([g.user['id'], g.user['id']])
    query = f"""
        SELECT
            u.id as user_id,
            u.username,
            u.full_name,
            u.role,
            u.is_active, u.deleted_at,
            u.team_creator_id,
            COALESCE(SUM(CASE WHEN r.status IN ('sent','delivered') THEN 1 ELSE 0 END), 0) as sent,
            COALESCE(SUM(CASE WHEN r.status='failed' THEN 1 ELSE 0 END), 0) as failed,
            COALESCE(SUM(CASE WHEN r.status IN ('pending','scheduled') THEN 1 ELSE 0 END), 0) as pending,
            COALESCE(COUNT(r.id), 0) as total,
            MAX(r.created_at) as last_activity
        FROM users u
        LEFT JOIN sms_attempts r ON u.id = r.created_by {date_filter}
        WHERE 1=1 {user_filter}
        GROUP BY u.id
        ORDER BY total DESC
    """
    # Build user lookup for team affiliation
    user_map = {}
    all_users = db.execute('SELECT id, username, full_name FROM users').fetchall()
    for u in all_users:
        user_map[u['id']] = {'username': u['username'], 'full_name': u['full_name']}

    rows = db.execute(query, params).fetchall()
    # Billable segments per user (commercial language rule), respecting the same
    # date window, so cost is charged per segment and only unsnapshotted attempts use account pricing.
    _uu_seg_scope = {}
    _uu_ids = [r['user_id'] for r in rows]
    if _uu_ids:
        _uu_seg_scope = sms_segment_breakdown_grouped(_uu_ids, date_filter_s, date_params_s, db=db)
    users = []
    for row in rows:
        total = row['total']
        sent = row['sent']
        rate = round((sent / total * 100), 1) if total > 0 else 0
        u_price = _price_for(row['user_id'])
        _seg = _uu_seg_scope.get(row['user_id'], {'total': 0, 'sent': 0, 'failed': 0})
        amount = sms_billing.amounts(_seg, u_price)['total']
        # Team affiliation
        team_affiliation = '-'
        if row['role'] == 'team_member' and row['team_creator_id']:
            creator = user_map.get(row['team_creator_id'])
            if creator:
                team_affiliation = creator['full_name'] or creator['username']
        users.append({
            'user_id': row['user_id'],
            'username': row['username'],
            'full_name': row['full_name'],
            'role': row['role'],
            'role_label': ROLE_LABELS.get(row['role'], row['role']),
            'is_active': bool(row['is_active']),
            'archived': row['deleted_at'] is not None,
            'team_affiliation': team_affiliation,
            'sent': sent,
            'failed': row['failed'],
            'pending': row['pending'],
            'total': total,
            'billed_segments': _seg['total'],
            'sent_segments': _seg['sent'],
            'failed_segments': _seg['failed'],
            'unit_price': sms_billing.unit(amount, _seg['total'], u_price),
            'total_cost': round(amount, 2),
            'success_rate': rate,
            'last_activity': row['last_activity'] or ''
        })
    # Overall summary - only use date params (not user_filter params).
    # Single-table query: MUST use the unaliased filter (date_filter_s).
    summary_filter = ''
    summary_params = list(date_params_s)
    if g.user['role'] == 'team_admin':
        summary_filter = ' AND created_by IN (SELECT id FROM users WHERE id=? OR team_creator_id=?)'
        summary_params.extend([g.user['id'], g.user['id']])
    summary = db.execute(f"""
        SELECT
            COALESCE(SUM(CASE WHEN status IN ('sent','delivered') THEN 1 ELSE 0 END), 0) as total_sent,
            COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END), 0) as total_failed,
            COALESCE(COUNT(id), 0) as total_all
        FROM sms_attempts WHERE 1=1 {date_filter_s} {summary_filter}
    """, summary_params).fetchone()

    # Team summary: aggregate by team, derived in Python from the per-user rows
    # above. The old implementation ran
    #   ta LEFT JOIN members LEFT JOIN sms_records
    #      ON (r.created_by = ta.id OR r.created_by = m.id)
    # whose OR-join cannot use any index (full scans per team -> 504 behind
    # nginx on large tables) AND counted the team_admin's own records once PER
    # MEMBER ROW, inflating team totals for teams with members. Deriving from
    # the already-fetched rows fixes both.
    team_summary = []
    if g.user['role'] == 'admin':
        for ta in rows:
            if ta['role'] != 'team_admin':
                continue
            members = [r for r in rows if r['team_creator_id'] == ta['user_id']]
            t_total = (ta['total'] or 0) + sum((m['total'] or 0) for m in members)
            t_sent = (ta['sent'] or 0) + sum((m['sent'] or 0) for m in members)
            t_failed = (ta['failed'] or 0) + sum((m['failed'] or 0) for m in members)
            team_summary.append({
                'team_name': ta['full_name'] or ta['username'],
                'team_admin': ta['username'],
                'member_count': sum(r['deleted_at'] is None for r in [ta, *members]),
                'total': t_total,
                'sent': t_sent,
                'failed': t_failed,
                'rate': round((t_sent / t_total * 100), 1) if t_total > 0 else 0
            })
        team_summary.sort(key=lambda t: t['total'], reverse=True)
    elif g.user['role'] == 'team_admin':
        # rows are already scoped to self + own members by user_filter.
        t_total = sum((r['total'] or 0) for r in rows)
        t_sent = sum((r['sent'] or 0) for r in rows)
        t_failed = sum((r['failed'] or 0) for r in rows)
        team_summary.append({
            'team_name': g.user['full_name'] or g.user['username'],
            'team_admin': g.user['username'],
            'member_count': sum(r['deleted_at'] is None for r in rows),
            'total': t_total,
            'sent': t_sent,
            'failed': t_failed,
            'rate': round((t_sent / t_total * 100), 1) if t_total > 0 else 0
        })

    return jsonify({
        'users': users,
        'summary': {
            'total_users': sum(r['deleted_at'] is None for r in rows),
            'total_sent': summary['total_sent'] if summary else 0,
            'total_failed': summary['total_failed'] if summary else 0,
            'total_all': summary['total_all'] if summary else 0
        },
        'team_summary': team_summary
    })

@app.route('/api/admin/unified-stats', methods=['GET'])
@login_required
@stats_cache_namespace('unified_stats')
def get_unified_stats():
    """Get unified statistics with 3 panels: my account, my team, all teams"""
    db = get_db()
    user_id, role = g.user['id'], g.user['role']
    date_from, date_to = date_range_params()
    filter_user_id = request.args.get('user_id', '')  # Account filter

    # Build date filter. One version for single-table queries (no alias),
    # one for JOIN queries using the sms_attempts alias `r`. The range form
    # (>= from / < to+1d) can use idx_sms_attempt_time,
    # unlike the old date() wrapper which forced a full scan per query.
    date_filter, date_params = _date_range_sql('created_at', date_from, date_to)
    date_filter_r, _ = _date_range_sql('r.created_at', date_from, date_to)
    # Request-scoped per-account price resolver (bulk users.country + memoized
    # per-country/global prices); avoids ~4 queries per account.
    _price_for = _make_sms_price_resolver(db)

    # Account filter, validated against the caller's scope:
    #  - admin may pick any account
    #  - team_admin may pick themselves or a member they created
    #  - custom role (data agent) may pick the whole team that created it
    #  - team_member can only ever see their own account
    if role == 'admin':
        scope_rows = db.execute("SELECT id FROM users").fetchall()
    else:
        vis_ids = _scope_user_ids(user_id, role)
        scope_rows = [] if not vis_ids else db.execute(
            "SELECT id FROM users WHERE id IN ({})".format(','.join(['?'] * len(vis_ids))),
            vis_ids).fetchall()
    scope_ids = {r['id'] for r in scope_rows}

    # Report scopes intentionally retain archived users for historical amounts.
    archived = {r['id'] for r in db.execute("SELECT id FROM users WHERE deleted_at IS NOT NULL").fetchall()}
    filter_uid = None
    if filter_user_id:
        if not re.fullmatch(r'[1-9][0-9]{0,9}', filter_user_id):
            return jsonify(error='Usuario inválido'), 400
        filter_uid = int(filter_user_id)
        if filter_uid not in scope_ids:
            return jsonify(error='Sin permiso para ver este usuario'), 403

    # 1. My Account stats (with optional account filter)
    account_user_id = filter_uid if filter_uid is not None else user_id
    my_account = db.execute(f"""
        SELECT
            COALESCE(SUM(CASE WHEN status IN ('sent','delivered') THEN 1 ELSE 0 END), 0) as sent,
            COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END), 0) as failed,
            COALESCE(SUM(CASE WHEN status IN ('pending','scheduled') THEN 1 ELSE 0 END), 0) as pending,
            COALESCE(COUNT(id), 0) as total
        FROM sms_attempts WHERE created_by = ? {date_filter}
    """, [account_user_id] + date_params).fetchone()

    my_account_price = _price_for(account_user_id)
    _acct_seg = sms_segment_breakdown_grouped([account_user_id], date_filter, date_params, db=db).get(account_user_id, {'total': 0, 'sent': 0, 'failed': 0})
    acct_amount = sms_billing.amounts(_acct_seg, my_account_price)
    my_account_data = {
        'total': my_account['total'] if my_account else 0,
        'sent': my_account['sent'] if my_account else 0,
        'failed': my_account['failed'] if my_account else 0,
        'pending': my_account['pending'] if my_account else 0,
        'billed_segments': _acct_seg['total'],
        'sent_segments': _acct_seg['sent'],
        'failed_segments': _acct_seg['failed'],
        'unit_price': sms_billing.unit(acct_amount['total'], _acct_seg['total'], my_account_price),
        **{k+'_cost': round(v, 2) for k,v in acct_amount.items()},
        'rate': round((my_account['sent'] / my_account['total'] * 100), 1) if my_account and my_account['total'] > 0 else 0
    }

    # 2. My Team stats
    my_team_data = None
    team_owner_id = _team_scope_owner_id(user_id, role)
    can_see_team = role in ('admin', 'team_admin') or team_owner_id is not None
    if can_see_team:
        # Scope of accounts this manager can see, narrowed down to a single
        # account when a valid user_id filter is provided.
        if role == 'admin':
            team_member_rows = db.execute(
                "SELECT id FROM users WHERE role IN ('team_admin','team_member')"
            ).fetchall()
            team_ids = [r['id'] for r in team_member_rows]
            team_name_default = 'Todos los Equipos'
        elif role == 'team_admin':
            team_member_rows = db.execute(
                "SELECT id FROM users WHERE id = ? OR team_creator_id = ?",
                (user_id, user_id)
            ).fetchall()
            team_ids = [r['id'] for r in team_member_rows]
            team_name_default = None
            admin_row = db.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
            if admin_row:
                team_name_default = f"Equipo de {admin_row['username']}"
        else:
            # custom role: the whole team of the team_admin that created it
            team_member_rows = db.execute(
                "SELECT id FROM users WHERE id = ? OR team_creator_id = ?",
                (team_owner_id, team_owner_id)
            ).fetchall()
            team_ids = [r['id'] for r in team_member_rows]
            if user_id not in team_ids:
                team_ids.append(user_id)
            oa = db.execute("SELECT username FROM users WHERE id = ?", (team_owner_id,)).fetchone()
            team_name_default = f"Equipo de {oa['username']}" if oa else 'Mi Equipo'

        # Narrow to the selected account if a valid filter was applied.
        if filter_uid is not None and filter_uid not in team_ids:
            return jsonify(error='Usuario fuera del equipo'), 403
        if filter_uid is not None:
            agg_ids = [filter_uid]
        else:
            agg_ids = team_ids
        agg_ph = ','.join('?' * len(agg_ids)) or 'NULL'

        # Reuse the period totals for both panels. Only a system admin needs
        # the full map (the all-teams panel ignores the account selector).
        sms_scope = 'created_by IS NOT NULL' if role == 'admin' else f'created_by IN ({agg_ph})'
        sms_args = [] if role == 'admin' else agg_ids
        real = "LOWER(COALESCE(api_msg,'')) NOT LIKE '%simulado%'"
        sms_by_uid = {r['uid']: dict(r) for r in db.execute(f"""
            SELECT created_by AS uid, COUNT(id) AS total, MAX(created_at) AS last_activity,
                   SUM(CASE WHEN status IN ('sent','delivered') THEN 1 ELSE 0 END) AS sent,
                   SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
                   SUM(CASE WHEN status IN ('pending','scheduled') THEN 1 ELSE 0 END) AS pending,
                   SUM(CASE WHEN {real} THEN billed_segments ELSE 0 END) AS seg_total,
                   SUM(CASE WHEN status IN ('sent','delivered') AND {real} THEN billed_segments ELSE 0 END) AS seg_sent,
                   SUM(CASE WHEN status='failed' AND {real} THEN billed_segments ELSE 0 END) AS seg_failed, {sms_billing.aggregates()}
            FROM sms_billed_attempts WHERE {sms_scope} {date_filter} GROUP BY created_by
        """, sms_args + date_params).fetchall()}
        member_rows = []
        for u in db.execute(f"""
            SELECT id, username, full_name, role, extnumber, country
            FROM users WHERE id IN ({agg_ph}) ORDER BY username ASC
        """, agg_ids).fetchall():
            row = dict(u)
            row.update(sms_by_uid.get(u['id'], dict(total=0, sent=0, failed=0, pending=0,
                       last_activity=None, seg_total=0, seg_sent=0, seg_failed=0)))
            member_rows.append(row)
        member_rows.sort(key=lambda r: -r['total'])
        team_stats = {k: sum(m[k] for m in member_rows)
                      for k in ('total', 'sent', 'failed', 'pending')}

        team_name = team_name_default or 'Mi Equipo'
        daily_limit = 0
        if role == 'team_admin':
            if not admin_row:
                admin_row = db.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
            if admin_row:
                team_name = f"Equipo de {admin_row['username']}"
            daily_limit = business_policy.load(db, user_id).get('sms_cap', 0)
        elif role == 'admin':
            team_name = 'Todos los Equipos'

        # When an account is selected, show that account name in the header.
        if filter_uid is not None:
            fu = db.execute("SELECT username, full_name FROM users WHERE id = ?", (filter_uid,)).fetchone()
            if fu:
                team_name = fu['full_name'] or fu['username']

        # "Hoy" card: when a date range is applied show sent count within the
        # selected period instead of the real-world today; otherwise today.
        if date_from or date_to:
            today_count = team_stats['total']
        else:
            today_filter_simple = "AND " + _today_range_sql('created_at', db)
            today_row = db.execute(f"""
                SELECT COUNT(*) as cnt FROM sms_attempts
                WHERE created_by IN ({agg_ph}) {today_filter_simple}
            """, agg_ids).fetchone()
            today_count = today_row['cnt'] if today_row else 0

        # Last activity (ignore date filter so the field stays meaningful)
        last_row = db.execute(f"""
            SELECT created_at AS last_at FROM sms_attempts
            WHERE created_by IN ({agg_ph}) AND created_at IS NOT NULL
            ORDER BY created_at DESC LIMIT 1
        """, agg_ids).fetchone()
        last_activity = last_row['last_at'] if last_row and last_row['last_at'] else None

        # Per-account voice (phone) stats: dialed = total calls, answered =
        # completed, talk_time = summed duration of completed calls (seconds).
        v_date_filter, v_date_params = _date_range_sql('v.initiated_at', date_from, date_to)
        voice_member_rows = db.execute(f"""
            SELECT v.created_by AS uid,
                   COUNT(v.id) AS calls,
                   COALESCE(SUM(CASE WHEN v.status='completed' THEN 1 ELSE 0 END), 0) AS answered,
                   COALESCE(SUM(CASE WHEN v.status='completed' THEN COALESCE(v.duration,0) ELSE 0 END), 0) AS talk
            FROM voice_records v
            WHERE v.created_by IN ({agg_ph}) {v_date_filter}
            GROUP BY v.created_by
        """, agg_ids + v_date_params).fetchall()
        voice_by_uid = {r['uid']: r for r in voice_member_rows}
        team_calls = sum((r['calls'] or 0) for r in voice_member_rows)
        team_answered = sum((r['answered'] or 0) for r in voice_member_rows)
        team_talk = sum((r['talk'] or 0) for r in voice_member_rows)

        members = []
        for m in member_rows:
            m_total = m['total'] or 0
            m_sent = m['sent'] or 0
            m_price = _price_for(m['id'])
            amounts = sms_billing.amounts(m, m_price)
            m_seg = {k: int(m['seg_'+k] or 0) for k in ('total','sent','failed')}
            v = voice_by_uid.get(m['id'])
            m_calls = (v['calls'] if v else 0) or 0
            m_answered = (v['answered'] if v else 0) or 0
            m_talk = (v['talk'] if v else 0) or 0
            members.append({
                'id': m['id'], 'archived': m['id'] in archived,
                'username': m['username'],
                'full_name': m['full_name'] or '',
                'role': m['role'],
                'extnumber': m['extnumber'] or '',
                'country': normalize_country(m['country']) if m['country'] else '',
                'total': m_total,
                'sent': m_sent,
                'failed': m['failed'] or 0,
                'pending': m['pending'] or 0,
                'billed_segments': m_seg['total'],
                'sent_segments': m_seg['sent'],
                'failed_segments': m_seg['failed'],
                'today': m_total,
                'unit_price': sms_billing.unit(amounts['total'], m_seg['total'], m_price),
                'rate': round((m_sent / m_total * 100), 1) if m_total > 0 else 0,
                'cost': round(amounts['total'], 2), 'amount': amounts['total'],
                'sent_cost': amounts['sent'], 'failed_cost': amounts['failed'],
                'calls': m_calls,
                'answered': m_answered,
                'talk_time': int(m_talk or 0),
                'last_activity': m['last_activity'],
            })

        # Team billed segments (sum of each account's segments) for the card.
        team_billed = sum(mm['billed_segments'] for mm in members)
        team_amount = sum(mm.pop('amount') for mm in members)

        # Team card cost = sum of each account's per-country cost (scope+period).
        team_cost = round(sum(mm['cost'] for mm in members), 2)

        my_team_data = {
            'team_name': team_name,
            'member_count': len(set(agg_ids) - archived),
            'total': team_stats['total'],
            'sent': team_stats['sent'],
            'failed': team_stats['failed'],
            'pending': team_stats['pending'],
            'today': today_count,
            'daily_limit': daily_limit,
            'last_activity': last_activity,
            'filtered': bool(date_from or date_to or filter_uid is not None),
            'members': members,
            'billed_segments': team_billed,
            'total_cost': team_cost,
            'calls': team_calls,
            'answered': team_answered,
            'talk_time': int(team_talk or 0),
            'unit_price': sms_billing.unit(team_amount, team_billed, my_account_price),
            'rate': round((team_stats['sent'] / team_stats['total'] * 100), 1) if team_stats['total'] > 0 else 0
        }
    # 3. All Teams stats (admin only).
    #
    # The page lists one row per "team unit": every team_admin becomes a team
    # (the row aggregates that admin plus all members they created). The system
    # admin itself is NOT a separate team -- any SMS the admin sends is counted
    # under their own "Administrador" row in the detail table, so the summary
    # cards always equal the sum of all rows below (including the admin row).
    all_teams_data = None
    all_teams_list = []
    if role == 'admin':
        unit_price = get_sms_unit_price(db)

        # (2) Today's sends per account (single grouped, sargable scan).
        _today_cond = _today_range_sql('created_at', db)
        today_by_uid = {}
        for r in db.execute(f"""
                SELECT created_by AS uid, COUNT(*) AS c FROM sms_attempts
                WHERE created_by IS NOT NULL AND {_today_cond} GROUP BY created_by
            """).fetchall():
            today_by_uid[r['uid']] = int(r['c'] or 0)
        # (3) Really-sent emails per account in the window (facturacion global).
        _email_filter, _email_params = _date_range_sql('created_at', date_from, date_to)
        baseline = _mail_baseline(db)
        email_by_uid = {}
        for r in db.execute(f"""
                SELECT created_by AS uid, COUNT(*) AS c, {_mail_amounts('er')} FROM email_records er
                WHERE status='sent' AND created_by IS NOT NULL {_email_filter}
                GROUP BY created_by
            """, list(_email_params)).fetchall():
            email_by_uid[r['uid']] = (int(r['c']), _mail_micros(r, baseline))

        def _build_unit_row(name, label, user_ids, unit_role='team_admin'):
            """Build one summary/detail row for a set of user ids, aggregating
            purely from the grouped maps above (zero extra SQL per unit)."""
            _zero = {'total': 0, 'sent': 0, 'failed': 0, 'seg_total': 0, 'seg_sent': 0, 'seg_failed': 0}
            t_total = t_sent = t_failed = 0
            _seg_total = _seg_sent = _seg_failed = 0
            t_today = t_email_sent = t_email_micros = 0
            t_cost = s_cost = f_cost = raw_cost = 0.0
            for uid in (user_ids or []):
                a = sms_by_uid.get(uid, _zero)
                p = _price_for(uid)
                t_total += a['total']
                t_sent += a['sent']
                t_failed += a['failed']
                _seg_total += a['seg_total']
                _seg_sent += a['seg_sent']
                _seg_failed += a['seg_failed']
                t_today += today_by_uid.get(uid, 0)
                n, micros = email_by_uid.get(uid, (0, 0))
                t_email_sent += n
                t_email_micros += micros
                amounts = sms_billing.amounts(a, p)
                raw_cost += amounts['total']
                t_cost += round(amounts['total'], 2)
                s_cost += amounts['sent']
                f_cost += amounts['failed']
            t_cost, s_cost, f_cost = round(t_cost, 2), round(s_cost, 2), round(f_cost, 2)
            t_rate = round((t_sent / t_total * 100), 1) if t_total > 0 else 0
            # Precio unitario medio ponderado del equipo (costo / segmentos). Solo
            # tiene sentido cuando hay segmentos facturados; la columna COSTO es
            # igual a 'precio x SMS Fact.' cuando todas las cuentas comparten pais.
            t_unit_price = sms_billing.unit(raw_cost, _seg_total, 0)
            t_email_cost = t_email_micros / 1000000

            return {
                'unit_role': unit_role,
                'team_name': name,
                'admin_name': name,
                'admin_username': label,
                'team_admin_username': label,
                'team_admin': label,
                'member_count': len(set(user_ids or []) - archived),
                'total': t_total,
                'sent': t_sent,
                'failed': t_failed,
                'billed_segments': _seg_total,
                'sent_segments': _seg_sent,
                'failed_segments': _seg_failed,
                'today': t_today,
                'rate': t_rate,
                'unit_price': t_unit_price,
                'total_cost': t_cost,
                'sent_cost': s_cost,
                'failed_cost': f_cost,
                'cost_total': t_cost,
                'cost_sent': s_cost,
                'cost_failed': f_cost,
                'email_sent': t_email_sent,
                'email_cost': t_email_cost,
                'email_unit_price': round(t_email_cost / t_email_sent, 6) if t_email_sent else 0,
            }

        # (a) One row per team_admin (admin + their members).
        team_admins = db.execute(
            "SELECT id, username, full_name FROM users WHERE role='team_admin' ORDER BY id"
        ).fetchall()
        for ta in team_admins:
            member_ids = [r['id'] for r in db.execute(
                "SELECT id FROM users WHERE id = ? OR team_creator_id = ?",
                (ta['id'], ta['id'])
            ).fetchall()]
            all_teams_list.append(_build_unit_row(
                ta['full_name'] or ta['username'], ta['username'], member_ids
            ))

        # (b) Every system admin as its own unit (admin's own sends). Previously
        # only the lowest-id admin was listed, which hid any additional admin
        # account (e.g. AG-MX) from the panel. Now each admin gets a row.
        admin_rows = db.execute(
            "SELECT id, username, full_name FROM users WHERE role='admin' ORDER BY id"
        ).fetchall()
        for ad in admin_rows:
            all_teams_list.append(_build_unit_row(
                ad['full_name'] or 'Administrador',
                ad['username'], [ad['id']], unit_role='admin'
            ))

        # (c) Unassigned SMS (created_by IS NULL), including legacy imports.
        # Archiving a user preserves created_by. These rows were invisible in
        # the panel, which is exactly the gap vs the operator report. Show them
        # as their own "Sin asignar" row (report-only, NO data change) and fold
        # them into the grand totals so the summary cards match the provider.
        ua_params = list(date_params)
        ua_row = db.execute(f"""
            SELECT
                COALESCE(SUM(CASE WHEN r.status IN ('sent','delivered') THEN 1 ELSE 0 END), 0) AS sent,
                COALESCE(SUM(CASE WHEN r.status='failed' THEN 1 ELSE 0 END), 0) AS failed,
                COALESCE(COUNT(r.id), 0) AS total,
                COALESCE(SUM(r.billed_segments), 0) AS segments,
                COALESCE(SUM(CASE WHEN r.status IN ('sent','delivered') THEN r.billed_segments ELSE 0 END), 0) AS seg_sent,
                COALESCE(SUM(CASE WHEN r.status='failed' THEN r.billed_segments ELSE 0 END), 0) AS seg_failed, {sms_billing.aggregates()}
            FROM sms_billed_attempts r
            WHERE r.created_by IS NULL
              AND COALESCE(r.api_msg,'') NOT LIKE '%simulado%'
              {date_filter_r}
        """, ua_params).fetchone()
        ua_total = int(ua_row['total'] or 0)
        ua_sent = int(ua_row['sent'] or 0)
        ua_failed = int(ua_row['failed'] or 0)
        ua_seg_total = int(ua_row['segments'] or 0)
        ua_seg_sent = int(ua_row['seg_sent'] or 0)
        ua_seg_failed = int(ua_row['seg_failed'] or 0)
        ua_today_row = db.execute(f"""
            SELECT COUNT(*) AS c FROM sms_attempts
            WHERE created_by IS NULL AND {_today_range_sql('created_at', db)}
              AND LOWER(COALESCE(api_msg,'')) NOT LIKE '%simulado%'
        """).fetchone()
        ua_today = int(ua_today_row['c'] or 0) if ua_today_row else 0
        ua_rate = round((ua_sent / ua_total * 100), 1) if ua_total else 0
        ua_price = _unassigned_sms_price(db)
        ua_amount = sms_billing.amounts(ua_row, ua_price)
        ua_cost = round(ua_amount['total'], 2)
        ua_price = sms_billing.unit(ua_amount['total'], ua_seg_total, ua_price)
        unassigned_row = {
            'unit_role': 'unassigned',
            'team_name': 'Sin asignar',
            'admin_name': 'Sin asignar',
            'admin_username': '',
            'team_admin_username': '',
            'team_admin': 'Sin asignar',
            'member_count': 0,
            'total': ua_total,
            'sent': ua_sent,
            'failed': ua_failed,
            'billed_segments': ua_seg_total,
            'sent_segments': ua_seg_sent,
            'failed_segments': ua_seg_failed,
            'today': ua_today,
            'rate': ua_rate,
            'unit_price': round(ua_price, 4),
            'total_cost': ua_cost,
            'sent_cost': round(ua_amount['sent'], 2),
            'failed_cost': round(ua_amount['failed'], 2),
            'cost_total': ua_cost,
            'cost_sent': round(ua_amount['sent'], 2),
            'cost_failed': round(ua_amount['failed'], 2),
            'email_sent': 0,
            'email_cost': 0.0,
            'email_unit_price': 0.0,
            'unassigned': True,
        }
        all_teams_list.append(unassigned_row)

        # Sort the combined list by total SMS desc so the biggest team is on
        # top; the unassigned row always stays at the bottom (key -1).
        all_teams_list.sort(key=lambda x: (-1 if x.get('unit_role') == 'unassigned' else x['total']), reverse=True)

        # Summary cards = sum of every row above (teams + admin).
        all_teams_data = {
            'member_count': sum(t['member_count'] for t in all_teams_list),
            'total': sum(t['total'] for t in all_teams_list),
            'sent': sum(t['sent'] for t in all_teams_list),
            'failed': sum(t['failed'] for t in all_teams_list),
            'billed_segments': sum(t.get('billed_segments', 0) for t in all_teams_list),
            'sent_segments': sum(t.get('sent_segments', 0) for t in all_teams_list),
            'failed_segments': sum(t.get('failed_segments', 0) for t in all_teams_list),
            'today': sum(t['today'] for t in all_teams_list),
            'unit_price': unit_price,
            'total_cost': round(sum(t['total_cost'] for t in all_teams_list), 4),
        }
        all_teams_data['rate'] = round(
            (all_teams_data['sent'] / all_teams_data['total'] * 100), 1
        ) if all_teams_data['total'] > 0 else 0
        # The number of "teams" shown in the badge is the number of team_admin
        # groups (the admin row is not counted as a team).
        all_teams_data['team_count'] = len(team_admins)

    # Get users list for filter dropdown
    users_list = []
    if role == 'admin':
        users_list = db.execute("SELECT id, username, full_name FROM users WHERE role IN ('team_admin','team_member') ORDER BY username").fetchall()
    elif role == 'team_admin' or _team_scope_owner_id(user_id, role):
        owner = user_id if role == 'team_admin' else _team_scope_owner_id(user_id, role)
        users_list = db.execute("SELECT id, username, full_name FROM users WHERE id = ? OR team_creator_id = ? ORDER BY username", (owner, owner)).fetchall()
    else:
        users_list = [{'id': user_id, 'username': session.get('username', ''), 'full_name': ''}]

    # Convert to dicts
    users_dicts = [{'id': u['id'], 'username': u['username'], 'full_name': u['full_name']} for u in users_list]

    # Precio global por defecto (usado solo cuando un pais no tiene precio propio).
    unit_price = get_sms_unit_price(db)

    # Costes del equipo: suma de los costos por pais de cada cuenta (ya calculados).
    if my_team_data:
        team_members = my_team_data.get('members') or []
        if team_members:
            my_team_data['total_cost'] = round(sum(mm.get('cost', 0) for mm in team_members), 2)
            my_team_data['sent_cost'] = round(sum(mm.pop('sent_cost') for mm in team_members), 2)
            my_team_data['failed_cost'] = round(sum(mm.pop('failed_cost') for mm in team_members), 2)

    # Cost fields are computed inside _build_unit_row for all_teams_list and
    # all_teams_data already includes the summed total_cost. Nothing extra to do.

    return jsonify({
        'my_account': my_account_data,
        'my_team': my_team_data,
        'all_teams': all_teams_data,
        'all_teams_list': all_teams_list,
        'users': users_dicts,
        'unit_price': unit_price
    })

@app.route('/api/admin/settlement', methods=['GET'])
@admin_required
def admin_settlement():
    return _settlement_report()


@app.get('/api/team/settlement/export-check')
@manager_required
def team_export_check():
    # CSV uses the displayed, filtered snapshot. Reauthorize immediately before download.
    if not business_policy.settlement_rights(get_db(), g.user)[1]:
        return jsonify(error='Exportación no autorizada'), 403
    if request.args:
        return jsonify(error='Parámetros no admitidos'), 400
    return jsonify(team_id=g.user['id'])


@app.route('/api/team/settlement', methods=['GET'])
@manager_required
def team_settlement():
    db = get_db()
    view, can_export = business_policy.settlement_rights(db, g.user)
    if not view:
        return jsonify(error='Liquidación no autorizada'), 403
    if set(request.args) - {'date_from', 'date_to'} or any(len(request.args.getlist(k)) != 1 for k in request.args):
        return jsonify(error='Solo se admiten fechas'), 400
    return _settlement_report(g.user['id'], can_export=can_export)


def _settlement_report(team_scope=None, *, can_export=False):
    """Panel de liquidacion: consumo y facturacion por EQUIPO y por CUENTA,
    cruzando los 3 canales (SMS segmentado, voz, correo) y cargos historicos junto a
    estadisticas de acciones por cuenta. El equipo se determina en el servidor.

    Coste SMS = intentos facturables por tarifa de ruta y saldo histórico por cuenta.
    Coste voz  = SUM(voice_records.price) para llamadas 'completed'.
    Coste mail = correos 'sent' x precio global de correo.
    """
    db = get_db()
    is_pg = getattr(db, 'db_type', 'sqlite') == 'postgres'
    date_from, date_to = date_range_params()

    try:
        for value in (date_from, date_to):
            if value and not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
                raise ValueError()
        lo, hi = ve_day_utc_bounds(date_from, date_to)
        if lo and hi and lo >= hi:
            raise ValueError()
    except (ValueError, OverflowError):
        return jsonify(error='Fechas de liquidación no válidas'), 400

    # Match the existing billing buckets (leader + members, including archives).
    where = ''
    scope_args = []
    if team_scope is not None:
        where = " WHERE (id=? AND role='team_admin') OR (team_creator_id=? AND role='team_member')"
        scope_args = [team_scope, team_scope]
    users = db.execute(
        "SELECT id, username, full_name, role, team_creator_id, country, deleted_at FROM users" +
        where + " ORDER BY id", scope_args
    ).fetchall()

    def _date_cond(alias, col='created_at'):
        """Return (sql, params) filtering expr on the tr's alias + column,
        using the Venezuela local day (UTC-4) converted to naive-UTC bounds
        (half-open [start, next_start), so 23:59:59.999 still counts)."""
        cond, params = '', []
        if team_scope is not None:
            cond = f" AND {alias}.created_by IN (SELECT id FROM users{where})"
            params = list(scope_args)
        _lo_st, _hi_st = ve_day_utc_bounds(date_from, date_to)
        if _lo_st:
            cond += f" AND {alias}.{col} >= ?"; params.append(_lo_st)
        if _hi_st:
            cond += f" AND {alias}.{col} < ?"; params.append(_hi_st)
        return cond, params

    # team_map: user_id -> team_admin user_id (or themselves for admin/team_admin with no parent)
    def _team_of(u):
        return u['team_creator_id'] if (u['team_creator_id'] and u['role'] == 'team_member') else u['id']

    # Build per-account actions: counts of each channel action in window
    acc = {}          # uid -> account agg
    for u in users:
        acc[u['id']] = {
            'user_id': u['id'], 'username': u['username'], 'full_name': u['full_name'],
            'role': u['role'], 'country': (u['country'] or '') if 'country' in u.keys() else '',
            'archived': u['deleted_at'] is not None,
            'team_creator_id': u['team_creator_id'], 'team_id': _team_of(u),
            'sms_total': 0, 'sms_sent': 0, 'sms_segments': 0, 'sms_segments_sent': 0, 'sms_cost': 0.0,
            'voice_total': 0, 'voice_completed': 0, 'voice_duration': 0, 'voice_cost': 0.0,
            'legacy_cost': 0.0,
            'mail_total': 0, 'mail_sent': 0, 'mail_cost': 0.0, 'total_cost': 0.0,
        }

    # ---- SMS by account ----
    price_for = _make_sms_price_resolver(db)
    sc, sp = _date_cond('sr')
    sms_rows = db.execute(f"""
        SELECT created_by,
               COUNT(*) AS total,
               COALESCE(SUM(CASE WHEN status IN ('sent','delivered') THEN 1 ELSE 0 END),0) AS sent,
               COALESCE(SUM(billed_segments),0) AS segments,
               COALESCE(SUM(CASE WHEN status IN ('sent','delivered') THEN billed_segments ELSE 0 END),0) AS segments_sent, {sms_billing.aggregates(False)}
        FROM sms_billed_attempts sr
        WHERE sr.billed_segments>0 {sc} AND COALESCE(sr.api_msg,'') NOT LIKE '%simulado%'
        GROUP BY created_by
    """, sp).fetchall()
    unassigned = {'sms_total': 0, 'sms_segments': 0, 'sms_segments_sent': 0, 'sms_cost': 0.0}
    zero_price_segments = 0
    for r in sms_rows:
        if r['created_by'] is None:
            unassigned.update(sms_total=int(r['total']), sms_segments=int(r['segments']),
                              sms_segments_sent=int(r['segments_sent']),
                              sms_cost=round(sms_billing.amounts(r, _unassigned_sms_price(db), False)['total'], 2))
            continue
        a = acc.get(r['created_by'])
        if not a:
            continue
        a['sms_total'] = int(r['total'] or 0)
        a['sms_sent'] = int(r['sent'] or 0)
        a['sms_segments'] = int(r['segments'] or 0)
        a['sms_segments_sent'] = int(r['segments_sent'] or 0)
        legacy_price = price_for(r['created_by'])
        if not legacy_price:
            zero_price_segments += int(r['legacy_total'])
        a['sms_cost'] = round(sms_billing.amounts(r, legacy_price, False)['total'], 2)

    # ---- Voice by account (sum price on completed) ----
    vc, vp = _date_cond('vr')
    voice_rows = db.execute(f"""
        SELECT created_by,
               COUNT(*) AS total,
               COALESCE(SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END),0) AS completed,
               COALESCE(SUM(CASE WHEN status='completed' THEN duration ELSE 0 END),0) AS dur,
               COALESCE(SUM(CASE WHEN status='completed' THEN price ELSE 0 END),0) AS price
        FROM voice_records vr
        WHERE 1=1 {vc}
        GROUP BY created_by
    """, vp).fetchall()
    for r in voice_rows:
        a = acc.get(r['created_by'])
        if not a:
            continue
        a['voice_total'] = int(r['total'] or 0)
        a['voice_completed'] = int(r['completed'] or 0)
        a['voice_duration'] = int(r['dur'] or 0)
        a['voice_cost'] = round(float(r['price'] or 0), 2)

    # Read retired charges only on upgraded databases. Keep the original
    # per-account rounding and fallback for records predating stored costs.
    if {'created_by', 'duration', 'cost', 'created_at', 'outcome'} <= set(table_columns('webphone_records')):
        wc, wp = _date_cond('wr')
        rows = db.execute(f"""
            SELECT created_by, SUM(duration) AS dur, SUM(cost) AS cost
            FROM webphone_records wr
            WHERE outcome='answered' {wc}
            GROUP BY created_by
        """, wp).fetchall()
        prices = {}
        if rows and {'country', 'unit_price', 'is_active', 'id'} <= set(table_columns('webphone_billing_prices')):
            for price in db.execute("SELECT country, unit_price FROM webphone_billing_prices WHERE is_active ORDER BY id").fetchall():
                prices.setdefault(price['country'].lower(), round(float(price['unit_price'] or 0), 6))
        for row in rows:
            a = acc.get(row['created_by'])
            if not a:
                continue
            cost = float(row['cost'] or 0)
            if cost <= 0:
                country = get_effective_sms_country(row['created_by'], db=db)
                minutes = (max(0, int(row['dur'] or 0)) + 59) // 60
                cost = minutes * prices.get((country or '').lower(), 0)
            a['legacy_cost'] = round(cost, 2)

    # ---- Email by account (sent only billed) ----
    ec, ep = _date_cond('er')
    mail_rows = db.execute(f"""
        SELECT created_by,
               COUNT(*) AS total,
               COALESCE(SUM(CASE WHEN status='sent' THEN 1 ELSE 0 END),0) AS sent, {_mail_amounts('er')}
        FROM email_records er
        WHERE 1=1 {ec}
        GROUP BY created_by
    """, ep).fetchall()
    baseline = _mail_baseline(db)
    mail_unit = get_email_unit_price()
    for r in mail_rows:
        a = acc.get(r['created_by'])
        if not a:
            continue
        a['mail_total'] = int(r['total'] or 0)
        a['mail_sent'] = int(r['sent'] or 0)
        # Preserve the original floating-point rounding for legacy-only periods.
        if r['legacy_n'] == r['sent']:
            a['mail_cost'] = round(a['mail_sent'] * (baseline / 1000000), 2)
        else:
            a['mail_cost'] = round(_mail_micros(r, baseline) / 1000000, 2)

    # ---- total per account ----
    for a in acc.values():
        a['total_cost'] = round(a['sms_cost'] + a['voice_cost'] + a['legacy_cost'] + a['mail_cost'], 2)

    # Each roll-up uses the posted (rounded) account values. Keep the
    # original team membership rule and expose the residual separately.
    costs = ('sms_cost','voice_cost','mail_cost','legacy_cost','total_cost')
    def rollup(members):
        totals = {k: sum(round(m[k]*100) for m in members)/100 for k in costs}
        for k in ('sms_total','sms_segments','sms_segments_sent','voice_completed','voice_duration','mail_sent'):
            totals[k] = sum(m[k] for m in members)
        totals['member_count'] = sum(not m['archived'] for m in members)
        return totals

    leaders = {u['id']:u for u in users if u['role']=='team_admin'}
    buckets = {uid: [] for uid in leaders}
    separate = []
    for a in acc.values():
        buckets.get(a['team_id'], separate).append(a)
    teams = [dict(team_id=uid, team_name=u['full_name'] or u['username'],
                  team_username=u['username'], **rollup(buckets[uid])) for uid,u in leaders.items()]
    teams.sort(key=lambda t: t['total_cost'], reverse=True)
    outside = rollup(separate)

    if team_scope is not None:
        if len(teams) != 1 or teams[0]['team_id'] != team_scope:
            return jsonify(error='Equipo no disponible'), 403
        basis = infinity_archive.settlement_basis(sys.modules[__name__], db, lo, hi, team_scope)
        preview = infinity_archive.preview_totals(basis)
        summary = rollup(list(acc.values()))
        preview['combined'] = infinity_archive.combined_preview(preview, summary, teams, {}, {}, team_only=True)
        # Explicit response: no platform review, outside accounts, global pool or activity.
        return jsonify(scope='team', can_export=can_export, teams=teams, accounts=list(acc.values()), summary=summary,
                       infinity_basis=basis, infinity_preview=preview, date_from=date_from, date_to=date_to)

    # ---- action stats per account (counts of performed actions) ----
    # templates are shared platform-wide (no created_by, no owner), so template
    # creation is intentionally NOT counted. "Send-side" actions (sms/voice/
    # mail) come from those records; group creation is counted via contact_groups
    # (which has created_by).
    def _counts_by_owner(table, alias, cond, params):
        q = f"SELECT {alias}.created_by AS u, COUNT(*) AS n FROM {table} {alias} WHERE 1=1 {cond} GROUP BY {alias}.created_by"
        return {r['u']: int(r['n'] or 0) for r in db.execute(q, params).fetchall()}

    gc, gp = _date_cond('gr')
    group_counts = _counts_by_owner('contact_groups', 'gr', gc, gp) if users else {}

    actions = []
    for a in acc.values():
        actions.append({
            'user_id': a['user_id'], 'username': a['username'], 'full_name': a['full_name'],
            'role': a['role'], 'team_id': a['team_id'],
            'sms_sends': a['sms_total'],
            'voice_calls': a['voice_total'],
            'email_sends': a['mail_total'],
            'groups_created': group_counts.get(a['user_id'], 0),
            'total_cost': a['total_cost'],
            'last_action': '',
        })
    actions.sort(key=lambda x: x['total_cost'], reverse=True)

    # ---- summary ----
    summary = {
        'member_count': sum(not a['archived'] for a in acc.values()),
        'sms_total': sum(a['sms_total'] for a in acc.values()),
        'sms_segments': sum(a['sms_segments'] for a in acc.values()),
        'sms_segments_sent': sum(a['sms_segments_sent'] for a in acc.values()),
        'sms_cost': round(sum(a['sms_cost'] for a in acc.values()), 2),
        'voice_completed': sum(a['voice_completed'] for a in acc.values()),
        'voice_duration': sum(a['voice_duration'] for a in acc.values()),
        'voice_cost': round(sum(a['voice_cost'] for a in acc.values()), 2),
        'legacy_cost': round(sum(a['legacy_cost'] for a in acc.values()), 2),
        'mail_sent': sum(a['mail_sent'] for a in acc.values()),
        'mail_cost': round(sum(a['mail_cost'] for a in acc.values()), 2),
        'total_cost': round(sum(a['total_cost'] for a in acc.values()), 2),
    }

    for key, value in unassigned.items():
        summary[key] = round(summary[key] + value, 2)
    summary['total_cost'] = round(summary['total_cost'] + unassigned['sms_cost'], 2)
    summary['unassigned_sms'] = unassigned
    groups = {}
    for account in acc.values():
        code = (account['country'] or '').strip().upper() or 'Sin país'
        groups.setdefault(code, []).append(account)
    by_country = [dict(country=code, **rollup(rows)) for code,rows in sorted(groups.items())]
    pool = {**rollup([]), **unassigned, 'total_cost':unassigned['sms_cost']}
    if unassigned['sms_total']:
        by_country.append(dict(country='Sin asignar', **pool))

    def differences(rows):
        return {k: (sum(round(r[k]*100) for r in rows) - round(summary[k]*100))/100 for k in costs}

    deltas = dict(countries=differences(by_country), teams=differences(teams+[outside,pool]),
                  accounts=differences(list(acc.values())+[pool]))
    review = dict(deltas=deltas, balanced=not any(any(d.values()) for d in deltas.values()),
                  legacy_mail_sent=sum(int(r['legacy_n']) for r in mail_rows if r['created_by'] in acc),
                  legacy_mail_unit=baseline / 1000000,
                  mail_unit=mail_unit, mail_paused=email_paused(get_email_config()),
                  unowned_mail_sent=sum(r['sent'] for r in mail_rows if r['created_by'] not in acc),
                  unowned_calls=sum(r['completed'] for r in voice_rows if r['created_by'] not in acc),
                  zero_price_segments=zero_price_segments)
    basis = infinity_archive.settlement_basis(sys.modules[__name__], db, lo, hi)
    preview = infinity_archive.preview_totals(basis)
    preview['combined'] = infinity_archive.combined_preview(preview, summary, teams, outside, pool)
    return jsonify({
        'infinity_basis': basis,
        'infinity_preview': preview,
        'review': review, 'outside_teams': outside, 'pool': pool,
        'countries': by_country,
        'teams': teams,
        'accounts': sorted(acc.values(), key=lambda x: x['team_id']),
        'actions': actions,
        'summary': summary,
        'date_from': date_from, 'date_to': date_to,
    })


def _quality_voice_gaps(db, users, windows, lo, hi):
    """Protect zero-activity decisions for current and historical phone routes."""
    required = {u['id']: set() for u in users}
    for u in users:
        if u['extnumber']:
            required[u['id']].add((u['voice_country'] or '').strip().lower())
    snapshots = db.execute("""SELECT bindings FROM infinity_bindings WHERE
        (observed_at>=? AND observed_at<?) OR observed_at=(
            SELECT MAX(observed_at) FROM infinity_bindings WHERE observed_at<?)""",
        (lo, hi, lo)).fetchall()
    for snapshot in snapshots:
        for key, match in json.loads(snapshot['bindings']).items():
            if isinstance(match, list) and match and match[0] in required:
                required[match[0]].add(key.split(':', 1)[0])
    start = _utc_to_ve(lo)
    end = _utc_to_ve(datetime.fromisoformat(hi) - timedelta(seconds=1))
    complete = {cc for cc, window in windows.items()
                if window['start'] <= start and window['end'] >= end}
    return {uid: sorted(countries - complete) for uid,countries in required.items()}


def _quality_touches(db, routes, contacts, now):
    """Match only the contact owner's activity. Never infer a CDR owner from a number."""
    phones, emails = set(), set()
    for c in contacts:
        if c['_key']:
            phones.add((c['created_by'], c['_key']))
        if c['_email']:
            emails.add((c['created_by'], c['_email']))
    last_phone, last_mail = {}, {}
    cutoff = (now - timedelta(days=180)).isoformat(' ', timespec='seconds')
    until = now.isoformat(' ', timespec='microseconds')

    def collect(cursor, keys, result, normalize):
        while (row := cursor.fetchone()) is not None:
            key = (row['uid'], normalize(row['destination']))
            if key in keys:
                result[key] = max(result.get(key, ''), _utc_to_ve(row['ts']))

    def matched(table, column, keys):
        # Only group destinations that can match an existing owner/contact.
        # Preserve Python's Unicode normalization: non-ASCII values use a
        # per-owner sentinel and are verified by collect() without SQL folding.
        join = ''
        args = [cutoff, until]
        if db.db_type == 'postgres':
            normalized = (
                "CASE WHEN translate(r.phone,'0123456789+','')='' THEN right(replace(r.phone,'+',''),10) "
                "ELSE right(regexp_replace(r.phone, '[^0-9]', '', 'g'), 10) END"
                if column == 'phone' else
                "lower(btrim(r.recipient_email, chr(32)||chr(9)||chr(10)||chr(11)||chr(12)||chr(13)||"
                "chr(28)||chr(29)||chr(30)||chr(31)) COLLATE \"C\")"
            )
            wanted = keys | {(uid, '') for uid, _ in keys}
            join = f"""
                JOIN jsonb_to_recordset(?::jsonb) AS k(owner_id integer, destination_key text)
                  ON k.owner_id=r.created_by AND k.destination_key =
                     CASE WHEN octet_length(r.{column})=length(r.{column})
                          THEN {normalized} ELSE '' END"""
            args.insert(0, json.dumps([dict(owner_id=u, destination_key=d) for u,d in wanted]))
        return db.execute(f"""SELECT r.created_by AS uid, r.{column} AS destination,
                     MAX(r.created_at) AS ts FROM {table} r {join}
                     WHERE r.created_at>=? AND r.created_at<? AND r.created_by IS NOT NULL
                     GROUP BY r.created_by,r.{column}""", args)

    if emails:
        collect(matched('email_records', 'recipient_email', emails), emails, last_mail,
                lambda value: (value or '').strip().lower())
    if phones:
        collect(matched('sms_attempts', 'phone', phones), phones, last_phone, _phone_digits_tail)
        dest = ("c.raw_json::jsonb->>'destnumber'" if db.db_type == 'postgres'
                else "json_extract(c.raw_json,'$.destnumber')")
        for cfg in routes:
            collect(db.execute(f"""SELECT c.account_id AS uid,{dest} AS destination,MAX(c.started_at) AS ts
                    FROM infinity_cdr c JOIN infinity_progress p ON p.source=c.source AND p.country=c.country
                    JOIN users u ON u.id=c.account_id AND u.team_creator_id=c.team_id
                    WHERE c.source=? AND c.country=? AND c.binding='matched'
                    AND TRIM(COALESCE(c.account_name,''))<>'' AND TRIM(COALESCE(c.team_name,''))<>''
                    AND c.started_at>=p.first_start AND c.started_at<p.through_utc
                    AND c.started_at>=? AND c.started_at<? GROUP BY c.account_id,{dest}""",
                    (infinity_archive.source(cfg), cfg['country'], cutoff, until)),
                    phones, last_phone, _phone_digits_tail)
    return last_phone, last_mail


@app.route('/api/admin/work-quality', methods=['GET'])
@admin_required
def admin_work_quality():
    """Active members only. Window counts share the employee overview queries."""
    db = get_db()
    date_from, date_to = date_range_params()
    today = (datetime.utcnow() - timedelta(hours=4)).date().isoformat()
    date_from = date_from or today
    date_to = date_to or today
    if date_from > date_to:
        date_from, date_to = date_to, date_from

    stale_days = min(36500, max(1, request.args.get('stale_days', 7, type=int)))
    team_filter = request.args.get('team', '').strip()
    utc_now = datetime.utcnow()
    now = utc_now - timedelta(hours=4)
    now_s = now.strftime('%Y-%m-%d %H:%M:%S')
    stale_cut = (now - timedelta(days=stale_days)).strftime('%Y-%m-%d %H:%M:%S')
    lo, hi = ve_day_utc_bounds(date_from, date_to)
    routes = _real_infin8linx_rows()
    people, coverage, windows = access_policy.overview_data(
        db, None, None, lo, hi, lambda: routes, False, manager=True, counts_only=True)
    users = db.execute("""SELECT u.id,u.username,u.full_name,u.role,u.team_creator_id,u.extnumber
        FROM users u JOIN users t ON t.id=u.team_creator_id
        WHERE u.role='team_member' AND u.is_active=1 AND u.deleted_at IS NULL
        AND t.role='team_admin' AND t.is_active=1 AND t.deleted_at IS NULL ORDER BY u.id""").fetchall()
    bindings = business_policy.voice_bindings(db)
    users = [dict(dict(u), voice_country=(bindings.get(u['id']) or (None,''))[1])
             for u in users if u['id'] in people]
    gaps = _quality_voice_gaps(db, users, windows, lo, hi)
    leaders = db.execute("""SELECT id,username,full_name FROM users WHERE role='team_admin'
                         AND is_active=1 AND deleted_at IS NULL ORDER BY id""").fetchall()
    contacts = db.execute("""
        SELECT id, name, phone, email, created_by, next_follow_up_at, follow_up_note
        FROM contacts ORDER BY id
    """).fetchall()
    crows = []
    for c in contacts:
        if c['created_by'] not in people:
            continue
        cd = dict(c)
        v = cd.get('next_follow_up_at')
        if isinstance(v, datetime):
            cd['next_follow_up_at'] = v.strftime('%Y-%m-%d %H:%M:%S')
        elif isinstance(v, str) and '.' in v and len(v.split('.', 1)[0]) == 19:
            cd['next_follow_up_at'] = v.split('.', 1)[0]
        cd['_key'] = _phone_digits_tail(cd.get('phone'))
        cd['_email'] = (cd.get('email') or '').strip().lower()
        crows.append(cd)

    owner_contacts = {}
    for cd in crows:
        owner_contacts.setdefault(cd['created_by'], []).append(cd)

    phone_touch, mail_touch = _quality_touches(db, routes, crows, utc_now)
    accounts = []
    for u in users:
        uid = u['id']
        mcs = owner_contacts.get(uid, [])
        promised_done = overdue = upcoming = no_promise = stale = touched_recent = 0
        overdue_days_max = 0
        overdue_list = []
        last_touch_overall = ''
        for cd in mcs:
            lt = max(phone_touch.get((uid, cd['_key']), ''), mail_touch.get((uid, cd['_email']), ''))
            if lt and lt > last_touch_overall:
                last_touch_overall = lt
            promise = cd.get('next_follow_up_at') or ''
            if not promise:
                no_promise += 1
                bucket = 'no_promise'
            elif promise > now_s:
                upcoming += 1
                bucket = 'upcoming'
            elif lt and lt >= promise:
                promised_done += 1
                bucket = 'done'
            else:
                overdue += 1
                bucket = 'overdue'
                try:
                    d = (now - datetime.strptime(promise, '%Y-%m-%d %H:%M:%S')).days
                    overdue_days_max = max(overdue_days_max, d)
                except ValueError:
                    d = 0
                if len(overdue_list) < 50:
                    overdue_list.append({
                        'contact_id': cd['id'], 'name': cd['name'], 'phone': cd['phone'],
                        'promised_at': promise, 'overdue_days': d,
                        'note': cd.get('follow_up_note') or '',
                    })
            # stale: no touch in stale window
            if not lt or lt < stale_cut:
                stale += 1
            else:
                touched_recent += 1

        total_contacts = len(mcs)
        promised_total = promised_done + overdue + upcoming
        overdue_rate = round(overdue / promised_total, 4) if promised_total else 0.0
        stale_rate = round(stale / total_contacts, 4) if total_contacts else 0.0
        metrics = people[uid]
        n_sms, n_voice, n_mail = metrics['sms'], metrics['calls'], metrics['mail']
        actions_total = n_sms + n_voice + n_mail
        pending = actions_total == 0 and bool(gaps[uid])
        inactive = actions_total == 0 and not pending

        # ---- risk grading ----
        if pending:
            risk = 'pending'
        elif inactive or overdue_rate >= 0.3 or (total_contacts > 0 and stale_rate >= 0.5):
            risk = 'red'
        elif overdue > 0 or stale > 0 or upcoming == 0 and total_contacts > 0:
            risk = 'yellow'
        else:
            risk = 'green'

        accounts.append({
            'user_id': uid, 'username': u['username'], 'full_name': u['full_name'],
            'role': u['role'], 'team_id': u['team_creator_id'],
            'pending': pending, 'coverage_gaps': gaps[uid],
            'total_contacts': total_contacts,
            'promised': promised_total, 'promised_done': promised_done,
            'overdue': overdue, 'upcoming': upcoming, 'no_promise': no_promise,
            'overdue_rate': overdue_rate, 'overdue_days_max': overdue_days_max,
            'stale_contacts': stale, 'touched_recent': touched_recent, 'stale_rate': stale_rate,
            'sms_actions': n_sms, 'voice_actions': n_voice,
            'mail_actions': n_mail, 'actions_total': actions_total, 'inactive': inactive,
            'last_touch': last_touch_overall,
            'risk': risk, 'overdue_list': overdue_list,
        })

    id_to_user = {u['id']: u for u in leaders}
    team_choices = []
    for tid in sorted(id_to_user):
        owner = id_to_user.get(tid)
        team_choices.append(dict(team_id=tid, team_name=(owner['full_name'] or owner['username']) if owner else f'Equipo {tid}'))
    if team_filter:
        try:
            tf_id = int(team_filter)
        except ValueError:
            tf_id = -1
        accounts = [a for a in accounts if a['team_id'] == tf_id]

    # ---- team rollup ----
    team_ids = sorted({a['team_id'] for a in accounts})
    teams = []
    for tid in team_ids:
        members = [a for a in accounts if a['team_id'] == tid]
        tu = id_to_user.get(tid)
        total_prom = sum(a['promised'] for a in members)
        total_overdue = sum(a['overdue'] for a in members)
        total_c = sum(a['total_contacts'] for a in members)
        total_stale = sum(a['stale_contacts'] for a in members)
        if any(a['risk'] == 'red' for a in members):
            trisk = 'red'
        elif any(a['pending'] for a in members):
            trisk = 'pending'
        elif any(a['risk'] == 'yellow' for a in members):
            trisk = 'yellow'
        else:
            trisk = 'green'
        teams.append({
            'team_id': tid,
            'team_name': ((tu['full_name'] or tu['username']) if tu else ('Equipo %s' % tid)),
            'accounts': len(members),
            'total_contacts': total_c,
            'promised': total_prom, 'overdue': total_overdue,
            'overdue_rate': round(total_overdue / total_prom, 4) if total_prom else 0.0,
            'stale_contacts': total_stale,
            'stale_rate': round(total_stale / total_c, 4) if total_c else 0.0,
            'actions_total': sum(a['actions_total'] for a in members),
            'risk': trisk,
        })
    teams.sort(key=lambda t: (t['risk'] != 'red', -t['overdue']))

    # ---- summary ----
    tot_prom = sum(a['promised'] for a in accounts)
    tot_overdue = sum(a['overdue'] for a in accounts)
    tot_c = sum(a['total_contacts'] for a in accounts)
    tot_stale = sum(a['stale_contacts'] for a in accounts)
    summary = {
        'accounts': len(accounts),
        'red': sum(1 for a in accounts if a['risk'] == 'red'),
        'yellow': sum(1 for a in accounts if a['risk'] == 'yellow'),
        'green': sum(1 for a in accounts if a['risk'] == 'green'),
        'pending': sum(a['pending'] for a in accounts),
        'inactive': sum(1 for a in accounts if a['inactive']),
        'total_contacts': tot_c,
        'promised': tot_prom, 'overdue': tot_overdue,
        'overdue_rate': round(tot_overdue / tot_prom, 4) if tot_prom else 0.0,
        'stale_contacts': tot_stale,
        'stale_rate': round(tot_stale / tot_c, 4) if tot_c else 0.0,
        'actions_total': sum(a['actions_total'] for a in accounts),
    }

    accounts.sort(key=lambda a: (a['risk'] != 'red', -a['overdue'], -a['stale_contacts']))

    return jsonify({
        'coverage': coverage, 'windows': windows,
        'team_choices': team_choices, 'teams': teams, 'accounts': accounts, 'summary': summary,
        'date_from': date_from, 'date_to': date_to, 'stale_days': stale_days,
    })


@app.route('/api/admin/export-teams', methods=['GET'])
@login_required
def export_teams_stats():
    """Exporta la estadistica por equipos a Excel (solo administrador)."""
    if session.get('role') != 'admin':
        return jsonify({'error': 'No autorizado'}), 403

    db = get_db()
    date_from, date_to = date_range_params()
    is_pg = db.db_type == 'postgres'

    date_filter_r = ''
    date_params = []
    _er_day = tz_date_expr('r.created_at', -4)
    if date_from:
        date_filter_r += f" AND {_er_day} >= date(?)"
        date_params.append(date_from)
    if date_to:
        date_filter_r += f" AND {_er_day} <= date(?)"
        date_params.append(date_to)

    price_for = _make_sms_price_resolver(db)
    if not OPENPYXL_AVAILABLE:
        return jsonify({'error': 'openpyxl no esta instalado en el servidor'}), 500

    # Desglose por equipo (team_admin groups + admin as its own unit).
    team_rows = db.execute(f"""
        SELECT
            u.id as unit_id,
            u.username as unit_username,
            u.full_name as unit_name,
            u.role as unit_role,
            COUNT(DISTINCT CASE WHEN m.deleted_at IS NULL THEN m.id END) as member_count,
            COALESCE(SUM(CASE WHEN r.status IN ('sent','delivered') THEN 1 ELSE 0 END), 0) as sent,
            COALESCE(SUM(CASE WHEN r.status='failed' THEN 1 ELSE 0 END), 0) as failed,
            COALESCE(COUNT(r.id), 0) as total
        FROM users u
        JOIN users m ON (m.id=u.id OR (u.role='team_admin' AND m.team_creator_id=u.id))
        LEFT JOIN sms_attempts r ON r.created_by=m.id {date_filter_r}
        WHERE u.role IN ('team_admin','admin')
        GROUP BY u.id
        ORDER BY total DESC
    """, date_params).fetchall()

    wb = Workbook()
    ws = wb.active
    ws.title = "Equipos"

    headers = [
        "Equipo", "Administrador", "Miembros", "Total SMS",
        "SMS facturados (segmentos)", "Enviados", "Fallidos", "Costo", "Hoy", "Exito %",
        "Costo enviados", "Costo fallidos", "Precio promedio",
        "Correos enviados", "Costo correos", "Precio medio correo"
    ]
    ws.append(headers)
    header_fill = PatternFill(start_color="2563EB", end_color="2563EB", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    for col in range(1, len(headers) + 1):
        c = ws.cell(row=1, column=col)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center")

    mail_baseline = _mail_baseline(db)
    for tr in team_rows:
        team_total = tr['total'] or 0
        team_sent = tr['sent'] or 0
        team_failed = tr['failed'] or 0
        team_rate = round((team_sent / team_total * 100), 1) if team_total > 0 else 0
        unit_id = tr['unit_id']
        unit_ids = [r['id'] for r in db.execute(
            "SELECT id FROM users WHERE id = ? UNION SELECT id FROM users WHERE team_creator_id = ?",
            (unit_id, unit_id)
        ).fetchall()]
        segments = sms_segment_breakdown_grouped(
            unit_ids, date_filter_r.replace('r.created_at', 'created_at'), date_params, db=db)
        _seg_total = sum(r['total'] for r in segments.values())
        amounts = [sms_billing.amounts(r, price_for(uid)) for uid, r in segments.items()]
        seg_cost = round(sum(round(r['total'], 2) for r in amounts), 2)
        seg_sent_cost = round(sum(r['sent'] for r in amounts), 2)
        seg_failed_cost = round(sum(r['failed'] for r in amounts), 2)
        unit_price = sms_billing.unit(sum(r['total'] for r in amounts), _seg_total, 0)
        ph = ','.join('?' * len(unit_ids))
        # Correos enviados (solo status='sent') y su costo (precio global).
        email_where_date = date_filter_r.replace('r.created_at', 'er.created_at')
        email_row = db.execute(
            f"SELECT COUNT(*) AS n, {_mail_amounts('er')} FROM email_records er "
            f"WHERE er.created_by IN ({ph}) AND er.status='sent' "
            f"{email_where_date}",
            unit_ids + date_params
        ).fetchone()
        team_email_sent = int(email_row['n'] or 0) if email_row else 0
        team_email_cost = _mail_micros(email_row, mail_baseline) / 1000000
        email_unit_price = round(team_email_cost / team_email_sent, 6) if team_email_sent else 0
        today_row = db.execute(f"""
            SELECT COUNT(*) as cnt FROM sms_attempts
            WHERE created_by IN (
                SELECT id FROM users WHERE id = ?
                UNION
                SELECT id FROM users WHERE team_creator_id = ?
            )
            AND {_today_range_sql('created_at', db)}
        """, (unit_id, unit_id)).fetchone()
        team_today = today_row['cnt'] if today_row else 0
        if tr['unit_role'] == 'admin':
            display_name = "Administrador"
            label = "Cuenta admin"
        else:
            display_name = tr['unit_name'] or tr['unit_username']
            label = tr['unit_username']
        ws.append([
            display_name, label, tr['member_count'], team_total,
            _seg_total, team_sent, team_failed, seg_cost,
            team_today, f"{team_rate}%",
            seg_sent_cost,
            seg_failed_cost, unit_price,
            team_email_sent, team_email_cost, email_unit_price
        ])

    widths = [22, 20, 12, 12, 12, 12, 12, 10, 10, 14, 14, 14, 14, 16, 14, 20]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    period = ""
    if date_from or date_to:
        period = f"_{date_from or 'inicio'}_{date_to or 'fin'}"
    filename = f"estadisticas_equipos{period}_{(datetime.utcnow() - timedelta(hours=4)).strftime('%Y%m%d')}.xlsx"
    return send_file(
        output,
        as_attachment=True,
        download_name=filename,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )

@app.route('/api/admin/team-daily-stats', methods=['GET'])
@login_required
def get_team_daily_stats():
    """Daily SMS statistics for the selected VE window, defaulting to 30 days."""
    from datetime import datetime, timedelta
    db = get_db()
    user_id, role = g.user['id'], g.user['role']

    if role == 'admin':
        date_filter = ""
        params = ()
    else:
        member_ids = _scope_user_ids(user_id, role)
        if member_ids:
            placeholders = ','.join('?' * len(member_ids))
            date_filter = f" AND created_by IN ({placeholders})"
            params = tuple(member_ids)
        else:
            # inbox admin-all already handled above; safe fallback to own
            date_filter = " AND created_by = ?"
            params = (user_id,)

    # No parameters retains the legacy rolling view. Explicit blanks request all dates.
    date_from, date_to = date_range_params()
    today = (datetime.utcnow() - timedelta(hours=4)).date()
    if 'date_from' not in request.args and 'date_to' not in request.args:
        date_from, date_to = (today - timedelta(days=29)).isoformat(), today.isoformat()
    window, bounds = _date_range_sql('created_at', date_from, date_to)
    _u_day = tz_date_expr('created_at', -4)
    rows = db.execute(f"""
        SELECT
            {_u_day} as day,
            COUNT(*) as total,
            SUM(CASE WHEN status IN ('sent','delivered') THEN 1 ELSE 0 END) as sent,
            SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) as failed
        FROM sms_attempts
        WHERE 1=1 {window} {date_filter}
        GROUP BY {_u_day}
        ORDER BY day ASC
    """, bounds + list(params)).fetchall()

    # Fill in missing days with zeros
    # PG returns `day` as a date object while SQLite returns a str; the lookup
    # keys below are always 'YYYY-MM-DD' strings, so normalize the dict key via
    # str() to keep both backends identical (PG: date -> 'YYYY-MM-DD'; SQLite:
    # str of str is idempotent).
    stats = {}
    for row in rows:
        stats[str(row['day'])] = {'total': row['total'], 'sent': row['sent'], 'failed': row['failed']}

    _now_ve = today.isoformat()
    days = sorted(stats)
    first = datetime.fromisoformat(date_from or (days[0] if days else date_to or _now_ve)).date()
    last = datetime.fromisoformat(date_to or max(_now_ve, first.isoformat())).date()
    if 0 <= (last-first).days <= 3660:
        days = [(first + timedelta(days=i)).isoformat() for i in range((last-first).days + 1)]
    result = []
    for day in days:
        result.append({
            'day': day,
            'total': stats.get(day, {}).get('total', 0),
            'sent': stats.get(day, {}).get('sent', 0),
            'failed': stats.get(day, {}).get('failed', 0)
        })

    # Compute summary totals
    total_all = sum(r['total'] for r in result)
    sent_all = sum(r['sent'] for r in result)
    today_str = _now_ve
    today_all = stats.get(today_str, {}).get('total', 0)

    return jsonify({'daily_stats': result, 'total': total_all, 'today': today_all, 'sent': sent_all})

# ==================== Estadisticas por Equipo (Admin) ====================

@app.route('/api/admin/team-stats', methods=['GET'])
@login_required
def get_team_stats():
    """Get aggregated SMS statistics grouped by team (for system admin only)"""
    if session['role'] != 'admin':
        return jsonify({'error': 'Acceso denegado'}), 403

    from datetime import datetime, timedelta
    db = get_db()

    # Get all team admins with their team info
    team_admins = db.execute("""
        SELECT u.id, u.username, u.full_name, u.is_active, u.created_at, u.deleted_at,
               (SELECT COUNT(*) FROM users WHERE team_creator_id = u.id AND deleted_at IS NULL) as member_count
        FROM users u
        WHERE u.role = 'team_admin'
        ORDER BY u.username ASC
    """).fetchall()

    teams = []
    for ta in team_admins:
        ta_id = ta['id']
        # Get member IDs (team admin + their members)
        member_ids = [u['id'] for u in db.execute(
            "SELECT id FROM users WHERE team_creator_id = ? UNION SELECT ? as id",
            (ta_id, ta_id)
        ).fetchall()]
        placeholders = ','.join('?' * len(member_ids))

        # Total SMS stats for this team
        total_row = db.execute(f"""
            SELECT
                COUNT(*) as total,
                SUM(CASE WHEN status IN ('sent','delivered') THEN 1 ELSE 0 END) as sent,
                SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) as failed,
                SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) as pending
            FROM sms_attempts
            WHERE created_by IN ({placeholders})
        """, member_ids).fetchone()

        # Today's SMS count (Venezuela local day)
        today_row = db.execute(f"""
            SELECT COUNT(*) as cnt
            FROM sms_attempts
            WHERE created_by IN ({placeholders})
              AND {tz_date_expr('created_at', -4)} = ?
        """, member_ids + [(datetime.utcnow() - timedelta(hours=4)).strftime('%Y-%m-%d')]).fetchone()

        # Last 30 days daily breakdown for chart (Venezuela local day)
        daily_rows = db.execute(f"""
            SELECT
                {tz_date_expr('created_at', -4)} as day,
                COUNT(*) as total,
                SUM(CASE WHEN status IN ('sent','delivered') THEN 1 ELSE 0 END) as sent
            FROM sms_attempts
            WHERE created_by IN ({placeholders})
              AND {tz_date_expr('created_at', -4)} >= ?
            GROUP BY {tz_date_expr('created_at', -4)}
            ORDER BY day ASC
        """, member_ids + [(datetime.utcnow() - timedelta(hours=4) - timedelta(days=29)).strftime('%Y-%m-%d')]).fetchall()

        daily_stats = {}
        for dr in daily_rows:
            # Normalize key to 'YYYY-MM-DD' str (PG returns date objects).
            daily_stats[str(dr['day'])] = {'total': dr['total'], 'sent': dr['sent']}

        _base_ve = datetime.utcnow() - timedelta(hours=4)
        chart_data = []
        for i in range(29, -1, -1):
            day = (_base_ve - timedelta(days=i)).strftime('%Y-%m-%d')
            chart_data.append({
                'day': day,
                'total': daily_stats.get(day, {}).get('total', 0),
                'sent': daily_stats.get(day, {}).get('sent', 0)
            })

        total_sms = total_row['total'] if total_row and total_row['total'] else 0
        sent_sms = total_row['sent'] if total_row and total_row['sent'] else 0
        success_rate = round(sent_sms / total_sms * 100, 1) if total_sms > 0 else 0

        teams.append({
            'team_admin_id': ta_id,
            'team_name': ta['full_name'] or ta['username'],
            'username': ta['username'],
            'is_active': ta['is_active'],
            'member_count': ta['member_count'],
            'daily_limit': business_policy.load(db, ta_id).get('sms_cap', 0),
            'total_sms': total_sms,
            'sent_sms': sent_sms,
            'failed_sms': total_row['failed'] if total_row and total_row['failed'] else 0,
            'pending_sms': total_row['pending'] if total_row and total_row['pending'] else 0,
            'today_sms': today_row['cnt'] if today_row else 0,
            'success_rate': success_rate,
            'daily_chart': chart_data
        })

    # Grand totals
    grand_total = sum(t['total_sms'] for t in teams)
    grand_sent = sum(t['sent_sms'] for t in teams)
    grand_today = sum(t['today_sms'] for t in teams)
    grand_members = sum(t['member_count'] for t in teams) + sum(t['deleted_at'] is None for t in team_admins)

    return jsonify({
        'teams': teams,
        'summary': {
            'total_teams': len(teams),
            'total_members': grand_members,
            'total_sms': grand_total,
            'today_sms': grand_today,
            'sent_sms': grand_sent,
            'success_rate': round(grand_sent / grand_total * 100, 1) if grand_total > 0 else 0
        }
    })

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
        "SELECT id, username, full_name, role, team_creator_id, country FROM users"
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

# ============================================================
# Daily auto-clear contacts (background thread)
# ============================================================
AUTO_CLEAR_LOCK_ID = 82347109
SMS_RETENTION_LOCK_ID = 82347111

# Contacts created by users with NO employee category are retained for this
# many days, then deleted by the daily job. (Finite category windows always
# win; a category with retention_days=0 still means "retain forever".)
UNCATEGORIZED_RETENTION_DAYS = 1

# Maximum rows a single CSV export returns (streamed). Protects memory/time on
# the ~700k-row table; apply a tighter date/search filter to narrow an export.
SMS_EXPORT_MAX_ROWS = int(os.environ.get('SMS_EXPORT_MAX_ROWS', '100000') or 100000)


def _export_filename(prefix):
    """Build a filesystem-safe, timestamped CSV filename: prefix_YYYYMMDD_HHMMSS.csv.
    Timestamp is Venezuela local time (UTC-4) so exported file names match the
    VE business period the data represents."""
    return f"{prefix}_{(datetime.utcnow() - timedelta(hours=4)).strftime('%Y%m%d_%H%M%S')}.csv"


def _parse_hhmm(value):
    if not value or not isinstance(value, str):
        return None
    m = re.match(r'^(\d{1,2}):(\d{2})$', value.strip())
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if 0 <= h <= 23 and 0 <= mi <= 59:
        return h, mi
    return None


def _setting_get(key, default=''):
    db = get_db()
    cur = db.execute("SELECT value FROM system_settings WHERE key=?", (key,))
    row = cur.fetchone()
    if not row:
        return default
    return row['value'] if isinstance(row, dict) else row[0]


def _setting_set(key, value, commit=True):
    db = get_db()
    if get_db_type() == 'postgres':
        db.execute(
            """
            INSERT INTO system_settings (key, value, updated_at)
            VALUES (?, ?, NOW())
            ON CONFLICT (key) DO UPDATE
            SET value=EXCLUDED.value, updated_at=NOW()
            """,
            (key, str(value)),
        )
    else:
        db.execute(
            """
            INSERT INTO system_settings (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE
            SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
            """,
            (key, str(value)),
        )
    # P1-04: allow the caller to defer the commit and group several writes
    # (e.g. auto-clear DELETE + success-date) into ONE atomic transaction.
    if commit:
        db.commit()


def get_auto_clear_config():
    return {
        'enabled': str(_setting_get('auto_clear_enabled', 'true')).lower() in ('1', 'true', 'yes', 'on'),
        'time': _setting_get('auto_clear_time', '03:00'),
        'last_run_at': _setting_get('auto_clear_last_run_at', ''),
        'last_run_count': int(_setting_get('auto_clear_last_run_count', '0') or 0),
        'last_run_status': _setting_get('auto_clear_last_run_status', ''),
    }


def set_auto_clear_config(enabled=None, time_str=None):
    if time_str is not None:
        parsed = _parse_hhmm(time_str)
        if parsed is None:
            raise ValueError('Hora invalida, use HH:MM')
        _setting_set('auto_clear_time', f'{parsed[0]:02d}:{parsed[1]:02d}')
    if enabled is not None:
        _setting_set('auto_clear_enabled', 'true' if enabled else 'false')


def run_auto_clear_contacts(triggered_by='scheduler'):
    """Delete contacts older than the retention window of the owning user.

    - User with a category whose retention_days > 0: delete after those days.
    - User with NO category (category_id NULL): delete after
      UNCATEGORIZED_RETENTION_DAYS (1 day).
    - Category with retention_days = 0: retain forever.
    - Contacts without a creator (created_by NULL) are retained.
    Groups are NEVER deleted. SMS/voice records are always retained."""
    db = get_db()
    lock_acquired = False
    try:
        if get_db_type() == 'postgres':
            cur = db.execute("SELECT pg_try_advisory_lock(?) AS got", (AUTO_CLEAR_LOCK_ID,))
            row = cur.fetchone()
            got = row['got'] if isinstance(row, dict) else row[0]
            lock_acquired = bool(got)
        else:
            db.execute("CREATE TABLE IF NOT EXISTS maintenance_locks (lock_name TEXT PRIMARY KEY, locked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            db.execute("DELETE FROM maintenance_locks WHERE lock_name='auto_clear_contacts' AND locked_at < datetime('now', '-1 day')")
            try:
                db.execute("INSERT INTO maintenance_locks(lock_name) VALUES('auto_clear_contacts')")
                db.commit()
                lock_acquired = True
            except Exception:
                lock_acquired = False

        if not lock_acquired:
            return {'status': 'locked', 'deleted': 0,
                    'details': 'Ya se esta ejecutando una limpieza'}

        # ---- Persistencia del ultimo exito (P1): reinicio / multi-worker ----
        # El loop de scheduler comprueba aqui, ya TRAS adquirir el lock de la
        # DB, si el dia calendario de Venezuela ya se completo con exito. Asi,
        # al reiniciar la app (o con varios workers Gunicorn) dentro del mismo
        # dia, la limpieza NO se repite: el estado vive en system_settings, no
        # solo en memoria. Los disparos manuales (admin) siempre se ejecutan.
        is_manual = str(triggered_by or '').startswith('admin')
        ve_today = (datetime.utcnow() - timedelta(hours=4)).date().isoformat()
        if not is_manual:
            last_done = _setting_get('auto_clear_last_success_ve_date', '')
            if last_done == ve_today:
                return {'status': 'already_done', 'deleted': 0,
                        'details': 'Ya se ejecuto hoy (fecha persistida); se omite'}

        is_pg = get_db_type() == 'postgres'
        uncat_days = str(UNCATEGORIZED_RETENTION_DAYS)
        if is_pg:
            # COUNT: a LEFT JOIN lets us express both retention rules clearly.
            count_cur = db.execute(
                """
                SELECT COUNT(*) AS c FROM contacts ct
                LEFT JOIN users u ON u.id = ct.created_by
                LEFT JOIN user_categories cat ON cat.id = u.category_id
                WHERE
                    (cat.retention_days IS NOT NULL AND cat.retention_days > 0
                        AND ct.created_at < NOW() - (cat.retention_days::text || ' days')::interval)
                 OR (u.category_id IS NULL AND ct.created_by IS NOT NULL
                        AND ct.created_at < NOW() - (? || ' days')::interval)
                """,
                (uncat_days,)
            )
            count_row = count_cur.fetchone()
            count = int((count_row['c'] if isinstance(count_row, dict) else count_row[0]) if count_row else 0)
            # DELETE (uncategorised owners, 1-day window)
            db.execute(
                """
                DELETE FROM contacts ct
                WHERE EXISTS (
                    SELECT 1 FROM users u
                    WHERE u.id = ct.created_by AND u.category_id IS NULL
                ) AND ct.created_at < NOW() - (? || ' days')::interval
                """,
                (uncat_days,)
            )
            # DELETE (categorised owners with a finite retention window)
            db.execute(
                """
                DELETE FROM contacts ct
                WHERE EXISTS (
                    SELECT 1 FROM users u
                    JOIN user_categories cat ON u.category_id = cat.id
                    WHERE u.id = ct.created_by
                      AND cat.retention_days > 0
                      AND ct.created_at < NOW() - (cat.retention_days::text || ' days')::interval
                )
                """
            )
        else:
            # SQLite (no alias on the DELETE target table; use id IN subquery).
            count_cur = db.execute(
                f"""
                SELECT COUNT(*) AS c FROM contacts ct
                LEFT JOIN users u ON u.id = ct.created_by
                LEFT JOIN user_categories cat ON cat.id = u.category_id
                WHERE
                    (cat.retention_days IS NOT NULL AND cat.retention_days > 0
                        AND ct.created_at < datetime('now', '-' || cat.retention_days || ' days'))
                 OR (u.category_id IS NULL AND ct.created_by IS NOT NULL
                        AND ct.created_at < datetime('now', '-{UNCATEGORIZED_RETENTION_DAYS} days'))
                """
            )
            count_row = count_cur.fetchone()
            count = int((count_row['c'] if isinstance(count_row, dict) else count_row[0]) if count_row else 0)
            db.execute(
                f"""
                DELETE FROM contacts
                WHERE id IN (
                    SELECT ct.id FROM contacts ct
                    LEFT JOIN users u ON u.id = ct.created_by
                    LEFT JOIN user_categories cat ON cat.id = u.category_id
                    WHERE
                        (cat.retention_days IS NOT NULL AND cat.retention_days > 0
                            AND ct.created_at < datetime('now', '-' || cat.retention_days || ' days'))
                     OR (u.category_id IS NULL AND ct.created_by IS NOT NULL
                            AND ct.created_at < datetime('now', '-{UNCATEGORIZED_RETENTION_DAYS} days'))
                )
                """
            )
        # P1-04: commit DELETE + all settings atomically in ONE transaction so
        # a crash between the delete and the success-date persist cannot cause
        # a repeated cleanup after restart (previously: DELETE committed here,
        # then each _setting_set committed again — a gap in between).
        now = datetime.utcnow().isoformat()
        _setting_set('auto_clear_last_run_at', now, commit=False)
        _setting_set('auto_clear_last_run_count', str(count), commit=False)
        _setting_set('auto_clear_last_run_status', 'ok', commit=False)
        # Solo los disparos automaticos bloquean la re-ejecucion del mismo dia
        # calendario VE (los manuales quedan registrados aparte y no bloquean).
        if not is_manual:
            _setting_set('auto_clear_last_success_ve_date', ve_today, commit=False)
        db.commit()

        details = f"Contactos expirados eliminados segun retencion por categoria: {count}; grupos conservados; disparado por: {triggered_by}"
        log_send('auto_clear_contacts', details, 'ok')
        app.logger.warning('auto_clear_contacts completed: %s', details)
        return {'status': 'success', 'deleted': count, 'details': details}
    except Exception as exc:
        db.rollback()
        try:
            _setting_set('auto_clear_last_run_status', f'error: {str(exc)[:200]}')
            log_send('auto_clear_contacts', f'Error: {str(exc)[:400]}', 'error')
        except Exception:
            pass
        app.logger.exception('auto_clear_contacts failed')
        raise
    finally:
        try:
            if get_db_type() == 'postgres' and lock_acquired:
                db.execute("SELECT pg_advisory_unlock(?)", (AUTO_CLEAR_LOCK_ID,))
                db.commit()
            elif lock_acquired:
                db.execute("DELETE FROM maintenance_locks WHERE lock_name='auto_clear_contacts'")
                db.commit()
        except Exception:
            pass


# P1-04: in-process cache of the last successfully cleaned Venezuela calendar
# day. Every gunicorn worker runs its own scheduler loop; after a successful
# run this worker skips the DB round-trip for the rest of the day (the
# persisted auto_clear_last_success_ve_date remains the cross-process/restart
# authority — it is re-checked inside run_auto_clear_contacts after taking the
# lock).
_AUTO_CLEAR_DONE_VE = None


def _auto_clear_loop():
    global _AUTO_CLEAR_DONE_VE
    app.logger.info('[auto-clear] background loop started')
    time.sleep(15)
    while True:
        try:
            with app.app_context():
                cfg = get_auto_clear_config()
                # Schedule tasks fire on Venezuela business time (UTC-4);
                # never on server-local time, which drifts by deployment region.
                now = datetime.utcnow() - timedelta(hours=4)
                if cfg['enabled']:
                    h, m = _parse_hhmm(cfg['time']) or (3, 0)
                    today = now.date().isoformat()
                    # Dont fire twice the same VE calendar day even when the
                    # process restarted / another worker already ran it: the
                    # guard lives in run_auto_clear_contacts (persisted date).
                    if (now.hour > h or (now.hour == h and now.minute >= m)) \
                            and today != _AUTO_CLEAR_DONE_VE:
                        try:
                            result = run_auto_clear_contacts(triggered_by='scheduler')
                            # P1-04: only mark the VE day as DONE when the run
                            # actually succeeded (or was already persisted by
                            # another worker). A 'locked' skip or a 'failed'
                            # exception must leave the cache empty so another
                            # worker / later tick retries.
                            status = result.get('status') if isinstance(result, dict) else ''
                            if status in ('success', 'already_done'):
                                _AUTO_CLEAR_DONE_VE = today
                            elif status == 'locked':
                                app.logger.info('[auto-clear] skipped: lock held by another worker; will retry')
                            else:
                                app.logger.warning('[auto-clear] run returned unexpected status %r', status)
                        except Exception as exc:
                            app.logger.warning('[auto-clear] run failed: %s (DONE not marked)', exc)
        except Exception as exc:
            app.logger.warning('[auto-clear] loop error: %s', exc)
        time.sleep(30)


# ============================================================
# SMS records retention (optional, opt-in via SMS_RETENTION_DAYS)
# ============================================================
def run_sms_retention(triggered_by='scheduler'):
    """Delete sms_records older than SMS_RETENTION_DAYS (opt-in).

    This is DISABLED by default so old data is never removed unexpectedly.
    Set env SMS_RETENTION_DAYS=N (N>0) to keep only the last N days of
    sms_records and delete the rest. Voice/email records are untouched.
    A cross-worker lock guarantees a single gunicorn worker cleans.
    """
    db = get_db()
    days = int(os.environ.get('SMS_RETENTION_DAYS', '0') or 0)
    if days <= 0:
        return {'deleted': 0, 'retention_days': 0, 'enabled': False}
    lock_acquired = False
    try:
        if get_db_type() == 'postgres':
            cur = db.execute("SELECT pg_try_advisory_lock(?) AS got", (SMS_RETENTION_LOCK_ID,))
            row = cur.fetchone()
            got = row['got'] if isinstance(row, dict) else row[0]
            lock_acquired = bool(got)
        else:
            db.execute("CREATE TABLE IF NOT EXISTS maintenance_locks (lock_name TEXT PRIMARY KEY, locked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            db.execute("DELETE FROM maintenance_locks WHERE lock_name='sms_retention' AND locked_at < datetime('now', '-1 day')")
            try:
                db.execute("INSERT INTO maintenance_locks(lock_name) VALUES('sms_retention')")
                db.commit()
                lock_acquired = True
            except Exception:
                lock_acquired = False
        if not lock_acquired:
            app.logger.info('[sms-retention] skipped: another worker holds the lock')
            return {'deleted': 0, 'retention_days': days, 'enabled': True, 'skipped': True}
        cutoff = datetime.utcnow() - timedelta(days=days)
        deleted = db.execute(
            "DELETE FROM sms_records WHERE COALESCE(quota_reserved_at,created_at) < ?",
            (cutoff,)
        ).rowcount
        db.commit()
        app.logger.info('[sms-retention] deleted %s rows older than %s days (%s)', deleted, days, triggered_by)
        return {'deleted': deleted, 'retention_days': days, 'enabled': True}
    except Exception as exc:
        db.rollback()
        app.logger.warning('[sms-retention] run failed: %s', exc)
        return {'deleted': 0, 'retention_days': days, 'enabled': True, 'error': str(exc)}
    finally:
        if lock_acquired and get_db_type() == 'postgres':
            try:
                db.execute("SELECT pg_advisory_unlock(?)", (SMS_RETENTION_LOCK_ID,))
                db.commit()
            except Exception:
                pass


def sms_retention_loop():
    """Background worker: delete old sms_records every 6 hours when enabled."""
    app.logger.info('[sms-retention] background loop started')
    time.sleep(30)
    while True:
        try:
            with app.app_context():
                days = int(os.environ.get('SMS_RETENTION_DAYS', '0') or 0)
                if days > 0:
                    run_sms_retention('scheduler')
        except Exception as exc:
            app.logger.warning('[sms-retention] loop error: %s', exc)
        time.sleep(21600)  # every 6 hours


@app.route('/api/config/auto-clear', methods=['GET'])
@login_required
@admin_required
def api_auto_clear_config():
    return jsonify(get_auto_clear_config())


@app.route('/api/config/auto-clear', methods=['PUT'])
@login_required
@admin_required
def api_auto_clear_update():
    data = request.get_json() or {}
    enabled = data.get('enabled')
    time_str = data.get('time')
    if enabled is None and time_str is None:
        return jsonify({'error': 'No hay cambios'}), 400
    try:
        set_auto_clear_config(enabled=enabled, time_str=time_str)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify(get_auto_clear_config())


@app.route('/api/config/auto-clear/run-now', methods=['POST'])
@login_required
@admin_required
def api_auto_clear_run_now():
    try:
        result = run_auto_clear_contacts(triggered_by=f'admin:{session.get("user_id")}')
        if isinstance(result, dict):
            status = result.get('status', '')
            if status == 'locked':
                return jsonify({'success': False, 'error': result.get('details', 'limpieza en curso')}), 409
            if status == 'success':
                return jsonify({'success': True, 'deleted': result.get('deleted', 0), 'status': status,
                                'details': result.get('details', '')})
            return jsonify({'success': True, 'deleted': result.get('deleted', 0), 'status': status,
                            'details': result.get('details', '')})
        # Backward compatibility for any direct tuple usage
        count, details = result
        return jsonify({'success': True, 'deleted': count, 'details': details})
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500


# ============================================================
# SMS delivery report (DR) reconciliation — background sync
# ============================================================

# How long after submission we keep polling /sms/state before giving up.
DR_POLL_WINDOW_HOURS = 72
# Per-channel default cap for a windowed sync pass (backfill caps via max_records).
DR_BATCH_LIMIT = 100
# Advisory lock id so only one Gunicorn worker runs a DR sync per tick.
DR_LOCK_ID = 82347110


def apply_delivery_reports(db, items, channel_id, requested):
    """Accept only unambiguous replies for the exact original dispatch scope."""
    replies = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        mid = _sms_mid(item.get('msgid'))
        if mid and mid in requested:
            replies[mid] = _sms_code(item.get('state')) if mid not in replies else None
    updates = []
    for mid,state in sorted(replies.items()):
        if state not in (0,1,2):
            continue
        status = ('sent','delivered','failed')[state]
        stamp = "delivered_at=datetime('now')," if state==1 else ''
        changed = db.execute(f"""UPDATE sms_records SET {stamp} status=?,dr_state=?,dr_checked_at=datetime('now')
            WHERE id=? AND api_config_id=? AND msgid=? AND status='sent'""",
            (status,state,requested[mid],channel_id,mid))
        if changed.rowcount:
            updates.append(dict(msgid=mid,state=state,state_name=SMS_DR_STATE_NAMES[state]))
    return updates


def _poll_sms_receipts(db, records, summary, manual=False):
    groups = {}
    for row in records:
        by_id = groups.setdefault(row['api_config_id'],{})
        mid = row['msgid']
        by_id[mid] = row['id'] if mid not in by_id else None
    updates = []
    for channel, ids in groups.items():
        cfg = get_sms_api_config(channel) if channel else None
        if not sms_audit.ready(cfg):
            summary['errors'].append('Sin canal original / 缺少原通道配置')
            continue
        mids = [mid for mid,rid in ids.items() if rid and mid and ',' not in mid]
        if len(mids)!=len(ids):
            summary['errors'].append('ID ambiguo / 消息 ID 存在歧义')
        for i in range(0,len(mids),100):
            chunk = mids[i:i+100]
            try:
                result = sms_api_query_status(chunk,cfg)
            except Exception:
                result = {}
            code = _sms_code(result.get('code')) if isinstance(result,dict) else -1
            if code!=0 or not isinstance(result.get('data'),list) or not result['data']:
                summary['errors'].append(SMS_STATUS_CODES.get(code,f'Error de consulta ({code})'))
                continue
            applied = apply_delivery_reports(db,result['data'],channel,{mid:ids[mid] for mid in chunk})
            db.commit()
            summary['checked'] += len(applied)
            summary['delivered'] += sum(u['state']==1 for u in applied)
            summary['failed'] += sum(u['state']==2 for u in applied)
            summary['channels'] += 1
            if manual:
                updates.extend(applied)
            else:
                time.sleep(0.4)
    return updates


def _sms_dr_sync_impl(triggered_by='scheduler', backfill=False, max_records=None):
    """Poll /sms/state for recently submitted, not-yet-final messages.

    Groups pending records by api_config_id (channel) so the right
    credentials are used. Best-effort; never raises to the caller.
    Returns a summary dict. Caller (run_sms_dr_sync) holds the cross-worker
    advisory lock so this body runs in a single Gunicorn worker per tick.

    backfill=True: ignore the 72h window and reconcile every record still in
    'sent' (old records never polled). max_records caps how many rows a single
    run processes so an admin can drain the backlog in bounded chunks.
    """
    db = get_db()
    summary = {'checked': 0, 'delivered': 0, 'failed': 0, 'channels': 0, 'backfill': bool(backfill), 'errors': []}
    try:
        _setting_set('sms_dr_last_sync', datetime.utcnow().isoformat(timespec='seconds'))
        db.commit()
    except Exception:
        pass
    try:
        limit = int(max_records or 0) or (DR_BATCH_LIMIT * 4)
        limit = max(1, min(limit, 100000))
        if backfill:
            rows = db.execute(
                """
                SELECT id, msgid, api_config_id FROM sms_records
                WHERE api_config_id IS NOT NULL AND status='sent' AND coalesce(msgid,'')<>''
                ORDER BY sent_at DESC LIMIT ?
                """,
                (limit,)
            ).fetchall()
        else:
            rows = db.execute(
                """
                SELECT id, msgid, api_config_id FROM sms_records
                WHERE api_config_id IS NOT NULL AND status='sent' AND coalesce(msgid,'')<>''
                  AND sent_at >= ?
                ORDER BY sent_at DESC LIMIT ?
                """,
                ((datetime.utcnow() - timedelta(hours=DR_POLL_WINDOW_HOURS)).strftime('%Y-%m-%d %H:%M:%S'),
                 limit)
            ).fetchall()
        if not rows:
            return summary
        summary['pending'] = len(rows)

        _poll_sms_receipts(db,rows,summary)
    except Exception as exc:
        summary['errors'].append(str(exc)[:160])
        app.logger.warning('[sms-dr] sync error: %s', exc)
    app.logger.info('SMS DR sync (%s): %s', triggered_by, summary)
    return summary


def run_sms_dr_sync(triggered_by='scheduler', backfill=False, max_records=None):
    """Acquire a cross-worker advisory lock, then run one DR sync pass.

    Guarantees only ONE Gunicorn worker polls the provider / updates rows per
    tick, which prevents the multi-worker deadlock on sms_records seen when
    several workers raced on the same tuples. On SQLite a maintenance_locks
    row is used instead. Skipping returns {'skipped': 'lock'}.
    """
    db = get_db()
    lock_acquired = False
    try:
        if get_db_type() == 'postgres':
            cur = db.execute("SELECT pg_try_advisory_lock(?) AS got", (DR_LOCK_ID,))
            row = cur.fetchone()
            got = row['got'] if isinstance(row, dict) else row[0]
            lock_acquired = bool(got)
        else:
            db.execute(
                "CREATE TABLE IF NOT EXISTS maintenance_locks "
                "(lock_name TEXT PRIMARY KEY, locked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
            )
            db.execute(
                "DELETE FROM maintenance_locks WHERE lock_name='sms_dr_sync' "
                "AND locked_at < datetime('now','-10 minutes')"
            )
            try:
                db.execute("INSERT INTO maintenance_locks(lock_name) VALUES('sms_dr_sync')")
                db.commit()
                lock_acquired = True
            except Exception:
                lock_acquired = False

        if not lock_acquired:
            return {'skipped': 'lock'}

        return _sms_dr_sync_impl(triggered_by, backfill=backfill, max_records=max_records)
    finally:
        if lock_acquired:
            try:
                if get_db_type() == 'postgres':
                    db.execute("SELECT pg_advisory_unlock(?)", (DR_LOCK_ID,))
                else:
                    db.execute("DELETE FROM maintenance_locks WHERE lock_name='sms_dr_sync'")
                db.commit()
            except Exception:
                pass


@app.route('/api/sms/dr-sync', methods=['POST'])
@login_required
@admin_required
def api_sms_dr_sync():
    """Admin: force a delivery-report reconciliation right now.

    body.backfill=true reconciles every lingering 'sent' record regardless of
    the 72h window (one-time historical backfill); body.max_records caps how
    many records a single run drains so the backlog can be cleared in chunks.
    """
    try:
        data = json_body()
        backfill = bool(data.get('backfill'))
        try:
            max_records = int(data.get('max_records') or 0)
        except (TypeError, ValueError):
            max_records = 0
        result = run_sms_dr_sync(
            triggered_by=f'admin:{session.get("user_id")}',
            backfill=backfill,
            max_records=max_records or None
        )
        invalidate_stats_cache()
        return jsonify(result)
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500


def recompute_billed_segments_batch(max_records=50000, last_id=0):
    """Re-rate historical sms_records.billed_segments under the CURRENT billing
    rule (Spanish 70-char class only when the text carries Spanish-specific
    glyphs; otherwise plain-Latin/English/Indonesian 160; CJK 70).

    Rows were already GSM-normalized at send time (accent/CJK folded to ASCII),
    so re-rating the stored content moves the old ASCII-Spanish text that the
    former keyword rule had billed at 70 into the 160 class — exactly the
    product decision to "make history follow the new rule".

    Keyset-paginated and idempotent: each call processes up to `max_records`
    rows with id > `last_id`, updates only rows whose stored segments change,
    and returns counters plus the next cursor. The admin endpoint/frontend loop
    drains the whole table in chunks so one HTTP request never blocks for long.
    """
    is_pg = get_db_type() == 'postgres'
    # Raw native cursor: bulk SELECT + executemany bypass the ? -> %s translation
    # and per-row overhead of the Flask wrapper. Placeholders are dialect-native.
    conn = get_db().conn
    conn.rollback()
    cur = conn.cursor()
    ph = '%s' if is_pg else '?'
    try:
        cur.execute(
            f"SELECT id, content, COALESCE(billed_segments,1) AS old_seg, billing_parts "
            f"FROM sms_records WHERE id > {ph} ORDER BY id ASC LIMIT {ph}",
            (last_id, int(max_records))
        )
        rows = cur.fetchall()
        scanned = len(rows)
        attempts = {}
        if rows:
            cur.execute(f"SELECT id,COUNT(*) FROM sms_attempts WHERE id > {ph} AND id <= {ph} "
                        "AND billed_segments>0 GROUP BY id", (last_id, rows[-1][0]))
            attempts = dict(cur.fetchall())
        changes = []
        changed = 0
        old_total = 0
        new_total = 0
        max_id = last_id
        for r in rows:
            rid, content, old_seg = r[0], r[1] or '', r[2] or 1
            new_seg = r[3] if r[3] is not None else sms_billing_segments(content)
            max_id = rid
            old_total += old_seg * attempts.get(rid, 0)
            new_total += new_seg * attempts.get(rid, 0)
            if int(new_seg) != int(old_seg):
                changes.append((new_seg, rid))
                changed += 1
        if changes:
            cur.executemany(
                "UPDATE sms_records SET billed_segments=COALESCE(billing_parts,%s) WHERE id=%s"
                if is_pg else
                "UPDATE sms_records SET billed_segments=COALESCE(billing_parts,?) WHERE id=?",
                changes
            )
        conn.commit()

        # Remaining rows strictly after the current cursor.
        cur.execute(f"SELECT COUNT(*) FROM sms_records WHERE id > {ph}", (max_id,))
        remaining = int(cur.fetchone()[0])
        cur.execute("SELECT COUNT(*) FROM sms_records")
        total_rows = int(cur.fetchone()[0])
        return {
            'scanned': scanned,
            'changed': changed,
            'old_segments_sum': old_total,
            'new_segments_sum': new_total,
            'segments_delta_in_batch': new_total - old_total,
            'next_last_id': max_id if rows else last_id,
            'remaining': remaining,
            'total_rows': total_rows,
            'done': remaining == 0,
        }
    finally:
        try:
            cur.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Automatic historical re-rating on startup (P1-4)
# ---------------------------------------------------------------------------
# The billing view now charges ONLY real submissions (-2 timeouts etc.). To
# make history follow the current rule without an admin clicking the manual
# endpoint, every worker boot drains the recompute loop once and records the
# rule version it applied. It is strictly idempotent (only rows whose segment
# count changes are updated), so a re-run changes nothing — amounts stay
# identical. PG workers serialize via an advisory lock; SQLite is single-
# process. Skipped entirely when the recorded version already matches.
BILLING_RULE_VERSION_KEY = 'sms_billing_rule_version'
BILLING_RULE_VERSION = 'v6-approved-latin-160-spanish-cjk-70'


def _auto_billing_recompute_once():
    """Run at startup: re-rate history under the current billing rule once.

    Uses system_settings[sms_billing_rule_version] as a fence so N restarts do
    not re-scan a large table every time. The recompute itself is idempotent —
    repeated execution leaves amounts unchanged (only changed rows are
    updated), which the acceptance criteria explicitly require.
    """
    try:
        with app.app_context():
            db = get_db()
            if _setting_get(BILLING_RULE_VERSION_KEY) == BILLING_RULE_VERSION:
                return
            if db.db_type != 'postgres':
                _drain_billing_recompute()
                return
            # Session lock survives the per-batch commits. Always release it
            # before returning this connection to the pool, even after a SQL error.
            lock = db.execute(
                "SELECT pg_try_advisory_lock(hashtext('sms_platform_auto_billing')) AS acquired"
            ).fetchone()
            if not lock['acquired']:
                return
            try:
                if _setting_get(BILLING_RULE_VERSION_KEY) != BILLING_RULE_VERSION:
                    _drain_billing_recompute()
            finally:
                db.rollback()
                try:
                    db.execute("SELECT pg_advisory_unlock(hashtext('sms_platform_auto_billing'))")
                except Exception:
                    db.close()  # Never return a possibly locked session to the pool.
                    raise
    except Exception:
        app.logger.exception('auto billing recompute failed')


def _drain_billing_recompute():
    db = get_db()
    last_id = 0
    while True:
        try:
            res = recompute_billed_segments_batch(max_records=50000, last_id=last_id)
        except Exception:
            db.rollback()
            raise
        if res.get('done'):
            break
        last_id = res.get('next_last_id', last_id)
    _setting_set(BILLING_RULE_VERSION_KEY, BILLING_RULE_VERSION)
    invalidate_stats_cache()
    app.logger.info('Auto SMS billing recompute finished (rule=%s)', BILLING_RULE_VERSION)


@app.route('/api/sms/recompute-billing', methods=['POST'])
@login_required
@admin_required
def api_sms_recompute_billing():
    """Admin: re-rate historical billed_segments under the current language rule.

    Body: {max_records: int (default 50000, clamped 1..100000), last_id: int}.
    Drain a large table by calling repeatedly with the returned next_last_id
    until done=true. Stats cache is invalidated on every chunk so panels move
    toward the corrected totals as the backfill progresses.
    """
    try:
        data = json_body()
        try:
            max_records = int(data.get('max_records') or 50000)
        except (TypeError, ValueError):
            max_records = 50000
        max_records = max(1, min(100000, max_records))
        try:
            last_id = int(data.get('last_id') or 0)
        except (TypeError, ValueError):
            last_id = 0
        result = recompute_billed_segments_batch(max_records=max_records, last_id=last_id)
        invalidate_stats_cache()
        return jsonify(result)
    except Exception as exc:
        get_db().rollback()
        return jsonify({'error': str(exc)}), 500


def sms_dr_loop():
    """Background worker: reconcile delivery reports every 5 minutes."""
    time.sleep(20)
    while True:
        try:
            with app.app_context():
                # Only sync against a real provider; simulation has no DR.
                db = get_db()
                has_real = db.execute(
                    "SELECT count(*) c FROM sms_api_configs "
                    "WHERE is_active=1 AND coalesce(domain,'')<>'' AND coalesce(spid,'')<>''"
                ).fetchone()['c']
                if has_real:
                    run_sms_dr_sync('scheduler')
        except Exception as exc:
            app.logger.warning('[sms-dr] loop error: %s', exc)
        time.sleep(300)


# ============================================================
# Voice Call (电呼) Provider Integration
# ============================================================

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
    d = dict(row)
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
    for row in _real_infin8linx_rows():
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
    return get_voice_config(country)


def _infinity_ready(cfg):
    return bool(cfg and cfg.get('is_active') and cfg.get('provider') == 'infin8linx'
                and all((cfg.get(key) or '').strip()
                        for key in ('api_domain', 'voice_appid', 'voice_accesskey')))


def is_voice_configured(country=None):
    return _infinity_ready(resolve_voice_config(country))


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
    try:
        db = get_db()
        tok_col, exp_col = _token_db_columns(config)
        db.execute(
            "UPDATE voice_configs SET voice_scheme=?, %s=?, %s=? WHERE id=?" % (tok_col, exp_col),
            (scheme, token, expiry, config.get('id')))
        db.commit()
    except Exception:
        pass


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
    token, err = infin8linx_get_token(config)
    if err:
        return False, '', err, resolved_ext
    # Re-read the row so we use the scheme/extension the token call may have
    # just auto-detected and persisted (e.g. plain http on a custom port).
    try:
        db = get_db()
        fresh = db.execute(
            'SELECT * FROM voice_configs WHERE id=?', (config.get('id'),)).fetchone()
        if fresh:
            config = dict(fresh)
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
                    token2, err2 = infin8linx_get_token(config, force=True)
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
    token, terr = infin8linx_get_token(config)
    if terr:
        return [], 0, terr
    try:
        db = get_db()
        fresh = db.execute(
            'SELECT * FROM voice_configs WHERE id=?', (config.get('id'),)).fetchone()
        if fresh:
            config = dict(fresh)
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
                    token2, err2 = infin8linx_get_token(config, force=True)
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
_last_cache_gc = time.time()


def _voice_cache_total_rows():
    return sum(len(v['bills']) for v in _voice_cdr_cache.values())


def _voice_cache_set(cache_key, now, bills, total, truncated):
    """Insert a cache entry under BOTH capacity caps with thread safety.
    Evicts expired entries opportunistically (once per 10s), then drops the
    oldest when the entry-count cap is hit and the row-count cap when the new
    aggregate would exceed VOICE_CDR_CACHE_ROWS_MAX."""
    global _last_cache_gc
    bills = list(bills or [])
    # 超大查询结果不入缓存：单次 walk 已有 2 万行时，缓存收益低而内存代价高，
    # 直接跳过（页面仍可正常返回，只是下一次同窗口会重新拉取）。
    if len(bills) > VOICE_CDR_CACHE_SKIP_ROWS:
        return
    with _voice_cdr_cache_lock:
        if time.time() - _last_cache_gc >= 10:
            expired = [k for k, v in _voice_cdr_cache.items() if (now - v['ts']) >= VOICE_CDR_CACHE_TTL]
            for k in expired:
                _voice_cdr_cache.pop(k, None)
            _last_cache_gc = time.time()
        if len(_voice_cdr_cache) >= VOICE_CDR_CACHE_MAX:
            oldest = min(_voice_cdr_cache.items(), key=lambda kv: kv[1]['ts'])[0]
            _voice_cdr_cache.pop(oldest, None)
        # Row-count cap: evict the largest entry (not just the oldest) so a few
        # fat windows cannot starve the whole cache.
        while _voice_cdr_cache and _voice_cache_total_rows() + len(bills) > VOICE_CDR_CACHE_ROWS_MAX:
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
    bills, total, err = infin8linx_get_records(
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
        more, _, e2 = infin8linx_get_records(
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


VE_TZ = ZoneInfo("America/Caracas")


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


def _voice_cdr_require_infinity(country=None):
    """Resolve the Infinity voice config backing the public CDR pages.

    When `country` (mx/co/pe) is given, that country's config is required.
    Without a country (or when it's empty/invalid) the FIRST *real* Infinity
    config is preferred — a fully-credentialed active `infin8linx` row — over
    a generic active row, so a simulation/placeholder config (e.g. Mexico)
    never shadows the actual carrier (e.g. Peru). Returns (cfg, err, code)."""
    cc = normalize_country(country)
    cfg = None
    if cc:
        cfg = get_voice_config(cc)
    else:
        rows = _real_infin8linx_rows()
        cfg = _voice_cfg_to_dict(rows[0]) if rows else get_voice_config(None)
    if not cfg or cfg.get('provider') != 'infin8linx':
        return None, jsonify({'error': 'No hay configuracion Infinity activa (voice)'}), 400
    return cfg, None, None


def _cdr_report_dates():
    """All three Infinity reports default to the current Venezuela calendar day."""
    today = (datetime.utcnow() - timedelta(hours=4)).date()
    start = (request.args.get('date_from') or '').strip() or today.isoformat()
    end = (request.args.get('date_to') or '').strip() or today.isoformat()
    return start, end, today.isoformat()


@app.route('/api/admin/voice/cdr', methods=['GET'])
@app.route('/api/admin/voice/extension-stats', methods=['GET'])
@admin_required
def admin_voice_report():
    report = voice_cdr_export if request.path.endswith('/cdr') else voice_extension_stats
    response = app.make_response(report(include_accounts=True))
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@app.get('/api/agent/voice/<report>')
@login_required
def agent_voice(report):
    if g.user['role'] != 'data_agent':
        return jsonify(error='Acceso denegado'), 403
    if _is_group_lead(g.user['id']) and 'voice-cdr' not in _role_menu('group-lead'):
        return jsonify(error='Acceso denegado'), 403
    members = access_policy.voice_members(get_db(), g.user['id'])
    team = g.user['team_creator_id']
    member = request.args.get('account_id','').strip()
    if (not members or request.args.get('team_id','').strip() not in ('',str(team))
            or (member and member not in members)):
        return jsonify(error='Sin autorización'), 403
    selected = [members[member]] if member else list(members.values())
    g.agent_members = members
    g.agent_csv = (business_policy.allowed(business_policy.load(get_db(),team),'export')
                   and all(m['csv'] for m in selected))
    if 'export' in request.args and not g.agent_csv:
        return jsonify(error='Exportación no autorizada'), 403
    if report == 'cdr-recording':
        cfg, error, code = _voice_cdr_require_infinity(request.args.get('country'))
        if error is not None:
            return error, code
        row = get_db().execute("""SELECT raw_json,account_id FROM infinity_cdr
            WHERE source=? AND country=? AND call_key=? AND team_id=? AND binding='matched'
              AND TRIM(COALESCE(account_name,''))<>'' AND TRIM(COALESCE(team_name,''))<>''""",
            (infinity_archive.source(cfg),cfg['country'],request.args.get('record',''),team)).fetchone()
        if not row or not members.get(str(row['account_id']),{}).get('audio'):
            return jsonify(error='Grabación no disponible'), 404
        record = json.loads(row['raw_json']).get('recordfilename')
        if not record or not _infinity_ready(cfg):
            return jsonify(error='Grabación no disponible'), 404
        url, err = infin8linx_get_record_url(cfg, record)
        if err or not url:
            return jsonify(error='Proveedor no disponible'), 502
        return jsonify(url=url)
    handler = {'cdr':voice_cdr_export,'extension-stats':voice_extension_stats,
               'extension-summary':voice_extension_summary}.get(report)
    if not handler:
        return jsonify(error='Informe no disponible'), 404
    return handler(include_accounts=True)


def _voice_report_bills(cfg, lo, hi, ext, include_accounts):
    """One source per query. Never combine live and archived rows or trust provider labels."""
    db = get_db()
    progress = db.execute('SELECT 1 FROM infinity_progress LIMIT 1').fetchone()
    start = datetime.fromisoformat(lo) + timedelta(hours=4)
    end = datetime.fromisoformat(hi) + timedelta(hours=4, seconds=1)
    if progress:
        if not _infinity_ready(cfg):
            return [], 'Infinity 未启用或配置不完整', {}
        src = infinity_archive.source(cfg)
        today = (infinity_archive.utcnow() - timedelta(hours=4)).date().isoformat()
        current_window = lo[:10] <= today <= hi[:10]
        p = db.execute('SELECT first_start,through_utc FROM infinity_progress WHERE source=?',(src,)).fetchone()
        if not p or p['through_utc'] == p['first_start']:
            if current_window:
                g.report_country, g.archive_gap = cfg['country'], True
            return [], '该国家尚未成功同步，请检查 Infinity 授权和同步任务', {}
        first = datetime.fromisoformat(str(p['first_start']))
        until = datetime.fromisoformat(str(p['through_utc']))
        if start < first < end:
            return [], '查询跨越归档起点，请按委内瑞拉时间 %s 分开查询' % _utc_to_ve(first), {}
        if start >= until:
            if current_window:
                g.report_country, g.archive_gap = cfg['country'], True
            return [], '尚未同步到所选时间，归档截止 %s（委内瑞拉时间）' % _utc_to_ve(until), {}
        if start >= first:
            args = [src, cfg['country'], infinity_archive.stamp(start), infinity_archive.stamp(min(end,until))]
            sql = """SELECT call_key,started_at,raw_json,binding,account_id,account_name,team_id,team_name
                     FROM infinity_cdr WHERE source=? AND country=? AND started_at>=? AND started_at<?"""
            members = getattr(g,'agent_members',None)
            if members is not None:
                sql += """ AND binding='matched' AND team_id=? AND TRIM(COALESCE(account_name,''))<>''
                       AND TRIM(COALESCE(team_name,''))<>'' AND account_id IN (SELECT m.id """ + access_policy.AGENT_SCOPE + " AND a.capability='read_voice')"
                args.extend([g.user['team_creator_id'],g.user['id']])
            if ext:
                sql += ' AND extension=?'
                args.append(_normalize_extnumber(ext).lower())
            sql += ' ORDER BY started_at DESC,call_key LIMIT ?'
            records = db.execute(sql,args+[_VOICE_CDR_MAX_ROWS+1]).fetchall()
            if len(records)>_VOICE_CDR_MAX_ROWS:
                return [], '归档结果超过 50000 条，请缩小时间范围', {}
            if current_window:
                g.report_country = cfg['country']
            def archived():
                for r in records:
                    owner = (r['binding'],r['account_id'],r['account_name'],r['team_id'],r['team_name'])
                    bill = json.loads(r['raw_json'])
                    if members is not None:
                        rights = members.get(str(r['account_id']))
                        if not rights:
                            continue
                        bill['recordfilename'] = (r['call_key'] if rights['audio'] and bill.get('recordfilename')
                                                  and 'export' not in request.args else '')
                        bill['customuuid'] = ''
                    yield bill, _utc_to_ve(r['started_at']), owner if include_accounts else ()
            return archived(), None, dict(total=len(records),fetched=len(records),source='archive',
                                         until=_utc_to_ve(until),partial=end>until)
    if hasattr(g,'agent_members'):
        return [], 'Sin archivo de Infinity para el período seleccionado', {}
    # For dates entirely before collection began, keep GetBill available without guessing owners.
    w_start,w_end = _voice_cdr_window(lo, hi)
    bills,err,meta = _infinity_walk_records(cfg,w_start,w_end,extnumber=ext,
        force_refresh=request.args.get('refresh') in ('1','true','yes'))
    lookup = infinity_archive.binding_lookup(db,start,end) if include_accounts and not progress else None

    def live_rows():
        for bill in bills or []:
            if not bill:
                continue
            owner = ('unknown',None,None,None,None) if include_accounts else ()
            if lookup and normalize_country(str(bill.get('country') or '')) in ('',cfg['country']):
                owner = lookup(cfg['country'], _normalize_extnumber(bill.get('extnumber')).lower(),
                               _parse_cdr_datetime(bill.get('starttime')))
            yield bill, _voice_ts_to_ve(bill.get('starttime')), owner
    return live_rows(),err,dict(meta or {},source='historical' if progress else 'live')


def _voice_owner_fields(owner):
    return dict(zip(('binding','account_id','account','team_id','team'),owner))


def _voice_account_label(row):
    return row['account'] or {'unknown':'无历史快照','conflict':'绑定冲突'}.get(row['binding'],'未匹配')


def _filter_voice_accounts(rows):
    """Build choices before pagination. Narrow employees by team, then filter rows."""
    team = request.args.get('team_id', '').strip()
    account = request.args.get('account_id', '').strip()
    teams, accounts, selected = {}, {}, []
    for row in rows:
        tid = str(row['team_id'] or 'none')
        uid = str(row['account_id'] or row['binding'])
        teams[tid] = row['team'] or '无所属团队'
        if team and team != tid:
            continue
        accounts[uid] = _voice_account_label(row)
        if not account or account == uid:
            selected.append(row)
    if hasattr(g,'agent_members'):
        for uid, info in g.agent_members.items():
            teams.setdefault(str(info['team_id']),info['team'])
            accounts.setdefault(uid,info['username'])
        return selected, dict(teams=teams, accounts=accounts, can_export=g.agent_csv)
    return selected, {'teams': teams, 'accounts': accounts}


def _append_voice_accounts_csv(headers, out, rows, meta):
    def cell(value):
        return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) else value

    headers[2:2] = (['所属团队（当前）', '员工账户（当前）'] if meta['source']=='live' else ['所属团队（通话时）','员工账户（通话时）'])
    for values, row in zip(out, rows):
        account = _voice_account_label(row)
        values[2:2] = [cell(row['team'] or '—'), cell(account)]


@app.route('/api/voice/cdr', methods=['GET'])
@login_required
def voice_cdr_export(include_accounts=False):
    """话单明细（CDR，优先读取 Infinity 归档）：GET /api/voice/cdr
    Params: date_from/date_to (YYYY-MM-DD, default today in Venezuela), ext (分机过滤),
    country (mx/co/pe — 按国家选真实 Infinity 配置，缺省自动挑第一个真实配置),
    page/per_page (JSON 分页), export=1 → 与 Infinity 后台话单同格式 CSV.
    登录后只读——仍要求已配置 Infinity 语音 API 才返回数据."""
    cfg, err_resp, err_code = _voice_cdr_require_infinity(request.args.get('country'))
    if err_resp is not None:
        return err_resp, err_code
    country = normalize_country(cfg.get('country'))
    requested = normalize_country(request.args.get('country'))
    if not country or (request.args.get('country') and requested != country):
        return jsonify({'error': 'No hay configuracion Infinity para este pais'}), 400
    date_from, date_to, _ve_today = _cdr_report_dates()
    try:
        _from_k, _to_k = voice_filter_bounds(date_from, date_to)
    except ValueError:
        return jsonify({'error': 'Formato de fecha/hora invalido (YYYY-MM-DD [HH:MM:SS])'}), 400
    ext = (request.args.get('ext') or '').strip()
    dest = (request.args.get('dest') or '').strip()
    answered = (request.args.get('answered') or '').strip()  # si/no/'' = all
    direccion_filter = (request.args.get('direccion') or '').strip()  # 1/2/'' = all
    metodo_filter = (request.args.get('metodo') or '').strip()  # 1..6/'' = all
    bills, err, cdr_meta = _voice_report_bills(cfg, _from_k, _to_k, ext, include_accounts)
    if err:
        return jsonify({'error': err}), 502
    rows = []
    for b, ve_start, owner in bills:
        # Convert Infinity server-local times to Venezuela local, and keep
        # only records whose Venezuela timestamp falls in the requested range
        # (the server window was converted from VE so it covers the same span).
        ve_inicio = ve_start
        if not (_from_k <= ve_inicio[:19] <= _to_k):
            continue
        if dest and dest not in str(b.get('destnumber') or ''):
            continue
        es_contestada = bool(str(b.get('answertime') or '').strip())
        if answered == 'si' and not es_contestada:
            continue
        if answered == 'no' and es_contestada:
            continue
        if direccion_filter and str(b.get('direction') or '') != direccion_filter:
            continue
        if metodo_filter and str(b.get('callmethod') or '') != metodo_filter:
            continue
        rows.append({
            **_voice_owner_fields(owner),
            'empresa': str(b.get('companycode') or '') or (cfg.get('name') or ''),
            'extension': str(b.get('extnumber') or ''),
            'caller': str(b.get('disnumber') or ''),
            'destinatario': str(b.get('destnumber') or ''),
            'inicio': ve_inicio,
            'respuesta': _voice_ts_to_ve(b.get('answertime')),
            'fin': _voice_ts_to_ve(b.get('endtime')),
            'espera_seg': _voice_espera_seg(b),
            'duracion_seg': int(b.get('billsec') or 0),
            'direccion': b.get('direction'),
            'cuelga': b.get('hangupdirection'),
            'metodo': b.get('callmethod'),
            'grabacion': str(b.get('recordfilename') or ''),
            'customuuid': str(b.get('customuuid') or ''),
        })
    # 呼叫时间默认倒序（最新通话在最上）
    rows.sort(key=lambda r: r['inicio'], reverse=True)
    extra = {}
    if include_accounts:
        rows, extra = _filter_voice_accounts(rows)
    elif g.user['role'] == 'team_admin':
        extra['can_export'] = business_policy.allowed(business_policy.load(get_db(), g.user['id']), 'export')
    if request.args.get('export') in ('1', 'true', 'True'):
        def _hhmmss(s):
            s = int(s or 0)
            return '%02d:%02d:%02d' % (s // 3600, (s % 3600) // 60, s % 60)
        headers = ['公司名', '分机号码', '主叫号码', '被叫号码', '呼叫时间', '应答时间',
                   '结束时间', '等待时长', '通话时长', '呼叫方向', '挂机方向', '呼叫类型',
                   '客户端ip', '服务端ip', '录音文件', '关联ID(customuuid)']
        out = []
        for r in rows:
            out.append([
                r['empresa'], r['extension'], r['caller'], r['destinatario'],
                r['inicio'], r['respuesta'], r['fin'],
                _hhmmss(r['espera_seg']), _hhmmss(r['duracion_seg']),
                _VOICE_CDR_DIR_LABEL.get(str(r['direccion']), str(r['direccion'] or '')),
                _VOICE_CDR_HANGUP_LABEL.get(str(r['cuelga']), ''),
                _VOICE_CDR_METHOD_LABEL.get(str(r['metodo']), str(r['metodo'] or '')),
                '', '', r['grabacion'], r['customuuid'],
            ])
        if include_accounts:
            _append_voice_accounts_csv(headers, out, rows, cdr_meta)
        return _voice_cdr_csv('cdr_voice_%s_%s.csv' % (date_from, date_to), headers, out,
                              cdr_meta)
    per_page = min(max(request.args.get('per_page', 50, type=int) or 50, 1), 500)
    page = max(request.args.get('page', 1, type=int) or 1, 1)
    start_i = (page - 1) * per_page
    return jsonify({
        'provider': 'infin8linx', 'date_from': date_from, 'date_to': date_to,
        'country': cfg.get('country') or '',
        'countries': voice_cdr_countries(), **extra,
        'total': len(rows), 'page': page, 'per_page': per_page,
        'records': rows[start_i:start_i + per_page],
        # 截断提示：运营商总记录数 / 实际拉取数（翻页时可能超过 5 万条上限）
        'report_source': cdr_meta['source'], 'through_ve': cdr_meta.get('until'),
        'partial': cdr_meta.get('partial', False), 'provider_total': cdr_meta.get('total', 0),
        'fetched': cdr_meta.get('fetched', len(rows)),
        'truncated': cdr_meta.get('truncated', False),
    })


@app.route('/api/voice/extension-stats', methods=['GET'])
@login_required
def voice_extension_stats(include_accounts=False):
    """分机话务统计（按 日期+分机 分组，优先读取 Infinity 归档）：
    GET /api/voice/extension-stats
    Params: date_from/date_to (YYYY-MM-DD, default today in Venezuela), ext 过滤,
    country (mx/co/pe — 按国家选真实 Infinity 配置，缺省自动挑第一个真实配置),
    export=1 → 与 Infinity 后台分机统计同格式 CSV.
    登录后只读——仍要求已配置 Infinity 语音 API 才返回数据."""
    cfg, err_resp, err_code = _voice_cdr_require_infinity(request.args.get('country'))
    if err_resp is not None:
        return err_resp, err_code
    country = normalize_country(cfg.get('country'))
    requested = normalize_country(request.args.get('country'))
    if not country or (request.args.get('country') and requested != country):
        return jsonify({'error': 'No hay configuracion Infinity para este pais'}), 400
    date_from, date_to, _ve_today = _cdr_report_dates()
    try:
        _from_k, _to_k = voice_filter_bounds(date_from, date_to)
    except ValueError:
        return jsonify({'error': 'Formato de fecha/hora invalido (YYYY-MM-DD [HH:MM:SS])'}), 400
    ext = (request.args.get('ext') or '').strip()
    bills, err, cdr_meta = _voice_report_bills(cfg, _from_k, _to_k, ext, include_accounts)
    if err:
        return jsonify({'error': err}), 502
    from collections import defaultdict
    agg = defaultdict(lambda: {'total': 0, 'contestadas': 0, 'seg': 0})
    for b, ve_start, owner in bills:
        # Keep only records whose Venezuela timestamp is inside the range.
        if not (_from_k <= ve_start[:19] <= _to_k):
            continue
        key = (ve_start[:10] or date_from, str(b.get('extnumber') or ''), owner)
        agg[key]['total'] += 1
        if str(b.get('answertime') or '').strip():
            agg[key]['contestadas'] += 1
        agg[key]['seg'] += int(b.get('billsec') or 0)
    rows = [{
        'fecha': k[0], 'extension': k[1], **_voice_owner_fields(k[2]),
        'total': v['total'], 'contestadas': v['contestadas'],
        'no_contestadas': v['total'] - v['contestadas'],
        'tasa': round(v['contestadas'] * 100.0 / v['total'], 2) if v['total'] else 0,
        'duracion_total_seg': v['seg'],
    } for k, v in sorted(agg.items())]
    extra = {}
    if include_accounts:
        rows, extra = _filter_voice_accounts(rows)
    elif g.user['role'] == 'team_admin':
        extra['can_export'] = business_policy.allowed(business_policy.load(get_db(), g.user['id']), 'export')
    if request.args.get('export') in ('1', 'true', 'True'):
        headers = ['日期', '分机号码', '总呼叫次数', '接通次数', '未接通次数',
                   '接通率', '总通话时长(秒)']
        out = [[r['fecha'], r['extension'], r['total'], r['contestadas'],
                r['no_contestadas'], '%.2f%%' % r['tasa'], r['duracion_total_seg']]
               for r in rows]
        if include_accounts:
            _append_voice_accounts_csv(headers, out, rows, cdr_meta)
        return _voice_cdr_csv('estadisticas_extensiones_%s_%s.csv' % (date_from, date_to),
                              headers, out, cdr_meta)
    return jsonify({'provider': 'infin8linx', 'date_from': date_from, 'date_to': date_to,
                    'country': cfg.get('country') or '',
                    'countries': voice_cdr_countries(), **extra,
                    'total': len(rows), 'rows': rows,
                    'report_source': cdr_meta['source'], 'through_ve': cdr_meta.get('until'),
                    'partial': cdr_meta.get('partial', False), 'provider_total': cdr_meta.get('total', 0),
                    'fetched': cdr_meta.get('fetched', len(rows)),
                    'truncated': cdr_meta.get('truncated', False)})


@app.route('/api/admin/voice/extension-summary', methods=['GET'])
@admin_required
def admin_voice_extension_summary():
    response = app.make_response(voice_extension_summary(include_accounts=True))
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@app.route('/api/voice/extension-summary', methods=['GET'])
@login_required
def voice_extension_summary(include_accounts=False):
    """话单分机汇总（Extensiones · 复现 Infinity 分机管理表）：GET /api/voice/extension-summary
    Params: country (mx/co/pe), date_from/date_to (YYYY-MM-DD, default today in Venezuela),
    ext filter. 登录后只读——仍要求已配置 Infinity 语音 API.
    从 CDR 聚合每个分机（号码维度）：total/contestadas/no_contestadas/tasa/
    duracion_total_seg, today_total/today_contestadas (今日=VE 日历日),
    last_active (VE 本地最近一次通话时间), recorded_count (有录音文件的话单数).
    这与 Infinity 后台的"注册状态/分机密码/注册节点"不同——那些是本机私有
    状态无法经 API 获取，这里用"话单活跃度"近似（今日/近7天有呼叫=活跃）。"""
    cfg, err_resp, err_code = _voice_cdr_require_infinity(request.args.get('country'))
    if err_resp is not None:
        return err_resp, err_code
    country = normalize_country(cfg.get('country'))
    requested = normalize_country(request.args.get('country'))
    if not country or (request.args.get('country') and requested != country):
        return jsonify({'error': 'No hay configuracion Infinity para este pais'}), 400
    date_from, date_to, _ve_today = _cdr_report_dates()
    try:
        _from_k, _to_k = voice_filter_bounds(date_from, date_to)
    except ValueError:
        return jsonify({'error': 'Formato de fecha/hora invalido (YYYY-MM-DD [HH:MM:SS])'}), 400
    ext = (request.args.get('ext') or '').strip()
    bills, err, cdr_meta = _voice_report_bills(cfg, _from_k, _to_k, ext, include_accounts)
    if err:
        return jsonify({'error': err}), 502
    from collections import defaultdict
    agg = defaultdict(lambda: {
        'total': 0, 'contestadas': 0, 'seg': 0, 'recorded': 0,
        'today_total': 0, 'today_answered': 0, 'last_active': '',
    })
    for b, ve_start, owner in bills:
        if not (_from_k <= ve_start[:19] <= _to_k):
            continue
        extnum = str(b.get('extnumber') or '')
        a = agg[extnum, owner]
        a['total'] += 1
        answered_now = bool(str(b.get('answertime') or '').strip())
        if answered_now:
            a['contestadas'] += 1
        a['seg'] += int(b.get('billsec') or 0)
        if str(b.get('recordfilename') or '').strip():
            a['recorded'] += 1
        if ve_start[:10] == _ve_today:
            a['today_total'] += 1
            if answered_now:
                a['today_answered'] += 1
        if ve_start and ve_start > a['last_active']:
            a['last_active'] = ve_start
    rows = [{
        'extension': k[0], **_voice_owner_fields(k[1]),
        'total': v['total'],
        'contestadas': v['contestadas'],
        'no_contestadas': v['total'] - v['contestadas'],
        'tasa': round(v['contestadas'] * 100.0 / v['total'], 2) if v['total'] else 0,
        'duracion_total_seg': v['seg'],
        'today_total': v['today_total'],
        'today_answered': v['today_answered'],
        'last_active': v['last_active'],
        'recorded_count': v['recorded'],
    } for k, v in agg.items()]
    rows.sort(key=lambda r: (-r['total'], r['extension']))
    extra = {}
    if include_accounts:
        rows, extra = _filter_voice_accounts(rows)
    return jsonify({'provider': 'infin8linx', 'date_from': date_from, 'date_to': date_to,
                    'country': cfg.get('country') or '',
                    'countries': voice_cdr_countries(),
                    've_today': _ve_today, **extra,
                    'total': len(rows), 'rows': rows,
                    'report_source': cdr_meta['source'], 'through_ve': cdr_meta.get('until'),
                    'partial': cdr_meta.get('partial', False), 'provider_total': cdr_meta.get('total', 0),
                    'fetched': cdr_meta.get('fetched', len(rows)),
                    'truncated': cdr_meta.get('truncated', False)})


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

    token, err = infin8linx_get_token(config)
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
        return requests.post(url, data={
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
                    token2, err2 = infin8linx_get_token(config, force=True)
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
    token, err = infin8linx_get_token(config)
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
                    token2, err2 = infin8linx_get_token(config, force=True)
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
        ok, ref, err, used_ext = infin8linx_make_call(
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


def voice_query_status(call_sid, config=None):
    """Query a call's live status from the provider. Returns dict or None."""
    if not call_sid or call_sid.startswith('SIM'):
        return None
    if config is None:
        config = get_voice_config()
    provider = (config or {}).get('provider', '')
    if provider == 'infin8linx':
        # Infinity exposes no live per-call endpoint; refresh the status by
        # pulling records (App.Sip_Cdr.GetBill) for a window around the call
        # and matching the bill by customuuid (else extnumber+destnumber).
        try:
            db = get_db()
            records = db.execute(
                "SELECT id, customuuid, provider_uuid, extnumber, initiated_at, phone, country "
                "FROM voice_records WHERE call_sid=? LIMIT 2", (call_sid,)
            ).fetchall()
            if len(records) != 1:
                return None
            rec = records[0]
            if not rec['initiated_at']:
                app.logger.warning('[voice-query-status] no DB record or missing initiated_at for call_sid=%s', call_sid)
                return None
            vcfg = resolve_voice_config(rec['country'] or None)
            if not vcfg or vcfg.get('provider') != 'infin8linx':
                return None
            country = normalize_country(rec['country'])
            config_country = normalize_country(vcfg.get('country'))
            if country and config_country and country != config_country:
                return None
            country = country or config_country
            try:
                # DB enrolled UTC naive → interpret as UTC, then build the
                # GetBill window in the OPERATOR's local offset (default +8)
                # so the ±6h window really covers the call on Infinity's side.
                t0 = datetime.strptime(str(rec['initiated_at'])[:19], '%Y-%m-%d %H:%M:%S')
            except (ValueError, TypeError):
                return None
            t0_utc = t0.replace(tzinfo=timezone.utc)
            op_tz = timezone(timedelta(hours=_voice_server_tz_hours()))
            t0_op = t0_utc.astimezone(op_tz)
            start = (t0_op - timedelta(hours=6)).strftime('%Y-%m-%d %H:%M:%S')
            end = (datetime.now(timezone.utc) + timedelta(hours=1)).astimezone(op_tz).strftime('%Y-%m-%d %H:%M:%S')
            bills, total, err = infin8linx_get_records(
                vcfg, start, end, page=1, perpage=50, syncflag=3,
                direction=3, callmethod=3,
                extnumber=str(rec['extnumber'] or ''),
                customuuid=str(rec['customuuid'] or ''))
            if err or not bills:
                # 运营商异常（接口报错或未返回任何话单）→ 明确提示，不误报零数据。
                app.logger.warning('[voice-query-status] provider error/empty for call_sid=%s: %s',
                                   call_sid, (str(err) or 'sin registros')[:200])
                return None
            cu, pu = _voice_id(rec['customuuid']), _voice_id(rec['provider_uuid'])
            exact = [b for b in bills if (cu and _voice_id(b.get('customuuid')) == cu)
                     or (pu and _voice_id(b.get('uuid')) == pu)]
            if len(exact) > 1:
                return None
            if exact:
                bill = exact[0]
            else:
                # A truncated result cannot establish uniqueness by number.
                if total and int(total) > len(bills):
                    return None
                dst = ''.join(c for c in str(rec['phone'] or '') if c.isdigit())[-10:]
                candidates = []
                for b in bills:
                    if not dst or str(b.get('extnumber') or '').strip() != str(rec['extnumber'] or ''):
                        continue
                    if not ''.join(c for c in str(b.get('destnumber') or '') if c.isdigit()).endswith(dst):
                        continue
                    when = _voice_bill_time(b)
                    if when and abs(when - t0) <= _VOICE_MATCH_WINDOW:
                        candidates.append(b)
                if len(candidates) != 1:
                    return None
                bill = candidates[0]
            # Re-read after network I/O. A concurrent push may already have
            # finalized this call or bound a different operator UUID.
            row, reason = _voice_match_bill(bill, country, 'voice-query-status')
            if row is None or row['id'] != rec['id']:
                app.logger.warning('[voice-query-status] rejected bill for %s (%s)', rec['id'], reason)
                return None
            status, duration, _, _, cause = _voice_bill_outcome(row, bill)
            return dict(row=row, bill=bill, country=country, status=status, duration=duration,
                        price=row['price'] or 0, hangupcause=cause, finished_at_utc=_parse_cdr_datetime(bill.get('endtime')))
        except Exception:
            # 程序异常（DB 字段缺失/类型错误等）必须留痕，避免被外层静默吞掉
            # 而表现成"查询不到话单"（P0-02：曾因 SELECT 缺 provider_uuid 导致
            # 两条取回链路同时失效）。
            app.logger.exception('[voice-query-status] program error for call_sid=%s', call_sid)
            return None
    return None


# ----- Voice API routes -----

def _voice_binding_valid(db, user, country, route):
    """Retain legacy uncatalogued phones, reject conflicting catalogue ownership."""
    number = _normalize_extnumber(user.get('extnumber'))
    if not number:
        return False
    if user.get('role') and user['role'] != 'admin':
        return business_policy.voice_bindings(db, user['id']).get(user['id']) == (route.get('extension'), country)
    if route.get('extension'):
        return bool(db.execute(
            'SELECT id FROM extensions WHERE id=? AND assigned_to=? AND country=? AND extnumber=?',
            (route['extension'], user['id'], country, number)).fetchone())
    rows = db.execute("""SELECT country, assigned_to FROM extensions
                         WHERE LOWER(TRIM(extnumber))=LOWER(?)""", (number,)).fetchall()
    return not rows or any(r['country'] in (country, '') and r['assigned_to'] in (None, user['id'])
                           for r in rows)


@app.route('/api/voice/call', methods=['POST'])
@login_required
def voice_place_call_route():
    """Place contact calls through Infinity only."""
    data = request.get_json() or {}
    phones = data.get('phones') or []
    script = (data.get('script') or '').strip()
    contact_names = data.get('contact_names', {}) or {}
    if isinstance(phones, str):
        phones = [phones]
    phones = [str(p).strip() for p in phones if str(p).strip()]
    if not phones:
        return jsonify({'error': 'Telefono(s) requerido(s)'}), 400
    if not script:
        script = '(sin guion)'
    if len(phones) > 200:
        return jsonify({'error': 'Maximo 200 numeros por llamada masiva'}), 400

    # Employee calls require a live extension binding.
    caller_country = ''
    route = {}
    if g.user['role'] != 'admin':
        route = business_policy.member(get_db(), g.user)
        caller_country = route['voice_country']
        if not route['voice']:
            return jsonify(error='Sin extensión autorizada / 未绑定已授权分机'),403
        if data.get('expected_country', caller_country) != caller_country:
            return jsonify(error='Cambió el país de telefonía. Actualice la página antes de llamar.'), 409
    # Never fall back to another country when the binding is missing.
    if g.user.get('role') != 'admin':
        if not caller_country:
            return jsonify(error='Sin extensión autorizada / 未绑定已授权分机'),403
        row = get_db().execute(
            "SELECT 1 FROM voice_configs WHERE country = ? LIMIT 1", (caller_country,)
        ).fetchone()
        if not row:
            return jsonify({
                'error': 'No hay configuracion de voz para el pais (%s) de este equipo. Contacta al Administrador del Sistema.' % caller_country.upper()
            }), 404
    elif caller_country:
        row = get_db().execute(
            "SELECT 1 FROM voice_configs WHERE country = ? LIMIT 1", (caller_country,)
        ).fetchone()
        if not row:
            caller_country = ''
    cfg = resolve_voice_config(caller_country)
    if not _infinity_ready(cfg):
        return jsonify({'error': 'Infinity no esta configurada o esta desactivada para este pais.'}), 409
    # Extension fija del agente que realiza la llamada.
    caller_ext = (g.user.get('extnumber') or '').strip() if hasattr(g, 'user') else ''
    # Con infin8linx (click-to-call real) cada agente DEBE tener su propia
    # extension fija asignada. Quien no la tiene no puede llamar.
    if not caller_ext:
        return jsonify({'error': 'No tienes una extension/telefono fijo asignado. Contacta a un administrador para asignar tu extension antes de realizar llamadas.'}), 403
    db = get_db()
    if g.user['role'] != 'admin' and not _voice_binding_valid(
            db, g.user, caller_country, route):
        return jsonify(error='Extensión no disponible. Revise Permisos.'), 409
    phones, contact_names = _routed_recipients(phones, contact_names, caller_country)
    contact_cache = build_contact_template_cache(db, phones)
    results = []
    errors = []
    for phone in phones:
        name = contact_names.get(phone, '')
        text = apply_template_vars(script, phone, contact_names, contact_cache)
        res = voice_place_call(phone, config=cfg, forced_ext=caller_ext)
        status = res['status']
        db.execute(
            "INSERT INTO voice_records (phone, contact_name, script, status, call_sid, provider, extnumber, country, customuuid, duration, price, error_msg, initiated_at, finished_at, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), CASE WHEN ? IN ('completed','failed','no-answer','busy','canceled') THEN datetime('now') ELSE NULL END, ?)",
            (phone, name, text, status, res['call_sid'],
             cfg['provider'],
             res.get('extnumber', ''),
             caller_country or ((cfg or {}).get('country') or ''),
             res.get('customuuid', ''),
             res['duration'], res['price'], res['error_msg'],
             status, g.user['id'])
        )
        # Commit each call immediately: a fast Infinity CDR callback may arrive
        # before the whole batch finishes, and a late commit would drop it.
        if status != 'failed':
            work_watch.touch(db, 'dial')
        db.commit()
        results.append({'phone': phone, 'status': status, 'call_sid': res['call_sid'],
                        'extnumber': res.get('extnumber', ''),
                        'customuuid': res.get('customuuid', ''),
                        'error': res['error_msg'], 'simulated': False})
        if status in ('failed', 'no-answer', 'busy'):
            errors.append(phone + ': ' + (res['error_msg'] or VOICE_STATUS_LABELS.get(status, status)))
    db.commit()
    log_send('voice_call', json.dumps({'count': len(results), 'user': g.user['username'],
                     'simulated': False, 'errors': errors[:5]}),
         'success' if not errors else ('partial' if results else 'error'))
    ok = sum(1 for r in results if r['status'] in ('completed', 'initiated', 'ringing', 'answered'))
    msg = f'{ok} llamada(s) iniciada(s)'
    if errors:
        msg += f', {len(errors)} fallida(s)'
    return jsonify({'message': msg, 'results': results, 'errors': errors[:10], 'simulated': False})


@app.route('/api/voice/records', methods=['GET'])
@login_required
def voice_list_records():
    db = get_db()
    page, per_page, offset = pagination_params()
    status = request.args.get('status', '').strip()
    search = request.args.get('search', '').strip()
    date_from, date_to = date_range_params()
    offset = (page - 1) * per_page

    where = ['1=1']
    params = []
    scope_where, scope_params = _scope_where('r', g.user['id'], g.user['role'])
    if scope_where != '1=1':
        where.append(scope_where)
        params.extend(scope_params)
    if status:
        where.append('r.status = ?')
        params.append(status)
    if search:
        where.append('(r.phone LIKE ? OR r.contact_name LIKE ? OR r.script LIKE ?)')
        like = f'%{search}%'
        params.extend([like, like, like])
    if date_from:
        where.append(f"{tz_date_expr('r.created_at', -4)} >= date(?)")
        params.append(date_from)
    if date_to:
        where.append(f"{tz_date_expr('r.created_at', -4)} <= date(?)")
        params.append(date_to)
    where_sql = ' AND '.join(where)

    total = db.execute(f"SELECT COUNT(*) AS c FROM voice_records r WHERE {where_sql}", params).fetchone()['c']
    rows = db.execute(
        f"SELECT r.*, u.username AS sender_username, u.full_name AS sender_full_name "
        f"FROM voice_records r LEFT JOIN users u ON u.id=r.created_by "
        f"WHERE {where_sql} ORDER BY r.id DESC LIMIT ? OFFSET ?",
        params + [per_page, offset]
    ).fetchall()
    items = []
    for r in rows:
        items.append({
            'id': r['id'], 'phone': r['phone'], 'contact_name': r['contact_name'] or '',
            'script': r['script'], 'status': r['status'],
            'status_label': VOICE_STATUS_LABELS.get(r['status'], r['status']),
            'call_sid': r['call_sid'] or '', 'provider': r['provider'] or '',
            'ext_used': r['extnumber'] or '',
            'duration': r['duration'] or 0, 'price': float(r['price'] or 0),
            'error_msg': r['error_msg'] or '',
            'record_file': (r['record_file'] or '') if 'record_file' in r.keys() else '',
            'provider_uuid': (r['provider_uuid'] or '') if 'provider_uuid' in r.keys() else '',
            'hangupcause': (r['hangupcause'] or 0) if 'hangupcause' in r.keys() else 0,
            # All DB voice timestamps are naive UTC; expose them in Venezuela
            # time (America/Caracas, UTC-4) so browser tz never changes output.
            'answer_at': _utc_to_ve(r['answer_at']) if 'answer_at' in r.keys() else None,
            'initiated_at': _utc_to_ve(r['initiated_at']),
            'finished_at': _utc_to_ve(r['finished_at']),
            'created_at': _utc_to_ve(r['created_at']),
            'created_by': r['created_by'],
            'sender_username': r['sender_username'] or '',
            'sender_full_name': r['sender_full_name'] or '',
        })
    return jsonify({'records': items, 'total': total, 'page': page, 'per_page': per_page})


@app.route('/api/voice/statistics', methods=['GET'])
@login_required
@stats_cache_namespace('voice_stats')
def voice_statistics():
    db = get_db()
    scope = ''
    params = []
    if g.user['role'] == 'team_member':
        scope = ' AND created_by = ?'
        params = [g.user['id']]
    elif g.user['role'] == 'team_admin':
        scope = ' AND created_by IN (SELECT id FROM users WHERE id=? OR team_creator_id=?)'
        params = [g.user['id'], g.user['id']]
    # Venezuela business timezone (UTC-4, no DST): daily buckets use local day.
    _day_expr = tz_date_expr('initiated_at', -4)
    _offset_now = datetime.utcnow() - timedelta(hours=4)
    today = _offset_now.strftime('%Y-%m-%d')
    today_calls = db.execute(
        f"SELECT COUNT(*) AS c FROM voice_records WHERE {_day_expr}=? {scope}", [today] + params
    ).fetchone()['c']
    total = db.execute(f"SELECT COUNT(*) AS c FROM voice_records WHERE 1=1 {scope}", params).fetchone()['c']
    completed = db.execute(
        f"SELECT COUNT(*) AS c FROM voice_records WHERE status='completed' {scope}", params
    ).fetchone()['c']
    failed = db.execute(
        f"SELECT COUNT(*) AS c FROM voice_records WHERE status IN ('failed','no-answer','busy','canceled') {scope}",
        params
    ).fetchone()['c']
    pending = db.execute(
        f"SELECT COUNT(*) AS c FROM voice_records WHERE status IN ('pending','initiated','ringing','answered') {scope}",
        params
    ).fetchone()['c']
    total_duration = db.execute(
        f"SELECT COALESCE(SUM(duration),0) AS s FROM voice_records WHERE status='completed' {scope}", params
    ).fetchone()['s'] or 0
    last7 = []
    for i in range(6, -1, -1):
        day = (_offset_now - timedelta(days=i)).strftime('%Y-%m-%d')
        c = db.execute(
            f"SELECT COUNT(*) AS c FROM voice_records WHERE {_day_expr}=? {scope}", [day] + params
        ).fetchone()['c']
        last7.append({'date': day, 'count': c})
    answer_rate = (completed / total * 100) if total else 0
    caller_country = normalize_country(g.user.get('country')) if hasattr(g, 'user') else ''
    route = business_policy.member(db, g.user) if g.user['role']!='admin' else {}
    caller_country = route.get('voice_country', caller_country)
    vcfg = resolve_voice_config(caller_country)
    provider = (vcfg or {}).get('provider', 'simulation')
    caller_ext = (g.user.get('extnumber') or '').strip() if hasattr(g, 'user') else ''
    configured = is_voice_configured(caller_country)
    # Con infin8linx, el agente debe tener extension fija propia para llamar.
    can_call = route.get('voice', True) and configured and bool(caller_ext)
    if can_call and g.user['role'] != 'admin':
        can_call = _voice_binding_valid(db, g.user, caller_country, route)
    return jsonify({
        'today_calls': today_calls, 'total': total, 'completed': completed,
        'failed': failed, 'pending': pending,
        'total_duration': int(total_duration),
        'answer_rate': round(answer_rate, 1),
        'last_7_days': last7,
        'configured': configured,
        'provider': provider,
        'caller_country': caller_country,
        'caller_ext': caller_ext,
        'can_call': can_call,
    })


@app.route('/api/voice/hangup', methods=['POST'])
@login_required
def voice_hangup_route():
    """Hang up an active Infinity call on the record's extension.

    Infinity exposes App.Sip_Call.HangupCall (per the voice API docs);
    the dial button uses MakeCall and this route completes the lifecycle
    by releasing the agent's extension/line.
    """
    data = request.get_json() or {}
    record_id = data.get('id')
    call_sid = (data.get('call_sid') or '').strip()
    if not record_id and not call_sid:
        return jsonify({'error': 'id o call_sid requerido'}), 400

    db = get_db()
    user = g.user
    role = user['role']
    uid = user['id']
    params = []
    where = ''
    if record_id:
        where = 'id=?'
        params.append(record_id)
    else:
        where = 'call_sid=?'
        params.append(call_sid)
    scope_where, scope_params = _scope_where_unnamed(uid, role)
    if scope_where != '1=1':
        where += ' AND ' + scope_where
        params.extend(scope_params)
    row = db.execute(
        "SELECT id, call_sid, extnumber, phone, status, country FROM voice_records WHERE " + where,
        tuple(params)
    ).fetchone()
    if not row:
        return jsonify({'error': 'Llamada no encontrada'}), 404

    ext = (row['extnumber'] or '').strip()
    if not ext:
        return jsonify({'error': 'La llamada no tiene extension registrada; no se puede colgar'}), 400

    rec_country = (row['country'] if 'country' in row.keys() else '') or ''
    user_country = (user['country'] if 'country' in user.keys() else '') or ''
    config = resolve_voice_config(rec_country or user_country or '')
    if (config or {}).get('provider') != 'infin8linx':
        return jsonify({'error': 'El proveedor actual no soporta colgado en tiempo real'}), 400

    ok, err = infin8linx_hangup(config, ext)
    if not ok:
        return jsonify({'error': err or 'No se pudo colgar la llamada'}), 502

    db.execute(
        "UPDATE voice_records SET status='canceled', finished_at=datetime('now') WHERE id=?",
        (row['id'],)
    )
    db.commit()
    try:
        log_send('voice_hangup', 'Colgo llamada %s ext %s' % (row['call_sid'] or row['id'], ext), 'success')
    except Exception:
        pass
    return jsonify({'success': True, 'status': 'canceled', 'message': 'Llamada colgada'})


_VOICE_MATCH_WINDOW = timedelta(minutes=15)


def _voice_bill_time(bill):
    return (_parse_cdr_datetime(bill.get('starttime')) or _parse_cdr_datetime(bill.get('endtime'))
            or _parse_cdr_datetime(bill.get('answertime')))


def _voice_id(value):
    value = str(value or '').strip()
    return '' if value.lower() in ('0', '-', 'none', 'null') else value


def _voice_find_record(customuuid='', provider_uuid='', dest='', ext='', country='',
                       ref_ts_utc=None, log_tag='voice-cdr'):
    """Resolve both identifiers together. Lock the match until the caller commits."""
    db = get_db()
    if db.db_type == 'sqlite' and not db.conn.in_transaction:
        db.execute('BEGIN IMMEDIATE')
    lock = ' FOR UPDATE' if db.db_type == 'postgres' else ''
    select = ("SELECT id, country, customuuid, provider_uuid, extnumber, status, duration, price "
              "FROM voice_records WHERE ")
    cu, pu = _voice_id(customuuid), _voice_id(provider_uuid)
    cc, ext = normalize_country(country), str(ext or '').strip()
    conditions, args = [], []
    for column, value in (('customuuid', cu), ('provider_uuid', pu)):
        if value:
            conditions.append(column + '=?')
            args.append(value)
    rows = []
    if conditions:
        rows = db.execute(select + ' OR '.join(conditions) + ' ORDER BY id LIMIT 2' + lock, args).fetchall()
    reason = 'customuuid' if cu else 'provider_uuid'
    if not rows:
        # Only a previously unbound operator UUID may be learned by composite
        # matching. An unknown platform ID cannot belong to a different call.
        if cu:
            return None, 'unknown_customuuid'
        digits = ''.join(c for c in str(dest or '') if c.isdigit())
        if not digits or not ext or not ref_ts_utc:
            return None, 'insufficient_identity'
        ref = ref_ts_utc
        window = _VOICE_MATCH_WINDOW
        where = ("phone LIKE ? AND extnumber=? AND initiated_at BETWEEN ? AND ? "
                 "AND status IN ('pending','initiated','ringing','answered')")
        args = ['%' + digits[-10:], ext, _voice_db_dt(ref - window), _voice_db_dt(ref + window)]
        if cc:
            where += ' AND country=?'
            args.append(cc)
        rows = db.execute(select + where + ' ORDER BY id LIMIT 2' + lock, args).fetchall()
        reason = 'dest_ext_time'
    if len(rows) != 1:
        return None, 'ambiguous' if rows else 'none'
    row = rows[0]
    for key, value in (('country', cc), ('extnumber', ext), ('customuuid', cu), ('provider_uuid', pu)):
        stored = str(row[key] or '').strip()
        if value and stored and value != stored:
            app.logger.warning('[%s] %s conflict for record %s', log_tag, key, row['id'])
            return None, key + '_conflict'
    return row, reason


def _voice_match_bill(bill, country, tag):
    if country and normalize_country(bill.get('country')) not in ('', country):
        return None, 'country_conflict'
    ref = _voice_bill_time(bill)
    return _voice_find_record(bill.get('customuuid'), bill.get('uuid'), bill.get('destnumber'),
                              bill.get('extnumber'), country, ref, tag)


def _map_infinity_cdr_status(cdr):
    """Map an Infinity CDR payload to a local voice_records status.

    billsec > 0  -> answered (the agent/customer spoke)
    answertime present but billsec 0 -> ringing then dropped
    otherwise use hangupcause heuristics.
    """
    try:
        billsec = int(cdr.get('billsec') or 0)
    except (TypeError, ValueError):
        billsec = 0
    answer = str(cdr.get('answertime') or '').strip()
    if billsec > 0:
        return 'answered'
    if answer:
        return 'busy'
    # No answer / failed / canceled. Use the official Infinity hangupcause
    # codes when present: 10001 ok / 10002 cancel / 10003 rejected /
    # 10004 carrier failure / 10005 timeout / 10006 busy; keep generic
    # no-answer otherwise.
    try:
        cause = int(cdr.get('hangupcause') or 0)
    except (TypeError, ValueError):
        cause = 0
    if cause == 10002:
        return 'canceled'
    if cause == 10004:
        return 'failed'
    if cause == 10006:
        return 'busy'
    return 'no-answer'


def _parse_cdr_datetime(value):
    """Parse a callback timestamp into a naive UTC datetime.

    Infinity pushes times in ITS server-local timezone (INFINITY_CDR_TZ_HOURS,
    default +8, may be a Z / +00:00 / T format). ``parse_infinity_time``
    identifies that source tz and converts to UTC; we strip the tzinfo so the
    value binds cleanly to a PostgreSQL TIMESTAMP column (a tz-aware offset
    would raise a psycopg2 error on naive timestamp columns). Returns None
    when the value cannot be parsed.

    Callers must pass the result through ``_voice_db_dt`` before binding to a
    SQL parameter so SQLite receives the canonical 'YYYY-MM-DD HH:MM:SS'
    string while PostgreSQL keeps the native datetime object."""
    dt = parse_infinity_time(value)
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def _voice_db_dt(value):
    """Adapt a naive UTC datetime (or None) to the active DB's parameter type.

    PostgreSQL: keep the datetime object (TIMESTAMP column, no implicit cast
    needed). SQLite: canonical 'YYYY-MM-DD HH:MM:SS' string, matching the
    storage format used by every other writer so string comparisons and the
    display converter (``_utc_to_ve``) keep working."""
    if value is None:
        return None
    if get_db_type() == 'postgres':
        return value
    return value.strftime('%Y-%m-%d %H:%M:%S')


def _voice_bill_outcome(row, bill):
    """Missing talk time is not a zero-second call."""
    try:
        seconds = int(str(bill.get('billsec')).strip())
    except (ValueError, TypeError):
        seconds = -1
    terminal = row['status'] in ('completed', 'failed', 'no-answer', 'busy', 'canceled')
    status, duration = row['status'], row['duration'] or 0
    # A zero without either a hangup cause or an end time can also be a
    # placeholder. Never turn a partial event into an irreversible no-answer.
    try:
        cause = int(bill.get('hangupcause') or 0)
    except (TypeError, ValueError):
        cause = 0
    incomplete = seconds < 0 or (seconds == 0 and not cause and not _parse_cdr_datetime(bill.get('endtime')))
    if not terminal and not incomplete:
        status = 'completed' if seconds else _map_infinity_cdr_status(bill)
        duration = seconds
    return status, duration, terminal, incomplete, cause


def _voice_save_bill(row, bill, country, *, callback):
    """Merge a bill into a locked row, preserving confirmed terminal fields."""
    db = get_db()
    status, duration, terminal, incomplete, cause = _voice_bill_outcome(row, bill)
    updates, args = [], []
    if not terminal and not incomplete:
        updates.extend(['status=?', 'duration=?'])
        args.extend([status, duration])
    updates.extend([
        "provider_uuid=COALESCE(NULLIF(provider_uuid, ''), NULLIF(?, ''))",
        "record_file=COALESCE(NULLIF(record_file, ''), NULLIF(?, ''))",
        "answer_at=COALESCE(answer_at, ?)", "finished_at=COALESCE(finished_at, ?)",
    ])
    args.extend([_voice_id(bill.get('uuid')), str(bill.get('recordfilename') or '').strip(),
                 _voice_db_dt(_parse_cdr_datetime(bill.get('answertime'))),
                 _voice_db_dt(_parse_cdr_datetime(bill.get('endtime')))])
    if not incomplete:
        updates.append("hangupcause=COALESCE(NULLIF(hangupcause, 0), NULLIF(?, 0), 0)")
        args.append(cause)
    if callback:
        updates.append('callback_received_at=?')
        args.append(_voice_db_dt(datetime.utcnow()))
    if country and not row['country']:
        updates.append('country=?')
        args.append(country)
    db.execute("UPDATE voice_records SET " + ', '.join(updates) + " WHERE id=?", args + [row['id']])
    db.commit()
    country = country or row['country'] or ''
    _voice_invalidate_cdr_cache(country or None)
    result = dict(id=row['id'], status=status, duration=duration, country=country,
                  deduped=terminal, incomplete=incomplete)
    if callback:
        try:
            log_send('voice_cdr', json.dumps(result), 'success')
        except Exception:
            app.logger.exception('[voice-cdr] audit failed')
    return result


@app.route('/api/voice/cdr', methods=['POST'])
def voice_cdr_callback():
    """CDR/callback endpoint called by Infinity when a call ends.

    Public (no login): Infinity servers push JSON here. We correlate via
    ``customuuid`` (sent on MakeCall) and fall back to destnumber + ext +
    recent initiated record. Updates status, durations and recording file.
    """
    cdr = request.get_json(silent=True) or request.form.to_dict() or {}
    app.logger.warning('[voice-cdr] received raw: %s', json.dumps(cdr, ensure_ascii=False)[:1200])
    # The official Infinity callback protocol has no signature. As optional
    # hardening, operators set INFINITY_CALLBACK_IPS (comma separated) to the
    # provider's known egress IPs; empty = allow any source (official default).
    _allow_ips = {s.strip() for s in os.environ.get('INFINITY_CALLBACK_IPS', '').split(',') if s.strip()}
    if _allow_ips:
        _peer = (request.headers.get('X-Forwarded-For', '').split(',')[0].strip()
                 or (request.remote_addr or ''))
        if _peer not in _allow_ips:
            app.logger.warning('[voice-cdr] rejected callback from %s (not in allow-list)', _peer)
            return jsonify({'ok': False, 'error': 'forbidden'}), 403
    try:
        # Defensive: Infin8linx also offers a real-time STATUS callback
        # (ring/answer/hangup, docs page e3698) that carries NO CDR fields.
        # If an operator accidentally points that URL here, ignore it instead
        # of overwriting the pending record (which would turn the later final
        # CDR push into a no-op dedup and lose the bill). Only the final CDR
        # push (docs page 36660) is consumed here.
        _st = str(cdr.get('status') or '').strip().lower() if isinstance(cdr, dict) else ''
        _cdr_like = isinstance(cdr, dict) and any(
            k in cdr for k in ('billsec', 'hangupcause', 'answertime', 'endtime', 'recordfilename')
        )
        if _st in ('ring', 'answer', 'hangup') and not _cdr_like:
            app.logger.warning('[voice-cdr] ignoring realtime status callback (status=%s)', _st)
            return jsonify({'ok': True, 'matched': False, 'kind': 'status_callback', 'ignored': True}), 200
        # Per-country callback address: the provider configures a different URL
        # per Infinity account (?country=mx|co|pe|ar).
        cb_country = normalize_country(
            request.args.get('country', '')
            or (cdr.get('country') if isinstance(cdr, dict) else '')
            or (request.form.get('country', '') if request.form else '')
        )
        row, reason = _voice_match_bill(cdr, cb_country, 'voice-cdr')
        if row is None:
            app.logger.warning('[voice-cdr] unmatched: %s', reason)
            return jsonify({'ok': True, 'matched': False, 'reason': reason}), 200
        result = _voice_save_bill(row, cdr, cb_country, callback=True)
        return jsonify(ok=True, matched=True, **result), 200
    except Exception as exc:
        app.logger.exception('[voice-cdr] processing failed')
        # Always 200 so Infinity does not retry-storm; log the error instead.
        return jsonify({'ok': False, 'error': str(exc)[:200]}), 200


@app.route('/api/voice/cdr/status', methods=['POST'])
def voice_cdr_status_callback():
    """Realtime STATUS callback — Infinity docs page e3698 (ring/answer/hangup).

    Consumed for live UX: advances the record's intermediate state
    (initiated → ringing → answered) or marks it ``pending`` when Infinity
    reports hangup but the final CDR has not arrived yet. The realtime packet
    carries NO billing fields (no billsec/answertime/endtime/hangupcause), so
    this endpoint NEVER writes terminal status, duration, answer_at,
    finished_at or hangupcause — those come exclusively from the final CDR
    push (/api/voice/cdr, docs page 36660). Terminal records are left
    untouched (deduped). Public (no login), same optional
    INFINITY_CALLBACK_IPS allow-list as the CDR endpoint.
    """
    st = request.get_json(silent=True) or request.form.to_dict() or {}
    app.logger.warning('[voice-cdr-status] received raw: %s',
                       json.dumps(st, ensure_ascii=False)[:800])
    _allow_ips = {s.strip() for s in os.environ.get('INFINITY_CALLBACK_IPS', '').split(',') if s.strip()}
    if _allow_ips:
        _peer = (request.headers.get('X-Forwarded-For', '').split(',')[0].strip()
                 or (request.remote_addr or ''))
        if _peer not in _allow_ips:
            app.logger.warning('[voice-cdr-status] rejected callback from %s', _peer)
            return jsonify({'ok': False, 'error': 'forbidden'}), 403
    try:
        cb_country = normalize_country(
            request.args.get('country', '')
            or (st.get('country') if isinstance(st, dict) else '')
            or (request.form.get('country', '') if request.form else '')
        )
        if cb_country and normalize_country(st.get('country')) not in ('', cb_country):
            return jsonify(ok=True, matched=False, reason='country_conflict'), 200
        cust = _voice_id(st.get('customuuid'))
        provider_uuid = _voice_id(st.get('uuid'))
        # Official e3698 field: callee = the dialed destination; extnumber = ext.
        dest = ''.join(ch for ch in str(st.get('callee') or '') if ch.isdigit())
        ext = str(st.get('extnumber') or '').strip()
        raw_status = str(st.get('status') or '').strip().lower()
        if raw_status not in ('ring', 'answer', 'hangup'):
            app.logger.warning('[voice-cdr-status] unknown status %r (ignored)', raw_status)
            return jsonify({'ok': True, 'matched': False, 'kind': 'status_callback',
                            'ignored': True, 'reason': 'unknown_status'}), 200
        new_status = {'ring': 'ringing', 'answer': 'answered', 'hangup': 'pending'}[raw_status]
        # Intermediate-state ladder; a realtime event may never move a record
        # backwards (late ring after answer/hangup, answer after hangup, ...).
        _ORDER = {'initiated': 0, 'ringing': 1, 'answered': 2, 'pending': 3}

        db = get_db()
        # The realtime packet carries starttime (operator local, +8 default) →
        # same parse chain as the CDR; used as the call-time window anchor so a
        # late/duplicate realtime event can never drift onto another identical
        # dest+ext call (review P0-03).
        _start_utc = _parse_cdr_datetime(st.get('starttime'))
        row, _reason = _voice_find_record(
            customuuid=cust,
            provider_uuid=provider_uuid,
            dest=dest,
            ext=ext,
            country=cb_country,
            ref_ts_utc=_start_utc,
            log_tag='voice-cdr-status')
        if row is None:
            app.logger.warning('[voice-cdr-status] no unique record for %s (country=%s, reason=%s)',
                               cust or provider_uuid or dest, cb_country or '-', _reason)
            return jsonify({'ok': True, 'matched': False, 'country': cb_country or ''}), 200

        rid = row['id']
        current = row['status'] or ''
        if current in ('completed', 'failed', 'no-answer', 'busy', 'canceled'):
            return jsonify({'ok': True, 'matched': True, 'id': rid, 'status': current,
                            'deduped': True, 'ignored': True}), 200
        if current == new_status:
            return jsonify({'ok': True, 'matched': True, 'id': rid, 'status': current,
                            'unchanged': True}), 200
        if _ORDER.get(new_status, -1) < _ORDER.get(current, 99):
            # Late/out-of-order realtime event — keep the more advanced state.
            return jsonify({'ok': True, 'matched': True, 'id': rid, 'status': current,
                            'ignored': True, 'reason': 'out_of_order'}), 200
        db.execute("UPDATE voice_records SET status=?, "
                   "provider_uuid=COALESCE(NULLIF(provider_uuid, ''), NULLIF(?, '')), "
                   "country=COALESCE(NULLIF(country, ''), ?) WHERE id=?",
                   (new_status, provider_uuid, cb_country, rid))
        db.commit()
        try:
            log_send('voice_cdr_status', json.dumps({'id': rid, 'status': new_status,
                                                     'uuid': provider_uuid,
                                                     'country': cb_country}, ensure_ascii=False), 'success')
        except Exception:
            pass
        return jsonify({'ok': True, 'matched': True, 'id': rid, 'status': new_status,
                        'country': cb_country or ''}), 200
    except Exception as exc:
        app.logger.exception('[voice-cdr-status] processing failed')
        return jsonify({'ok': False, 'error': str(exc)[:200]}), 200


@app.route('/api/voice/monitor', methods=['GET'])
@login_required
def voice_monitor():
    """Panel de monitoreo de llamadas (salud del canal de voz).

    Aggregates: per-status counts for today (Venezuela calendar day UTC-4,
    same convention as the voice records pages), calls stuck in intermediate
    states (initiated/pending/ringing/answered older than 15 min == CDR likely
    never coming back), callback liveness (last CDR/status callback received +
    count in the last 24h) and per-country health badges. Same role scope as
    the voice records endpoints (`_scope_where`).
    """
    db = get_db()
    uid = g.user['id']
    role = g.user['role']
    scope_where, scope_params = _scope_where('r', uid, role)
    now = datetime.utcnow()
    fmt = '%Y-%m-%d %H:%M:%S'
    # "Hoy" = dia calendario de Venezuela (UTC-4), igual que las paginas de voz.
    start_utc = ((now - timedelta(hours=4)).replace(hour=0, minute=0, second=0, microsecond=0)
                 + timedelta(hours=4))
    end_utc = start_utc + timedelta(days=1)
    start_s = start_utc.strftime(fmt)
    end_s = end_utc.strftime(fmt)

    # 1) Today per-status counts.
    if scope_where == '1=1':
        where_day = ' WHERE r.created_at >= ? AND r.created_at < ?'
    else:
        where_day = ' WHERE ' + scope_where + ' AND r.created_at >= ? AND r.created_at < ?'
    rows = db.execute(
        "SELECT r.status AS st, COUNT(*) AS c, "
        "COALESCE(SUM(CASE WHEN r.status='completed' THEN r.duration ELSE 0 END),0) AS secs "
        "FROM voice_records r" + where_day + " GROUP BY r.status",
        scope_params + [start_s, end_s]).fetchall()
    today = {'total': 0, 'completed': 0, 'no_answer': 0, 'busy': 0, 'failed': 0,
             'canceled': 0, 'initiated': 0, 'ringing': 0, 'answered': 0, 'pending': 0,
             'talk_secs': 0}
    for r in rows:
        st = r['st'] if not isinstance(r, tuple) else str(r[0] or '')
        c = int(r['c'] if not isinstance(r, tuple) else r[1] or 0)
        secs = int(r['secs'] if not isinstance(r, tuple) else r[2] or 0)
        today['total'] += c
        if st in today:
            today[st] = c
            if st == 'completed':
                today['talk_secs'] = secs
    today['success_rate'] = round(today['completed'] * 100.0 / today['total'], 1) if today['total'] else 0.0

    # 2) Stale calls: intermediate states that never became terminal in 15 min.
    stale_cutoff = (now - timedelta(minutes=15)).strftime(fmt)
    conds = []
    if scope_where != '1=1':
        conds.append(scope_where)
    conds.append("r.status IN ('initiated','pending','ringing','answered')")
    conds.append("(r.initiated_at IS NULL OR r.initiated_at < ?)")
    stale_rows = db.execute(
        "SELECT r.id, r.phone, r.status, r.extnumber, r.country, r.initiated_at "
        "FROM voice_records r WHERE " + " AND ".join(conds) + " ORDER BY r.id DESC LIMIT 25",
        scope_params + [stale_cutoff]).fetchall()
    stale = []
    for r in stale_rows:
        d = dict(r) if not isinstance(r, tuple) else {
            'id': r[0], 'phone': r[1], 'status': r[2], 'extnumber': r[3],
            'country': r[4], 'initiated_at': r[5]}
        mins = -1
        try:
            ia = (d.get('initiated_at') or '')
            if ia:
                mins = max(0, int((now - datetime.strptime(str(ia)[:19], fmt)).total_seconds() // 60))
        except Exception:
            mins = -1
        # Display timestamps in Venezuela time (storage is naive UTC) so the
        # frontend renders the same string directly, like the other voice pages.
        d['initiated_at'] = _utc_to_ve(d.get('initiated_at'))
        d['minutes'] = mins
        d['status_label'] = VOICE_STATUS_LABELS.get(d.get('status'), d.get('status'))
        stale.append(d)

    # 3) Callback liveness (rows written by the CDR / status handlers).
    last = None
    cb_24h = 0
    try:
        last = db.execute(
            "SELECT action, created_at, details FROM send_logs "
            "WHERE action IN ('voice_cdr','voice_cdr_status') ORDER BY id DESC LIMIT 1"
        ).fetchone()
        cb_24h = db.execute(
            "SELECT COUNT(*) AS c FROM send_logs "
            "WHERE action IN ('voice_cdr','voice_cdr_status') AND created_at >= ?",
            ((now - timedelta(hours=24)).strftime(fmt),)).fetchone()['c']
        if isinstance(last, tuple):
            last = {'action': last[0], 'created_at': last[1], 'details': last[2]}
    except Exception:
        last = None
        cb_24h = 0
    callback = {
        'last_action': (last['action'] if last else '') or '',
        'last_at': _utc_to_ve((last['created_at'] if last else '') or ''),
        'count_24h': int(cb_24h or 0),
    }

    # 4) Per-country today totals vs configured badge.
    cc_conds = []
    if scope_where != '1=1':
        cc_conds.append(scope_where)
    cc_conds.append("r.created_at >= ? AND r.created_at < ?")
    cc_rows = db.execute(
        "SELECT COALESCE(r.country,'') AS cc, COUNT(*) AS total, "
        "SUM(CASE WHEN r.status='completed' THEN 1 ELSE 0 END) AS done, "
        "SUM(CASE WHEN r.status IN ('initiated','pending') THEN 1 ELSE 0 END) AS stuck "
        "FROM voice_records r WHERE " + " AND ".join(cc_conds) + " GROUP BY COALESCE(r.country,'')",
        scope_params + [start_s, end_s]).fetchall()
    cc_agg = {}
    for r in cc_rows:
        d = dict(r) if not isinstance(r, tuple) else {'cc': r[0] or '', 'total': r[1], 'done': r[2], 'stuck': r[3]}
        cc = d['cc'] or ''
        cc_agg[cc] = {'country': cc, 'total': int(d['total'] or 0),
                      'completed': int(d['done'] or 0), 'stuck': int(d['stuck'] or 0)}
    vcs = db.execute("SELECT country, provider, api_domain, voice_appid, voice_accesskey, is_active "
                     "FROM voice_configs ORDER BY id").fetchall()
    countries = []
    for vc in vcs:
        d = _voice_cfg_to_dict(vc)
        cc = (d.get('country') or '').strip()
        b = cc_agg.get(cc, {'country': cc, 'total': 0, 'completed': 0, 'stuck': 0})
        countries.append({
            'country': cc,
            'configured': _infinity_ready(d),
            'total': b['total'],
            'completed': b['completed'],
            'stuck': b['stuck'],
        })

    return jsonify({
        'today': today,
        'stale': stale,
        'stale_cutoff_minutes': 15,
        'callback': callback,
        'countries': countries,
        'scope': 'admin' if role == 'admin' else 'team',
    })


@app.route('/l/<code>', methods=['GET'])
def short_link_redirect(code):
    """Public short-link redirect for payment/collection URLs sent in SMS."""
    from urllib.parse import urlparse
    db = get_db()
    clean = (code or '').strip().strip('/')
    try:
        row = db.execute(
            "SELECT original_url FROM short_links WHERE code=?", (clean,)
        ).fetchone()
    except Exception:
        row = None
    if not row:
        return "Enlace no valido", 404
    target = row['original_url'] if 'original_url' in row.keys() else row[0]
    # Only allow http(s) redirect targets to avoid open-redirect abuse.
    if not (target or '').lower().startswith(('http://', 'https://')):
        return "Enlace no valido", 400
    # Best-effort click counting; never block the redirect on it.
    try:
        db.execute(
            "UPDATE short_links SET hit_count = hit_count + 1, last_hit_at = "
            + ("NOW()" if db.db_type == 'postgres' else "datetime('now')")
            + " WHERE code=?",
            (clean,)
        )
        db.commit()
    except Exception:
        db.rollback()
    return redirect(target, code=302)


@app.route('/api/voice/recording', methods=['GET'])
@login_required
def voice_recording_url():
    """Return a (short-lived) recording download URL for a call.

    Uses Infinity App.Sip_Cdr.GetRecodeFile. Requires record_file from CDR.
    """
    rid = request.args.get('id', type=int)
    if not rid:
        return jsonify({'error': 'id requerido'}), 400
    db = get_db()
    scope_where = '1=1'
    scope_params = []
    if g.user['role'] == 'team_member':
        scope_where = 'created_by = ?'
        scope_params = [g.user['id']]
    elif g.user['role'] == 'team_admin':
        scope_where = 'created_by IN (SELECT id FROM users WHERE id=? OR team_creator_id=?)'
        scope_params = [g.user['id'], g.user['id']]
    row = db.execute(
        f"SELECT id, record_file, country, created_by FROM voice_records WHERE id=? AND {scope_where}",
        [rid] + scope_params
    ).fetchone()
    if not row:
        return jsonify({'error': 'Llamada no encontrada'}), 404
    record_file = (row['record_file'] if 'record_file' in row.keys() else '') or ''
    if not record_file:
        return jsonify({'error': 'Esta llamada no tiene grabacion disponible'}), 404
    rec_country = (row['country'] if 'country' in row.keys() else '') or ''
    user_country = (g.user['country'] if 'country' in g.user.keys() else '') or ''
    config = resolve_voice_config(rec_country or user_country or '')
    if (config or {}).get('provider') != 'infin8linx':
        return jsonify({'error': 'El proveedor no soporta grabaciones'}), 400
    url, err = infin8linx_get_record_url(config, record_file)
    if err:
        return jsonify({'error': err}), 502
    return jsonify({'url': url, 'record_file': record_file})


@app.route('/api/voice/cdr-recording', methods=['GET'])
@login_required
def voice_cdr_recording_url():
    """Resolve a recording URL straight from the raw CDR table (no DB id).

    The public CDR page (`/api/voice/cdr`) lists Infinity raw records that
    carry only `recordfilename`, not a `voice_records.id`, so the existing
    `/api/voice/recording?id=` endpoint cannot serve them. This endpoint takes
    `country` (mx/co/pe, must resolve to a REAL Infinity config) + `record`
    (the recordfilename) and returns the short-lived download URL.
    Login required: the CDR table itself is public read-only, but recordings
    are sensitive so their URLs stay behind auth.
    """
    record = (request.args.get('record') or '').strip()
    if not record:
        return jsonify({'error': 'record (recordfilename) requerido'}), 400
    cfg, err_resp, err_code = _voice_cdr_require_infinity(request.args.get('country'))
    if err_resp is not None:
        return err_resp, err_code
    url, err = infin8linx_get_record_url(cfg, record)
    if err:
        return jsonify({'error': err}), 502
    return jsonify({'url': url, 'record_file': record, 'country': cfg.get('country') or ''})


@app.route('/api/voice/query-status', methods=['POST'])
@login_required
def voice_query_status_route():
    data = request.get_json() or {}
    call_sid = (data.get('call_sid') or '').strip()
    record_id = data.get('id')
    if not call_sid and record_id:
        db = get_db()
        row = db.execute("SELECT call_sid FROM voice_records WHERE id=?", (record_id,)).fetchone()
        if row:
            call_sid = row['call_sid'] or ''
    if not call_sid:
        return jsonify({'error': 'call_sid requerido'}), 400
    if not call_sid.startswith('INF'):
        return jsonify({
            'success': True,
            'status': 'initiated',
            'live_status_supported': False,
            'message': 'No se pudo consultar el estado en tiempo real; proveedor no soportado o llamada simulada.'
        }), 200

    # INF identifies the provider. Resolve credentials by the record's country
    # inside voice_query_status, never by the first active account.
    info = voice_query_status(call_sid, {'provider': 'infin8linx'})
    if not info:
        return jsonify({
            'success': True,
            'status': 'initiated',
            'live_status_supported': False,
            'message': 'No se pudo consultar el estado en tiempo real con Infinity.'
        }), 200
    result = _voice_save_bill(info['row'], info['bill'], info['country'], callback=False)
    return jsonify(success=True, price=info['price'], **result)


@app.route('/api/config/voice', methods=['GET'])
@admin_required
def voice_get_config():
    # List all per-country voice configs (like sms_api_configs).
    return jsonify({'configs': list_voice_configs()})


@app.route('/api/config/voice', methods=['POST'])
@admin_required
def voice_create_config():
    data = request.get_json() or {}
    name = (data.get('name') or '').strip()
    country = normalize_country(data.get('country'))
    if not name:
        return jsonify({'error': 'Nombre es requerido'}), 400
    if not country:
        return jsonify({'error': 'Pais invalido (use mx/co/pe)'}), 400
    db = get_db()
    exists = db.execute("SELECT id FROM voice_configs WHERE country = ?", (country,)).fetchone()
    if exists:
        return jsonify({'error': 'Ya existe una configuracion para este pais'}), 409
    cursor = db.execute(
        "INSERT INTO voice_configs (name, country, provider, is_active) VALUES (?, ?, 'infin8linx', ?)",
        (name, country, True)
    )
    db.commit()
    return jsonify({'message': 'Configuracion creada', 'id': cursor.lastrowid}), 201


@app.route('/api/config/voice/<int:config_id>', methods=['PUT'])
@admin_required
def voice_update_config(config_id):
    data = request.get_json() or {}
    db = get_db()
    row = db.execute("SELECT * FROM voice_configs WHERE id = ?", (config_id,)).fetchone()
    if not row:
        return jsonify({'error': 'Configuracion no encontrada'}), 404
    row = dict(row)
    name = (data.get('name') or row.get('name') or '').strip()
    country = normalize_country(data.get('country', row.get('country')))
    provider = (data.get('provider') or row.get('provider') or 'infin8linx').strip().lower()
    if provider not in ('simulation', 'infin8linx'):
        return jsonify({'error': 'Proveedor invalido'}), 400
    api_domain = (data.get('api_domain') if 'api_domain' in data else row.get('api_domain')) or ''
    # Normalize: store host[:port] without scheme so the UI stays clean;
    # _voice_api_url() prepends https:// on every request.
    api_domain = api_domain.strip()
    if api_domain.startswith(('http://', 'https://')):
        api_domain = re.sub(r'^https?://', '', api_domain)
    api_domain = api_domain.rstrip('/')
    voice_appid = (data.get('voice_appid') if 'voice_appid' in data else row.get('voice_appid')) or ''
    from_number = (data.get('from_number') if 'from_number' in data else row.get('from_number')) or ''
    dest_prefix_raw = data.get('dest_prefix') if 'dest_prefix' in data else row.get('dest_prefix')
    dest_prefix = ''.join(ch for ch in str(dest_prefix_raw or '') if ch.isdigit())
    new_ak = data.get('voice_accesskey')
    if new_ak is not None and new_ak.strip() == '':
        voice_accesskey = row.get('voice_accesskey') or ''  # write-only: keep
    elif new_ak is not None:
        voice_accesskey = new_ak.strip()
    else:
        voice_accesskey = row.get('voice_accesskey') or ''
    is_active = 1 if data.get('is_active', True) else 0
    # Keep the legacy database marker for incomplete credentials. Calls are disabled.
    provider = 'infin8linx' if (api_domain.strip() and voice_appid.strip() and voice_accesskey.strip()) else 'simulation'

    token_reset = (
        ('voice_appid' in data and (voice_appid or '') != (row.get('voice_appid') or ''))
        or (new_ak is not None and new_ak.strip() != '')
    )
    sets = ("name=?, country=?, provider=?, api_domain=?, voice_appid=?, voice_accesskey=?,"
            " from_number=?, dest_prefix=?, is_active=?, updated_at=datetime('now')")
    params = [name, country, provider, api_domain.strip(), voice_appid.strip(),
              voice_accesskey, from_number.strip(), dest_prefix, is_active]
    if token_reset:
        sets += ", voice_token='', voice_token_expiry=0"
        _INFIN_TOKEN_CACHE.pop('vcfg:%s' % config_id, None)
    params.append(config_id)
    db.execute("UPDATE voice_configs SET " + sets + " WHERE id=?", params)
    db.commit()
    return jsonify({
        'message': 'Configuracion actualizada',
        'provider': provider,
        'configured': bool(is_active and provider == 'infin8linx'),
    })


@app.route('/api/config/voice/<int:config_id>', methods=['DELETE'])
@admin_required
def voice_delete_config(config_id):
    db = get_db()
    db.execute("DELETE FROM voice_configs WHERE id=?", (config_id,))
    db.commit()
    _INFIN_TOKEN_CACHE.pop('vcfg:%s' % config_id, None)
    return jsonify({'message': 'Configuracion eliminada'})


@app.route('/api/config/voice/test', methods=['POST'])
@admin_required
def voice_test_config():
    """Validate Infinity credentials for a given config id or country."""
    data = json_body()
    pull_requested = bool(data.get('pull'))
    config_id = data.get('config_id')
    db = get_db()
    if config_id:
        row = db.execute("SELECT * FROM voice_configs WHERE id = ?", (config_id,)).fetchone()
        if not row:
            return jsonify({'error': 'Configuracion no encontrada'}), 404
        cfg = dict(row)
        cfg['provider'] = (cfg.get('provider') or '').lower()
    else:
        country = normalize_country(data.get('country') or request.args.get('country'))
        cfg = resolve_voice_config(country)
    if not cfg or not is_voice_configured(cfg.get('country')):
        return jsonify({'error': 'API de voz no configurada para este pais'}), 400
    if cfg['provider'] == 'infin8linx':
        raw_domain = (cfg.get('api_domain') or '').strip()
        appid = (cfg.get('voice_appid') or '').strip()
        accesskey = (cfg.get('voice_accesskey') or '').strip()
        if not (raw_domain and appid and accesskey):
            return jsonify({'error': 'Faltan URL, AppID o AccessKey para probar'}), 400
        # Probe connectivity over https then http (whichever answers first).
        scheme, resp, conn_err = _voice_probe_host(cfg, appid, accesskey, timeout=10)
        if not scheme:
            return jsonify({
                'error': (conn_err or 'No se pudo conectar') +
                         '. Verifique que el servidor tenga salida al host/puerto '
                         '(firewall/security group) y que la URL sea correcta.'
            }), 400
        # Parse the answer from the reachable endpoint.
        try:
            data = resp.json() if resp is not None else {}
        except Exception:
            return jsonify({'error': 'Respuesta no JSON en %s://%s (revisar URL/puerto)'
                                     % (scheme, re.sub(r'^https?://', '', raw_domain))}), 400
        if int(data.get('ret', 0)) != 200:
            return jsonify({'error': str(data.get('msg') or ('HTTP %s - revisar credenciales/URL' % (resp.status_code if resp else '?')))[:300]}), 400
        body = data.get('data') or {}
        if int(body.get('status', 1)) != 0:
            errs = body.get('errors') or {}
            return jsonify({'error': str(body.get('desc') or errs.get('codemsg') or 'Credenciales rechazadas')[:300]}), 400
        token = ((body.get('result') or {}).get('token') or '').strip()
        if not token:
            return jsonify({'error': 'El servidor no devolvio token'}), 400
        # Persist the working scheme + token so real calls use the right protocol.
        try:
            db.execute(
                "UPDATE voice_configs SET voice_scheme = ?, voice_token = ?, "
                "voice_token_expiry = ? WHERE id = ?",
                (scheme, token, int(time.time()) + 12 * 3600, cfg['id']))
            db.commit()
        except Exception:
            pass
        _INFIN_TOKEN_CACHE[_token_cache_key(cfg)] = {
            'token': token, 'expiry': int(time.time()) + 12 * 3600}
        if pull_requested:
            # Data-call probe: after a successful login, pull a small sample of
            # records via App.Sip_Cdr.GetBill to prove the CDR endpoint works.
            try:
                fresh = db.execute(
                    "SELECT * FROM voice_configs WHERE id=?", (cfg['id'],)).fetchone()
                fresh_cfg = dict(fresh) if fresh else cfg
                # Infinity interpreta starttime/endtime en SU zona horaria local
                # (_voice_server_tz_hours, default +8) — igual que en cdr/consulta
                # activa. Enviar UTC crudo desplazaria la ventana 8h y el probe
                # podria no ver llamadas recientes; aqui expresamos "ahora" en la
                # hora del operador.
                _op_now = datetime.utcnow() + timedelta(hours=_voice_server_tz_hours())
                w_start = (_op_now - timedelta(days=7)).strftime('%Y-%m-%d %H:%M:%S')
                w_end = (_op_now + timedelta(minutes=1)).strftime('%Y-%m-%d %H:%M:%S')
                bills, total, berr = infin8linx_get_records(
                    fresh_cfg, w_start, w_end, page=1, perpage=3,
                    syncflag=3, direction=3, callmethod=3)
                if berr:
                    app.logger.warning('[voice-test] login OK but GetBill failed: %s', berr[:200])
                    return jsonify({
                        'success': False,
                        'error': 'Login OK, pero al leer registros: %s' % berr
                    }), 400
                sample = []
                for b in (bills or [])[:3]:
                    sample.append({
                        'uuid': b.get('uuid'),
                        'extnumber': b.get('extnumber'),
                        'destnumber': b.get('destnumber'),
                        'starttime': b.get('starttime'),
                        'endtime': b.get('endtime'),
                        'billsec': b.get('billsec'),
                        'hangupcause': b.get('hangupcause'),
                        'customuuid': b.get('customuuid'),
                    })
                return jsonify({
                    'success': True, 'pull': True, 'totalitems': total,
                    'sample': sample,
                    'message': 'Conexion OK con Infinity; %d registros disponibles '
                               '(mostrando %d).' % (total, len(sample))
                })
            except Exception as e:  # noqa: BLE001
                app.logger.warning('[voice-test] pull exception: %s', str(e)[:200])
                return jsonify({'success': False,
                                'error': 'Error al leer registros: ' + str(e)[:300]}), 400
        label = COUNTRY_LABELS.get(cfg.get('country'), 'General')
        return jsonify({'success': True,
                        'message': 'Conexion OK con Infinity (%s) via %s' % (label, scheme.upper()),
                        'scheme': scheme,
                        'token_preview': (token[:6] + '...' + token[-4:]) if len(token) > 12 else 'OK'})
    return jsonify({'error': 'Proveedor no soportado'}), 400


# ---------------------------------------------------------------------------
# Extensions management (separate page)
# ---------------------------------------------------------------------------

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
    cc = _phone_country(db,user)
    if not cc or not user['extnumber']:
        return jsonify(error='Sin extensión autorizada / 暂无可用分机'),403
    rows = db.execute("""SELECT e.id,e.extnumber,s.ciphertext FROM extensions e
        JOIN users u ON u.id=e.assigned_to AND LOWER(TRIM(u.extnumber))=LOWER(TRIM(e.extnumber))
        LEFT JOIN extension_secrets s ON s.extension_id=e.id
        WHERE u.id=? AND e.country=? AND u.team_creator_id=? AND u.role='team_member'
        AND u.is_active=1 AND u.deleted_at IS NULL AND u.session_token=?""",
        (user['id'],cc,user['team_creator_id'],session['session_token'])).fetchall()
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
        if not _extensions_mark_assigned(number,uid,cc):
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


# ============================================================
# Email (Correo empresarial via SMTP)
# ============================================================

EMAIL_PROVIDER_PRESETS = {
    'microsoft365': {'label': 'Microsoft 365 (Outlook)', 'host': 'smtp.office365.com', 'port': 587, 'use_ssl': False, 'use_tls': True},
    'gmail':         {'label': 'Google Workspace (Gmail)', 'host': 'smtp.gmail.com', 'port': 465, 'use_ssl': True, 'use_tls': False},
    'ses':           {'label': 'Amazon SES', 'host': 'email-smtp.us-east-1.amazonaws.com', 'port': 587, 'use_ssl': False, 'use_tls': True},
    'mailgun':       {'label': 'Mailgun', 'host': 'smtp.mailgun.org', 'port': 587, 'use_ssl': False, 'use_tls': True},
    'sendgrid':      {'label': 'SendGrid', 'host': 'smtp.sendgrid.net', 'port': 587, 'use_ssl': False, 'use_tls': True},
    'tencent':       {'label': 'Tencent Exmail', 'host': 'smtp.exmail.qq.com', 'port': 465, 'use_ssl': True, 'use_tls': False},
    'aliyun':        {'label': 'Aliyun Enterprise', 'host': 'smtp.qiye.aliyun.com', 'port': 465, 'use_ssl': True, 'use_tls': False},
    'custom':        {'label': 'Otro / Personalizado', 'host': '', 'port': 587, 'use_ssl': False, 'use_tls': True},
}

EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')


def _row_with_dates(row, date_cols):
    """Return a dict(row) with datetime columns normalized to the
    'YYYY-MM-DD HH:MM:SS' string the SPA parses. SQLite already returns such
    strings; PostgreSQL returns datetime objects that Flask would otherwise
    JSON-serialize as RFC-822 (new Date() then shows 'Invalid Date')."""
    d = dict(row)
    for k in date_cols:
        v = d.get(k)
        if isinstance(v, datetime):
            d[k] = v.strftime('%Y-%m-%d %H:%M:%S')
        elif isinstance(v, str) and '.' in v:
            # SQLite may return 'YYYY-MM-DD HH:MM:SS.ffffff'; drop fractional seconds
            head = v.split('.', 1)[0]
            if len(head) == 19:
                d[k] = head
    return d


def get_email_config_row():
    db = get_db()
    return db.execute("SELECT * FROM email_config ORDER BY id LIMIT 1").fetchone()


def get_email_config():
    row = get_email_config_row()
    if not row:
        return None
    return dict(row)


def get_email_fixed_template_row():
    """Single-row fixed-email-template config (id=1). Returns None when the
    row has never been written (no fixed template configured yet)."""
    db = get_db()
    return db.execute("SELECT * FROM email_fixed_template WHERE id=1").fetchone()


def get_email_fixed_template():
    row = get_email_fixed_template_row()
    if not row:
        return None
    return dict(row)


EMAIL_PAUSED = 'El envio de correos esta pausado por el administrador.'


def email_paused(cfg):
    return bool(cfg and not cfg.get('is_active'))


def is_email_configured(cfg):
    return bool(cfg and not email_paused(cfg) and cfg.get('host') and cfg.get('username') and cfg.get('password')
                and cfg.get('from_email'))


def _app_senders_map(team_creator_id=None):
    """Active APP name -> {from_email, from_name} (keys lower-cased/stripped).

    With team_creator_id given (a team_admin's id), only that team's own
    mappings are returned. With None, only the global defaults (NULL team) are
    returned. The enqueue path combines both (team first, then global fallback).
    """
    db = get_db()
    if team_creator_id is None:
        rows = db.execute(
            "SELECT app_name, from_email, from_name FROM email_app_senders "
            "WHERE is_active=1 AND team_creator_id IS NULL"
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT app_name, from_email, from_name FROM email_app_senders "
            "WHERE is_active=1 AND team_creator_id=?",
            (team_creator_id,)
        ).fetchall()
    out = {}
    for r in rows:
        email = (r['from_email'] or '').strip()
        if not email:
            continue
        out[(r['app_name'] or '').strip().lower()] = {
            'from_email': email,
            'from_name': (r['from_name'] or '').strip(),
        }
    return out


def _mail_baseline(db):
    row = db.execute("SELECT micros FROM mail_billing_baseline WHERE id=1").fetchone()
    if not row:
        raise RuntimeError('Missing historical email rate')
    return int(row['micros'])


# Keep the number of legacy rows separate. A captured zero is an actual rate.
def _mail_amounts(alias):
    return f"""SUM(CASE WHEN {alias}.status='sent' AND {alias}.billed_micros IS NULL
                         THEN 1 ELSE 0 END) AS legacy_n,
               SUM(CASE WHEN {alias}.status='sent' THEN COALESCE({alias}.billed_micros,0)
                         ELSE 0 END) AS captured_micros"""


def _mail_micros(row, baseline):
    return int(row['legacy_n'] or 0)*baseline + int(row['captured_micros'] or 0)


def get_email_unit_price():
    """Precio unitario global por correo (email_config.unit_price). 0 si no hay."""
    row = get_email_config_row()
    if row and 'unit_price' in row.keys() and row['unit_price'] is not None:
        try:
            return round(float(row['unit_price']), 6)
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def _apply_unsub_headers(msg, sender_email, to_email, body_html):
    """Add RFC 8058 one-click unsubscribe headers + a visible footer link.
    Returns the (possibly extended) body_html; no-op when the public base URL
    is unknown. Shared by the bulk worker (_build_email_message) and the
    config-page test send (send_email_via_smtp) so both emit exactly the
    headers Gmail checks."""
    unsub = _unsub_url(to_email)
    if not unsub:
        return body_html
    msg['List-Unsubscribe'] = f'<{unsub}>' + (f', <mailto:{sender_email}?subject=unsubscribe>' if sender_email else '')
    msg['List-Unsubscribe-Post'] = 'List-Unsubscribe=One-Click'
    return (body_html or '') + (
        '<p style="font-size:12px;color:#888;margin-top:24px;">'
        'Si no deseas recibir mas correos, puedes '
        f'<a href="{unsub}">cancelar la suscripcion aqui</a>.</p>')


def send_email_via_smtp(cfg, to_email, subject, body_html, from_email=None, from_name=None):
    """Send one email through SMTP. Raises on failure. Returns (ok, error).

    from_email/from_name optionally override the configured default sender
    (used when testing a per-APP sender address)."""
    import smtplib
    from email.message import EmailMessage
    msg = EmailMessage()
    sender_name = (from_name if from_name is not None else (cfg.get('from_name') or '')).strip()
    sender_email = (from_email or cfg.get('from_email') or '').strip()
    msg['From'] = f'{sender_name} <{sender_email}>' if sender_name else sender_email
    msg['To'] = to_email
    msg['Subject'] = subject
    # Same RFC 8058 one-click unsubscribe headers as bulk sends, so the config
    # page test button verifies exactly what Gmail checks.
    body_html = _apply_unsub_headers(msg, sender_email, to_email, body_html)
    # SES Configuration Set tag, mirroring bulk sends (see _build_email_message).
    ses_cfg = (os.environ.get('SES_CONFIGURATION_SET') or '').strip()
    ses_host = (cfg.get('host') or '').strip().lower()
    if ses_cfg and ('amazonses.com' in ses_host or ses_host.startswith('email-smtp')):
        msg['X-SES-CONFIGURATION-SET'] = ses_cfg
    # Plain text fallback: strip tags minimally.
    plain = re.sub(r'<br\s*/?>', '\n', body_html or '')
    plain = re.sub(r'</p\s*>', '\n', plain, flags=re.I)
    plain = re.sub(r'<[^>]+>', '', plain)
    msg.set_content(plain.strip() or body_html or '')
    msg.add_alternative(body_html or '', subtype='html')

    host = cfg['host'].strip()
    port = int(cfg.get('port') or 587)
    use_ssl = bool(cfg.get('use_ssl'))
    use_tls = bool(cfg.get('use_tls'))
    if use_ssl:
        server = smtplib.SMTP_SSL(host, port, timeout=25)
    else:
        server = smtplib.SMTP(host, port, timeout=25)
    try:
        server.ehlo()
        if use_tls and not use_ssl:
            server.starttls()
            server.ehlo()
        server.login(cfg['username'].strip(), cfg.get('password') or '')
        if email_paused(get_email_config()):
            raise RuntimeError(EMAIL_PAUSED)
        if not _test_recipient_allowed(cfg,to_email):
            raise RuntimeError('Destinatario de prueba no permitido')
        server.send_message(msg)
    finally:
        try:
            server.quit()
        except Exception:
            pass
    return True, ''


def _email_html_body(plain):
    """Turn plain-text-with-vars into a simple styled HTML email."""
    esc = (plain or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    esc = esc.replace('\n', '<br>')
    return (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;'
        'color:#1E293B;line-height:1.6;">' + esc + '</div>'
    )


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
    cfg.pop('password', None)
    cfg['is_active'] = bool(cfg['is_active'])
    cfg['configured'] = is_email_configured(cfg)
    cfg['has_password'] = bool(get_email_config_row()['password'])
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
    password = data.get('password')  # None/'' => keep existing

    db = get_db()
    row = get_email_config_row()
    now = datetime.utcnow()
    if row:
        new_pwd = row['password']
        if password not in (None, ''):
            new_pwd = password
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
             password or '', from_email, from_name, unit_price, data.get('is_active', True), now)
        )
    db.commit()
    invalidate_stats_cache()
    return jsonify({'message': 'Configuracion de correo guardada'})


def _test_recipient_allowed(cfg,to_email):
    addr = to_email.strip().lower()
    if mail_guard.strict(cfg):
        allowed = {s.strip().lower() for s in os.getenv('MAIL_TEST_ADDRESSES','').split(',')}
        if addr not in allowed or mail_guard.held(addr) or not mail_guard.ready(get_db(),cfg):
            return False
    return not mail_guard.blocked(get_db(),addr)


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
        return jsonify({'error': f'No se pudo enviar: {str(e)}'}), 400


# ----- Per-APP sender addresses (direcciones de envio por APP) -------------
def _sender_scope(user):
    """Team isolation for APP->sender mappings.
    Returns (own_team_id, is_admin). own_team_id is None for admins (see all).
    For a team_admin it is their own id; for a member / custom role it is their
    team admin's id (users.team_creator_id), so members see the SAME app set their
    team admin configured instead of an empty scope (which previously made the
    contact editor APP dropdown and the Excel template show no apps)."""
    if user['role'] == 'admin':
        return None, True
    if user['role'] == 'team_admin':
        return user['id'], False
    leader_id = user.get('team_creator_id')
    return (leader_id if leader_id else user['id']), False


def _sender_team_clause(own_team_id):
    """SQL scope fragment for listing. Admin (own_team_id None) sees all rows;
    a team_admin sees its own team's rows + the global default (NULL team) rows
    read-only (marked team_creator_id is None)."""
    if own_team_id is None:
        return '1=1', ()
    return '(team_creator_id IS NULL OR team_creator_id = ?)', (own_team_id,)


def _sender_can_edit(db, sid, own_team_id, is_admin):
    """Whether the current user may modify the given sender row.
    admin:yes; team_admin: rows owned by their team (team_creator_id = own id)
    plus the global system-default rows (team_creator_id IS NULL), so they can
    maintain every row they see in their list."""
    row = db.execute("SELECT team_creator_id FROM email_app_senders WHERE id=?", (sid,)).fetchone()
    if not row:
        return None, False
    if is_admin:
        return row, True
    tc = row['team_creator_id']
    return row, (tc == own_team_id or tc is None)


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


# Columns accepted in the bulk-upload file (header, lower-cased, es/en aliases).
_SENDER_BULK_HEADERS = {
    'app': ('app', 'app_name', 'nombre app', 'nombre de la app', 'aplicacion', 'appname'),
    'email': ('correo', 'correo remitente', 'email', 'from_email', 'remitente', 'correo electronico', 'e-mail'),
    'name': ('nombre remitente', 'nombre remitente (opcional)', 'from_name', 'nombre', 'alias', 'display name'),
    'active': ('activa', 'activo', 'estado', 'is_active', 'active', 'status'),
}


def _sender_bulk_header_map(fieldnames):
    """Map canonical keys (app/email/name/active) -> actual CSV column name."""
    mapping = {}
    norm = {}
    for f in fieldnames or []:
        key = ' '.join(str(f or '').strip().lower().split())
        norm[key] = f
    for canon, aliases in _SENDER_BULK_HEADERS.items():
        for a in aliases:
            if a in norm:
                mapping[canon] = norm[a]
                break
    return mapping


def _sender_active_from_value(val):
    """Interpret an "activa" cell. Defaults to active for blank/unrecognized."""
    if val is None:
        return True
    s = str(val).strip().lower()
    if s in ('', 'activa', 'activo', 'si', 's', 'yes', 'y', 'true', '1', 'verdadero'):
        return True
    if s in ('inactiva', 'inactivo', 'no', 'n', 'no activa', 'false', '0', 'falso'):
        return False
    return True


def _parse_sender_bulk_rows(file_storage):
    """Parse an uploaded .xlsx/.csv/.txt into a list of dicts
    {app_name, from_email, from_name, is_active}. Raises ValueError (Spanish) on
    structural failures. Per-row validation happens in the inserter so the
    response can report every bad row instead of failing the whole file.
    """
    filename = (file_storage.filename or '').lower()
    rows = []
    if filename.endswith('.xlsx'):
        try:
            from openpyxl import load_workbook
        except ImportError:
            raise ValueError('El servidor no tiene openpyxl instalado')
        try:
            wb = load_workbook(file_storage, read_only=True, data_only=True)
        except Exception as e:
            raise ValueError('No se pudo leer el archivo Excel: %s' % e)
        ws = wb.worksheets[0]
        iterator = ws.iter_rows(values_only=True)
        try:
            header = next(iterator)
        except StopIteration:
            return rows
        heads = [('' if c is None else str(c).strip()) for c in header]
        # Build a positional mapping by matching header text.
        pos = {}
        lower_heads = [' '.join(h.lower().split()) for h in heads]
        for canon, aliases in _SENDER_BULK_HEADERS.items():
            for a in aliases:
                if a in lower_heads:
                    pos[canon] = lower_heads.index(a)
                    break
        if 'app' not in pos or 'email' not in pos:
            raise ValueError('El archivo debe contener columnas "APP" y "Correo remitente" en la primera fila.')
        for r in iterator:
            if r is None:
                continue
            def _cell(key):
                idx = pos.get(key)
                if idx is None or idx >= len(r) or r[idx] is None:
                    return ''
                return str(r[idx]).strip()
            app_name = _cell('app')
            email = _cell('email')
            if not app_name and not email:
                continue
            rows.append({
                'app_name': app_name,
                'from_email': email,
                'from_name': _cell('name'),
                'is_active': _sender_active_from_value(_cell('active') if 'active' in pos else None),
            })
        return rows
    if filename.endswith('.xls'):
        raise ValueError('El formato .xls (Excel antiguo) no es compatible. Guarde el archivo como .xlsx y vuelva a intentarlo.')
    # CSV / TXT
    try:
        raw = file_storage.read()
        text = raw.decode('utf-8-sig', errors='replace') if isinstance(raw, (bytes, bytearray)) else str(raw)
    except Exception as e:
        raise ValueError('No se pudo leer el archivo: %s' % e)
    import csv as _csv
    import io as _io
    # Sniff the delimiter (comma or semicolon, common in es-LOC Excel CSVs).
    sample = text[:2048]
    try:
        dialect = _csv.Sniffer().sniff(sample, delimiters=',;\t')
        delimiter = dialect.delimiter
    except Exception:
        delimiter = ';' if sample.count(';') > sample.count(',') else ','
    reader = _csv.DictReader(_io.StringIO(text), delimiter=delimiter)
    mapping = _sender_bulk_header_map(reader.fieldnames)
    if 'app' not in mapping or 'email' not in mapping:
        raise ValueError('El archivo debe contener columnas "APP" y "Correo remitente" en la primera fila.')
    for row in reader:
        app_name = (row.get(mapping['app']) or '').strip()
        email = (row.get(mapping['email']) or '').strip()
        if not app_name and not email:
            continue
        from_name = (row.get(mapping['name']) or '').strip() if 'name' in mapping else ''
        is_active = _sender_active_from_value(row.get(mapping['active'])) if 'active' in mapping else True
        rows.append({
            'app_name': app_name,
            'from_email': email,
            'from_name': from_name,
            'is_active': is_active,
        })
    return rows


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


def _email_scope_where(user, alias='r', mode='auto'):
    """Visibility scope for email records, mirroring SMS/voice. mode: auto|own|team."""
    return _scope_where(alias, user['id'], user['role'], mode)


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


_SMS_PRICING_ENGINE_HINT = get_db_type()

def _ensure_sms_pricing_table():
    """Idempotent self-healing guard: if the sms_billing_prices table is missing
    (e.g. production Postgres that was never re-bootstrapped after the feature
    shipped), create it on the fly so the Facturacion page works without waiting
    for a container restart. Returns True when the table is guaranteed present."""
    db = get_db()
    try:
        db.execute("SELECT 1 FROM sms_billing_prices LIMIT 1").fetchone()
        return True
    except Exception as e:
        # Backends differ in the exception type; match on the message text.
        msg = str(e).lower()
        if 'does not exist' not in msg and 'no such table' not in msg and 'undefinedtable' not in msg:
            return False
    if _SMS_PRICING_ENGINE_HINT == 'postgres':
        try:
            db.execute("""
                CREATE TABLE IF NOT EXISTS sms_billing_prices (
                    id SERIAL PRIMARY KEY,
                    country VARCHAR(20) NOT NULL UNIQUE,
                    country_name VARCHAR(40) DEFAULT '',
                    unit_price NUMERIC(14,4) NOT NULL DEFAULT 0,
                    is_active BOOLEAN DEFAULT TRUE,
                    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
                )
            """)
            db.commit()
            return True
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            return False
    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS sms_billing_prices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                country TEXT NOT NULL UNIQUE,
                country_name TEXT DEFAULT '',
                unit_price REAL NOT NULL DEFAULT 0,
                is_active INTEGER DEFAULT 1,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        db.commit()
        return True
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return False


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


def _resolve_email_send_targets(user, mode, contact_ids, group_id):
    """Resolve bulk-email targets (contacts with a valid, deduped email).

    Shared by /api/email/send and /api/email/sender-preview so both always see
    the exact same recipient set. Returns (targets, None) or (None, (msg, code));
    targets is a list of (contact dict, email)."""
    db = get_db()
    if mode == 'group' and group_id:
        where, params = _contact_scope_for_group('c', user['id'], user['role'], group_id)
        rows = db.execute(
            f"SELECT c.id, c.name, c.phone, c.email, c.app_name, c.amount, c.discount_amount, c.payment_link, c.notes, c.remark, c.created_by "
            f"FROM contacts c WHERE c.group_id=? AND COALESCE(c.email,'')<>'' AND {where}",
            [int(group_id)] + params
        ).fetchall()
    else:
        if not isinstance(contact_ids, list) or not contact_ids:
            return None, ('Selecciona al menos un contacto con correo', 400)
        where, params = _contact_visible_where('c')
        ph = ','.join(['?'] * len(contact_ids))
        rows = db.execute(
            f"SELECT c.id, c.name, c.phone, c.email, c.app_name, c.amount, c.discount_amount, c.payment_link, c.notes, c.remark, c.created_by "
            f"FROM contacts c WHERE c.id IN ({ph}) AND COALESCE(c.email,'')<>'' AND {where}",
            [int(x) for x in contact_ids] + params
        ).fetchall()

    targets = []
    seen = set()
    for r in rows:
        email = (r['email'] or '').strip()
        if not EMAIL_RE.match(email) or email.lower() in seen:
            continue
        seen.add(email.lower())
        targets.append((dict(r), email))
    if not targets:
        return None, ('Ningun contacto valido con correo electronico', 400)
    return targets, None


def _make_email_sender_resolver(db, user, cfg):
    """Per-contact From-address resolver, shared by /api/email/send (enqueue)
    and /api/email/sender-preview so the preview always matches the real send.

    Precedence per contact: the contact-owner team's APP mapping -> the global
    (NULL-team) APP mapping -> the SMTP default From."""
    global_senders = _app_senders_map(None)
    team_cache = {}

    def _owner_team(owner_id):
        """Team-unit id that owns a contact: the team_admin's own id for any
        contact in their team. None => no team (only global mappings apply)."""
        if user['role'] == 'admin':
            # Admin-owned contacts have no team; only global applies.
            if owner_id is None:
                return None
            if owner_id in team_cache:
                return team_cache[owner_id]
            # A member owner's unit is their team_creator_id; a team_admin
            # owner IS the unit root (team_creator_id NULL) -> their own id.
            own = db.execute(
                "SELECT team_creator_id FROM users WHERE id=?", (owner_id,)
            ).fetchone()
            tid = (own['team_creator_id'] or owner_id) if own else None
            team_cache[owner_id] = tid
            return tid
        if user['role'] == 'team_admin':
            return user['id']
        # Member/custom role: mappings are keyed by their leader's team id —
        # NOT the member's own id.
        return user.get('team_creator_id')

    def resolve_sender(c):
        key = (c.get('app_name') or '').strip().lower()
        if key:
            team = _owner_team(c.get('created_by'))
            if team is not None:
                team_map = _app_senders_map(team)
                if key in team_map:
                    return team_map[key]['from_email'], team_map[key]['from_name']
            if key in global_senders:
                return global_senders[key]['from_email'], global_senders[key]['from_name']
        if cfg:
            return ((cfg.get('from_email') or '').strip(), (cfg.get('from_name') or '').strip())
        return '', ''

    return resolve_sender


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


def _email_job_dict(row):
    d = dict(row)
    d['processed'] = (d['sent'] or 0) + (d['failed'] or 0) + (d['suppressed'] or 0)
    deliverable = max(0, (d['total'] or 0) - (d['suppressed'] or 0))
    d['progress'] = round(100.0 * ((d['sent'] or 0) + (d['failed'] or 0)) / deliverable, 1) if deliverable else 100.0
    d['simulated'] = bool(d['simulated'])
    return d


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


# ----- Background email queue worker ---------------------------------------
EMAIL_QUEUE_LOCK_ID = 73190452
EMAIL_QUEUE_POLL_SECONDS = int(os.environ.get('EMAIL_QUEUE_POLL_SECONDS', '10') or 10)
EMAIL_WORKERS = max(1, int(os.environ.get('EMAIL_WORKERS', '4') or 4))
EMAIL_MAX_ATTEMPTS = max(1, int(os.environ.get('EMAIL_MAX_ATTEMPTS', '3') or 3))
# Conservative global send rate (emails/second) shared across the thread pool.
EMAIL_RATE_PER_SEC = max(1, int(os.environ.get('EMAIL_RATE_PER_SEC', '12') or 12))


class _PersistentSmtp:
    """One authenticated SMTP connection reused across many messages, with
    no automatic replay after an ambiguous SMTP result."""
    def __init__(self, cfg):
        import smtplib
        self._smtplib = smtplib
        self.cfg = cfg
        self.server = None

    def _connect(self):
        cfg = self.cfg
        if cfg.get('use_ssl'):
            server = self._smtplib.SMTP_SSL(cfg['host'].strip(), int(cfg.get('port') or 465), timeout=30)
        else:
            server = self._smtplib.SMTP(cfg['host'].strip(), int(cfg.get('port') or 587), timeout=30)
        server.ehlo()
        if cfg.get('use_tls') and not cfg.get('use_ssl'):
            server.starttls()
            server.ehlo()
        server.login(cfg['username'].strip(), cfg.get('password') or '')
        self.server = server

    # Bound simultaneous short-lived status reads to one loan per process.
    _status_lock = threading.Lock()

    def _still_active(self):
        # A pause can occur during rate limiting, login or reconnect.
        # Do not share the queue coordinator's connection between threads.
        try:
            with self._status_lock, app.app_context():
                current = get_email_config()
                return is_email_configured(current) and current['updated_at'] == self.cfg['updated_at']
        except Exception:
            app.logger.exception('SMTP state unavailable, deferring delivery')
            return False

    def send(self, msg, rid, addr):
        if self.server is None:
            if not self._still_active():
                return 'deferred'
            self._connect()
        with self._status_lock, app.app_context():
            db = get_db()
            current = get_email_config()
            if not is_email_configured(current) or current['updated_at'] != self.cfg['updated_at']:
                return 'deferred'
            operator = db.execute(
                "SELECT b.settings FROM email_records r JOIN business_access b ON b.uid=r.created_by "
                "WHERE r.id=?", (rid,)).fetchone()
            if operator and json.loads(operator['settings']).get('mail') is False:
                return 'suppressed'
            decision = mail_guard.claim(db, rid, addr, current, get_email_fixed_template())
            if decision != 'claimed':
                db.rollback()
                return decision
            db.commit()
        # The peer may have accepted DATA even when the final ACK was lost.
        # Never reconnect and resubmit an ambiguous delivery.
        try:
            self.server.send_message(msg)
        except (self._smtplib.SMTPDataError, self._smtplib.SMTPRecipientsRefused) as exc:
            # Apply explicit mailbox/policy rejects immediately, even without SNS.
            if isinstance(exc, self._smtplib.SMTPRecipientsRefused):
                code, detail = next(iter(exc.recipients.values()), (0, b''))
            else:
                code, detail = exc.smtp_code, exc.smtp_error
            if 500 <= code < 600:
                diagnostic = str(detail).upper()
                reason = None
                if 'HM08' in diagnostic or '5.7.1' in diagnostic:
                    reason = mail_guard.reason_for('Bounce', {}, diagnostic)
                elif '5.1.1' in diagnostic:
                    reason = 'bounce'
                elif '5.2.2' in diagnostic:
                    reason = 'full'
                if reason:
                    with app.app_context():
                        db = get_db()
                        mail_guard.add_block(db, addr.strip().lower(), reason)
                        db.commit()
            raise
        return 'sent'

    def close(self):
        if self.server is not None:
            try:
                self.server.quit()
            except Exception:
                pass
            self.server = None


def _unsub_signature(email: str) -> str:
    """HMAC signature for unsubscribe links — blocks suppressing arbitrary
    addresses by guessing the URL."""
    import hmac
    return hmac.new(app.secret_key.encode(), (email or '').strip().lower().encode(),
                    hashlib.sha256).hexdigest()[:20]


def _unsub_url(email: str) -> str:
    """Absolute one-click unsubscribe URL for a recipient. '' when the public
    base URL is unknown (no SHORT_LINK_BASE_URL env and no request context)."""
    base = _short_link_base()
    email = (email or '').strip().lower()
    if not base or not email:
        return ''
    token = _unsub_cipher().encrypt(email.encode()).decode()
    return f"{base}/api/email/unsubscribe?t={token}"


def _unsub_cipher():
    import base64
    from cryptography.fernet import Fernet
    key = hashlib.sha256(b'unsubscribe-v1\0' + app.secret_key.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _build_email_message(cfg, to_email, subject, body_html, from_email=None, from_name=None):
    from email.message import EmailMessage
    msg = EmailMessage()
    # Per-record From (APP-specific mailbox); fall back to the global SMTP config.
    sender_email = (from_email or cfg.get('from_email') or '').strip()
    sender_name = (from_name if from_name is not None else (cfg.get('from_name') or '')).strip()
    msg['From'] = f'{sender_name} <{sender_email}>' if sender_name else sender_email
    msg['To'] = to_email
    msg['Subject'] = subject
    # One-click unsubscribe (RFC 8058): Gmail/Yahoo REQUIRE it for bulk
    # senders since 2024 and its absence is a strong spam signal for any
    # volume. Both the header and a visible footer link are added.
    body_html = _apply_unsub_headers(msg, sender_email, to_email, body_html)
    # SES Configuration Set: when sending through SES SMTP and a configuration
    # set name is configured, tag the message so SES emits Bounce/Complaint
    # events to the linked SNS topic (which our /api/email/sns/callback auto-
    # suppresses bad addresses). Only applied for SES hosts to avoid leaking a
    # meaningless header to third-party SMTP relays.
    ses_cfg = (os.environ.get('SES_CONFIGURATION_SET') or '').strip()
    ses_host = (cfg.get('host') or '').strip().lower()
    if ses_cfg and ('amazonses.com' in ses_host or ses_host.startswith('email-smtp')):
        msg['X-SES-CONFIGURATION-SET'] = ses_cfg
    # SES VERP-style envelope for bounce attribution via the From address;
    # plain = minimal text fallback.
    plain = re.sub(r'<br\s*/?>', '\n', body_html or '')
    plain = re.sub(r'</p\s*>', '\n', plain, flags=re.I)
    plain = re.sub(r'<[^>]+>', '', plain)
    msg.set_content(plain.strip() or body_html or '')
    msg.add_alternative(body_html or '', subtype='html')
    return msg


def _process_email_queue_once():
    """Send one batch of pending emails under the cross-worker advisory lock.
    Uses a small thread pool, each thread holds its own persistent SMTP
    connection. Returns number of records processed."""
    db = get_db()
    if get_db_type() == 'postgres':
        raw = db.conn.cursor()
        raw.execute("SELECT pg_try_advisory_lock(%s)", (EMAIL_QUEUE_LOCK_ID,))
        got = raw.fetchone()[0]
    else:
        db.execute(
            "CREATE TABLE IF NOT EXISTS maintenance_locks "
            "(lock_name TEXT PRIMARY KEY, locked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        # Reclaim a stale lock (worker crash) after 10 minutes.
        db.execute(
            "DELETE FROM maintenance_locks WHERE lock_name='email_queue' "
            "AND locked_at < datetime('now','-10 minutes')"
        )
        try:
            db.execute("INSERT INTO maintenance_locks(lock_name) VALUES('email_queue')")
            db.commit()
            got = True
        except Exception:
            got = False
    if not got:
        return 0
    lock_released = False

    def _release_lock():
        nonlocal lock_released
        if lock_released:
            return
        lock_released = True
        if get_db_type() == 'postgres':
            raw.execute("SELECT pg_advisory_unlock(%s)", (EMAIL_QUEUE_LOCK_ID,))
            db.conn.commit()
        else:
            db.execute("DELETE FROM maintenance_locks WHERE lock_name='email_queue'")
            db.commit()

    try:
        cfg = get_email_config()
        if not is_email_configured(cfg):
            # Release the lock before returning; otherwise this PG session holds
            # the advisory lock forever and no other worker can ever drain.
            _release_lock()
            return 0
        # _still_active checks the same config revision before SMTP submission.
        billed_micros = round(float(cfg['unit_price'] or 0) * 1000000)
        if mail_guard.strict(cfg) and not mail_guard.ready(db,cfg):
            return 0
        pending = db.execute(
            "SELECT r.id, r.job_id, r.created_by, r.recipient_email, r.subject, r.body, r.from_email, r.sender_display_name, r.attempts, "
            "CASE WHEN s.email IS NOT NULL THEN 1 ELSE 0 END AS blocked "
            "FROM email_records r "
            "LEFT JOIN email_suppressions s ON LOWER(s.email) = LOWER(r.recipient_email) "
            "LEFT JOIN email_dispatch d ON d.record_id=r.id "
            "WHERE r.status='pending' AND (d.retry_at IS NULL OR d.retry_at<=?) ORDER BY r.id LIMIT 200",
            (mail_guard.now(),)
        ).fetchall()
        if not pending:
            return 0
        # System-level hard block: never send to a blacklisted address, even if
        # it was suppressed (bounce/complaint) AFTER this job was enqueued. Flip
        # these rows to 'suppressed' up front so they are not handed to SMTP.
        blocked_rows = [r for r in pending if r['blocked']]
        if blocked_rows:
            for r in blocked_rows:
                db.execute(
                    "UPDATE email_records SET status='suppressed', "
                    "error_msg='Direccion en lista negra (queja/rebote)' WHERE id=? AND status='pending'",
                    (r['id'],))
        revoked = {r['uid'] for r in db.execute('SELECT uid,settings FROM business_access').fetchall()
                   if json.loads(r['settings']).get('mail') is False}
        to_send = []
        for r in pending:
            if r['blocked']:
                continue
            if r['created_by'] in revoked:
                db.execute("UPDATE email_records SET status='failed', error_msg='Permiso de correo retirado' "
                           "WHERE id=? AND status='pending'", (r['id'],))
            else:
                to_send.append(r)
        sendable = to_send
        # Mark job as processing.
        db.execute("UPDATE email_jobs SET status='processing', started_at=COALESCE(started_at, ?) "
                   "WHERE status='queued' AND job_id IN (" + ','.join('?' for _ in pending) + ")",
                   [datetime.utcnow()] + [r['job_id'] for r in pending])
        db.commit()

        import threading
        from concurrent.futures import ThreadPoolExecutor
        rate_interval = 1.0 / EMAIL_RATE_PER_SEC
        gate = threading.Lock()
        next_slot = [time.time()]
        local = threading.local()
        transports = []

        def get_smtp():
            if not hasattr(local, 'smtp'):
                local.smtp = _PersistentSmtp(cfg)
                transports.append(local.smtp)
            return local.smtp

        def deliver(rec):
            rid = rec['id']
            to_email = rec['recipient_email']
            subject = rec['subject']
            html = rec['body']
            attempts = rec['attempts'] or 0
            from_email = (rec['from_email'] or '').strip() or cfg['from_email'].strip()
            from_name = rec['sender_display_name']
            # Simple global rate limiter (token start-time spacing).
            with gate:
                now = time.time()
                wait = next_slot[0] - now
                if wait > 0:
                    time.sleep(wait)
                next_slot[0] = max(now, next_slot[0]) + rate_interval
            import smtplib
            smtp = get_smtp()
            try:
                msg = _build_email_message(cfg, to_email, subject, html,
                                           from_email=from_email, from_name=from_name)
                if msg.get('X-SES-CONFIGURATION-SET'):
                    msg['X-SES-MESSAGE-TAGS'] = 'platform_record=' + str(rid)
                decision = smtp.send(msg,rid,to_email)
                if decision == 'unknown':
                    return rid, 'failed', 'Resultado SMTP desconocido: revisar antes de reenviar', attempts
                return rid, decision, '', attempts + int(decision=='sent')
            except Exception as exc:
                smtp.close()
                code = getattr(exc,'smtp_code',0)
                if isinstance(exc,smtplib.SMTPRecipientsRefused):
                    code = next(iter(exc.recipients.values()),(0,))[0]
                nxt = attempts+1
                retry = 400<=code<500 and nxt<EMAIL_MAX_ATTEMPTS
                err = ('SMTP '+str(code)) if code else 'Resultado desconocido: revisar antes de reenviar'
                app.logger.warning('mail dispatch record=%s error=%s code=%s',rid,type(exc).__name__,code)
                return rid, 'pending' if retry else 'failed', err, nxt

        results = []
        try:
            with ThreadPoolExecutor(max_workers=EMAIL_WORKERS) as ex:
                for r in ex.map(deliver, sendable):
                    if r[1] != 'deferred':
                        results.append(r)
        finally:
            for transport in transports:
                transport.close()

        now = datetime.utcnow()
        sent = failed = 0
        for rid, status, err, att in results:
            if status == 'sent':
                db.execute("UPDATE email_records SET status='sent', error_msg='', attempts=?, sent_at=?, "
                           "billed_micros=? WHERE id=? AND status='pending'",
                           (att, now, billed_micros, rid))
                sent += 1
            elif status == 'failed':
                db.execute("UPDATE email_records SET status='failed', error_msg=?, attempts=? WHERE id=? AND status='pending'",
                           (err, att, rid))
                failed += 1
            elif status == 'suppressed':
                db.execute("UPDATE email_records SET status='suppressed', error_msg=? WHERE id=? AND status='pending'",
                           ('Bloqueado por politica de envio',rid))
            else:
                retry_at = now + timedelta(minutes=min(60,2 ** min(att,6)))
                db.execute("UPDATE email_dispatch SET claim_at=NULL, retry_at=? WHERE record_id=?", (retry_at,rid))
                db.execute("UPDATE email_records SET error_msg=?, attempts=? WHERE id=? AND status='pending'",
                           (err,att,rid))
        # Roll up counters for every affected job (native ? placeholders are
        # translated to %s for PostgreSQL by the wrapper).
        for jid in sorted({r['job_id'] for r in pending if r['job_id']}):
            mail_guard.refresh_job(db,jid)
        db.commit()
        return len(results)
    except Exception:
        db.rollback()
        raise
    finally:
        try:
            _release_lock()
        except Exception:
            pass


def email_queue_loop():
    """Background tick: drain the pending email queue. Only one gunicorn
    worker runs it at a time via the EMAIL_QUEUE_LOCK advisory lock."""
    while True:
        time.sleep(EMAIL_QUEUE_POLL_SECONDS)
        try:
            with app.app_context():
                _process_email_queue_once()
        except Exception as e:
            app.logger.warning(f"[email-queue] loop error: {e}")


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


# ----- Suppression list (SES bounces/complaints) + SNS webhook -------------
def _add_suppression(email, reason, detail=''):
    email = (email or '').strip().lower()
    if not email or not EMAIL_RE.match(email):
        return False
    db = get_db()
    try:
        mail_guard.lock(db,email)
        db.execute(
            "INSERT INTO email_suppressions (email, reason, detail, created_at) VALUES (?,?,?,?) "
            "ON CONFLICT(email) DO NOTHING",
            (email, reason, (detail or '')[:500], datetime.utcnow())
        )
        mail_guard.add_block(db,email,reason)
        db.commit()
        return True
    except Exception:
        db.rollback()
        app.logger.exception('Failed to persist mail suppression')
        return False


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


def _parse_inbound_email(raw_mime):
    """Parse a raw RFC-822 message (str or bytes) delivered by SES inbound via
    SNS 'content'. Return a dict with sender email/name, recipient, subject,
    body (plain preferred, simple HTML fallback), message_id."""
    from email import message_from_bytes, message_from_string
    from email.utils import parseaddr, getaddresses

    if isinstance(raw_mime, bytes):
        em = message_from_bytes(raw_mime)
    else:
        em = message_from_string(raw_mime)

    sname, saddr = parseaddr(em.get('From', ''))
    to_list = [a for _, a in getaddresses(em.get_all('To', []) or []) if a]
    rcpt = to_list[0] if to_list else ''
    subject = em.get('Subject', '') or ''
    try:
        from email.header import decode_header, make_header
        subject = str(make_header(decode_header(subject)))
    except Exception:
        pass
    message_id = (em.get('Message-ID') or '').strip()

    plain_parts, html_parts = [], []

    def decode_part(part):
        try:
            payload = part.get_payload(decode=True)
            if payload is None:
                return ''
            charset = part.get_content_charset() or 'utf-8'
            return payload.decode(charset, errors='replace')
        except Exception:
            return ''

    if em.is_multipart():
        for part in em.walk():
            ctype = part.get_content_type()
            disp = (part.get('Content-Disposition') or '').lower()
            if 'attachment' in disp:
                continue
            if ctype == 'text/plain':
                plain_parts.append(decode_part(part))
            elif ctype == 'text/html':
                html_parts.append(decode_part(part))
    else:
        if em.get_content_type() == 'text/html':
            html_parts.append(decode_part(em))
        else:
            plain_parts.append(decode_part(em))

    if plain_parts:
        body = '\n'.join(p for p in plain_parts if p is not None)
    elif html_parts:
        html = '\n'.join(h for h in html_parts if h)
        body = re.sub(r'<\s*br\s*/?\s*>', '\n', html, flags=re.I)
        body = re.sub(r'</\s*p\s*>', '\n', body, flags=re.I)
        body = re.sub(r'<[^>]+>', '', body)
    else:
        body = ''
    body = body.strip()

    return {
        'human_reply': bool(
            (em.get('In-Reply-To') or em.get('References')) and body
            and len(em.get_all('From', [])) == 1
            and em.get('Auto-Submitted', 'no').strip().lower() == 'no'
            and em.get('Precedence', '').lower() not in ('bulk', 'list', 'junk')
            and not any(em.get(h) for h in ('List-Id', 'X-Autoreply', 'X-Autorespond'))
            and em.get_content_type() != 'multipart/report'
            and em.get('Return-Path', '').strip() != '<>'
            and not saddr.lower().startswith(('mailer-daemon@', 'postmaster@'))
        ),
        'sender_email': (saddr or '').strip(),
        'sender_name': (sname or '').strip(),
        'recipient_email': rcpt.strip(),
        'subject': subject.strip(),
        'body': body,
        'message_id': message_id,
    }


def _store_email_reply(db, info, verified=None):
    """Insert one inbound reply, correlating to the most recent outbound record
    from this sender and inheriting its owner scope. Idempotent by message_id.

    With per-APP sender addresses, the reply's To (the mailbox the customer wrote
    back to) pins the exact outbound record — and therefore the account that sent
    it — by matching email_records.from_email. A recipient-only fallback keeps
    legacy/single-sender rows working. Returns the new row id, or None if it was
    a duplicate."""
    sender = info['sender_email'].lower()
    if not sender:
        return None
    mail_guard.lock(db, sender)
    if info['message_id']:
        dup = db.execute(
            "SELECT id FROM email_replies WHERE message_id=?",
            (info['message_id'],)).fetchone()
        if dup:
            return None
    # Priority: the mailbox the customer replied TO matches our outgoing From,
    # so the reply is attributed to the exact account that sent that email.
    to_lower = (info.get('recipient_email') or '').strip().lower()
    orig = None
    if to_lower:
        orig = db.execute(
            "SELECT id, created_by, app_name FROM email_records "
            "WHERE LOWER(from_email)=? AND LOWER(recipient_email)=? "
            "ORDER BY id DESC LIMIT 1",
            (to_lower, sender)).fetchone()
    if not orig:
        # Fallback: single global sender / legacy rows with empty from_email.
        orig = db.execute(
            "SELECT id, created_by, app_name FROM email_records "
            "WHERE LOWER(recipient_email)=? ORDER BY id DESC LIMIT 1",
            (sender,)).fetchone()
    original_record_id = orig['id'] if orig else None
    created_by = orig['created_by'] if orig else None
    orig_app = (orig['app_name'] or '') if orig else ''
    # Auto-link the contact whose email matches the reply sender. Order of
    # preference: (1) same app as the original outbound email AND owned by the
    # same account that sent it, (2) same app, (3) same owner, (4) most recent.
    contact_id = None
    if sender:
        cands = db.execute(
            "SELECT id, created_by, app_name FROM contacts WHERE LOWER(email)=? AND email<>'' "
            "ORDER BY id DESC",
            (sender,)).fetchall()
        if cands:
            def _same_app(c):
                return (c['app_name'] or '') == orig_app
            for c in cands:
                if _same_app(c) and created_by is not None and c['created_by'] == created_by:
                    contact_id = c['id']
                    break
            if contact_id is None:
                for c in cands:
                    if _same_app(c):
                        contact_id = c['id']
                        break
            if contact_id is None:
                for c in cands:
                    if created_by is not None and c['created_by'] == created_by:
                        contact_id = c['id']
                        break
            if contact_id is None:
                contact_id = cands[0]['id']
    now = datetime.utcnow()
    cur = db.execute(
        "INSERT INTO email_replies (sender_email, sender_name, recipient_email, subject, body, "
        "original_record_id, created_by, contact_id, is_read, message_id, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING id",
        (info['sender_email'], info['sender_name'], info['recipient_email'],
         info['subject'][:500], info['body'], original_record_id, created_by,
         contact_id, False, info['message_id'], now))
    rid = cur.fetchone()['id']
    if verified:
        mail_guard.register_reply(db, info, *verified)
    db.commit()
    return rid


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


def _reply_visible_or_404(db, user, reply_id):
    """Return the reply row iff the current user may see it, else (None, error response)."""
    row = db.execute("SELECT * FROM email_replies WHERE id=?", (reply_id,)).fetchone()
    if not row:
        return None, (jsonify({'error': 'Respuesta no encontrada'}), 404)
    where, params = _email_scope_where(user, 'x')
    allowed = db.execute(
        f"SELECT 1 AS ok FROM email_replies x WHERE x.id=? AND {where}",
        [reply_id] + params).fetchone()
    if not allowed:
        return None, (jsonify({'error': 'No autorizado'}), 403)
    return row, None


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


@app.route('/api/contacts/<int:cid>/card', methods=['GET'])
@login_required
def contact_card(cid):
    """Return the full contact card (group name + activity stats) for a single
    contact. Applied to the caller's contact visibility scope. Returns
    {contact: {...}} or {contact: null}."""
    db = get_db()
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
    return jsonify({'contact': _row_with_dates(cd, ('created_at', 'next_follow_up_at'))})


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


@app.route('/api/email/statistics', methods=['GET'])
@login_required
@stats_cache_namespace('email_stats')
def email_statistics_api():
    db = get_db()
    user = g.user
    where, params = _email_scope_where(user)
    date_from, date_to = date_range_params()
    # Venezuela business timezone (UTC-4, no DST): daily buckets use local day.
    _day_expr = tz_date_expr('r.created_at', -4)
    _offset_now = datetime.utcnow() - timedelta(hours=4)
    if date_from:
        where += f" AND {_day_expr} >= ?"; params.append(date_from)
    if date_to:
        where += f" AND {_day_expr} <= ?"; params.append(date_to)
    row = db.execute(
        f"SELECT COUNT(*) AS total, "
        f"SUM(CASE WHEN r.status IN ('sent','simulated') THEN 1 ELSE 0 END) AS sent, "
        f"SUM(CASE WHEN r.status='failed' THEN 1 ELSE 0 END) AS failed, "
        f"SUM(CASE WHEN r.status='pending' THEN 1 ELSE 0 END) AS pending, "
        f"SUM(CASE WHEN r.status='suppressed' THEN 1 ELSE 0 END) AS suppressed "
        f"FROM email_records r WHERE {where}", params
    ).fetchone()
    total = int(row['total'] or 0)
    sent = int(row['sent'] or 0)
    failed = int(row['failed'] or 0)
    pending = int(row['pending'] or 0)
    suppressed = int(row['suppressed'] or 0)
    # last 7 days in Venezuela timezone (date filter reused for the windowed query)
    cutoff = (_offset_now - timedelta(days=6)).strftime('%Y-%m-%d')
    chart_where = where + f" AND {_day_expr} >= ?"
    chart_params = params + [cutoff]
    chart = db.execute(
        f"SELECT {_day_expr} AS d, COUNT(*) AS n FROM email_records r "
        f"WHERE {chart_where} GROUP BY {_day_expr}", chart_params
    ).fetchall()
    unit_price = get_email_unit_price()
    billed = db.execute(
        f"SELECT {_mail_amounts('r')} FROM email_records r WHERE {where} AND r.status='sent'",
        params
    ).fetchone()
    total_cost = _mail_micros(billed, _mail_baseline(db)) / 1000000
    cfg = get_email_config()
    return jsonify({
        'total': total, 'sent': sent, 'failed': failed,
        'pending': pending, 'suppressed': suppressed,
        'success_rate': round(sent * 100.0 / total, 1) if total else 0.0,
        'configured': is_email_configured(cfg), 'paused': email_paused(cfg),
        'cost': total_cost,
        'unit_price': unit_price,
        'last_7_days': [{'date': r['d'], 'count': int(r['n'] or 0)} for r in chart],
    })


def audit_member_routes():
    """Current permissions and quota headroom. No provider requests or background threads."""
    from collections import Counter
    db = get_db()
    db.rollback()
    try:
        db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        db.execute("SET LOCAL statement_timeout='60s'")
        if db.execute('SHOW transaction_read_only').fetchone()['transaction_read_only'] != 'on':
            raise RuntimeError('Read-only transaction required')
        if db.execute('SELECT bool_or(is_active) AS active FROM email_config').fetchone()['active'] is not False:
            raise RuntimeError('Cannot verify mail pause')
        today = (datetime.now(timezone.utc)-timedelta(hours=4)).date().isoformat()
        print('READ ONLY, mail paused, VE',today)
        latest = db.execute('SELECT bindings FROM infinity_bindings ORDER BY observed_at DESC LIMIT 1').fetchone()
        bindings = json.loads(latest['bindings']) if latest else {}
        active = {r['id']:dict(r) for r in db.execute("""SELECT u.id,u.role,u.team_creator_id,
            t.is_active AS team_active,t.deleted_at AS team_deleted FROM users u
            LEFT JOIN users t ON t.id=u.team_creator_id AND t.role='team_admin'
            WHERE u.is_active=1 AND u.deleted_at IS NULL AND u.role='team_member'""").fetchall()}
        for leader in db.execute("SELECT id,country FROM users WHERE role='team_admin' AND is_active=1 AND deleted_at IS NULL ORDER BY id").fetchall():
            policy = business_policy.load(db,leader['id'])
            home = normalize_country(leader['country'])
            caps = {cc:policy.get('sms_cap_'+cc,0) for cc in business_policy.COUNTRIES}
            print('team',leader['id'],'home',home,'SMS',business_policy.countries(policy,'sms'),
                  'voice',business_policy.countries(policy,'voice'),'country caps',caps)
        groups = Counter()
        mismatches = []
        for staff in business_policy.staff_routes(sys.modules[__name__],db):
            uid = staff['id']
            if uid not in active:
                continue
            user = active.pop(uid)
            team = user['team_creator_id']
            route = business_policy.member(db,user)
            cc,vc = route['sms_country'],route['voice_country']
            quota = member_sms_quota(db,user)
            ceiling = quota.get('total_limit',quota['limit'])
            cap = quota.get('country_limit',0)
            used = quota.get('total_used',quota['used'])
            local = quota.get('country_used',0)
            balances = [n-n_used for n,n_used in [(ceiling,used),(cap,local)] if n]
            remaining = max(0,min(balances)) if balances else None
            actual = max(0,quota['limit']-quota['used']) if quota['limit'] else None
            if (actual != remaining or ceiling != staff['total_cap'] or cap != staff['country_cap']
                    or any(route[k]!=staff[k] for k in ('sms','voice','sms_country','voice_country'))):
                mismatches.append(uid)
            channel = get_team_sms_config(uid)
            sms = ('blocked' if not route['sms'] else 'no_channel' if not channel else
                   'country_conflict' if normalize_country(channel['country']) not in ('',cc) else
                   'incomplete' if not sms_audit.ready(channel) else 'configured')
            number = _normalize_extnumber(staff['extnumber'])
            user['extnumber'] = number
            config = resolve_voice_config(vc) if vc else None
            voice = ('blocked' if not route['voice'] else 'no_extension' if not number else
                     'binding_conflict' if not _voice_binding_valid(db,user,vc,route) else
                     'no_provider' if not _infinity_ready(config) or config['country']!=vc else 'configured')
            owner = bindings.get(vc+':'+number.lower())
            snapshot = ('none' if not number else 'matched' if isinstance(owner,list)
                        and owner[0]==uid and owner[2]==team else 'review')
            groups[(team,cc,sms,channel['id'] if channel else 0,ceiling,cap,vc,voice,snapshot)] += 1
            if sms!='configured':
                remaining = 0
            if not cc or (number and not vc):
                print('unbound team/member', team, uid, 'SMS', cc or '-', 'voice', vc or '-')
            if used or remaining == 0:
                print('quota team/member',team,uid,cc,'total used',used,'country used',local if cap else '-',
                      'remaining',remaining if remaining is not None else 'unlimited')
            if not user['team_active'] or user['team_deleted'] or snapshot=='review' or sms=='country_conflict':
                print('review team/member',team,uid,'SMS',sms,'voice',voice,'snapshot',snapshot)
        for key,n in sorted(groups.items()):
            print('team/sms/status/channel/shared_cap/country_cap/voice/status/snapshot',*key,'members',n)
        if (datetime.now(timezone.utc)-timedelta(hours=4)).date().isoformat()!=today:
            raise RuntimeError('VE date changed, repeat the audit')
        print('Members checked',sum(groups.values()),'without team',sorted(active),'policy mismatches',mismatches)
        return int(bool(mismatches))
    finally:
        db.rollback()


staff_api.install(app, get_db, login_required, admin_required, lock_user_row, _resolve_user_permissions)
work_watch.install(app, get_db, login_required, lock_user_row, _resolve_user_permissions)
business_policy.install(sys.modules[__name__], infinity_archive.report)
access_policy.install(app, get_db, manager_required, login_required, lock_user_row,
                      ve_day_utc_bounds, _utc_to_ve, resolve_voice_config, lambda *args: infin8linx_get_record_url(*args),
                      lambda: _real_infin8linx_rows(), _resolve_user_permissions, hash_password, _parse_cdr_datetime)

# init_db() runs migrations that query schema via get_db()/table_columns(),
# which require a Flask app context (they read flask.g). At import time there
# is no request context, so wrap the call explicitly: without this, on a
# fresh install every migration silently fails with "Working outside of
# application context" and the users table is left missing login-columns,
# breaking login with a 500.
with app.app_context():
    if __name__ == '__main__' and sys.argv[1:] == ['import-mail-permissions']:
        # Maintenance identity, never the public sender or the runtime role.
        db = get_db()
        for line in sys.stdin:
            mail_guard.import_permission(db, json.loads(line))
            db.commit()  # Release address and loan locks before reading the next line.
        sys.exit(0)

    db_mode = os.environ.get('SMS_DB_MODE', 'legacy')
    audit_voice = __name__ == '__main__' and sys.argv[1:2] == ['audit-infinity']
    audit_routes = __name__ == '__main__' and sys.argv[1:2] == ['audit-routes']
    if (audit_voice or audit_routes) and db_mode != 'runtime':
        raise RuntimeError('Audit requires runtime mode')
    if db_mode == 'runtime':
        if get_db_type() != 'postgres':
            raise RuntimeError('Runtime mode requires PostgreSQL')
        db = get_db()
        role = db.execute("""
            SELECT rolname FROM pg_roles WHERE rolname=current_user AND rolname='sms_runtime'
            AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
            AND NOT has_schema_privilege('public','CREATE')
            AND NOT has_database_privilege(current_database(),'CREATE')
            AND NOT EXISTS (SELECT 1 FROM pg_auth_members WHERE member=pg_roles.oid)
        """).fetchone()
        if not role:
            raise RuntimeError('Invalid runtime database privileges')
        db.execute('SELECT quota_country,quota_used FROM sms_attempts LIMIT 0')
        db.execute('SELECT billing_country,billing_micros,quota_used FROM sms_billed_attempts LIMIT 0')
        db.execute('SELECT chargeable FROM sms_records LIMIT 0')
        db.execute('SELECT blocked_until FROM sms_channel_guard LIMIT 0')
        db.execute('SELECT extension_id,ciphertext FROM extension_secrets LIMIT 0')
        db.execute('SELECT local_parts,carrier_parts FROM sms_carrier_audit LIMIT 0')
        db.execute('SELECT uid FROM business_access LIMIT 0')
        db.execute('SELECT billed_micros FROM email_records LIMIT 0')
        db.execute('SELECT claim_at FROM email_dispatch LIMIT 0')
        _mail_baseline(db)
        db.execute('SELECT uid,phase,last_ms FROM work_watch LIMIT 0')
        db.execute('SELECT beat FROM work_presence LIMIT 0')
        db.execute('SELECT issued FROM work_event LIMIT 0')
        db.execute('SELECT seen FROM work_inbox LIMIT 0')
        db.execute('SELECT call_key FROM infinity_cdr LIMIT 0')
    elif db_mode in ('legacy', 'migrate'):
        init_db()
        if db_mode == 'migrate':
            sys.exit(0)  # One-off maintenance process. Never start background workers.
    else:
        raise RuntimeError('Unknown SMS_DB_MODE')

    if audit_routes:
        sys.exit(audit_member_routes())
    if audit_voice:
        day = (datetime.utcnow()-timedelta(hours=4)).date() if len(sys.argv)==2 else datetime.fromisoformat(sys.argv[2]).date()
        sys.exit(infinity_archive.audit_day(sys.modules[__name__],day.isoformat()))

    if __name__ == '__main__' and sys.argv[1:] == ['sync-ses']:
        import boto3
        client = boto3.client('sesv2', region_name=os.getenv('SES_GUARD_REGION','us-east-1'))
        state, scanned = mail_guard.sync(get_db(), client)
        print(state, scanned)
        sys.exit(0 if state == 'HEALTHY' else 2)

    # One-shot systemd job. Never start the other delivery/retention workers.
    if __name__ == '__main__' and sys.argv[1:] == ['watch-work']:
        if db_mode!='runtime':
            raise RuntimeError('Runtime only')
        close_db(None)
        work_watch.serve(app,get_db,_real_infin8linx_rows,_parse_cdr_datetime)
        sys.exit(0)
    if __name__ == '__main__' and sys.argv[1:] == ['scan-work']:
        if db_mode!='runtime':
            raise RuntimeError('Runtime only')
        work_watch.scan(get_db(),_real_infin8linx_rows,_parse_cdr_datetime)
        sys.exit(0)
    if __name__ == '__main__' and sys.argv[1:] == ['sync-infinity']:
        sys.exit(report_refresh.scheduled(sys.modules[__name__]))

# Start daily auto-clear worker after the database is ready. In production,
# Gunicorn imports this module once per worker; the advisory/SQLite lock
# guarantees only one worker performs the actual deletion per day.
_auto_clear_thread = threading.Thread(target=_auto_clear_loop, name='auto-clear-contacts', daemon=True)
_auto_clear_thread.start()
app.logger.info('Daily auto-clear contacts worker thread started')

# Background delivery-report reconciliation (provider /sms/state polling).
_dr_thread = threading.Thread(target=sms_dr_loop, name='sms-dr-sync', daemon=True)
_dr_thread.start()
app.logger.info('SMS delivery-report worker thread started')

# Background bulk-email queue worker (persistent SMTP connections + small
# thread pool). The advisory lock guarantees a single gunicorn worker drains
# the queue at a time.
_email_queue_thread = threading.Thread(target=email_queue_loop, name='email-queue', daemon=True)
_email_queue_thread.start()
app.logger.info('Email queue worker thread started')

# Optional SMS retention worker (active only when SMS_RETENTION_DAYS>0).
_retention_thread = threading.Thread(target=sms_retention_loop, name='sms-retention', daemon=True)
_retention_thread.start()
app.logger.info('SMS retention worker thread started')

# Pending SMS recovery worker (two-phase send crash window). Runs every
# RECOVERY_INTERVAL_SECONDS; claim markers keep multi-worker gunicorn safe.
_pending_recovery_thread = threading.Thread(target=_sms_pending_recovery_loop, name='sms-pending-recovery', daemon=True)
_pending_recovery_thread.start()
app.logger.info('SMS pending recovery worker thread started')

# Automatic historical billing re-rate on startup (P1-4): applies the current
# segmentation rule to existing rows once (version-fenced, idempotent, multi-
# worker safe via advisory lock) so 161-char history moves from 1 to 2 parts
# without an admin clicking the manual endpoint.
_billing_recompute_thread = threading.Thread(target=_auto_billing_recompute_once, name='sms-billing-autorecompute', daemon=True)
_billing_recompute_thread.start()
app.logger.info('Auto SMS billing recompute worker thread started')


# ============================================================
# AI Assist (ChatGPT via OpenAI-compatible Chat Completions API)
# ------------------------------------------------------------
# Flow: the browser opens POST /api/ai/assist and reads an SSE stream.
# The server relays OpenAI's chat-completions stream tokens 1:1 with a "needle"
# line terminator so the client can stop mid-stream. The API key is read from
# OPENAI_API_KEY (never stored, never logged). The model is OPTIONAL on the
# client request, defaulting to OPENAI_MODEL or gpt-4o-mini, so payloads stay
# model-agnostic and work against any OpenAI-compatible endpoint (Azure, proxies).
# Responses are NOT persisted — this is a stateless review/tooling endpoint.
# ============================================================
OPENAI_API_KEY = os.environ.get('OPENAI_API_KEY', '').strip()
OPENAI_BASE_URL = os.environ.get('OPENAI_BASE_URL', 'https://api.openai.com/v1').strip().rstrip('/')
OPENAI_MODEL = os.environ.get('OPENAI_MODEL', 'gpt-4o-mini').strip()


def ai_config_status():
    """Public-ish status: whether an API key is configured (never leaks the key)."""
    return bool(OPENAI_API_KEY)


@app.route('/api/ai/status', methods=['GET'])
@login_required
def ai_status():
    """Whether the AI endpoint is configured (never exposes the key itself)."""
    return jsonify({
        'configured': bool(OPENAI_API_KEY),
        'model': OPENAI_MODEL,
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
    if not OPENAI_API_KEY:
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
    model = (data.get('model') or '').strip() or OPENAI_MODEL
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
    url = OPENAI_BASE_URL + '/chat/completions'
    headers = {
        'Authorization': 'Bearer ' + OPENAI_API_KEY,
        'Content-Type': 'application/json',
    }
    try:
        upstream = http_requests.post(url, json=payload, headers=headers, stream=True, timeout=(10, 180))
    except Exception as e:
        app.logger.error('ai_assist upstream connect error: %s', e)
        return jsonify({'error': 'No se pudo conectar con OpenAI: %s' % str(e)}), 502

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

if __name__ == '__main__':
    port = int(os.environ.get('DEPLOY_RUN_PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False)
