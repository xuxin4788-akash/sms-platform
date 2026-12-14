import os
import re
import sqlite3
import hashlib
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

# Cache for recently generated plaintext passwords.
# The database only stores bcrypt hashes; existing passwords cannot be recovered.
# This map keeps plaintext only for passwords generated/reset in the current
# process so they can be included in the next user export, then it is cleared.
EXPORTABLE_PASSWORDS = {}

# Enable Gzip compression
Compress(app)
app.config['COMPRESS_MIMETYPES'] = ['text/html', 'text/css', 'text/xml', 'application/json', 'application/javascript', 'text/javascript']
app.config['COMPRESS_LEVEL'] = 6
app.config['COMPRESS_MIN_SIZE'] = 500

CORS(app, supports_credentials=True, origins=[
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


def pagination_params(default_per_page=20):
    """Return (page, per_page, offset) from query args, clamped to sane bounds."""
    page = max(1, request.args.get('page', 1, type=int) or 1)
    per_page = request.args.get('per_page', default_per_page, type=int) or default_per_page
    per_page = max(1, min(per_page, 500))
    return page, per_page, (page - 1) * per_page


def date_range_params():
    """Stripped (date_from, date_to) query args ('' when absent)."""
    return (request.args.get('date_from', '').strip(),
            request.args.get('date_to', '').strip())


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
            "WHERE table_name=? ORDER BY ordinal_position", (table,)).fetchall()
        return [r['column_name'] if isinstance(r, dict) else r[0] for r in rows]
    return [r[1] for r in db.execute(f"PRAGMA table_info({table})").fetchall()]


# Business timezone: the operations team is Venezuela-based. Stats are
# bucketed by local day (UTC-4, America/Caracas, no DST since 2007).
REPORT_TZ = 'America/Caracas'


def ve_today_expr(db_type=None):
    """SQL expression for Venezuela's current calendar day (UTC-4).

    NOTA: los contadores de cupo diario (count_today_sms/count_today_emails)
    usan _today_range_sql() (intervalo UTC semiabierto sobre la columna
    created_at) y NO esta expresion — `date(created_at) = VE hoy` compararia
    la fecha UTC de la columna con la fecha local de Venezuela y romperia el
    conteo entre 20:00-23:59 VE (ver timezone architecture en AGENTS.md).
    Se mantiene solo para queries administrativas heredadas."""
    is_pg = (db_type or get_db_type()) == 'postgres'
    if is_pg:
        return "(CURRENT_TIMESTAMP AT TIME ZONE 'UTC' + INTERVAL '-4 hours')::date"
    return "date('now', '-4 hours')"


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

    def execute(self, query, params=None):
        if params is None:
            params = ()
        if self.db_type == 'postgres':
            # Convert SQLite placeholders to PostgreSQL.
            # IMPORTANT: psycopg2 treats '%' as a format character whenever params
            # are passed. Any literal '%' already present in the SQL (e.g. an
            # inline LIKE '%simulado%') must be doubled to '%%' FIRST, otherwise a
            # sequence like '%s' is mistaken for an extra placeholder ->
            # "IndexError: tuple index out of range" (PG only; SQLite ignores it).
            import re
            pg_query = query.replace('%', '%%')
            pg_query = pg_query.replace('?', '%s')
            pg_query = pg_query.replace("datetime('now')", "NOW()")
            # PostgreSQL BOOLEAN columns: SQLite uses 1/0 integers, PG needs TRUE/FALSE
            import re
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
        self.conn.commit()

    def rollback(self):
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

def _get_pg_pool():
    global _pg_pool
    if _pg_pool is None:
        import psycopg2.pool
        # sync worker handles one request at a time, so minconn=1 reuses a single
        # warm connection; maxconn=2 leaves small headroom. Each worker keeps its
        # own process-level pool, so total PG connections ≈ workers × maxconn.
        _pg_pool = psycopg2.pool.SimpleConnectionPool(
            1, 2, app.config['DATABASE_URL']
        )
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
    # Historical pending rows carry no proof that submission never started.
    for name, definition in (
        ('dispatch_state', "TEXT NOT NULL DEFAULT 'legacy'"),
        ('dispatch_token', "TEXT NOT NULL DEFAULT ''"),
        ('dispatch_at', 'TIMESTAMP'),
        ('submitted_at', 'TIMESTAMP'),
        ('quota_reserved_at', 'TIMESTAMP'),
        ('retry_history', "TEXT NOT NULL DEFAULT '[]'"),
    ):
        if name not in columns:
            execute(f"ALTER TABLE sms_records ADD COLUMN {name} {definition}")
    execute("CREATE INDEX IF NOT EXISTS idx_sms_request ON sms_records(created_by,request_id)")
    execute("CREATE INDEX IF NOT EXISTS idx_sms_quota ON sms_records(created_by,COALESCE(quota_reserved_at,created_at))")
    execute("CREATE INDEX IF NOT EXISTS idx_sms_pending ON sms_records(COALESCE(dispatch_at,created_at)) WHERE status='pending'")


def _sms_attempt_view(execute, postgres):
    """Read-only projection over all history. A retry atomically moves the
    previous refusal to retry_history; it must stay in its original period.
    Current queued/uncertain rows remain visible even when not billable.

    Billing CASE (P0 behavior fix): a submission is only billable when the
    provider actually received the request — `sent` / `delivered` / `failed`
    (explicitly accepted / delivered / refused) or `verifying` with a
    TIMEOUT (-2, the request left our network but no response arrived).
    Connection failures (-3), unexpected exceptions (-4), unanswered receipts
    (0/NULL, no msgid) and pending rows are unproven and NOT billed, even if
    a legacy `submitted_at` was written for them (that column no longer
    drives billing — it only feeds the display timestamps).
    """
    if postgres:
        create = "CREATE OR REPLACE VIEW"
        expand = "CROSS JOIN LATERAL jsonb_array_elements(s.retry_history::jsonb) WITH ORDINALITY h(item,n)"
        number = "h.n"
        field = lambda k: f"(h.item->>'{k}')"
        stamp = lambda t: f"CAST(NULLIF({t}, '') AS timestamp)"
    else:
        # SQLite cannot ALTER a view; DROP+recreate so every deploy re-applies
        # the CURRENT billing CASE instead of keeping a stale definition.
        execute("DROP VIEW IF EXISTS sms_attempts")
        create = "CREATE VIEW"
        expand = "CROSS JOIN json_each(s.retry_history) h"
        number = "h.key+1"
        field = lambda k: f"json_extract(h.value, '$.{k}')"
        stamp = lambda t: f"NULLIF({t}, '')"
    execute("CREATE INDEX IF NOT EXISTS idx_sms_retries ON sms_records(id) WHERE retry_history <> '[]'")
    execute("CREATE INDEX IF NOT EXISTS idx_sms_attempt_time ON sms_records(COALESCE(submitted_at,sent_at,created_at))")
    previous = f"COALESCE({stamp(field('submitted_at'))},{stamp(field('sent_at'))},s.created_at)"
    execute(f"""
        {create} sms_attempts AS
        SELECT id, created_by, phone, contact_name, content, request_id, status, msgid,
               api_code, api_msg, api_config_id, dr_state, dr_checked_at, delivered_at, scheduled_at,
               COALESCE(submitted_at,sent_at,created_at) AS created_at,
               COALESCE(submitted_at,sent_at) AS sent_at, 0 AS retry_index,
               CASE WHEN LOWER(COALESCE(api_msg,'')) LIKE '%simulado%'
                         OR (api_code=-1 AND api_msg='API SMS no configurada') THEN 0
                    WHEN status IN ('sent','delivered','failed')
                      OR (status='verifying' AND api_code=-2)
                    THEN billed_segments ELSE 0 END AS billed_segments,
               COALESCE(quota_reserved_at,created_at) AS quota_at
        FROM sms_records
        UNION ALL
        SELECT s.id, s.created_by, s.phone, s.contact_name, s.content, s.request_id, 'failed', '',
               CAST({field('api_code')} AS INTEGER), {field('api_msg')},
               CAST({field('api_config_id')} AS INTEGER), 0, NULL, NULL, NULL,
               {previous}, {previous}, {number}, s.billed_segments,
               COALESCE({stamp(field('quota_reserved_at'))}, {previous})
        FROM sms_records s {expand}
        WHERE s.retry_history <> '[]' AND CAST({field('api_code')} AS INTEGER)>0
    """)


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
                username VARCHAR(255) UNIQUE NOT NULL,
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

            CREATE TABLE IF NOT EXISTS webphone_billing_prices (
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
                app_name VARCHAR(255) NOT NULL UNIQUE,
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

        # ---- Carrier SIP IP trunks (managed online, rendered to Asterisk) ----
        cur.execute("""
            CREATE TABLE IF NOT EXISTS sip_trunks (
                id SERIAL PRIMARY KEY,
                name VARCHAR(100) NOT NULL UNIQUE,
                host VARCHAR(255) NOT NULL,
                port INTEGER NOT NULL DEFAULT 5060,
                codecs VARCHAR(100) NOT NULL DEFAULT 'alaw,ulaw',
                dial_prefix VARCHAR(20) NOT NULL DEFAULT '',
                match_prefix VARCHAR(100) NOT NULL DEFAULT '',
                sort_order INTEGER NOT NULL DEFAULT 100,
                is_active BOOLEAN DEFAULT TRUE,
                note VARCHAR(255) DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );
        """)

        # ---- Simple key/value settings for the SIP trunk module (e.g. the
        # VOS3000 static fallback on/off switch shown on #/sip-trunks) ----
        cur.execute("""
            CREATE TABLE IF NOT EXISTS sip_settings (
                key VARCHAR(50) PRIMARY KEY,
                value VARCHAR(200) NOT NULL DEFAULT ''
            );
        """)

        # ---- Inbound client SIP trunks: WE terminate/resell lines to external
        # PBX/call-center customers. They authenticate by static source IP
        # (PJSIP identify, no registration); their calls land in [from-customer-*]
        # which enforces a destination-prefix whitelist before re-originating via
        # the shared [out] router. Managed online, rendered to Asterisk. ----
        cur.execute("""
            CREATE TABLE IF NOT EXISTS sip_client_trunks (
                id SERIAL PRIMARY KEY,
                name VARCHAR(100) NOT NULL UNIQUE,
                ip_whitelist VARCHAR(500) NOT NULL DEFAULT '',
                codecs VARCHAR(100) NOT NULL DEFAULT 'alaw,ulaw',
                allow_prefix VARCHAR(200) NOT NULL DEFAULT '52',
                dial_prefix VARCHAR(200) NOT NULL DEFAULT '',
                caller_id VARCHAR(100) NOT NULL DEFAULT '',
                max_channels INTEGER NOT NULL DEFAULT 0,
                sort_order INTEGER NOT NULL DEFAULT 100,
                is_active BOOLEAN DEFAULT TRUE,
                note VARCHAR(255) DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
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

        # ---- Web phone (SIP.js / Telefono Web) call records ----
        cur.execute("""
            CREATE TABLE IF NOT EXISTS webphone_records (
                id SERIAL PRIMARY KEY,
                call_token VARCHAR(40) NOT NULL DEFAULT '',
                phone VARCHAR(50) NOT NULL DEFAULT '',
                contact_id INTEGER REFERENCES contacts(id) ON DELETE SET NULL,
                contact_name VARCHAR(255) NOT NULL DEFAULT '',
                extnumber VARCHAR(100) NOT NULL DEFAULT '',
                outcome VARCHAR(20) NOT NULL DEFAULT 'unknown'
                    CHECK(outcome IN ('answered','terminated','failed','rejected',
                                     'no-answer','busy','canceled','unknown')),
                duration INTEGER NOT NULL DEFAULT 0,
                price NUMERIC(14,6) NOT NULL DEFAULT 0,
                cost NUMERIC(14,6) NOT NULL DEFAULT 0,
                reason VARCHAR(255) NOT NULL DEFAULT '',
                record_file VARCHAR(255) DEFAULT '',
                initiated_at TIMESTAMP,
                finished_at TIMESTAMP,
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            );
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_webphone_records_creator ON webphone_records(created_by, created_at);
            CREATE INDEX IF NOT EXISTS idx_webphone_records_outcome ON webphone_records(outcome);
            CREATE TABLE IF NOT EXISTS webphone_daily_stats (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                stat_date DATE NOT NULL,
                total_calls INTEGER NOT NULL DEFAULT 0,
                answered INTEGER NOT NULL DEFAULT 0,
                terminated INTEGER NOT NULL DEFAULT 0,
                failed INTEGER NOT NULL DEFAULT 0,
                total_duration INTEGER NOT NULL DEFAULT 0,
                answered_duration INTEGER NOT NULL DEFAULT 0,
                cost NUMERIC(14,6) NOT NULL DEFAULT 0,
                updated_at TIMESTAMP NOT NULL DEFAULT NOW(),
                UNIQUE(user_id, stat_date)
            );
            CREATE INDEX IF NOT EXISTS idx_webphone_daily_user ON webphone_daily_stats(user_id, stat_date);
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
        if not pg_column_exists('sip_client_trunks', 'dial_prefix'):
            cur.execute(
                "ALTER TABLE sip_client_trunks ADD COLUMN dial_prefix VARCHAR(200) NOT NULL DEFAULT ''")

        if not pg_column_exists('users', 'category_id'):
            cur.execute("ALTER TABLE users ADD COLUMN category_id INTEGER REFERENCES user_categories(id) ON DELETE SET NULL")

        # webphone billing price columns + migration on existing databases
        if pg_table_exists('webphone_records'):
            for col in ('price', 'cost'):
                if not pg_column_exists('webphone_records', col):
                    cur.execute("ALTER TABLE webphone_records ADD COLUMN %s NUMERIC(14,6) NOT NULL DEFAULT 0" % col)
            if not pg_column_exists('webphone_records', 'record_file'):
                cur.execute("ALTER TABLE webphone_records ADD COLUMN record_file VARCHAR(255) DEFAULT ''")
        if pg_table_exists('webphone_daily_stats'):
            for col_sql in ('answered_duration INTEGER NOT NULL DEFAULT 0', 'cost NUMERIC(14,6) NOT NULL DEFAULT 0'):
                col = col_sql.split(' ')[0]
                if not pg_column_exists('webphone_daily_stats', col):
                    cur.execute("ALTER TABLE webphone_daily_stats ADD COLUMN %s" % col_sql)
        if not pg_table_exists('webphone_billing_prices'):
            cur.execute("""
                CREATE TABLE webphone_billing_prices (
                    id SERIAL PRIMARY KEY,
                    country VARCHAR(20) NOT NULL UNIQUE,
                    country_name VARCHAR(40) DEFAULT '',
                    unit_price NUMERIC(14,4) NOT NULL DEFAULT 0,
                    is_active BOOLEAN DEFAULT TRUE,
                    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
                )
            """)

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
                app_name VARCHAR(255) NOT NULL UNIQUE,
                from_email VARCHAR(255) NOT NULL DEFAULT '',
                from_name VARCHAR(255) DEFAULT '',
                team_creator_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            )""")
        if not pg_column_exists('email_app_senders', 'team_creator_id'):
            cur.execute("ALTER TABLE email_app_senders ADD COLUMN team_creator_id INTEGER REFERENCES users(id) ON DELETE SET NULL")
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
        _sms_attempt_view(cur.execute, True)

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
        if not pg_column_exists('users', 'webphone_ext'):
            cur.execute("ALTER TABLE users ADD COLUMN webphone_ext VARCHAR(20) DEFAULT NULL")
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
        # Migration (strict inheritance): Miembro de Equipo and custom roles
        # (data agent) must always follow their team admin's country. Backfill
        # any historic rows created before this rule so they align with their
        # leader (same chain as create_user/update_user). Idempotent.
        try:
            cur.execute("""
                UPDATE users SET country = tc.country
                FROM users tc
                WHERE users.team_creator_id = tc.id
                  AND tc.role = 'team_admin'
                  AND users.role <> 'admin'
                  AND users.role <> 'team_admin'
                  AND tc.country IS NOT NULL
                  AND tc.country <> ''
                  AND (users.country IS NULL OR users.country <> tc.country)
            """)
            conn.commit()
        except Exception as e:
            print(f"Backfill member country (PG) warning: {e}")
            try:
                conn.rollback()
            except Exception:
                pass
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
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                full_name TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'team_member',
                team_creator_id INTEGER,
                category_id INTEGER,
                is_active INTEGER NOT NULL DEFAULT 1,
                daily_limit INTEGER DEFAULT 0,
                session_token TEXT DEFAULT '',
                extnumber TEXT DEFAULT NULL,
                webphone_ext TEXT DEFAULT NULL,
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
                app_name TEXT NOT NULL UNIQUE,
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

            CREATE TABLE IF NOT EXISTS sip_trunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                host TEXT NOT NULL,
                port INTEGER NOT NULL DEFAULT 5060,
                codecs TEXT NOT NULL DEFAULT 'alaw,ulaw',
                dial_prefix TEXT NOT NULL DEFAULT '',
                match_prefix TEXT NOT NULL DEFAULT '',
                sort_order INTEGER NOT NULL DEFAULT 100,
                is_active INTEGER DEFAULT 1,
                note TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS sip_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS sip_client_trunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                ip_whitelist TEXT NOT NULL DEFAULT '',
                codecs TEXT NOT NULL DEFAULT 'alaw,ulaw',
                allow_prefix TEXT NOT NULL DEFAULT '52',
                dial_prefix TEXT NOT NULL DEFAULT '',
                caller_id TEXT NOT NULL DEFAULT '',
                max_channels INTEGER NOT NULL DEFAULT 0,
                sort_order INTEGER NOT NULL DEFAULT 100,
                is_active INTEGER DEFAULT 1,
                note TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS extensions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                extnumber TEXT NOT NULL,
                country TEXT NOT NULL DEFAULT '',
                assigned_to INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(extnumber, country),
                FOREIGN KEY (assigned_to) REFERENCES users(id) ON DELETE SET NULL
            );

            -- Web phone (SIP.js / Telefono Web) call records
            CREATE TABLE IF NOT EXISTS webphone_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                call_token TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                contact_id INTEGER,
                contact_name TEXT NOT NULL DEFAULT '',
                extnumber TEXT NOT NULL DEFAULT '',
                outcome TEXT NOT NULL DEFAULT 'unknown'
                    CHECK(outcome IN ('answered','terminated','failed','rejected',
                                     'no-answer','busy','canceled','unknown')),
                duration INTEGER NOT NULL DEFAULT 0,
                price REAL NOT NULL DEFAULT 0,
                cost REAL NOT NULL DEFAULT 0,
                reason TEXT NOT NULL DEFAULT '',
                record_file TEXT DEFAULT '',
                initiated_at TEXT,
                finished_at TEXT,
                created_by INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (contact_id) REFERENCES contacts(id) ON DELETE SET NULL,
                FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
            );
            CREATE INDEX IF NOT EXISTS idx_webphone_records_creator ON webphone_records(created_by, created_at);
            CREATE INDEX IF NOT EXISTS idx_webphone_records_outcome ON webphone_records(outcome);

            -- Web phone daily aggregate: one row per account per day
            CREATE TABLE IF NOT EXISTS webphone_daily_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                stat_date TEXT NOT NULL,
                total_calls INTEGER NOT NULL DEFAULT 0,
                answered INTEGER NOT NULL DEFAULT 0,
                terminated INTEGER NOT NULL DEFAULT 0,
                failed INTEGER NOT NULL DEFAULT 0,
                total_duration INTEGER NOT NULL DEFAULT 0,
                answered_duration INTEGER NOT NULL DEFAULT 0,
                cost REAL NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(user_id, stat_date),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_webphone_daily_user ON webphone_daily_stats(user_id, stat_date);

            -- Web phone billing prices per country
            CREATE TABLE IF NOT EXISTS webphone_billing_prices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                country TEXT NOT NULL UNIQUE,
                country_name TEXT NOT NULL DEFAULT '',
                unit_price REAL NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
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
        # Web phone billing columns
        for _tbl, _cols in (
            ('webphone_records', (("price", "REAL NOT NULL DEFAULT 0"), ("cost", "REAL NOT NULL DEFAULT 0"), ("record_file", "TEXT DEFAULT ''"))),
            ('webphone_daily_stats', (("answered_duration", "INTEGER NOT NULL DEFAULT 0"), ("cost", "REAL NOT NULL DEFAULT 0"))),
        ):
            try:
                existing = set(table_columns(_tbl))
            except Exception:
                continue
            for _col, _type in _cols:
                if _col not in existing:
                    try:
                        db.execute(f"ALTER TABLE {_tbl} ADD COLUMN {_col} {_type}")
                        db.commit()
                    except Exception:
                        pass
        # Seed default webphone pricing rows (mx/co/pe/ar) if present
        try:
            n = db.execute("SELECT COUNT(*) c FROM webphone_billing_prices").fetchone()['c']
            if n == 0:
                for _iso, _name in (('mx', 'Mexico'), ('co', 'Colombia'), ('pe', 'Peru'), ('ar', 'Argentina')):
                    db.execute(
                        "INSERT INTO webphone_billing_prices (country, country_name, unit_price, is_active) VALUES (?,?,?,1)",
                        (_iso, _name, 0))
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
        # Migration: add webphone_ext (Asterisk local WebRTC peer) to users
        try:
            db.execute("ALTER TABLE users ADD COLUMN webphone_ext TEXT DEFAULT NULL")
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
                    username TEXT UNIQUE NOT NULL,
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

        # Migration: add unit_price to sms_api_configs (precio por SMS por pais)
        try:
            cols = table_columns('sms_api_configs')
            if 'unit_price' not in cols:
                db.execute("ALTER TABLE sms_api_configs ADD COLUMN unit_price REAL DEFAULT 0")
                db.commit()
        except Exception:
            pass

        # Migration: inbound client trunks dial_prefix (customer dial code stripped
        # before the whitelist/normalize stage, e.g. 821 before 52XXXXXXXXXX).
        try:
            cols = table_columns('sip_client_trunks')
            if cols and 'dial_prefix' not in cols:
                db.execute("ALTER TABLE sip_client_trunks ADD COLUMN dial_prefix TEXT DEFAULT ''")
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

        _sms_attempt_view(db.execute, False)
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
                    app_name TEXT NOT NULL UNIQUE,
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

        USERS_DDL_NO_CHECK = (
            'CREATE TABLE users ('
            'id INTEGER PRIMARY KEY AUTOINCREMENT,'
            'username TEXT UNIQUE NOT NULL,'
            'password_hash TEXT NOT NULL,'
            'full_name TEXT NOT NULL DEFAULT \'\','
            'role TEXT NOT NULL DEFAULT \'team_member\','
            'team_creator_id INTEGER,'
            'category_id INTEGER,'
            'is_active INTEGER NOT NULL DEFAULT 1,'
            'daily_limit INTEGER DEFAULT 0,'
            'permissions TEXT DEFAULT \'\','
            'extnumber TEXT DEFAULT NULL,'
            'webphone_ext TEXT DEFAULT NULL,'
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
                db.execute(USERS_DDL_NO_CHECK)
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
                db.execute(USERS_DDL_NO_CHECK)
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

        # Migration (strict inheritance, SQLite): Miembro de Equipo / custom
        # roles must always follow their team admin's country. Backfill historic
        # rows created before this rule (see PG branch above). Idempotent.
        try:
            db.execute("""
                UPDATE users
                SET country = (SELECT tc.country FROM users tc
                               WHERE tc.id = users.team_creator_id
                                 AND tc.role = 'team_admin')
                WHERE team_creator_id IS NOT NULL
                  AND role != 'admin'
                  AND role != 'team_admin'
                  AND (
                      country IS NULL
                      OR country != (SELECT tc.country FROM users tc
                                     WHERE tc.id = users.team_creator_id
                                       AND tc.role = 'team_admin')
                  )
            """)
            db.commit()
        except Exception as e:
            print(f"Backfill member country (SQLite) warning: {e}")
            db.rollback()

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

_WEBPHONE_COUNTRIES = (('mx', 'Mexico'), ('co', 'Colombia'), ('pe', 'Peru'), ('ar', 'Argentina'))

def get_webphone_unit_price(country, db=None):
    """Precio por minuto de llamada web de un pais (webphone_billing_prices).
    0 si el pais no esta configurado."""
    if not country:
        return 0.0
    own = db is None
    if own:
        db = get_db()
    row = db.execute(
        "SELECT unit_price FROM webphone_billing_prices WHERE UPPER(country)=UPPER(?) "
        "AND is_active=1 ORDER BY id LIMIT 1", (str(country),)
    ).fetchone()
    if row and row['unit_price'] is not None:
        try:
            return round(float(row['unit_price']), 6)
        except (ValueError, TypeError):
            return 0.0
    return 0.0

def get_webphone_unit_price_for(user_id, db=None):
    """Precio/minuto de llamada web para una cuenta (por pais del agente)."""
    own = db is None
    if own:
        db = get_db()
    return get_webphone_unit_price(get_effective_sms_country(user_id, db=db), db=db)

def webphone_answered_minutes(duration_seconds):
    """Minutos facturables de una llamada contestada (redondeo hacia arriba).
    Solo cuenta si duration > 0; 0 si no hubo conversacion."""
    try:
        d = max(0, int(duration_seconds or 0))
    except (TypeError, ValueError):
        d = 0
    if d <= 0:
        return 0
    return max(1, -(-d // 60))  # ceil(d/60)

def webphone_call_cost(unit_price, duration_seconds):
    """Coste de una llamada: price/minuto x minutos (redondeo hacia arriba)."""
    mins = webphone_answered_minutes(duration_seconds)
    try:
        return round(float(unit_price or 0) * mins, 6)
    except (TypeError, ValueError):
        return 0.0

def _webphone_record_dir():
    """Directory where Asterisk MixMonitor writes phone-<ext>-<ts>.wav files.
    In the container it is /recordings (shared volume); overridable for tests."""
    return os.environ.get('WEBPHONE_RECORD_DIR') or '/recordings'

def webphone_resolve_record_file(extnumber, initiated_at=None):
    """Match a phone-<EXT>-<YYMMDDHHMMSS>.wav recording on disk for a webphone
    call, using the agent extension and (optionally) the call start time.

    Returns the file path if a matching recording exists, else None.
    """
    if not extnumber:
        return None
    ext = str(extnumber).strip()
    rec_dir = _webphone_record_dir()
    try:
        if not os.path.isdir(rec_dir):
            return None
        ts_hint = ''
        if initiated_at:
            hint = str(initiated_at).strip()
            # accept 'YYYY-MM-DD HH:MM:SS' and 'YYYY-MM-DDTHH:MM:SS'
            hint = hint.replace('T', ' ')
            if ' ' in hint:
                hint = hint[:19]
            digits = ''.join(ch for ch in hint if ch.isdigit())
            if len(digits) >= 14:
                ts_hint = digits[:14]  # YYYYMMDDHHMMSS
            elif len(digits) >= 8:
                ts_hint = digits[:14].ljust(14, '0')
        # candidate files: phone-<ext>-<ts>.wav ; try exact-time match first
        prefix = 'phone-' + ext + '-'
        candidates = []
        try:
            with os.scandir(rec_dir) as it:
                for e in it:
                    if not e.is_file(): continue
                    name = e.name
                    if not name.startswith(prefix): continue
                    if not name.endswith('.wav'): continue
                    candidates.append((name, e.path))
        except OSError:
            return None
        if not candidates:
            return None
        candidates.sort()
        # closest-timestamp heuristic (fall back to newest for that extension)
        if ts_hint:
            best, best_dist = None, None
            for _name, path in candidates:
                ts = ''.join(ch for ch in _name[len(prefix):len(prefix)+14] if ch.isdigit())
                if len(ts) == 14:
                    try:
                        dist = abs(int(ts) - int(ts_hint))
                    except ValueError:
                        dist = None
                    if dist is not None and (best_dist is None or dist < best_dist):
                        best, best_dist = path, dist
            if best:
                return best
        # fallback: newest file for that extension within the same-ish window
        return candidates[-1][1] if candidates else None
    except Exception:
        return None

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
    """Coste de los SMS de un conjunto segun la tarifa comercial: se factura por
    SEGMENTO (long SMS cuenta como varios SMS), aplicando el precio del pais de
    cada cuenta. Suma por cuenta: segmentos * precio unitario."""
    own = db is None
    if own:
        db = get_db()
    seg_by_uid = sms_segments_for_scope(where, params, db=db, group=True)
    total = 0.0
    for uid, segs in seg_by_uid.items():
        try:
            price = get_sms_unit_price_for(uid, db=db) if uid else _unassigned_sms_price(db)
        except Exception:
            price = get_sms_unit_price(db=db)
        total += int(segs) * float(price)
    return round(total, 2)

def sms_segment_breakdown(user_ids, date_filter_sql, date_params, db=None):
    """Return (total_segments, sent_segments, failed_segments) for the given set
    of user ids within the optional single-table date filter."""
    own = db is None
    if own:
        db = get_db()
    if not user_ids:
        return 0, 0, 0
    ph = ','.join('?' * len(user_ids))
    row = db.execute(
        f"SELECT COALESCE(SUM(billed_segments),0) AS total, "
        f"COALESCE(SUM(CASE WHEN status IN ('sent','delivered') THEN billed_segments ELSE 0 END),0) AS sent, "
        f"COALESCE(SUM(CASE WHEN status='failed' THEN billed_segments ELSE 0 END),0) AS failed "
        f"FROM sms_attempts WHERE created_by IN ({ph}) {date_filter_sql} "
        f"AND LOWER(COALESCE(api_msg,'')) NOT LIKE '%simulado%'",
        list(user_ids) + list(date_params)
    ).fetchone()
    return int(row['total'] or 0), int(row['sent'] or 0), int(row['failed'] or 0)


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
        f"COALESCE(SUM(CASE WHEN status='failed' THEN billed_segments ELSE 0 END),0) AS failed "
        f"FROM sms_attempts WHERE created_by IN ({ph}) {date_filter_sql} "
        f"AND LOWER(COALESCE(api_msg,'')) NOT LIKE '%simulado%' GROUP BY created_by",
        list(user_ids) + list(date_params)
    ).fetchall()
    for r in rows:
        result[r['created_by']] = {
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

def calc_cost(count, price):
    """Calcula el coste total redondeado a 2 decimales."""
    try:
        return round(float(count or 0) * float(price or 0), 2)
    except (ValueError, TypeError):
        return 0.0

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({'error': 'No autorizado'}), 401
        user_row = get_db().execute("SELECT * FROM users WHERE id=? AND is_active=1", (session['user_id'],)).fetchone()
        if not user_row:
            session.clear()
            return jsonify({'error': 'Sesion expirada'}), 401
        user = dict(user_row)
        # Estrategia B: solo la ultima sesion iniciada es valida.
        # Si el token de la cookie no coincide con el de la base, se invalida.
        if not user.get('session_token') or session.get('session_token') != user.get('session_token'):
            session.clear()
            return jsonify({'error': 'Sesion invalidada. Se ha iniciado sesion en otro dispositivo.'}), 401
        g.user = user
        return f(*args, **kwargs)
    return decorated

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({'error': 'No autorizado'}), 401
        user_row = get_db().execute("SELECT * FROM users WHERE id=? AND is_active=1", (session['user_id'],)).fetchone()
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
        return f(*args, **kwargs)
    return decorated

def manager_required(f):
    """Require admin or team_admin role."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({'error': 'No autorizado'}), 401
        user_row = get_db().execute("SELECT * FROM users WHERE id=? AND is_active=1", (session['user_id'],)).fetchone()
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
    permissions = [p for p in permissions if p not in ADMIN_ONLY_PAGES]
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
SMS_STATUS_CODES = {
    0: 'Exito',
    10: 'Parametros requeridos faltantes',
    11: 'Parametros invalidos',
    12: 'Cuenta/contrasena incorrectos',
    13: 'Saldo insuficiente',
    14: 'IP no en lista blanca',
    15: 'Limite de frecuencia excedido',
    16: 'Problema con el contenido',
    17: 'Error de codificacion',
    18: 'Problema con la firma',
    19: 'Error de plantilla',
    20: 'SMS no encontrado',
    21: 'Error del sistema',
    22: 'Numero invalido',
    23: 'Contenido sensible',
    24: 'Numero en lista negra',
}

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
        'id': config['id'],
        'name': config['name'] or '',
        'country': config['country'] or '',
        'domain': config['domain'] or '',
        'spid': config['spid'] or '',
        'api_pwd': config['api_pwd'] or '',
        'sender_name': config['sender_name'] or '',
        'unit_price': uprice,
    }

def get_user_api_country(user_row):
    """Pais de configuracion (SMS + voz) de una cuenta.

    Sigue SIEMPRE el pais del Administrador de Equipo que gestiona la cuenta
    (creador del equipo). El Administrador del Sistema (admin) no pertenece a
    ningun equipo y usa la configuracion global (devuelve '').
    """
    if not user_row:
        return ''
    if isinstance(user_row, dict):
        user_row = dict(user_row)
    else:
        user_row = dict(user_row)
    if user_row['role'] == 'admin':
        return ''
    ta_id = user_row.get('team_creator_id')
    if user_row['role'] == 'team_admin':
        # El propio administrador de equipo: su pais.
        ta_id = user_row.get('id')
    if not ta_id:
        return normalize_country(user_row.get('country') or '')
    row = get_db().execute(
        "SELECT country FROM users WHERE id=? AND country IS NOT NULL AND country != ''",
        (ta_id,)
    ).fetchone()
    return normalize_country(row['country'] if row else '')


# Country-name normalisation for legacy SMS config rows. Mirrors the JS
# helper _countryFromNameOrCode used by the unified config page: rows that
# stored a non-ISO value in `country` (e.g. empty, "Mexico", "Colombia ") are
# displayed under the right country block there, so the server-side lookup
# must accept the same forms to avoid "No hay configuracion SMS para el pais".
_SMS_COUNTRY_NAME_ALIASES = {
    'mx': ('mexico', 'méx', 'mex'),
    'co': ('colombia', 'col', 'colomb'),
    'pe': ('peru', 'per', 'perú'),
    'ar': ('argentina', 'arg', 'argent'),
}


def _sms_row_matches_country(config, cc):
    """True when an sms_api_configs row belongs to country code `cc`.

    Accepts an exact ISO code (uppercase-insensitive), or any documented
    country-name alias (Mexico/Colombia/Peru/Argentina + short forms) so
    legacy rows with a name-ish/in-empty `country` still resolve.
    """
    stored = (config['country'] or '').strip().lower()
    if stored == cc:
        return True
    aliases = _SMS_COUNTRY_NAME_ALIASES.get(cc, ())
    if stored and any(a == stored for a in aliases):
        return True
    # Some legacy rows only carry the country in the display `name`.
    name = (config['name'] or '').strip().lower()
    return bool(name and any(a == name for a in aliases))


def get_sms_config_for_country(country):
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
    config = next((c for c in rows if _sms_row_matches_country(c, cc)), None)
    if not config:
        return None
    try:
        uprice = float(config['unit_price']) if config['unit_price'] is not None else 0.0
    except (ValueError, TypeError):
        uprice = 0.0
    return {
        'id': config['id'],
        'name': config['name'] or '',
        'country': config['country'] or cc,
        'domain': config['domain'] or '',
        'spid': config['spid'] or '',
        'api_pwd': config['api_pwd'] or '',
        'sender_name': config['sender_name'] or '',
        'unit_price': uprice,
    }


def get_team_sms_config(user_id):
    """Get SMS API config for a user.

    The config ALWAYS follows the country of the team admin that manages the
    account (the system admin uses the global config). Returns None when the
    account's country has no SMS config row -> the caller must return 404.
    """
    db = get_db()
    user = db.execute(
        "SELECT id, role, team_creator_id, country FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    if not user or user['role'] == 'admin':
        return get_sms_api_config()
    country = get_user_api_country(user)
    # Cuentas no-admin sin pais de equipo (p.ej. un Administrador de Equipo
    # historico sin pais): NO caen a la config global -> el emisor devuelve 404
    # para obligar a asignar el pais del equipo.
    if not country:
        return None
    return get_sms_config_for_country(country)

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


def phone_to_das(phone):
    """Convert a normalized phone (+52...) to the API 'das' format (0052...)."""
    p = normalize_phone(phone)
    if p.startswith('+'):
        return '00' + p[1:]
    return p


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
    try:
        rows = db.execute(
            "SELECT phone, name, app_name, amount, discount_amount, payment_link "
            "FROM contacts WHERE REPLACE(REPLACE(REPLACE(phone, ' ', ''), '-', ''), '+', '') IN (" + placeholders + ")",
            stripped
        ).fetchall()
    except Exception:
        rows = []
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


def resolve_extension_pool_country(member_country=None, team_admin_id=None, db=None):
    """Pais del que se toma la extension para un agente nuevo.

    Orden de fallback (igual que la marcacion de voz):
      pais propio del miembro (form) -> pais del lider de equipo (team_admin)
      -> pais por defecto del equipo (team_config) -> 'mx'.
    Asi, si el lider/equipo es de Mexico y el miembro no trae pais, la
    extension se toma del pool de Mexico en vez del pool vacio ''.
    """
    c = normalize_country(member_country)
    if c:
        return c
    own_db = db is None
    if own_db:
        db = get_db()
    # Pais del lider que crea/gestiona al miembro.
    if team_admin_id:
        row = db.execute(
            "SELECT country FROM users WHERE id = ? AND country IS NOT NULL AND country != ''",
            (team_admin_id,)
        ).fetchone()
        c = normalize_country(row['country'] if row and not isinstance(row, tuple) else '')
        if c:
            return c
    # Pais por defecto del equipo (team_config, si la columna existe).
    try:
        if getattr(db, 'db_type', 'sqlite') == 'postgres':
            tc = db.execute("SELECT country FROM team_config WHERE country IS NOT NULL AND country != '' ORDER BY id LIMIT 1").fetchone()
        else:
            cols = {r[1] for r in db.execute("PRAGMA table_info(team_config)").fetchall()}
            tc = db.execute("SELECT country FROM team_config WHERE country IS NOT NULL AND country != '' ORDER BY id LIMIT 1").fetchone() if 'country' in cols else None
        if tc:
            val = tc['country'] if not isinstance(tc, tuple) else tc[0]
            c = normalize_country(val)
            if c:
                return c
    except Exception:
        pass
    return 'mx'


def _leader_country(db, leader_id):
    """Pais del Administrador de Equipo (team_admin) que gestiona una cuenta.

    Las cuentas de Miembro y roles personalizados (data agent) siempre lo
    heredan de su lider de equipo, no se eligen manualmente.
    """
    if not leader_id:
        return None
    row = db.execute("SELECT country FROM users WHERE id = ?", (leader_id,)).fetchone()
    if not row:
        return None
    c = normalize_country(row['country'] if not isinstance(row, tuple) else row[0])
    return c or None


def allocate_extension(exclude_id=None, country=None):
    """Auto-assign a free extension for a country.

    Prefers the extensions catalog (managed from the Extensiones page); when
    the catalog is empty (older installs that only configured pool strings),
    falls back to the voice_config pool strings. Returns the chosen extension
    or '' if none is available. The caller must invoke
    _extensions_mark_assigned(ext, user_id, country) after the user is created.
    """
    import random as _random
    _extensions_seed_from_config()
    country = normalize_country(country)
    if _extensions_table_ready():
        picked = _extensions_allocate(country, exclude_id=exclude_id)
        if picked:
            return picked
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
# Webphone (browser SIP.js -> Asterisk gateway) local peer allocation.
#
# This is a DIFFERENT number space from `extensions`/`users.extnumber`:
#   * users.extnumber = VOS3000 large number, used by the Infinity voice
#     click-to-call feature (provider-side SIP).
#   * users.webphone_ext = a local Asterisk WebRTC endpoint from the numeric
#     peer range (default 1001-1200, mirrors the asterisk container's
#     PEER_START..PEER_END). The browser registers this over WSS; Asterisk
#     then routes the call out through its VOS3000 trunk.
# All local peers authenticate with the single shared PHONE_PEER_SECRET.
# ---------------------------------------------------------------------------

def _webphone_peer_range():
    """Return (start, end) local Asterisk peer numbers from the environment.

    Defaults mirror the asterisk container entrypoint (1001-1150).
    """
    def _int(name, default):
        try:
            v = int(os.environ.get(name, ''))
            return v if v > 0 else default
        except (TypeError, ValueError):
            return default
    start = _int('PHONE_PEER_START', 1001)
    end = _int('PHONE_PEER_END', 1200)
    if end < start:
        end = start
    return start, end


def _normalize_webphone_peer(value):
    """Normalize to a 4-digit local peer string, or '' if not a plain number."""
    d = ''.join(ch for ch in str(value or '') if ch.isdigit())
    return d.lstrip('0') and str(int(d)).zfill(4) or ''


def allocate_webphone_peer(exclude_id=None):
    """Pick a free local Asterisk WebRTC peer and persist it on the user.

    Selects the lowest free peer in PHONE_PEER_START..PHONE_PEER_END that is
    not already held by another ACTIVE account, then writes it to
    users.webphone_ext. Returns the 4-digit peer string, or '' when the whole
    range is in use. The exclusion id is the caller's own row so its current
    peer is reused rather than treated as taken. Inactive accounts do not
    consume a peer; if such an account is later reactivated it is simply
    allocated the next free number.
    """
    db = get_db()
    start, end = _webphone_peer_range()
    taken = set()
    rows = db.execute(
        "SELECT webphone_ext FROM users "
        "WHERE is_active = 1 "
        "AND webphone_ext IS NOT NULL AND TRIM(webphone_ext) <> ''"
    ).fetchall()
    for row in rows:
        val = row['webphone_ext'] if not isinstance(row, tuple) else row[0]
        p = _normalize_webphone_peer(val)
        if p and p.isdigit():
            taken.add(int(p))
    if exclude_id:
        own = db.execute(
            "SELECT webphone_ext FROM users WHERE id=?", (exclude_id,)
        ).fetchone()
        ownv = own['webphone_ext'] if own and not isinstance(own, tuple) else (own[0] if own else '')
        ownp = _normalize_webphone_peer(ownv)
        if ownp and ownp.isdigit():
            taken.discard(int(ownp))
    for n in range(start, end + 1):
        if n not in taken:
            peer = str(n).zfill(4)
            # A disabled account may still show this peer as stale data; clear
            # it so a peer is never stored on two rows at once.
            db.execute(
                "UPDATE users SET webphone_ext=NULL "
                "WHERE is_active = 0 AND webphone_ext = ?",
                (peer,)
            )
            return peer
    return ''


def ensure_webphone_peer(user_id):
    """Make sure one account holds a valid local webphone peer; allocate and
    persist one when it has none. Returns the peer string or '' if the whole
    range is exhausted. Safe to call repeatedly (idempotent).
    """
    db = get_db()
    row = db.execute(
        "SELECT webphone_ext FROM users WHERE id=?", (user_id,)
    ).fetchone()
    if not row:
        return ''
    val = row['webphone_ext'] if not isinstance(row, tuple) else row[0]
    peer = _normalize_webphone_peer(val)
    start, end = _webphone_peer_range()
    if peer and peer.isdigit() and start <= int(peer) <= end:
        return peer
    picked = allocate_webphone_peer(exclude_id=user_id)
    if not picked:
        return ''
    try:
        db.execute(
            "UPDATE users SET webphone_ext=? WHERE id=?", (picked, user_id)
        )
        db.commit()
    except Exception:
        db.rollback()
        return ''
    return picked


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


def _extensions_seed_from_config(force=False):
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
    db.commit()


def _extensions_allocate(country, exclude_id=None):
    """Pick and atomically mark a free extension for the country from the
    extensions catalog. Returns the extension string or '' if none available.
    """
    import random as _random
    db = get_db()
    country = normalize_country(country)
    rows = db.execute(
        "SELECT id, extnumber FROM extensions "
        "WHERE country=? AND (assigned_to IS NULL) "
        "ORDER BY id",
        (country,)
    ).fetchall()
    candidates = []
    for r in rows:
        ext = r['extnumber'] if not isinstance(r, tuple) else r[1]
        eid = r['id'] if not isinstance(r, tuple) else r[0]
        # Extra safety: ensure no active user holds it (assigned_to should be
        # NULL already, but users assigned before the table existed may exist).
        if _find_user_by_extnumber(ext, exclude_id=exclude_id):
            continue
        candidates.append((eid, ext))
    if not candidates:
        return ''
    eid, ext = _random.choice(candidates)
    return ext


def _extensions_mark_assigned(extnumber, user_id, country):
    """Link an extension row to a user after allocation."""
    if not _extensions_table_ready() or not extnumber:
        return
    db = get_db()
    country = normalize_country(country)
    norm = _normalize_extnumber(extnumber)
    row = db.execute(
        "SELECT id FROM extensions WHERE LOWER(TRIM(extnumber))=LOWER(?) AND country=?",
        (norm, country)
    ).fetchone()
    if row:
        eid = row['id'] if not isinstance(row, tuple) else row[0]
        db.execute("UPDATE extensions SET assigned_to=? WHERE id=?", (user_id, eid))
        db.commit()
    else:
        # Auto-register an extension that came from the legacy pool string.
        owner = _find_user_by_extnumber(norm)
        db.execute(
            "INSERT INTO extensions (extnumber, country, assigned_to) VALUES (?,?,?)",
            (norm, country, user_id if not owner else owner['id'])
        )
        db.commit()


def _extensions_release(extnumber):
    """Clear assigned_to for an extension when a user releases it."""
    if not _extensions_table_ready() or not extnumber:
        return
    db = get_db()
    norm = _normalize_extnumber(extnumber)
    db.execute(
        "UPDATE extensions SET assigned_to=NULL WHERE LOWER(TRIM(extnumber))=LOWER(?)",
        (norm,)
    )
    db.commit()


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
    return bool(config['domain'] and config['spid'] and config['api_pwd'])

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

    # Normalize and convert phone format: +52... -> 0052...
    das = phone_to_das(phone)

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
        result = resp.json()
        return result
    except http_requests.exceptions.ConnectTimeout:
        # ConnectTimeout also inherits Timeout. No connection was established.
        return {'code': -3, 'msg': 'Tiempo de conexion agotado', 'data': None, 'not_submitted': True}
    except http_requests.exceptions.Timeout:
        # Waiting for a response after submitting is billable.
        return {'code': -2, 'msg': 'Tiempo de espera agotado', 'data': None}
    except http_requests.exceptions.ConnectionError:
        # No network request reached the carrier (bad domain / refused host):
        # nothing was submitted -> caller must NOT persist submitted_at and the
        # billing view must NOT charge this row (api_code=-3 -> unproven).
        return {'code': -3, 'msg': 'Error de conexion con el proveedor', 'data': None, 'not_submitted': True}
    except Exception as e:
        # Unexpected error: submission cannot be proven either way -> never bill.
        return {'code': -4, 'msg': f'Error: {str(e)}', 'data': None, 'not_submitted': True}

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
        # Normalize and convert phone format: +52... -> 0052...
        das = phone_to_das(phone)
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
        result = resp.json()
        return result
    except http_requests.exceptions.ConnectTimeout:
        # ConnectTimeout also inherits Timeout. No connection was established.
        return {'code': -3, 'msg': 'Tiempo de conexion agotado', 'data': None, 'not_submitted': True}
    except http_requests.exceptions.Timeout:
        # Waiting for a response after submitting is billable.
        return {'code': -2, 'msg': 'Tiempo de espera agotado', 'data': None}
    except http_requests.exceptions.ConnectionError:
        # No network request reached the carrier -> nothing submitted -> never bill.
        return {'code': -3, 'msg': 'Error de conexion con el proveedor', 'data': None, 'not_submitted': True}
    except Exception as e:
        # Unexpected error: submission cannot be proven either way -> never bill.
        return {'code': -4, 'msg': f'Error: {str(e)}', 'data': None, 'not_submitted': True}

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
        resp = http_requests.get(url, params=params, timeout=15)
        result = resp.json()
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

@app.after_request
def add_cache_headers(response):
    """Add cache headers: HTML must not be cached (so asset version bumps take effect);
    static files under /static/ use 1 hour cache with ETag validation."""
    if request.path == '/' or request.path.startswith('/api/'):
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    elif request.path.startswith('/static/'):
        response.headers['Cache-Control'] = 'public, max-age=3600'
    return response

@app.route('/')
def index():
    # Root always renders the SPA (login card when anonymous, panel when a
    # session exists) — pagoserve.com is the SMS Marketing entry point.
    return render_template(
        'index.html',
        app_environment=app.config['APP_ENVIRONMENT'],
        app_label=app.config['APP_LABEL'],
    )


@app.route('/panel')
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
    user = db.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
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

    # Record login IP and rotate session token
    login_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
    db.execute(
        "UPDATE users SET last_login_ip=?, last_login_at=datetime('now'), session_token=? WHERE id=?",
        (login_ip, session_token, user['id'])
    )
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
    session.clear()
    return jsonify({'message': 'Sesion cerrada'})

@app.route('/api/auth/me', methods=['GET'])
@login_required
def get_me():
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
            permissions = ['dashboard', 'contacts', 'groups', 'templates', 'send', 'records', 'calls', 'content-search', 'users', 'my-account', 'my-team', 'all-teams', 'api-config', 'email-senders', 'extensions', 'email', 'email-records', 'email-config', 'retention', 'role-permissions']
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
    if g.user.get('role') != 'admin':
        for p in AUTO_GRANT_PAGES:
            if p not in permissions:
                permissions.append(p)

    # Get team country code. The country follows the team admin of the account
    # (all accounts in a team inherit their team admin's pais) so the dashboard
    # phone default matches the actual API/voice country.
    team_country = ''
    try:
        if g.user['role'] == 'admin':
            cfg = db.execute("SELECT country FROM sms_api_configs WHERE is_active = 1 LIMIT 1").fetchone()
            if cfg:
                team_country = cfg['country'] or ''
        else:
            team_country = get_user_api_country(g.user)
    except Exception as e:
        app.logger.error(f"Error loading team country: {e}")

    country_codes = {'MX': '+52', 'CO': '+57', 'US': '+1', 'BR': '+55'}
    team_country_code = country_codes.get(team_country, '+52')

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

    return jsonify({
        'user': {
            'id': g.user['id'],
            'username': g.user['username'],
            'full_name': g.user['full_name'],
            'role': g.user['role'],
            'role_label': ROLE_LABELS.get(g.user['role'], g.user['role']),
            'permissions': permissions,
            'permsConfigured': perms_configured,
            'extnumber': g.user['extnumber'] if 'extnumber' in g.user.keys() else None,
            'webphone_ext': g.user['webphone_ext'] if 'webphone_ext' in g.user.keys() else None,
            'webphone_configured': bool(os.environ.get('PHONE_PEER_SECRET', '')),
            'country': normalize_country(g.user['country']) if 'country' in g.user.keys() else '',
            'country_label': COUNTRY_LABELS.get(normalize_country(g.user['country'])) if 'country' in g.user.keys() else '',
            'category_id': category_id,
            'category_name': category_name,
            'category_retention_days': category_retention_days,
            'team_country_code': team_country_code,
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

    sms_limit = effective_daily_sms_limit(db, g.user) if sms_enforced else 0
    mail_limit = effective_daily_email_limit(db, g.user) if mail_enforced else 0
    sms_used = count_today_sms(db, uid)
    mail_used = count_today_emails(db, uid)

    def _block(used, limit, enforced):
        return {
            'used': used,
            'limit': limit,
            'remaining': (limit - used) if enforced and limit > 0 else None,
            'enforced': enforced,
        }

    return jsonify({
        'role': role,
        'sms': _block(sms_used, sms_limit, sms_enforced),
        'email': _block(mail_used, mail_limit, mail_enforced),
    })


@app.route('/api/my/webphone-credential', methods=['GET'])
@login_required
def my_webphone_credential():
    """Return the current user's local Asterisk peer + shared peer secret so
    the embedded webphone auto-registers without a prior manual login on the
    standalone phone page.

    The registered account is users.webphone_ext (a numeric local WebRTC peer
    in PHONE_PEER_START..PHONE_PEER_END), NOT users.extnumber (which is the
    VOS3000 large number used by Infinity voice calls). A free peer is auto-
    allocated on first use.
    """
    db = get_db()
    uid = g.user['id']
    ext = _normalize_webphone_peer(g.user.get('webphone_ext') or '')
    start, end = _webphone_peer_range()

    if not ext or not (start <= int(ext) <= end):
        picked = allocate_webphone_peer(exclude_id=uid)
        if not picked:
            return jsonify({
                'configured': False,
                'reason': 'no_extension',
                'message': 'Todas las extensiones del telefono web (' + str(start) + '-' + str(end) + ') estan en uso; pida al administrador que amplie el rango.',
            }), 409
        ext = picked
        try:
            db.execute(
                "UPDATE users SET webphone_ext=? WHERE id=?",
                (ext, uid),
            )
            db.commit()
        except Exception:
            db.rollback()

    secret = os.environ.get('PHONE_PEER_SECRET', '') or ''
    if not secret:
        return jsonify({
            'configured': False,
            'reason': 'no_secret',
            'extension': ext,
            'message': 'El servidor no tiene configurado el secreto SIP (PHONE_PEER_SECRET).',
        }), 503

    return jsonify({
        'configured': True,
        'extension': ext,
        'secret': secret,
    })


def _normalize_outbound_destination(raw):
    """Mirror of the Asterisk [normalize] dialplan (extensions.conf):

    filter digits -> if it starts with 52 and is longer than 10 digits, strip
    the country code -> if an 11-digit number starting with 1 remains, drop it.
    Returns the local (10-digit) number that [out] routes on.
    """
    num = ''.join(ch for ch in str(raw or '') if ch.isdigit())
    local = num
    if local[:2] == '52' and len(local) > 10:
        local = local[2:]
    if local[:1] == '1' and len(local) == 11:
        local = local[1:]
    return num, local


@app.route('/api/my/webphone-route-trace', methods=['GET'])
@login_required
def my_webphone_route_trace():
    """Predict which outbound SIP trunk a dialed number will use, applying the
    SAME logic as the generated [trunks-route] dialplan (sort_order ASC, first
    match_prefix wins, empty match_prefix = catch-all; otherwise the static
    VOS3000 fallback or Hangup(34) when that switch is off).

    Powers the WebPhone debug card so the agent sees the line + the exact
    destination string sent to the carrier at dial time.
    Query: ?to=<number>
    """
    raw = request.args.get('to', '')
    raw_num, local = _normalize_outbound_destination(raw)
    trunks = list_sip_trunks(active_only=True)

    matched = None
    matched_prefix = None
    is_catchall = False
    for t in trunks:
        prefixes = [p for p in (t.get('match_prefix') or '').split(',') if p]
        if not prefixes:
            matched = t
            is_catchall = True
            break
        hit = next((p for p in prefixes if local.startswith(p)), None)
        if hit:
            matched = t
            matched_prefix = hit
            break

    if matched:
        dest = (matched.get('dial_prefix') or '') + local
        return jsonify({
            'input': raw,
            'normalized': local,
            'route': 'managed',
            'trunk_id': matched['id'],
            'trunk_name': matched['name'],
            'endpoint': _trunk_endpoint_name(matched['name']),
            'host': matched['host'],
            'port': int(matched['port'] or 5060),
            'match_prefix': matched_prefix or '',
            'catch_all': is_catchall,
            'dial_prefix': matched.get('dial_prefix') or '',
            'destination': dest,
            'dial_string': 'PJSIP/%s/sip:%s@%s:%d' % (
                _trunk_endpoint_name(matched['name']), dest, matched['host'],
                int(matched['port'] or 5060)),
        })

    if get_vos3000_fallback_enabled():
        return jsonify({
            'input': raw,
            'normalized': local,
            'route': 'vos3000_static',
            'trunk_name': 'VOS3000 (respaldo estatico)',
            'endpoint': 'trunk-vos3000',
            'host': os.environ.get('VOS3000_HOST', ''),
            'port': int(os.environ.get('VOS3000_PORT') or 5060),
            'destination': local,
            'dial_string': 'PJSIP/trunk-vos3000/%s' % local,
        })

    return jsonify({
        'input': raw,
        'normalized': local,
        'route': 'rejected',
        'trunk_name': None,
        'cause_code': 34,
        'destination': None,
        'dial_string': None,
        'message': 'Ninguna linea coincide y el respaldo VOS3000 esta desactivado (Hangup 34).',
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
            "WHERE category_id IS NOT NULL GROUP BY category_id"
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


@app.route('/api/users', methods=['GET'])
@manager_required
def list_users():
    db = get_db()
    current = g.user
    role_filter = request.args.get('role', '').strip()
    search = request.args.get('search', '').strip()

    # Base query with team creator name and category
    base_select = """
        SELECT u.id, u.username, u.full_name, u.role, u.permissions, u.team_creator_id,
               u.is_active, u.created_at, u.updated_at,
               u.last_login_ip, u.last_login_at, u.extnumber, u.webphone_ext, u.country,
               u.category_id,
               c.name AS category_name, c.retention_days AS category_retention_days,
               tc.username AS team_creator_name, tc.full_name AS team_creator_fullname,
               tc.role AS team_creator_role, tc.country AS team_creator_country
        FROM users u
        LEFT JOIN users tc ON u.team_creator_id = tc.id
        LEFT JOIN user_categories c ON u.category_id = c.id
    """

    if current['role'] == 'admin':
        where_clauses = ["u.id != ?"]
        params = [current['id']]
        if role_filter:
            where_clauses.append("u.role = ?")
            params.append(role_filter)
        if search:
            where_clauses.append("(u.username LIKE ? OR u.full_name LIKE ?)")
            params.extend([f'%{search}%', f'%{search}%'])
        where_sql = " WHERE " + " AND ".join(where_clauses) if where_clauses else ""
        users = db.execute(base_select + where_sql + " ORDER BY u.created_at DESC", params).fetchall()
    else:
        # Team admin sees all team members (team_creator_id = current['id'] OR same team)
        where_clauses = ["(u.team_creator_id = ? OR (u.team_creator_id IN (SELECT team_creator_id FROM users WHERE id = ?) AND u.team_creator_id IS NOT NULL))"]
        params = [current['id'], current['id']]
        if role_filter:
            where_clauses.append("u.role = ?")
            params.append(role_filter)
        if search:
            where_clauses.append("(u.username LIKE ? OR u.full_name LIKE ?)")
            params.extend([f'%{search}%', f'%{search}%'])
        where_sql = " AND ".join(where_clauses)
        users = db.execute(base_select + " WHERE " + where_sql + " ORDER BY u.created_at DESC", params).fetchall()

    result = []
    for u in users:
        ud = dict(u)
        ud['role_label'] = ROLE_LABELS.get(ud['role'], ud['role'])
        # Country (Pais column): show the account's own country, else inherit
        # the country of its team admin (same chain as create_user:
        # self -> team leader -> team default). This keeps e.g. a member whose
        # team leader is Mexico (AK-MX/AG-MX) showing "Mexico" even when it has
        # no country of its own (common for inactive accounts).
        own_country = normalize_country(ud.get('country'))
        ud['country'] = own_country or normalize_country(ud.get('team_creator_country'))
        ud['country_label'] = COUNTRY_LABELS.get(ud['country'], '') if ud['country'] else ''
        # Parse permissions
        import json as _json
        perms_raw = ud.get('permissions', '') or ''
        try:
            ud['permissions'] = _json.loads(perms_raw) if perms_raw else []
        except Exception:
            ud['permissions'] = []
        # Admin always has all permissions
        if ud['role'] == 'admin':
            ud['permissions'] = ['dashboard', 'contacts', 'groups', 'templates', 'send', 'records', 'calls', 'content-search', 'users', 'my-account', 'my-team', 'all-teams', 'api-config', 'email-senders', 'extensions']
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
    return jsonify({'users': result})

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
                leader = db.execute("SELECT id FROM users WHERE id=? AND role='team_admin'", (requested_team_id,)).fetchone()
                if not leader:
                    return jsonify({'error': 'El equipo seleccionado no existe'}), 400
                team_creator_id = requested_team_id
            else:
                team_creator_id = None
    elif current['role'] == 'team_admin':
        # Team admin can create team members OR any custom role (e.g. a data
        # agent). Both are placed under this team (team_creator_id = self), so
        # they share the team's data scope. The default team_member behaviour
        # is kept when no explicit role is supplied.
        if not _is_custom_role(role):
            if role != 'team_member':
                return jsonify({'error': 'Solo puede crear Miembros de Equipo'}), 400
        else:
            # Ensure the custom role exists in role_permissions.
            rp = db.execute("SELECT role FROM role_permissions WHERE role = ?", (role,)).fetchone()
            if not rp:
                return jsonify({'error': 'El rol no existe'}), 400
        team_creator_id = current['id']
    else:
        return jsonify({'error': 'Permisos insuficientes'}), 403
    db = get_db()
    existing = db.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
    if existing:
        return jsonify({'error': 'El nombre de usuario ya existe'}), 409
    # Las extensiones NO se asignan manualmente: se elige automaticamente una
    # libre del pool configurado si el administrador marca "asignar telefono".
    assign_extension = bool(data.get('assign_extension', False))
    extnumber = None
    raw_country = normalize_country(data.get('country'))
    # El Administrador de Equipo DEBE tener pais: todas las cuentas de su equipo
    # siguen su pais para resolver la API SMS/voz; sin pais no habria match.
    if role == 'team_admin' and not raw_country:
        return jsonify({'error': 'El Administrador de Equipo debe tener un pais asignado (Mexico/Colombia/Peru/Argentina)'}), 400
    # Categoria del empleado (define los dias de retencion de sus contactos).
    # Si no se especifica, se asigna la categoria por defecto.
    category_id = resolve_category_id(data.get('category_id'))
    if category_id is None and not (data.get('category_id') is not None and str(data.get('category_id')).strip() != ''):
        category_id = get_default_category_id()
    # Pais del agente. Regla estricta:
    #   - team_admin: se toma de la seleccion del usuario (obligatorio).
    #   - Miembro de Equipo / rol personalizado (data agent): se hereda SIEMPRE
    #     del Administrador de Equipo que lo gestiona (team_creator_id). El pais
    #     recibido en el formulario se ignora para estas cuentas, no se puede
    #     elegir manualmente (la API SMS/voz sigue el pais del lider).
    if role == 'team_admin':
        country = raw_country
    else:
        country = _leader_country(db, team_creator_id) or None
    if assign_extension:
        extnumber = allocate_extension(country=country)
        if not extnumber:
            label = {'mx': 'Mexico', 'co': 'Colombia', 'pe': 'Peru', 'ar': 'Argentina'}.get(country, 'el pool')
            return jsonify({'error': f'No hay extensiones disponibles para {label}. Pida al administrador del sistema que agregue mas extensiones en Configuracion de Voz.'}), 409
    # Pre-allocate a local webphone peer so every new account is immediately
    # able to register the embedded phone. A full range leaves webphone_ext
    # NULL (the admin backfill or lazy credential endpoint fills it later).
    webphone_peer = allocate_webphone_peer() or None
    cur = db.execute(
        "INSERT INTO users (username, password_hash, full_name, role, team_creator_id, extnumber, webphone_ext, country, category_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (username, hash_password(password), full_name, role, team_creator_id, extnumber, webphone_peer, country or None, category_id)
    )
    new_user_id = cur.lastrowid
    EXPORTABLE_PASSWORDS[int(new_user_id)] = password
    if extnumber:
        _extensions_mark_assigned(extnumber, new_user_id, country)
    # If creating a team_admin, create team_config (API follows country, so no
    # manual api_config_id is stored).
    if role == 'team_admin':
        db.execute(
            "INSERT INTO team_config (team_admin_id, daily_sms_limit) VALUES (?, 100)",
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
    user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not user:
        return jsonify({'error': 'Usuario no encontrado'}), 404
    # Permission checks
    if current['role'] == 'admin':
        # System admin can edit anyone except changing their own role
        pass
    elif current['role'] == 'team_admin':
        # Team admin can only edit their own team members
        if user['team_creator_id'] != current['id']:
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
    # System admin can (re)assign a team_member / custom-role account to a team
    # (team_creator_id), or detach it (equipo_id='' / null). team_admin rows are
    # never attached to another team.
    if current['role'] == 'admin' and ('team_creator_id' in data or 'equipo_id' in data):
        raw_team = data.get('team_creator_id', data.get('equipo_id', None))
        if raw_team is None or str(raw_team).strip() == '':
            new_team = None
        elif str(raw_team).strip().isdigit():
            new_team = int(raw_team)
            leader = db.execute("SELECT id FROM users WHERE id=? AND role='team_admin'", (new_team,)).fetchone()
            if not leader:
                return jsonify({'error': 'El equipo seleccionado no existe'}), 400
        else:
            new_team = None
        # A team leader cannot be attached to a parent team.
        target_role = (data.get('role') if (current['role'] == 'admin' and 'role' in data) else user['role'])
        if target_role == 'team_admin':
            new_team = None
        updates.append("team_creator_id=?")
        params.append(new_team)
    if is_active in (0, 1, True, False):
        updates.append("is_active=?")
        params.append(int(is_active))
    # Pais del agente (mx/co/pe). Cambiar de pais no reasigna la extension:
    # si tenia una y el pais cambia, el admin debe liberarla y reasignar.
    # Regla estricta de herencia:
    #   - team_admin: pais seleccionado por el usuario (obligatorio).
    #   - Miembro de Equipo / rol personalizado (data agent): SIEMPRE se hereda
    #     del Administrador de Equipo que lo gestiona (team_creator_id, incluido
    #     el que se asigne en esta misma edicion). El pais del formulario se
    #     ignora para estas cuentas: no pueden elegirlo manualmente.
    target_role = (data.get('role') if (current['role'] == 'admin' and 'role' in data) else user['role'])
    if target_role == 'team_admin':
        if 'country' in data:
            new_country = normalize_country(data.get('country'))
            if not new_country:
                return jsonify({'error': 'El Administrador de Equipo debe tener un pais asignado (Mexico/Colombia/Peru/Argentina)'}), 400
            updates.append("country=?")
            params.append(new_country)
    else:
        # Miembro / rol personalizado: el pais quedara atado al lider del equipo.
        # Resolvemos el team_creator_id final (el asignado en esta edicion si el
        # admin lo cambio, si no el que tiene ahora guardado).
        final_leader = None
        if current['role'] == 'admin' and ('team_creator_id' in data or 'equipo_id' in data):
            raw_team = data.get('team_creator_id', data.get('equipo_id', None))
            if raw_team is not None and str(raw_team).strip().isdigit():
                final_leader = int(raw_team)
        if final_leader is None:
            final_leader = user['team_creator_id']
        leader_country = _leader_country(db, final_leader)
        updates.append("country=?")
        params.append(leader_country or None)
    # Categoria del empleado (retencion de contactos). Se permite asignar o
    # desasignar (category_id=null -> usa la default en la practica).
    if 'category_id' in data:
        new_category = resolve_category_id(data.get('category_id'))
        updates.append("category_id=?")
        params.append(new_category)
    if password:
        if len(password) < 6:
            return jsonify({'error': 'La contrasena debe tener minimo 6 caracteres'}), 400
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
    if wants_release:
        released_ext = _normalize_extnumber(user['extnumber'] if 'extnumber' in user.keys() else None)
        updates.append("extnumber=?")
        params.append(None)
    elif wants_assign:
        # Si ya tenia una extension, se conserva; si no, se asigna una libre.
        had_ext = _normalize_extnumber(user['extnumber'] if 'extnumber' in user.keys() else None)
        if not had_ext:
            member_country = normalize_country(data.get('country')) if 'country' in data else (
                normalize_country(user['country'] if 'country' in user.keys() else None))
            # Hereda el pais del lider/equipo si el miembro no tiene uno propio.
            leader_id = user['team_creator_id'] if 'team_creator_id' in user.keys() else None
            target_country = resolve_extension_pool_country(member_country, team_admin_id=leader_id)
            new_ext = allocate_extension(exclude_id=user_id, country=target_country)
            if not new_ext:
                label = {'mx': 'Mexico', 'co': 'Colombia', 'pe': 'Peru', 'ar': 'Argentina'}.get(target_country, 'el pool')
                return jsonify({'error': f'No hay extensiones disponibles para {label}. Pida al administrador del sistema que agregue mas extensiones en la pagina de Extensiones.'}), 409
            new_ext_country = target_country
            updates.append("extnumber=?")
            params.append(new_ext)
    params.append(user_id)
    db.execute(f"UPDATE users SET {', '.join(updates)} WHERE id=?", params)
    db.commit()
    # If the account was just reactivated and its (now stale) peer was reused
    # by another active account while it was inactive, clear it and allocate a
    # fresh free one so two peers never collide.
    became_active = int(is_active) if is_active in (0, 1, True, False) else int(user['is_active'] or 0)
    if became_active == 1 and not int(user['is_active'] or 0):
        old_peer = _normalize_webphone_peer(user['webphone_ext'] if 'webphone_ext' in user.keys() else None)
        conflict = False
        if old_peer:
            clash = db.execute(
                "SELECT id FROM users WHERE id <> ? AND is_active = 1 AND webphone_ext = ?",
                (user_id, old_peer)
            ).fetchone()
            conflict = bool(clash)
        if old_peer and conflict:
            db.execute("UPDATE users SET webphone_ext=NULL WHERE id=?", (user_id,))
            db.commit()
        ensure_webphone_peer(user_id)
    if released_ext:
        _extensions_release(released_ext)
    if new_ext:
        _extensions_mark_assigned(new_ext, user_id, new_ext_country)
    # Regla estricta de herencia: si el pais de un Administrador de Equipo cambia,
    # todos los Miembros de Equipo y roles personalizados que gestiona siguen SIEMPRE
    # ese pais. Se actualiza en cascada para mantener la vinculacion estricta.
    if current['role'] == 'admin' and target_role == 'team_admin':
        old_country = user['country'] if 'country' in user.keys() else None
        new_leader_country = normalize_country(data.get('country')) if 'country' in data else None
        if new_leader_country and new_leader_country != old_country:
            db.execute("UPDATE users SET country=? WHERE team_creator_id=?", (new_leader_country, user_id))
            db.commit()
    return jsonify({'message': 'Usuario actualizado'})

@app.route('/api/users/<int:user_id>', methods=['DELETE'])
@manager_required
def delete_user(user_id):
    current = g.user
    db = get_db()
    if user_id == current['id']:
        return jsonify({'error': 'No puede eliminar su propia cuenta'}), 400
    user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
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
        if user['role'] != 'team_member':
            return jsonify({'error': 'Solo puede eliminar Miembros de Equipo'}), 403
    else:
        return jsonify({'error': 'Permisos insuficientes'}), 403
    # Protection: cannot delete a team_admin who still has members under them
    if user['role'] == 'team_admin':
        member_count = db.execute(
            "SELECT COUNT(*) as cnt FROM users WHERE team_creator_id=?",
            (user_id,)
        ).fetchone()
        if member_count and member_count['cnt'] > 0:
            return jsonify({
                'error': f"Este Administrador de Equipo tiene {member_count['cnt']} miembro(s) a cargo. Elimine o reasigne los miembros primero."
            }), 400
    deleted_ext = _normalize_extnumber(user['extnumber'] if 'extnumber' in user.keys() else None)
    db.execute("DELETE FROM users WHERE id=?", (user_id,))
    db.commit()
    if deleted_ext:
        _extensions_release(deleted_ext)
    return jsonify({'message': 'Usuario eliminado'})

def _bulk_create_users_core(current_user, users, default_api_config_id, default_password=None, assign_extensions=False, default_country=None, default_category_id=None):
    """Core bulk-creation logic shared by JSON and Excel upload.

    Returns (created, errors). Each created item includes the plain-text
    password used (for the password-list export); existing/hashed passwords
    are never returned elsewhere.

    When assign_extensions is True, each created user gets a free extension
    auto-allocated from the pool of their country (u.country mx/co/pe, or the
    global fallback pool). No manual assignment is allowed.
    default_country (mx/co/pe/'') applies to rows that omit their own country.
    """
    db = get_db()
    default_country = normalize_country(default_country)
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
    existing_users = set(r['username'].lower() for r in db.execute("SELECT username FROM users").fetchall())
    _extensions_seed_from_config()
    use_catalog = _extensions_table_ready()
    # Extensions already taken (active users / catalog assignments).
    taken_extensions = set()
    if use_catalog:
        for r in db.execute(
            "SELECT LOWER(TRIM(extnumber)) AS e FROM extensions WHERE assigned_to IS NOT NULL"
        ).fetchall():
            taken_extensions.add((r['e'] if not isinstance(r, tuple) else r[0]) or '')
    for r in db.execute(
        "SELECT extnumber FROM users WHERE is_active = 1 AND extnumber IS NOT NULL AND TRIM(extnumber) != ''"
    ).fetchall():
        taken_extensions.add(_normalize_extnumber(r['extnumber'] if not isinstance(r, tuple) else r[0]).lower())
    # Build per-country free pools (catalog first, legacy pool string fallback).
    pools_by_country = {}
    for _cc in ('mx', 'co', 'pe', 'ar', ''):
        if use_catalog:
            rows = db.execute("SELECT extnumber FROM extensions WHERE country=?", (_cc,)).fetchall()
            all_pool = [_normalize_extnumber(r['extnumber'] if not isinstance(r, tuple) else r[0]) for r in rows]
        else:
            all_pool = _get_extension_pool(_cc or None)
        pools_by_country[_cc] = {
            'all': all_pool,
            'free': [e for e in all_pool if _normalize_extnumber(e).lower() not in taken_extensions]
        }
    if assign_extensions:
        if not any(p['all'] for p in pools_by_country.values()):
            preflight_error = 'No hay extensiones configuradas. Pida al administrador del sistema que agregue extensiones en la pagina de Extensiones antes de asignar.'
            return None, [{'index': -1, 'username': '', 'error': preflight_error}], role
    # Pais de respaldo para filas sin pais: pais del lider/equipo -> mx.
    fallback_country = resolve_extension_pool_country(default_country, team_admin_id=team_creator_id, db=db)
    seen_usernames = set()

    for idx, u in enumerate(users):
        if not isinstance(u, dict):
            errors.append({'index': idx, 'username': '', 'error': 'Formato invalido'})
            continue
        username = (u.get('username') or '').strip()
        full_name = (u.get('full_name') or '').strip()
        # Pais del agente. Regla estricta:
        #   - Administradores de Equipo: fila -> default de la tanda; obligatorio.
        #   - Miembro / rol personalizado (data agent): SIEMPRE se hereda del
        #     Administrador de Equipo que los gestiona (team_creator_id); el pais
        #     de la fila o de la tanda se ignora para estas cuentas.
        if role == 'team_admin':
            country = normalize_country(u.get('country')) or default_country
            if not country:
                errors.append({'index': idx, 'username': username, 'error': 'El Administrador de Equipo debe tener un pais asignado (Mexico/Colombia/Peru/Argentina)'})
                continue
        else:
            country = _leader_country(db, team_creator_id) or None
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

        uname_lower = username.lower()
        if uname_lower in existing_users or uname_lower in seen_usernames:
            errors.append({'index': idx, 'username': username, 'error': 'El nombre de usuario ya existe'})
            continue

        if assign_extensions:
            pool_info = pools_by_country.get(country) or pools_by_country[fallback_country] or pools_by_country['']
            free_pool = pool_info['free']
            if not free_pool:
                label = COUNTRY_LABELS.get(country, 'el pool')
                errors.append({'index': idx, 'username': username, 'error': f'No quedan extensiones libres para {label}. Pida al administrador del sistema que agregue mas extensiones.'})
                continue
            import random as _random
            chosen = _random.choice(free_pool)
            free_pool.remove(chosen)
            extnumber = chosen
            taken_extensions.add(_normalize_extnumber(chosen).lower())

        try:
            # Categoria: por fila o la default de la creacion masiva; si no, la default global.
            row_cat = resolve_category_id(u.get('category_id'))
            if row_cat is None:
                row_cat = bulk_category_id
            # Every bulk-created account also gets a local webphone peer when
            # the range still has free ones (NULL once exhausted).
            webphone_peer = allocate_webphone_peer() or None
            db.execute(
                "INSERT INTO users (username, password_hash, full_name, role, team_creator_id, extnumber, webphone_ext, country, category_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (username, hash_password(password), full_name, role, team_creator_id, extnumber, webphone_peer, country or None, row_cat)
            )
            new_user_row = db.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
            new_user_id = new_user_row['id']
            if role == 'team_admin':
                db.execute(
                    "INSERT INTO team_config (team_admin_id, daily_sms_limit) VALUES (?, 100)",
                    (new_user_id,)
                )
            EXPORTABLE_PASSWORDS[int(new_user_id)] = password
            if extnumber:
                _extensions_mark_assigned(extnumber, new_user_id, country)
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
            errors.append({'index': idx, 'username': username, 'error': 'Error al crear: ' + str(e)})

    db.commit()
    return created, errors, role


@app.route('/api/users/bulk', methods=['POST'])
@manager_required
def bulk_create_users():
    """Bulk create users.
    Admin -> creates team_admins (each needs api_config_id).
    Team_admin -> creates team_members under their management.
    Payload: { "users": [ {"username":..,"password":..,"full_name":..,"api_config_id":..}, ... ], "api_config_id": <optional default>, "default_password": <optional> }
    """
    data = request.get_json() or {}
    users = data.get('users', [])
    if not isinstance(users, list) or not users:
        return jsonify({'error': 'Debe proporcionar una lista de usuarios'}), 400
    if len(users) > 500:
        return jsonify({'error': 'No se pueden crear mas de 500 usuarios a la vez'}), 400

    default_api_config_id = data.get('api_config_id')
    default_password = data.get('default_password')
    assign_extensions = bool(data.get('assign_extensions', False))
    default_country = data.get('country')
    default_category_id = data.get('category_id')
    result = _bulk_create_users_core(g.user, users, default_api_config_id, default_password, assign_extensions=assign_extensions, default_country=default_country, default_category_id=default_category_id)
    if result[0] is None:
        # Special case: pre-validation error (e.g. empty pool when assigning)
        if len(result) > 2 and isinstance(result[1], list) and result[1] and result[1][0].get('index') == -1:
            return jsonify({'error': result[1][0]['error']}), 409
        return jsonify({'error': 'Permisos insuficientes'}), 403
    created, errors, role = result
    return jsonify({
        'message': 'Creacion masiva completada',
        'created_count': len(created),
        'error_count': len(errors),
        'created': created,
        'errors': errors
    }), 200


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
        'pais': 'country', 'país': 'country', 'country': 'country',
    }

    def parse_country(val):
        s = normalize(val)
        if s in ('mx', 'mexico', 'méxico', '52', '+52'):
            return 'mx'
        if s in ('co', 'colombia', '57', '+57'):
            return 'co'
        if s in ('pe', 'peru', 'perú', '51', '+51'):
            return 'pe'
        if s in ('ar', 'argentina', '54', '+54'):
            return 'ar'
        return ''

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


@app.route('/api/users/bulk-import', methods=['POST'])
@manager_required
def bulk_import_users():
    """Bulk create users from an uploaded Excel file (.xlsx/.xls).

    Form fields: api_config_id (required for admin), default_password (optional).
    """
    if 'file' not in request.files:
        return jsonify({'error': 'No se ha enviado ningun archivo'}), 400
    file = request.files['file']
    if not file.filename:
        return jsonify({'error': 'Archivo invalido'}), 400
    if not file.filename.lower().endswith(('.xlsx', '.xls')):
        return jsonify({'error': 'El archivo debe ser Excel (.xlsx o .xls)'}), 400

    try:
        users = _parse_excel_users(file)
    except Exception as e:
        return jsonify({'error': 'No se pudo leer el archivo Excel: ' + str(e)}), 400

    if not users:
        return jsonify({'error': 'El archivo no contiene usuarios validos'}), 400
    if len(users) > 500:
        return jsonify({'error': 'No se pueden crear mas de 500 usuarios a la vez'}), 400

    default_api_config_id = request.form.get('api_config_id')
    if default_api_config_id:
        try:
            default_api_config_id = int(default_api_config_id)
        except (TypeError, ValueError):
            default_api_config_id = None
    default_password = request.form.get('default_password')
    assign_extensions = request.form.get('assign_extensions', 'false').lower() in ('1', 'true', 'on', 'yes')
    default_country = request.form.get('country')
    default_category_id = request.form.get('category_id')

    result = _bulk_create_users_core(g.user, users, default_api_config_id, default_password, assign_extensions=assign_extensions, default_country=default_country, default_category_id=default_category_id)
    if result[0] is None:
        if result[1]:
            return jsonify({'error': result[1][0].get('error', 'Permisos insuficientes')}), 409
        return jsonify({'error': 'Permisos insuficientes'}), 403
    created, errors, role = result
    return jsonify({
        'message': 'Importacion completada',
        'created_count': len(created),
        'error_count': len(errors),
        'created': created,
        'errors': errors
    }), 200


@app.route('/api/users/bulk-password', methods=['POST'])
@manager_required
def bulk_update_passwords():
    """Bulk reset passwords for users, generating a random password per user.

    Admin can reset team_admins/team_members (not other admins).
    Team_admin can reset only their own team_members.
    Payload: { "ids": [1, 2, 3] } (each gets a unique random 10-char password).
    Cannot change own password here.
    """
    data = request.get_json() or {}
    ids = data.get('ids')
    # Backwards compatibility: accept { "items": [{"id":1}, ...] } as well
    if ids is None:
        items = data.get('items', [])
        if isinstance(items, list):
            ids = [it.get('id') for it in items if isinstance(it, dict)]
    if not isinstance(ids, list) or not ids:
        return jsonify({'error': 'Debe proporcionar una lista de usuarios'}), 400
    if len(ids) > 500:
        return jsonify({'error': 'No se pueden actualizar mas de 500 usuarios a la vez'}), 400

    db = get_db()
    current = g.user
    updated = []
    errors = []

    for idx, uid in enumerate(ids):
        if not uid:
            errors.append({'index': idx, 'error': 'ID de usuario requerido'})
            continue
        new_password = generate_password(10)

        row = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if not row:
            errors.append({'index': idx, 'id': uid, 'error': 'Usuario no encontrado'})
            continue
        if int(uid) == int(current['id']):
            errors.append({'index': idx, 'id': uid, 'username': row['username'], 'error': 'Use "Mi Cuenta" para cambiar su propia contrasena'})
            continue
        if current['role'] == 'team_admin':
            if row['role'] != 'team_member' or (row['team_creator_id'] is not None and int(row['team_creator_id']) != int(current['id'])):
                errors.append({'index': idx, 'id': uid, 'username': row['username'], 'error': 'Solo puede restablecer miembros de su equipo'})
                continue
        elif current['role'] == 'admin':
            if row['role'] == 'admin':
                errors.append({'index': idx, 'id': uid, 'username': row['username'], 'error': 'No puede modificar a otro administrador del sistema'})
                continue

        try:
            db.execute("UPDATE users SET password_hash=?, session_token=NULL WHERE id=?", (hash_password(new_password), uid))
            updated.append({'id': uid, 'username': row['username'], 'password': new_password})
            EXPORTABLE_PASSWORDS[int(uid)] = new_password
        except Exception as e:
            errors.append({'index': idx, 'id': uid, 'username': row['username'], 'error': 'Error al actualizar: ' + str(e)})

    db.commit()
    return jsonify({
        'message': 'Contrasenas actualizadas',
        'updated_count': len(updated),
        'error_count': len(errors),
        'updated': updated,
        'errors': errors
    }), 200


def _users_for_export(current_user):
    """Return the list of users visible to the current user, with joined fields."""
    db = get_db()
    if current_user['role'] == 'admin':
        rows = db.execute("""
            SELECT u.id, u.username, u.full_name, u.role, u.is_active, u.created_at,
                   u.team_creator_id, u.last_login_ip, u.last_login_at, u.extnumber, u.country,
                   c.username as creator_username,
                   tc.api_config_id, sac.name as config_name, sac.country as config_country
            FROM users u
            LEFT JOIN users c ON u.team_creator_id = c.id
            LEFT JOIN team_config tc ON u.id = tc.team_admin_id
            LEFT JOIN sms_api_configs sac ON tc.api_config_id = sac.id
            ORDER BY u.id
        """).fetchall()
    elif current_user['role'] == 'team_admin':
        rows = db.execute("""
            SELECT u.id, u.username, u.full_name, u.role, u.is_active, u.created_at,
                   u.team_creator_id, u.last_login_ip, u.last_login_at, u.extnumber
            FROM users u
            WHERE u.id=? OR u.team_creator_id=?
            ORDER BY u.id
        """, (current_user['id'], current_user['id'])).fetchall()
    else:
        rows = db.execute("""
            SELECT u.id, u.username, u.full_name, u.role, u.is_active, u.created_at,
                   u.last_login_ip, u.last_login_at, u.extnumber
            FROM users u WHERE u.id=?
        """, (current_user['id'],)).fetchall()
    return rows


def _build_users_workbook(rows, include_passwords=False, password_map=None, viewer_role='admin'):
    """Build an openpyxl Workbook for user export.

    include_passwords=True adds a 'Contrasena' column using password_map {id: plain},
    intended only for freshly created/reset passwords. Existing accounts show
    'Configurada (no visible)'.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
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
    if include_passwords:
        headers.append('Contrasena')

    header_font = Font(bold=True, color='FFFFFF')
    header_fill = PatternFill(start_color='2563EB', end_color='2563EB', fill_type='solid')
    for ci, h in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=ci, value=h)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')

    password_map = password_map or {}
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
            role_labels.get(r['role'], r['role']),
            r.get('extnumber') or '',
            COUNTRY_LABELS.get(agent_country, '') if agent_country else '',
            team_field,
            config_field,
            'Activo' if is_active else 'Inactivo',
            _utc_to_ve(r['created_at']),
            r['last_login_ip'] or '',
            _utc_to_ve(r['last_login_at'])
        ]
        if include_passwords:
            values.append(password_map.get(r['id'], 'Configurada (no visible)'))
        for ci, v in enumerate(values, start=1):
            ws.cell(row=ri, column=ci, value=v)

    # Auto-ish column widths
    widths = [6, 18, 24, 26, 14, 14, 18, 20, 10, 22, 18, 22]
    if include_passwords:
        widths.append(18)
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
    ws.cell(row=1, column=4).comment = Comment(
        'OPCIONAL. Pais del agente para asignar su extension: mx (Mexico), co (Colombia) o pe (Peru).',
        'SMS Platform'
    )

    # Example rows
    examples = [
        ['juan.perez', 'Clave1234', 'Juan Perez', 'mx'],
        ['maria.lopez', '', 'Maria Lopez', 'co'],
        ['carlos.ruiz', '', 'Carlos Ruiz', 'pe'],
    ]
    for row in examples:
        ws.append(row)

    ws.column_dimensions['A'].width = 22
    ws.column_dimensions['B'].width = 18
    ws.column_dimensions['C'].width = 28
    ws.column_dimensions['D'].width = 10

    # Note row: extensions are assigned by the system, not from the file.
    note_row = len(examples) + 3
    note_cell = ws.cell(row=note_row, column=1,
                        value='Nota: la columna "pais" define de que pool de extensiones se asigna (mx/co/pe). Las extensiones no se escriben en el archivo; se asignan automaticamente (marque "Asignar extension" al importar).')
    note_cell.font = Font(italic=True, color='B45309')
    ws.merge_cells(start_row=note_row, start_column=1, end_row=note_row, end_column=4)

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name='plantilla_usuarios.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )


@app.route('/api/users/export', methods=['GET'])
@login_required
def export_users():
    """Export the visible user list as an .xlsx file (no password column).

    Plain-text passwords are only exported immediately after a batch password
    reset via /api/users/export-passwords. The general user list intentionally
    omits passwords to avoid leaking credentials.
    """
    from io import BytesIO
    from flask import send_file
    rows = _users_for_export(g.user)
    wb = _build_users_workbook(
        rows,
        include_passwords=False,
        viewer_role=g.user['role'],
        password_map={}
    )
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
    """Export an .xlsx that includes plain-text passwords for the given ids.

    Only ids present in `ids` AND freshly known via `passwords` map (created/reset
    in the same operation) get their plain text. Others are marked as not visible.
    Payload: { "ids": [1,2], "passwords": {"1": "plain123"} }
    """
    from io import BytesIO
    from flask import send_file
    data = request.get_json() or {}
    ids = data.get('ids') or []
    passwords = data.get('passwords') or {}
    # Normalize keys to int
    try:
        id_set = set(int(i) for i in ids)
    except (TypeError, ValueError):
        return jsonify({'error': 'Lista de IDs invalida'}), 400
    password_map = {}
    for k, v in passwords.items():
        try:
            password_map[int(k)] = v
        except (TypeError, ValueError):
            continue

    rows = _users_for_export(g.user)
    # If ids provided, restrict to those; otherwise export all visible with known pw
    if id_set:
        rows = [r for r in rows if r['id'] in id_set]
    wb = _build_users_workbook(rows, include_passwords=True, password_map=password_map, viewer_role=g.user['role'])
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name='contrasenas_usuarios.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )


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
        user = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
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
            if user['role'] != 'team_member':
                errors.append({'id': uid, 'username': user['username'], 'error': 'Solo puede eliminar Miembros de Equipo'})
                continue
        else:
            errors.append({'id': uid, 'error': 'Permisos insuficientes'})
            continue
        # Protection: cannot delete a team_admin who still has members under them
        if user['role'] == 'team_admin':
            member_count = db.execute(
                "SELECT COUNT(*) as cnt FROM users WHERE team_creator_id=?",
                (uid,)
            ).fetchone()
            if member_count and member_count['cnt'] > 0:
                errors.append({
                    'id': uid,
                    'username': user['username'],
                    'error': f"Tiene {member_count['cnt']} miembro(s) a cargo. Elimínelos o reasígnelos primero."
                })
                continue
        db.execute("DELETE FROM users WHERE id=?", (uid,))
        deleted.append({'id': uid, 'username': user['username']})

    db.commit()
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
    {'id': 'dashboard', 'label': 'Panel Principal', 'icon': 'grid'},
    {'id': 'contacts', 'label': 'Contactos', 'icon': 'users'},
    {'id': 'groups', 'label': 'Grupos', 'icon': 'folder'},
    {'id': 'templates', 'label': 'Plantillas', 'icon': 'file-text'},
    {'id': 'send', 'label': 'Enviar SMS', 'icon': 'send'},
    {'id': 'records', 'label': 'Registros SMS', 'icon': 'activity'},
    {'id': 'calls', 'label': 'Llamadas', 'icon': 'phone'},
    {'id': 'webphone-stats', 'label': 'Telefono Web', 'icon': 'phone'},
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
    {'id': 'sip-trunks', 'label': 'Lineas de Operador', 'icon': 'server'},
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
ADMIN_ONLY_PAGES = {'api-config', 'extensions', 'sip-trunks',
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
        'calls', 'webphone-stats', 'email', 'email-records', 'email-records-team', 'email-replies', 'content-search', 'users',
        'my-account', 'my-team', 'all-teams', 'retention', 'email-senders',
    ],
    'team_member': [
        'dashboard', 'contacts', 'groups', 'templates', 'send', 'records',
        'calls', 'webphone-stats', 'email', 'email-records', 'email-replies', 'my-account',
    ],
}

# Pages that are auto-granted to every non-admin role even when the role has
# an explicit (possibly older) permission set stored. Used to roll out new
# features without forcing an admin to re-check permissions for existing teams.
# Admin-only pages (e.g. email-config) must never be added here.
AUTO_GRANT_PAGES = {'email', 'email-records', 'email-records-team', 'email-replies',
                    'email-senders', 'webphone-stats'}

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

    role_perms = []
    for r in roles:
        perms_raw = r['permissions'] or ''
        try:
            perms = _json.loads(perms_raw) if perms_raw else []
        except Exception:
            perms = []
        label = ''
        try:
            label = (r['label'] or '') if 'label' in r.keys() else ''
        except Exception:
            label = ''
        role_perms.append({
            'role': r['role'],
            'role_label': ROLE_LABELS.get(r['role'], label or r['role']),
            'is_builtin': r['role'] in ('admin', 'team_admin', 'team_member'),
            'label': label,
            'permissions': perms
        })

    return jsonify({
        'available_pages': [dict(p, admin_only=(p['id'] in ADMIN_ONLY_PAGES))
                            for p in AVAILABLE_PAGES],
        'roles': role_perms
    })

@app.route('/api/role-permissions/<role>', methods=['PUT'])
@admin_required
def update_role_permissions(role):
    """Update permissions for a specific role"""
    import json as _json
    db = get_db()

    data = request.get_json()
    permissions = data.get('permissions', [])

    # Validate permissions
    valid_ids = [p['id'] for p in AVAILABLE_PAGES]
    for p in permissions:
        if p not in valid_ids:
            return jsonify({'error': 'Invalid permission: ' + p}), 400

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

    return jsonify({'success': True, 'role': role, 'permissions': permissions})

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
    if role in ('admin', 'team_admin', 'team_member'):
        return jsonify({'error': 'No puede crear un rol con un identifador reservado'}), 400

    valid_ids = [p['id'] for p in AVAILABLE_PAGES]
    for p in permissions:
        if p not in valid_ids:
            return jsonify({'error': 'Invalid permission: ' + p}), 400
    # Custom roles are always non-admin -> admin-only pages cannot be granted.
    permissions = [p for p in permissions if p not in ADMIN_ONLY_PAGES]

    existing = db.execute("SELECT role FROM role_permissions WHERE role = ?", (role,)).fetchone()
    if existing:
        return jsonify({'error': 'Ya existe un rol con ese identifador'}), 409

    db.execute("INSERT INTO role_permissions (role, permissions, label) VALUES (?, ?, ?)",
               (role, _json.dumps(permissions), label))
    db.commit()
    return jsonify({'success': True, 'role': role, 'label': label, 'permissions': permissions}), 201

@app.route('/api/role-permissions/<role>', methods=['DELETE'])
@admin_required
def delete_role_permission(role):
    """Delete a custom role. Reserved roles (admin/team_admin/team_member)
    cannot be deleted. If any user currently holds the role, refuse."""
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
    db.commit()
    return jsonify({'success': True, 'role': role})
@admin_required
def get_permissions():
    """Get all available pages and current permissions for all users"""
    import json as _json
    db = get_db()
    users = db.execute("""
        SELECT id, username, full_name, role, permissions
        FROM users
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
            'permissions': perms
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
    target = db.execute("SELECT id, role FROM users WHERE id=?", (user_id,)).fetchone()
    if not target:
        return jsonify({'error': 'Usuario no encontrado'}), 404
    if target['role'] == 'admin':
        return jsonify({'error': 'No se pueden modificar los permisos del administrador'}), 403

    data = request.get_json()
    permissions = data.get('permissions', [])

    # Validate permissions
    valid_ids = [p['id'] for p in AVAILABLE_PAGES]
    permissions = [p for p in permissions if p in valid_ids]
    # Non-admin accounts can never be granted system-admin-only pages.
    permissions = [p for p in permissions if p not in ADMIN_ONLY_PAGES]

    db.execute("UPDATE users SET permissions=?, updated_at=datetime('now') WHERE id=?",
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
    return _scope_where(alias, session.get('user_id'), session.get('role'))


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


def _resolve_team_scope_filter(team_id: str, sender_id: str, uid: int, role) -> tuple[str, list]:
    """Resolve optional team / sender filters to a SQL WHERE fragment, always
    constrained to the current user's visible scope of users.

    - team_id: a team_admin user id -> restrict to that team_admin + their members.
    - sender_id: a single account user id -> restrict to that account.
    Any requested filter not inside the visible scope is ignored (no filter
    applied), so a team_admin cannot spy on other teams.
    """
    if not team_id and not sender_id:
        return "", []
    db = get_db()
    visible = _scope_user_ids(uid, role)   # [] means admin sees everything
    # Build the set of user ids that can appear.
    if team_id:
        try:
            team_admin = int(team_id)
        except (TypeError, ValueError):
            return "", []
        # team unit = the admin + members under them
        unit = [team_admin] + [r['id'] for r in db.execute(
            "SELECT id FROM users WHERE team_creator_id=?", (team_admin,)).fetchall()]
        # team_admin must be a real team_admin (or admin-as-own-unit omitted here)
        owner_role = db.execute("SELECT role FROM users WHERE id=?",
                                (team_admin,)).fetchone()
        if not owner_role:
            return "", []
        if owner_role['role'] == 'team_admin':
            visible_check = unit
        elif owner_role['role'] == 'admin':
            # admin "team" = just the admin account itself
            visible_check = [team_admin]
        else:
            return "", []
        if visible and not set(visible_check) <= set(visible):
            return "", []
        ids = visible_check
        if len(ids) == 1:
            return "r.created_by = ?", [ids[0]]
        return ("r.created_by IN (" + ",".join("?" * len(ids)) + ")", ids)
    if sender_id:
        try:
            sender = int(sender_id)
        except (TypeError, ValueError):
            return "", []
        if visible and sender not in visible:
            return "", []
        return "r.created_by = ?", [sender]
    return "", []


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


def _scope_where_unnamed_aliased(alias: str, uid: int, role, mode: str = 'auto') -> tuple[str, list]:
    """Same as _scope_where_unnamed but qualifies the owner column with an
    explicit table alias (`alias.created_by`) to avoid ambiguity when the query
    JOINs another table (e.g. contact_groups LEFT JOIN contacts) that also has a
    created_by column."""
    if mode == 'own':
        return f"{alias}.created_by = ?", [uid]
    if role == 'admin':
        return "1=1", []
    if role == 'team_admin':
        owner = uid
    else:
        owner = _team_scope_owner_id(uid, role)
    if owner is not None:
        return (f"({alias}.created_by = ? OR {alias}.created_by IN "
                f"(SELECT id FROM users WHERE team_creator_id = ?))", [owner, owner])
    return f"{alias}.created_by = ?", [uid]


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
    recent call across BOTH voice_records (电呼) and webphone_records (Telefono Web).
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
    # 软电话 (Telefono Web)
    try:
        rows = get_db().execute(
            "SELECT phone, outcome AS status, duration, initiated_at, finished_at, created_at "
            "FROM webphone_records WHERE (" + like_clause + ")" + scope,
            like_params + sparams).fetchall()
        _consider(rows, 'webphone')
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
        "c", session.get('user_id'), session.get('role'), group_id)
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
    if search:
        query += " AND (c.name LIKE ? OR c.phone LIKE ? OR c.notes LIKE ?)"
        count_query += " AND (c.name LIKE ? OR c.phone LIKE ? OR c.notes LIKE ?)"
        params.extend([f'%{search}%', f'%{search}%', f'%{search}%'])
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
    query += f" ORDER BY {order} LIMIT ? OFFSET ?"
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

@app.route('/api/contacts', methods=['POST'])
@login_required
def create_contact():
    data = request.get_json() or {}
    name = (data.get('name') or '').strip()
    phone = normalize_phone((data.get('phone') or '').strip())
    notes = (data.get('notes') or '').strip()
    remark = (data.get('remark') or '').strip()
    app_name = (data.get('app_name') or '').strip()[:255]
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
        db.commit()
        return jsonify({'message': 'Contacto creado', 'phone': phone}), 201
    except Exception as e:
        db.rollback()
        import logging
        logging.getLogger('app').exception('create_contact failed')
        return jsonify({'error': 'Error al crear contacto: %s' % str(e)}), 500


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
    for item in contacts:
        if not isinstance(item, dict):
            skipped += 1
            continue
        name = (str(item.get('name') or '').strip())[:100]
        phone = normalize_phone((str(item.get('phone') or '').strip())[:30])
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
            "SELECT id FROM contacts WHERE REPLACE(REPLACE(REPLACE(phone, ' ', ''), '-', ''), '+', '') = ? LIMIT 1",
            (key.lstrip('+'),)
        ).fetchone()
        if existing:
            skipped += 1
            continue
        db.execute(
            "INSERT INTO contacts (name, phone, notes, remark, group_id, created_by) VALUES (?, ?, ?, ?, ?, ?)",
            (name, phone, notes, payload.get('remark', 'Contacto del dispositivo'), group_id, session.get('user_id'))
        )
        created += 1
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
    phone = normalize_phone(raw_phone) if raw_phone else contact['phone']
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
    app_name = (str(data.get('app_name', contact['app_name'] or '') or '')).strip()[:255]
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
        "UPDATE contacts SET name=?, phone=?, notes=?, remark=?, group_id=?, app_name=?, amount=?, discount_amount=?, payment_link=?, email=?, next_follow_up_at=?, follow_up_note=? WHERE id=?",
        (name, phone, notes, remark, group_id, app_name, amount, discount_amount, payment_link, email,
         next_follow_up_at, follow_up_note, contact_id)
    )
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
    own_team_id = _sender_scope(g.user)[0]
    clause, params = _sender_team_clause(own_team_id)
    rows = db.execute(
        "SELECT app_name FROM email_app_senders WHERE app_name <> '' AND "
        + clause + " ORDER BY LOWER(app_name)", params).fetchall()
    apps = [r['app_name'] for r in rows if r['app_name']]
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
        own_team_id = _sender_scope(g.user)[0]
        _clause, _params = _sender_team_clause(own_team_id)
        _app_rows = db.execute(
            "SELECT LOWER(TRIM(app_name)) AS k FROM email_app_senders "
            "WHERE app_name <> '' AND " + _clause, _params).fetchall()
        legal_apps = {r['k'] for r in _app_rows}
        # Group name -> id map for per-row `group` assignment (groups are global).
        # Mirrors the group dropdown list in the Excel template.
        _grp_rows = db.execute("SELECT id, name FROM contact_groups").fetchall()
        group_by_name = {(r['name'] or '').strip().lower(): r['id'] for r in _grp_rows if r['name']}
        batch_group_id = group_id
        for i, row in enumerate(reader, start=2):
            name = (row.get('name') or row.get('nombre') or '').strip()
            phone = normalize_phone((row.get('phone') or row.get('telefono') or row.get('tel') or '').strip())
            notes = (row.get('notes') or row.get('notas') or row.get('observaciones') or '').strip()
            remark = (row.get('remark') or row.get('nota') or '').strip()
            app_name = (row.get('app_name') or row.get('app') or '').strip()[:255]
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
            if app_name and legal_apps and app_name.lower() not in legal_apps:
                errors.append(f"Fila {i}: APP '{app_name}' no es valida (use una APP configurada en Direcciones de envio por APP)")
                continue
            db.execute(
                "INSERT INTO contacts (name, phone, notes, remark, group_id, app_name, amount, discount_amount, payment_link, email, created_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, phone, notes, remark, row_group_id, app_name, amount, discount_amount, payment_link, email, owner_id)
            )
            imported += 1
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
    db = get_db()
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
    apps = [r['app_name'] for r in rows]
    return jsonify({'apps': apps})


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
    where, scope_params = _group_visible_where('cg', session.get('user_id'), session.get('role'))
    groups = db.execute(
        "SELECT cg.*, COUNT(c.id) as contact_count "
        "FROM contact_groups cg "
        "LEFT JOIN contacts c ON c.group_id = cg.id "
        "WHERE " + where + " "
        "GROUP BY cg.id "
        "ORDER BY cg.created_at DESC",
        scope_params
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
    query += " ORDER BY updated_at DESC"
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

def _team_limit_value(db, team_admin_id):
    """daily_sms_limit for a team_admin id (0 = sin limite). Returns 0 if none."""
    if not team_admin_id:
        return 0
    row = db.execute(
        "SELECT daily_sms_limit FROM team_config WHERE team_admin_id=?",
        (team_admin_id,)
    ).fetchone()
    if row and row['daily_sms_limit']:
        return int(row['daily_sms_limit'])
    return 0


def get_global_daily_sms_limit(db):
    """Limite diario global (definido por el administrador del sistema).
    Se guarda en team_config.global_daily_sms_limit (mismo valor en todas las
    filas; se lee el maximo no nulo). 0 = sin limite."""
    row = db.execute(
        "SELECT MAX(global_daily_sms_limit) AS g FROM team_config"
    ).fetchone()
    if row and row['g']:
        return int(row['g'])
    return 0


def set_global_daily_sms_limit(db, limit):
    """Persiste el limite global. Si existe al menos una fila de team_config,
    actualiza todas; si no existe ninguna, crea una fila marcadora asociada al
    administrador (no viola la FK) que el listado de equipos ignora."""
    existing = db.execute("SELECT COUNT(*) AS c FROM team_config").fetchone()
    if existing and existing['c']:
        db.execute("UPDATE team_config SET global_daily_sms_limit=?", (limit,))
    else:
        admin_id = g.user['id'] if g.get('user') else 1
        db.execute(
            "INSERT INTO team_config (team_admin_id, daily_sms_limit, global_daily_sms_limit) "
            "VALUES (?, 0, ?)",
            (admin_id, limit)
        )
    db.commit()


def effective_daily_sms_limit(db, user):
    """Limite diario efectivo para un miembro: el mas estricto (menor positivo)
    entre el limite de su equipo, el limite global y su limite PERSONAL
    (users.daily_limit, DATA_SPEC seccion 9). 0 = sin limite.
    Solo aplica a team_member."""
    limits = []
    # Limite del equipo del miembro
    team_limit = _team_limit_value(db, user.get('team_creator_id'))
    if team_limit > 0:
        limits.append(team_limit)
    # Limite global (definido por el administrador del sistema)
    g_limit = get_global_daily_sms_limit(db)
    if g_limit > 0:
        limits.append(g_limit)
    # Limite personal del usuario (users.daily_limit)
    try:
        personal = int(user.get('daily_limit') or 0)
    except (TypeError, ValueError):
        personal = 0
    if personal > 0:
        limits.append(personal)
    return min(limits) if limits else 0


def count_today_sms(db, user_id):
    """SMS contabilizados hoy para un usuario (enviados + pendientes + entregados
    + verificando + rechazados).

    quota_at incluye reservas y rechazos archivados en UTC naive. El
    cupo diario se computa contra el dia calendario de Venezuela (UTC-4), usando
    un intervalo UTC semiabierto [VE hoy 00:00, VE mañana 00:00) convertido a
    UTC (04:00 -> 28:00) — NUNCA `date(created_at)=VE hoy`, que compara la fecha
    UTC con la fecha local y rompe el conteo entre 20:00-23:59 VE. Incluye
    'delivered' y 'verifying': la entrega posterior NO libera el cupo ya consumido
    (evita que los acuses de la operadora reseteen el limite diario), y un envio
    con resultado desconocido (timeout) tampoco libera el cupo hasta que se
    confirme el desenlace. Incluye 'failed': un rechazo explicito de la operadora
    es una SUMA REAL enviada — cada intento de envio (aceptado, pendiente,
    entregado o rechazado) consume cupo, impidiendo que un usuario acumule
    facturacion reenviando lotes rechazados sin agotar su limite diario."""
    # The view includes the current reservation plus each archived refusal.
    # Retrying reuses the base row but never erases its earlier quota usage.
    row = db.execute(
        "SELECT COUNT(*) as cnt FROM sms_attempts "
        "WHERE created_by=? AND " + _today_range_sql('quota_at', db) +
        " AND status IN ('sent','pending','delivered','verifying','failed')",
        (user_id,)
    ).fetchone()
    return int(row['cnt']) if row and row['cnt'] else 0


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
            "INSERT INTO team_config (team_admin_id, daily_sms_limit, global_daily_email_limit) "
            "VALUES (?, 0, ?)",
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


def _retry_payload_check(db, rows, phones, content, contact_names, contact_cache):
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
            if rfn and (rfn == r['phone'] or normalize_phone(rfn) == r['phone']):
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
                  number. Occupies quota and is NEVER re-sent automatically.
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
    return 'failed', '', SMS_STATUS_CODES.get(state, 'Rechazado por el operador')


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

    def _upd(rid, status, msgid, api_code, api_msg):
        db.execute(
            "UPDATE sms_records SET status=?, msgid=?, api_code=?, api_msg=?, dispatch_state='done', sent_at=datetime('now') WHERE id=? AND status='pending'",
            (status, msgid, api_code, api_msg, rid)
        )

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
        return True

    def record_submission(batch):
        # Only after provider I/O, never on queue creation or claim. Persist
        # separately so a failed result update cannot erase the charge.
        ids = [r['id'] for r in batch]
        marks = ','.join('?' for _ in ids)
        db.execute(
            "UPDATE sms_records SET submitted_at=dispatch_at "
            f"WHERE id IN ({marks}) AND dispatch_token=? AND submitted_at IS NULL",
            (*ids, batch[0]['token']))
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
        if isinstance(res.get('data'), dict):
            mid = _sms_mid(res['data'].get('msgid'))
            if code == 0 and _sms_code(res['data'].get('state', 0)) != 0:
                code = -1
        elif res.get('data'):
            code = -1
        st, mid2, dmsg = _sms_status_from_code(code, mid, str(res.get('msg') or ''))
        _upd(p['id'], st, mid2, code, dmsg)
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
            if code == 0 and isinstance(res.get('data'), list) and res['data']:
                result_map = {}
                for item in res['data']:
                    if not isinstance(item, dict):
                        continue
                    das_val = str(item.get('das', '') or '').strip()
                    if das_val:
                        key = das_val.removeprefix('00').removeprefix('+')
                        # Multiple results for one recipient are ambiguous.
                        result_map[key] = item if key not in result_map else None
                for p in pbatch:
                    item = result_map.get(p['phone'].removeprefix('+'))
                    st, mid2, dmsg = _sms_status_from_code(None, '', api_msg, per_item=item, per_item_missing=item is None)
                    rcode = _sms_code(item.get('state')) if item else None
                    _upd(p['id'], st, mid2, rcode, dmsg)
                    records.append({'phone': p['phone'], 'status': st, 'msgid': mid2})
                    if st == 'failed':
                        errors.append("%s: %s" % (p['phone'], dmsg))
            elif code <= 0 or res.get('data'):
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

    # Simulation mode (provider not configured) - only used for FRESH sends.
    for p in pending_rows:
        _upd(p['id'], 'sent', '', 0, 'API no configurada - envio simulado')
        records.append({'phone': p['phone'], 'status': 'sent', 'simulated': True})
    db.commit()
    return records, errors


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
            if valid and r['dispatch_state'] == 'queued' and r['current_day']:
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


@app.route('/api/sms/send', methods=['POST'])
@login_required
def send_sms():
    data = request.get_json()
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
    if not isinstance(phones, list) or any(not isinstance(p, str) or not p.strip() for p in phones):
        return jsonify({'error': 'Lista de destinatarios invalida.'}), 400
    if len(phones) > SMS_BATCH_CAP:
        return jsonify({'error': 'Maximo %s numeros por envio' % SMS_BATCH_CAP}), 400
    if len({normalize_phone(p) for p in phones}) != len(phones):
        return jsonify({'error': 'Hay numeros repetidos en el envio.'}), 400
    db = get_db()
    # Tomar lock de fila sobre la cuenta ANTES de leer el contador: asi dos
    # envios concurrentes de la misma cuenta se serializan y no pueden ambos
    # pasar el chequeo del tope diario (evita el rebase del limite por TOCTOU).
    lock_user_row(db, g.user['id'])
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
    contact_cache = build_contact_template_cache(db, phones)
    retry_targets = []
    if client_ref:
        past = db.execute(
            "SELECT id, phone, status, content, billed_segments, api_code, api_msg, msgid, dr_state, sent_at, submitted_at, quota_reserved_at, api_config_id, retry_history FROM sms_records WHERE created_by=? AND request_id=? ORDER BY id",
            (g.user['id'], client_ref)
        ).fetchall()
        if past:
            ok, error = _retry_payload_check(db, past, phones, content, contact_names, contact_cache)
            if not ok:
                db.rollback()
                return jsonify({'error': error}), 400
            if any(r['status'] in ('pending', 'verifying') for r in past):
                db.rollback()
                return jsonify({'message': 'Este envio ya esta en proceso o en verificacion; revisalo en Registros SMS antes de reintentar.', 'records': [], 'errors': [], 'idempotent': True, 'verifying': True}), 200
            # A delivery failure after acceptance is never a submission refusal.
            for r in past:
                if (r['status'] == 'failed' and (r['api_code'] or 0) > 0
                        and not r['msgid'] and not r['dr_state']):
                    history = json.loads(r['retry_history'])
                    history.append({k: r[k] for k in ('api_code', 'api_msg', 'api_config_id', 'sent_at', 'submitted_at', 'quota_reserved_at')})
                    retry_targets.append(dict(id=r['id'], phone=r['phone'], msg=r['content'],
                                              history=json.dumps(history, default=str)))
            if not retry_targets:
                db.rollback()
                return jsonify({'message': 'Este envio ya fue completado (solicitud repetida).', 'records': [], 'errors': [], 'idempotent': True}), 200
    send_delta = len(retry_targets) if retry_targets else len(phones)
    # Limite diario: solo aplica a miembros de equipo. Se toma el valor mas
    # estricto (el menor positivo) entre el limite del equipo y el global.
    # (Las filas reactivadas de un reintento vuelven a ocupar cupo diario.)
    if g.user['role'] == 'team_member':
        eff_limit = effective_daily_sms_limit(db, g.user)
        if eff_limit > 0:
            used = count_today_sms(db, g.user['id'])
            if used + send_delta > eff_limit:
                return jsonify({
                    'error': 'Limite diario alcanzado: ya enviaste %s de %s SMS hoy. Este envio requiere %s numero(s).'
                             % (used, eff_limit, send_delta)
                }), 429
    api_configured = is_sms_api_configured(g.user['id'])
    sms_config = get_team_sms_config(g.user['id'])
    # El pais de la cuenta SIEMPRE sigue al Administrador de Equipo. Si el equipo
    # no tiene pais asignado, o ese pais no tiene configuracion SMS, no se cae en
    # simulacion ni en la config global: se rechaza con 404.
    if g.user['role'] != 'admin':
        country = get_user_api_country(g.user)
        if not country:
            return jsonify({
                'error': 'Este equipo no tiene un pais asignado. El Administrador del Sistema debe definir el pais del Administrador de Equipo (Mexico/Colombia/Peru/Argentina).'
            }), 404
        if not sms_config:
            # P0-2: distinguish a channel that exists but was disabled from a
            # country that never had a row — both reject, but the message and
            # HTTP code say why (503 vs 404).
            country_rows = db.execute(
                "SELECT * FROM sms_api_configs WHERE is_active=0"
            ).fetchall()
            if any(_sms_row_matches_country(c, country) for c in country_rows):
                return jsonify({
                    'error': 'El canal de SMS esta desactivado para el pais (%s). Contacta al Administrador del Sistema.' % country.upper()
                }), 503
            return jsonify({
                'error': 'No hay configuracion SMS para el pais (%s) de este equipo. Contacta al Administrador del Sistema.' % country.upper()
            }), 404
    if retry_targets and not api_configured:
        return jsonify({
            'error': 'No hay proveedor SMS configurado; no se puede reenviar el lote. Verifica en Registros SMS.'
        }), 503
    # P0-2: channels exist but none is active — an admin must NOT silently fall
    # back to simulation (fake "success" while the channel is disabled). Only a
    # truly fresh install with ZERO channel rows keeps the sim/test path.
    if not api_configured:
        has_any_config = db.execute("SELECT 1 FROM sms_api_configs LIMIT 1").fetchone()
        if has_any_config:
            return jsonify({
                'error': 'El canal de SMS esta desactivado. Activa una configuracion SMS para poder enviar.'
            }), 503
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
        phone = normalize_phone(raw_phone)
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
            phone = normalize_phone(raw)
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
    else:
        # API not configured - simulate sending (for testing). Still two-phase so
        # the short links committed at the same point as the records.
        for p in phones:
            phone = (p or '').strip()
            if not phone:
                continue
            name = contact_names.get(phone, '')
            msg = build_sms_message(content, phone, contact_names, contact_cache, shorten_links=True, shorten_db=db, shorten_commit=False)
            bill_segments = sms_billing_segments_short(msg)
            cur = db.execute(
                "INSERT INTO sms_records (phone, contact_name, content, status, msgid, api_code, api_msg, api_config_id, billed_segments, request_id, created_by, created_at) VALUES (?, ?, ?, 'pending', '', NULL, '', ?, ?, ?, ?, datetime('now'))",
                (phone, name, msg, api_config_id, bill_segments, client_ref, g.user['id'])
            )
            pending_records.append({'id': cur.lastrowid, 'phone': phone, 'name': name, 'msg': msg, 'bill_segments': bill_segments})

    if pending_records:
        token = secrets.token_hex(16)
        for row in pending_records:
            row['token'] = token
        marks = ','.join('?' for _ in pending_records)
        db.execute(
            "UPDATE sms_records SET dispatch_state=?, dispatch_token=?, "
            "quota_reserved_at=datetime('now'), dispatch_at=datetime('now') "
            f"WHERE id IN ({marks})",
            ('queued' if api_configured else 'simulation', token, *(r['id'] for r in pending_records)))
    # COMMIT phase 1: pending records + short links become visible to other
    # transactions immediately; the daily-quota/user row lock is released.
    db.commit()

    # ============ PHASE 2 (provider): send + UPDATE records to sent/failed ============
    # Every batch/record is COMMITted right after the provider result so a later
    # failure never loses already-persisted rows; rows whose outcome stays
    # unknown become 'verifying' (quota stays occupied, never auto-resent).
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
    if retry_targets:
        result_msg = 'Reintento: ' + result_msg
    if not api_configured:
        result_msg += ' (modo simulacion - API no configurada)'

    return jsonify({'message': result_msg, 'records': records, 'errors': errors[:10]})

@app.route('/api/records/filters', methods=['GET'])
@login_required
def records_filters_api():
    """Options for the team / account (sender) filter dropdowns used on the
    team-scoped pages (Buscar Contenido, Correos del Equipo). Only exposes
    teams and accounts inside the current user's visible scope, so a
    team_admin / data agent only gets their own team."""
    db = get_db()
    uid = g.user['id']
    role = g.user['role']
    visible = _scope_user_ids(uid, role)   # [] for admin => all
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
    db = get_db()
    page, per_page, offset = pagination_params()
    status = request.args.get('status', '').strip()
    date_from, date_to = date_range_params()
    search = request.args.get('search', '').strip()
    scope = request.args.get('scope', 'auto').strip()
    offset = (page - 1) * per_page
    query = ("SELECT r.*, u.username AS sender_username, u.full_name AS sender_full_name, "
             "u.role AS sender_role FROM sms_attempts r "
             "LEFT JOIN users u ON u.id = r.created_by WHERE 1=1")
    count_query = "SELECT COUNT(*) as total FROM sms_attempts r WHERE 1=1"
    params = []
    # Role-based scope filtering: pass scope=own (my own records) or scope=team
    # (records of the whole managed scope) from the client; auto follows the
    # per-role rule.
    mode = scope if scope in ('own', 'team') else 'auto'
    scope_where, scope_params = _scope_where('r', g.user['id'], g.user['role'], mode)
    if scope_where != '1=1':
        query += " AND " + scope_where
        count_query += " AND " + scope_where.replace('r.created_by', 'created_by')
        params.extend(scope_params)
    team_where, team_params = _resolve_team_scope_filter(
        request.args.get('team', '').strip(), request.args.get('sender', '').strip(),
        g.user['id'], g.user['role'])
    if team_where:
        query += " AND " + team_where
        count_query += " AND " + team_where.replace('r.created_by', 'created_by')
        params.extend(team_params)
    if status:
        query += " AND r.status = ?"
        count_query += " AND status = ?"
        params.append(status)
    if date_from or date_to:
        _lo, _hi = ve_day_utc_bounds(date_from, date_to)
        if _lo:
            query += " AND r.created_at >= ?"
            count_query += " AND created_at >= ?"
            params.append(_lo)
        if _hi:
            query += " AND r.created_at < ?"
            count_query += " AND created_at < ?"
            params.append(_hi)
    if search:
        query += " AND (r.phone LIKE ? OR r.contact_name LIKE ? OR r.content LIKE ? OR u.username LIKE ?)"
        count_query += " AND (phone LIKE ? OR contact_name LIKE ? OR content LIKE ?)"
        count_params = params + [f'%{search}%'] * 3
        params.extend([f'%{search}%'] * 4)
    else:
        count_params = list(params)
    total = db.execute(count_query, count_params).fetchone()['total']
    query += " ORDER BY r.created_at DESC, r.id DESC, r.retry_index DESC LIMIT ? OFFSET ?"
    params.extend([per_page, offset])
    records = db.execute(query, params).fetchall()
    return jsonify({
        'records': [_row_with_dates(r, ('created_at', 'sent_at', 'delivered_at', 'scheduled_at', 'dr_checked_at')) for r in records],
        'total': total,
        'page': page,
        'per_page': per_page,
        'total_pages': (total + per_page - 1) // per_page
    })

@app.route('/api/sms/records/export', methods=['GET'])
@login_required
def export_sms_records():
    """Download the current SMS record filter as a UTF-8-BOM CSV.

    Shares the exact role scope and filters (status/date/search) with the list
    endpoint so the export matches what the user sees. Streamed in batches to
    avoid loading the whole table into memory; capped at SMS_EXPORT_MAX_ROWS.
    """
    import io as _io
    import csv as _csv
    from flask import Response

    status = request.args.get('status', '').strip()
    date_from, date_to = date_range_params()
    search = request.args.get('search', '').strip()

    scope = request.args.get('scope', 'auto').strip()
    mode = scope if scope in ('own', 'team') else 'auto'

    where = " WHERE 1=1"
    params = []
    scope_where, scope_params = _scope_where('r', g.user['id'], g.user['role'], mode)
    if scope_where != '1=1':
        where += " AND " + scope_where
        params.extend(scope_params)
    if status:
        where += " AND r.status = ?"
        params.append(status)
    if date_from or date_to:
        _lo_ex, _hi_ex = ve_day_utc_bounds(date_from, date_to)
        if _lo_ex:
            where += " AND r.created_at >= ?"
            params.append(_lo_ex)
        if _hi_ex:
            where += " AND r.created_at < ?"
            params.append(_hi_ex)
    if search:
        where += (" AND (r.phone LIKE ? OR r.contact_name LIKE ? "
                  "OR r.content LIKE ? OR u.username LIKE ?)")
        params.extend([f'%{search}%'] * 4)

    db = get_db()
    total = db.execute(
        "SELECT COUNT(*) AS total FROM sms_attempts r "
        "LEFT JOIN users u ON u.id = r.created_by" + where, params
    ).fetchone()['total']

    export_limit = SMS_EXPORT_MAX_ROWS
    truncated = total > export_limit
    filename = _export_filename('registros_sms')

    def generate():
        # The request-scoped connection is closed once the view returns, before
        # WSGI consumes this generator. Open a dedicated read connection here
        # (wrapped in DBWrapper so '?' placeholders and dict rows work) and
        # close it when streaming finishes.
        if get_db_type() == 'postgres':
            import psycopg2 as _pg
            # P1-01: use the app config (the bare DATABASE_URL name did not
            # exist → NameError on PG). Same autocommit→SET→autocommit dance as
            # get_db() so the session is pinned to UTC without tripping
            # "set_session cannot be used inside a transaction".
            conn = _pg.connect(app.config['DATABASE_URL'])
            conn.autocommit = True
            with conn.cursor() as pcur:
                pcur.execute("SET TIME ZONE 'UTC'")
            conn.autocommit = False
        else:
            import sqlite3 as _sqlite
            conn = _sqlite.connect(app.config['DATABASE'])
            conn.row_factory = _sqlite.Row
            conn.execute("PRAGMA journal_mode=WAL")
        sdb = DBWrapper(conn, get_db_type())

        buf = _io.StringIO()
        # UTF-8 BOM so Excel opens accented content correctly.
        buf.write('\ufeff')
        writer = _csv.writer(buf)
        writer.writerow([
            'Fecha', 'Usuario', 'Nombre completo', 'Telefono', 'Contacto',
            'Contenido', 'Estado', 'Caracteres', 'Segmentos facturados', 'Simulado',
            'ID Mensaje', 'Codigo API', 'Respuesta API'
        ])
        yield buf.getvalue()

        BATCH = 2000
        last_id = last_retry = 0
        emitted = 0
        try:
            while emitted < export_limit:
                limit = min(BATCH, export_limit - emitted)
                rows = sdb.execute(
                    "SELECT r.*, u.username AS sender_username, "
                    "u.full_name AS sender_full_name "
                    "FROM sms_attempts r LEFT JOIN users u ON u.id = r.created_by"
                    + where + " AND (r.id,r.retry_index) > (?,?) ORDER BY r.id,r.retry_index LIMIT ?",
                    params + [last_id, last_retry, limit]
                ).fetchall()
                if not rows:
                    break
                buf = _io.StringIO()
                writer = _csv.writer(buf)
                for r in rows:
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
                    last_id, last_retry = r['id'], r['retry_index']
                    emitted += 1
                yield buf.getvalue()
        finally:
            sdb.close()

    headers = {
        'Content-Disposition': f"attachment; filename={filename}",
        'X-Total-Rows': str(total),
        'X-Exported-Rows': str(min(total, export_limit)),
        'X-Export-Truncated': '1' if truncated else '0',
    }
    return Response(generate(), mimetype='text/csv; charset=utf-8', headers=headers)


@app.route('/api/activity', methods=['GET'])
@login_required
def activity_feed():
    """Unified per-action detail feed: one row per voice call, per SMS and per
    email (+ reply flag). 'kind'=phone|sms|email. Team column resolves each
    account's team leader. Supports report_tz, date range, team, account, kind,
    search, pagination and CSV export (?export=1). Powers the 'Actividad'
    (Consolidado) page and the employee-work-monitoring layer."""
    from datetime import datetime as _dt
    kind = request.args.get('kind', '').strip().lower()
    date_from, date_to = date_range_params()
    team = request.args.get('team', '').strip()
    account = request.args.get('account', '').strip()
    search = request.args.get('search', '').strip()
    page = max(1, int(request.args.get('page', '1') or 1))
    per_page = min(200, max(1, int(request.args.get('per_page', '25') or 25)))
    export = request.args.get('export', '').strip() == '1'
    tz = request.args.get('report_tz', 'local').strip()
    tz = tz if tz in ('carrier', 'local') else 'local'

    db = get_db()
    uid, role = g.user['id'], g.user['role']

    # visible account ids (admin=None => all)
    vis = _scope_user_ids(uid, role)
    scope_ids = None if (vis == []) else vis
    if team:
        tids = [int(x) for x in _team_user_ids(team)]
        tids = tids if scope_ids is None else [x for x in tids if x in scope_ids]
        scope_ids = tids
    if account:
        try:
            aid = int(account)
        except ValueError:
            aid = 0
        scope_ids = [aid] if (scope_ids is None or aid in scope_ids) else []

    kind_ok = lambda k: (not kind) or kind == k
    rows = []
    # ---- voice calls ----
    if kind_ok('phone'):
        sql = ("SELECT v.id, v.created_by, v.phone, v.contact_name, v.status, "
               "v.duration, v.initiated_at, v.created_at, v.country "
               "FROM voice_records v WHERE 1=1")
        prm = []
        if scope_ids is not None:
            sql += " AND v.created_by IN (%s)" % ','.join(['?'] * len(scope_ids))
            prm.extend(scope_ids)
        if date_from or date_to:
            _alo, _ahi = ve_day_utc_bounds(date_from, date_to)
            if _alo:
                sql += " AND COALESCE(v.initiated_at, v.created_at) >= ?"; prm.append(_alo)
            if _ahi:
                sql += " AND COALESCE(v.initiated_at, v.created_at) < ?"; prm.append(_ahi)
        if search:
            sql += (" AND (v.phone LIKE ? OR v.contact_name LIKE ? OR v.status LIKE ?)")
            prm.extend(['%' + search + '%'] * 3)
        sql += " ORDER BY COALESCE(v.initiated_at, v.created_at) DESC"
        for r in db.execute(sql, prm).fetchall():
            rows.append(_activity_phone(r))
    # ---- sms ----
    if kind_ok('sms'):
        sql = ("SELECT r.id, r.created_by, r.phone, r.contact_name, r.status, "
               "r.content, r.sent_at, r.created_at, r.billed_segments "
               "FROM sms_attempts r WHERE 1=1")
        prm = []
        if scope_ids is not None:
            sql += " AND r.created_by IN (%s)" % ','.join(['?'] * len(scope_ids))
            prm.extend(scope_ids)
        if date_from or date_to:
            _alo, _ahi = ve_day_utc_bounds(date_from, date_to)
            if _alo:
                sql += " AND COALESCE(r.sent_at, r.created_at) >= ?"; prm.append(_alo)
            if _ahi:
                sql += " AND COALESCE(r.sent_at, r.created_at) < ?"; prm.append(_ahi)
        if search:
            sql += (" AND (r.phone LIKE ? OR r.contact_name LIKE ? OR r.content LIKE ? OR r.status LIKE ?)")
            prm.extend(['%' + search + '%'] * 4)
        sql += " ORDER BY COALESCE(r.sent_at, r.created_at) DESC"
        for r in db.execute(sql, prm).fetchall():
            rows.append(_activity_sms(r))
    # ---- email ----
    if kind_ok('email'):
        sql = ("SELECT e.id, e.created_by, e.recipient_email, e.contact_name, "
               "e.status, e.subject, e.sent_at, e.created_at, e.from_email, e.app_name, "
               "(SELECT COUNT(*) FROM email_replies rp "
               " WHERE rp.original_record_id = e.id) AS reply_count "
               "FROM email_records e WHERE 1=1")
        prm = []
        if scope_ids is not None:
            sql += " AND e.created_by IN (%s)" % ','.join(['?'] * len(scope_ids))
            prm.extend(scope_ids)
        if date_from or date_to:
            _alo, _ahi = ve_day_utc_bounds(date_from, date_to)
            if _alo:
                sql += " AND COALESCE(e.sent_at, e.created_at) >= ?"; prm.append(_alo)
            if _ahi:
                sql += " AND COALESCE(e.sent_at, e.created_at) < ?"; prm.append(_ahi)
        if search:
            sql += (" AND (e.recipient_email LIKE ? OR e.contact_name LIKE ? OR e.subject LIKE ? OR e.status LIKE ? OR e.app_name LIKE ?)")
            prm.extend(['%' + search + '%'] * 5)
        sql += " ORDER BY COALESCE(e.sent_at, e.created_at) DESC"
        for r in db.execute(sql, prm).fetchall():
            rows.append(_activity_email(r))

    rows.sort(key=lambda x: (x['at'] or ''), reverse=True)
    total = len(rows)

    # account/team display maps
    acc = {}
    team_map = {}
    acc_ids = list({r['account_id'] for r in rows})
    if acc_ids:
        marks = ','.join(['?'] * len(acc_ids))
        for u in db.execute("SELECT id, username, full_name, team_creator_id FROM users WHERE id IN (%s)" % marks, acc_ids).fetchall():
            acc[u['id']] = {'username': u['username'], 'full_name': u['full_name'], 'team_creator_id': u['team_creator_id']}
        tids = list({u['team_creator_id'] for u in acc.values() if u['team_creator_id']})
        if tids:
            tmarks = ','.join(['?'] * len(tids))
            for u in db.execute("SELECT id, username, full_name FROM users WHERE id IN (%s)" % tmarks, tids).fetchall():
                team_map[u['id']] = u['full_name'] or u['username']
    for x in rows:
        a = acc.get(x['account_id'])
        tc = a['team_creator_id'] if a else None
        x['account'] = (a['full_name'] or a['username']) if a else ''
        x['team_name'] = team_map.get(tc) or 'Sin equipo'

    if export:
        return _activity_csv(rows, total, kind, date_from, date_to)

    start = (page - 1) * per_page
    page_rows = rows[start:start + per_page]
    return jsonify({'rows': page_rows, 'total': total, 'page': page,
                    'per_page': per_page, 'date_from': date_from, 'date_to': date_to})


def _activity_phone(r):
    # `at` is returned as naive UTC (like sms/email rows) so the frontend
    # formatFullDate() converts it ONCE to Venezuela local time. Returning a
    # pre-converted VE string here made the frontend convert a second time
    # (double -4h, phone rows showed 4h too early). The CSV exporter
    # (_activity_csv) applies _utc_to_ve() to match what the page displays.
    return {'kind': 'phone', 'id': r['id'],
            'at': str(r['initiated_at'] or r['created_at'] or ''),
            'account_id': r['created_by'],
            'target': r['phone'] or '', 'contact': r['contact_name'] or '',
            'status': r['status'] or '',
            'answered': 1 if (r['status'] in ('completed', 'answered')) else 0,
            'duration_sec': r['duration'] or 0,
            'country': r['country'] or '',
            'reply_count': None, 'content': ''}


def _activity_sms(r):
    return {'kind': 'sms', 'id': r['id'],
            'at': str(r['sent_at'] or r['created_at'] or ''),
            'account_id': r['created_by'],
            'target': r['phone'] or '', 'contact': r['contact_name'] or '',
            'status': r['status'] or '', 'duration_sec': 0,
            'country': '', 'reply_count': None,
            'content': (r['content'] or '')[:120]}


def _activity_email(r):
    return {'kind': 'email', 'id': r['id'],
            'at': str(r['sent_at'] or r['created_at'] or ''),
            'account_id': r['created_by'],
            'target': r['recipient_email'] or '', 'contact': r['contact_name'] or '',
            'status': r['status'] or '', 'duration_sec': 0,
            'country': '',
            'reply_count': r['reply_count'] or 0,
            'content': (r['subject'] or '')[:120]}


def _team_user_ids(team_id):
    """Return ids of one team unit: leader (team_admin) + its members."""
    db = get_db()
    try:
        leader = int(team_id)
    except (TypeError, ValueError):
        return []
    n = db.execute("SELECT COUNT(*) AS n FROM users WHERE id=?", (leader,)).fetchone()['n']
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
            'unit_price': float(c['unit_price']) if 'unit_price' in c.keys() and c['unit_price'] is not None else 0.0,
            'is_active': bool(c['is_active']),
            'updated_at': c['updated_at']
        })
    return jsonify({'configs': config_list})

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
    unit_price, price_err = parse_unit_price(data, 'por SMS')
    if price_err:
        return jsonify({'error': price_err}), 400
    try:
        cursor = db.execute(
            "INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name, unit_price) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name, country, domain, spid, api_pwd, sender_name, unit_price)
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
    name = data.get('name', '').strip()
    country = data.get('country', '').strip()
    domain = data.get('domain', '').strip()
    spid = data.get('spid', '').strip()
    api_pwd = data.get('api_pwd', '').strip()
    sender_name = data.get('sender_name', '').strip()
    is_active = data.get('is_active', True)
    unit_price, price_err = parse_unit_price(data, 'por SMS')
    if price_err:
        return jsonify({'error': price_err}), 400
    db.execute(
        "UPDATE sms_api_configs SET name=?, country=?, domain=?, spid=?, api_pwd=?, sender_name=?, unit_price=?, is_active=?, updated_at=datetime('now') WHERE id=?",
        (name, country, domain, spid, api_pwd, sender_name, unit_price, 1 if is_active else 0, config_id)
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
    if not config or not (config.get('domain') and config.get('spid') and config.get('api_pwd')):
        return jsonify({'error': 'Configure el Dominio, SPID y Contrasena API primero'}), 400

    # Test connection by calling charset check with a simple text
    result = sms_api_check_charset("Test", config)
    api_code = result.get('code', -1)

    if api_code == 0:
        charset_info = result.get('data', {})
        log_send('test_connection', json.dumps({
                'domain': config['domain'],
                'spid': config['spid'],
                'charset': charset_info.get('charset', 'N/A'),
                'result': 'success'
            }), 'success')
        return jsonify({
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


@app.route('/api/admin/webphone-backfill', methods=['POST'])
@admin_required
def admin_webphone_backfill():
    """Provision a local webphone peer for every existing account that lacks
    one. Returns counts so the admin can see how many remain unassigned (when
    the peer range is exhausted). Idempotent: accounts that already hold a
    valid in-range peer are untouched.
    """
    db = get_db()
    start, end = _webphone_peer_range()
    rows = db.execute(
        "SELECT id, webphone_ext FROM users WHERE is_active = 1 ORDER BY id"
    ).fetchall()
    assigned = 0
    already = 0
    failed = 0
    failed_ids = []
    for row in rows:
        uid = row['id'] if not isinstance(row, tuple) else row[0]
        val = row['webphone_ext'] if not isinstance(row, tuple) else row[1]
        peer = _normalize_webphone_peer(val)
        if peer and peer.isdigit() and start <= int(peer) <= end:
            already += 1
            continue
        picked = ensure_webphone_peer(uid)
        if picked:
            assigned += 1
        else:
            failed += 1
            failed_ids.append(uid)
    return jsonify({
        'message': 'Asignacion de extensiones de telefono web completada',
        'total': len(rows),
        'already_assigned': already,
        'newly_assigned': assigned,
        'unassigned': failed,
        'unassigned_user_ids': failed_ids,
        'peer_range': {'start': start, 'end': end},
    })


@app.route('/api/admin/webphone-usage', methods=['GET'])
@admin_required
def admin_webphone_usage():
    """Show local Asterisk peer utilization so an admin can tell whether the
    PHONE_PEER_START..PHONE_PEER_END range must be enlarged.
    """
    db = get_db()
    start, end = _webphone_peer_range()
    capacity = end - start + 1
    active_rows = db.execute(
        "SELECT id, username, full_name, webphone_ext FROM users "
        "WHERE is_active = 1 AND webphone_ext IS NOT NULL AND TRIM(webphone_ext) <> '' "
        "ORDER BY CAST(webphone_ext AS INTEGER)"
    ).fetchall()
    inactive_rows = db.execute(
        "SELECT id, username, full_name, webphone_ext FROM users "
        "WHERE is_active = 0 AND webphone_ext IS NOT NULL AND TRIM(webphone_ext) <> '' "
        "ORDER BY CAST(webphone_ext AS INTEGER)"
    ).fetchall()

    def _pack(rows):
        out = []
        for r in rows:
            out.append({
                'id': r['id'],
                'username': r['username'],
                'full_name': r['full_name'],
                'peer': r['webphone_ext'],
            })
        return out

    active = _pack(active_rows)
    inactive = _pack(inactive_rows)
    used_peers = {int(_normalize_webphone_peer(a['peer'])) for a in active}
    used_peers = {n for n in used_peers if start <= n <= end}
    free = capacity - len(used_peers)
    return jsonify({
        'peer_range': {'start': start, 'end': end},
        'capacity': capacity,
        'active_assigned': len(active),
        'free': free,
        'inactive_holding_peer': len(inactive),
        'active_accounts': active,
        'inactive_accounts': inactive,
    })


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
        params = [g.user['id'], g.user['id']] + params
    query = f"""
        SELECT
            u.id as user_id,
            u.username,
            u.full_name,
            u.role,
            u.is_active,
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
    # date window, so cost is charged per segment and historical data re-rates.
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
            'team_affiliation': team_affiliation,
            'sent': sent,
            'failed': row['failed'],
            'pending': row['pending'],
            'total': total,
            'billed_segments': _seg['total'],
            'sent_segments': _seg['sent'],
            'failed_segments': _seg['failed'],
            'unit_price': u_price,
            'total_cost': round(_seg['total'] * u_price, 2),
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
            COUNT(*) as total_users,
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
                'member_count': len(members) + 1,
                'total': t_total,
                'sent': t_sent,
                'failed': t_failed,
                'rate': round((t_sent / t_total * 100), 1) if t_total > 0 else 0
            })
        team_summary.sort(key=lambda t: t['total'], reverse=True)
    elif g.user['role'] == 'team_admin':
        # rows are already scoped to self + own members by user_filter.
        members = [r for r in rows if r['team_creator_id'] == g.user['id']]
        t_total = sum((r['total'] or 0) for r in rows)
        t_sent = sum((r['sent'] or 0) for r in rows)
        t_failed = sum((r['failed'] or 0) for r in rows)
        team_summary.append({
            'team_name': g.user['full_name'] or g.user['username'],
            'team_admin': g.user['username'],
            'member_count': len(members) + 1,
            'total': t_total,
            'sent': t_sent,
            'failed': t_failed,
            'rate': round((t_sent / t_total * 100), 1) if t_total > 0 else 0
        })

    return jsonify({
        'users': users,
        'summary': {
            'total_users': summary['total_users'] if summary else 0,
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
    user_id = session['user_id']
    role = session['role']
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

    filter_uid = None
    if filter_user_id and str(filter_user_id).isdigit():
        cand = int(filter_user_id)
        if cand in scope_ids:
            filter_uid = cand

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
    my_account_data = {
        'total': my_account['total'] if my_account else 0,
        'sent': my_account['sent'] if my_account else 0,
        'failed': my_account['failed'] if my_account else 0,
        'pending': my_account['pending'] if my_account else 0,
        'billed_segments': _acct_seg['total'],
        'sent_segments': _acct_seg['sent'],
        'failed_segments': _acct_seg['failed'],
        'unit_price': my_account_price,
        'total_cost': round(_acct_seg['total'] * my_account_price, 2),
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
        if filter_uid is not None and filter_uid in team_ids:
            agg_ids = [filter_uid]
        else:
            agg_ids = team_ids
        agg_ph = ','.join('?' * len(agg_ids))

        team_stats = db.execute(f"""
            SELECT
                COUNT(DISTINCT u.id) as member_count,
                COALESCE(SUM(CASE WHEN r.status IN ('sent','delivered') THEN 1 ELSE 0 END), 0) as sent,
                COALESCE(SUM(CASE WHEN r.status='failed' THEN 1 ELSE 0 END), 0) as failed,
                COALESCE(SUM(CASE WHEN r.status IN ('pending','scheduled') THEN 1 ELSE 0 END), 0) as pending,
                COALESCE(COUNT(r.id), 0) as total
            FROM users u
            LEFT JOIN sms_attempts r ON r.created_by = u.id {date_filter_r}
            WHERE u.id IN ({agg_ph})
        """, date_params + agg_ids).fetchone()

        if team_stats:
            team_name = team_name_default or 'Mi Equipo'
            daily_limit = 0
            if role == 'team_admin':
                if not admin_row:
                    admin_row = db.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
                if admin_row:
                    team_name = f"Equipo de {admin_row['username']}"
                limit_row = db.execute("SELECT daily_sms_limit FROM team_config WHERE team_admin_id = ?", (user_id,)).fetchone()
                if limit_row and limit_row['daily_sms_limit']:
                    daily_limit = limit_row['daily_sms_limit']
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
                period_row = db.execute(f"""
                    SELECT COUNT(*) as cnt FROM sms_attempts
                    WHERE created_by IN ({agg_ph}) {date_filter}
                """, agg_ids + date_params).fetchone()
                today_count = period_row['cnt'] if period_row else 0
            else:
                today_filter_simple = "AND " + _today_range_sql('created_at', db)
                today_row = db.execute(f"""
                    SELECT COUNT(*) as cnt FROM sms_attempts
                    WHERE created_by IN ({agg_ph}) {today_filter_simple}
                """, agg_ids).fetchone()
                today_count = today_row['cnt'] if today_row else 0

            # Last activity (ignore date filter so the field stays meaningful)
            last_row = db.execute(f"""
                SELECT MAX(created_at) as last_at FROM sms_attempts
                WHERE created_by IN ({agg_ph})
            """, agg_ids).fetchone()
            last_activity = last_row['last_at'] if last_row and last_row['last_at'] else None

            # Per-account breakdown for every account in the (possibly filtered) scope.
            member_rows = db.execute(f"""
                SELECT u.id, u.username, u.full_name, u.role, u.extnumber, u.country,
                       COALESCE(SUM(CASE WHEN r.status IN ('sent','delivered') THEN 1 ELSE 0 END), 0) AS sent,
                       COALESCE(SUM(CASE WHEN r.status='failed' THEN 1 ELSE 0 END), 0) AS failed,
                       COALESCE(SUM(CASE WHEN r.status IN ('pending','scheduled') THEN 1 ELSE 0 END), 0) AS pending,
                       COALESCE(COUNT(r.id), 0) AS total,
                       MAX(r.created_at) AS last_activity
                FROM users u
                LEFT JOIN sms_attempts r ON r.created_by = u.id {date_filter_r}
                WHERE u.id IN ({agg_ph})
                GROUP BY u.id
                ORDER BY total DESC, u.username ASC
            """, date_params + agg_ids).fetchall()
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
            seg_by_uid = sms_segment_breakdown_grouped(agg_ids, date_filter, date_params, db=db)
            for m in member_rows:
                m_total = m['total'] or 0
                m_sent = m['sent'] or 0
                m_price = _price_for(m['id'])
                m_seg = seg_by_uid.get(m['id'], {'total': 0, 'sent': 0, 'failed': 0})
                v = voice_by_uid.get(m['id'])
                m_calls = (v['calls'] if v else 0) or 0
                m_answered = (v['answered'] if v else 0) or 0
                m_talk = (v['talk'] if v else 0) or 0
                members.append({
                    'id': m['id'],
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
                    'unit_price': m_price,
                    'rate': round((m_sent / m_total * 100), 1) if m_total > 0 else 0,
                    'cost': round(m_seg['total'] * m_price, 2),
                    'calls': m_calls,
                    'answered': m_answered,
                    'talk_time': int(m_talk or 0),
                    'last_activity': m['last_activity'],
                })

            # Team billed segments (sum of each account's segments) for the card.
            team_billed = sum(mm['billed_segments'] for mm in members)

            # Team card cost = sum of each account's per-country cost (scope+period).
            team_cost = round(sum(mm['cost'] for mm in members), 2)

            my_team_data = {
                'team_name': team_name,
                'member_count': len(agg_ids),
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
                'unit_price': _price_for(account_user_id),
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

        # ---- Grouped one-pass aggregation (was: ~7 full scans PER team unit,
        # which 504'd the page behind nginx on production-size tables) ----
        # (1) Per-account SMS aggregates in the window: message counts include
        # simulated rows (as before); segment sums exclude them (billing rule).
        _real = "LOWER(COALESCE(api_msg,'')) NOT LIKE '%simulado%'"
        sms_by_uid = {}
        for r in db.execute(f"""
                SELECT created_by AS uid,
                       COUNT(id) AS total,
                       COALESCE(SUM(CASE WHEN status IN ('sent','delivered') THEN 1 ELSE 0 END), 0) AS sent,
                       COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END), 0) AS failed,
                       COALESCE(SUM(CASE WHEN {_real} THEN billed_segments ELSE 0 END), 0) AS seg_total,
                       COALESCE(SUM(CASE WHEN status IN ('sent','delivered') AND {_real} THEN billed_segments ELSE 0 END), 0) AS seg_sent,
                       COALESCE(SUM(CASE WHEN status='failed' AND {_real} THEN billed_segments ELSE 0 END), 0) AS seg_failed
                FROM sms_attempts
                WHERE created_by IS NOT NULL {date_filter}
                GROUP BY created_by
            """, list(date_params)).fetchall():
            sms_by_uid[r['uid']] = {k: int(r[k] or 0) for k in ('total', 'sent', 'failed', 'seg_total', 'seg_sent', 'seg_failed')}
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
        email_by_uid = {}
        for r in db.execute(f"""
                SELECT created_by AS uid, COUNT(*) AS c FROM email_records
                WHERE status='sent' AND created_by IS NOT NULL {_email_filter}
                GROUP BY created_by
            """, list(_email_params)).fetchall():
            email_by_uid[r['uid']] = int(r['c'] or 0)
        _email_unit_price = get_email_unit_price()

        def _build_unit_row(name, label, user_ids, unit_role='team_admin'):
            """Build one summary/detail row for a set of user ids, aggregating
            purely from the grouped maps above (zero extra SQL per unit)."""
            _zero = {'total': 0, 'sent': 0, 'failed': 0, 'seg_total': 0, 'seg_sent': 0, 'seg_failed': 0}
            t_total = t_sent = t_failed = 0
            _seg_total = _seg_sent = _seg_failed = 0
            t_today = t_email_sent = 0
            t_cost = s_cost = f_cost = 0.0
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
                t_email_sent += email_by_uid.get(uid, 0)
                t_cost += round(a['seg_total'] * p, 2)
                s_cost += a['seg_sent'] * p
                f_cost += a['seg_failed'] * p
            t_cost, s_cost, f_cost = round(t_cost, 2), round(s_cost, 2), round(f_cost, 2)
            t_rate = round((t_sent / t_total * 100), 1) if t_total > 0 else 0
            # Precio unitario medio ponderado del equipo (costo / segmentos). Solo
            # tiene sentido cuando hay segmentos facturados; la columna COSTO es
            # igual a 'precio x SMS Fact.' cuando todas las cuentas comparten pais.
            t_unit_price = round(t_cost / _seg_total, 4) if _seg_total else 0
            t_email_cost = round(_email_unit_price * t_email_sent, 6)

            return {
                'unit_role': unit_role,
                'team_name': name,
                'admin_name': name,
                'admin_username': label,
                'team_admin_username': label,
                'team_admin': label,
                'member_count': len(user_ids or []),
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
                'email_unit_price': _email_unit_price,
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

        # (c) Unassigned SMS (created_by IS NULL): real provider sends recorded
        # without an owner account (bulk import path). They were invisible in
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
                COALESCE(SUM(CASE WHEN r.status='failed' THEN r.billed_segments ELSE 0 END), 0) AS seg_failed
            FROM sms_attempts r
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
        ua_cost = round(ua_seg_total * ua_price, 2)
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
            'sent_cost': round(ua_seg_sent * ua_price, 2),
            'failed_cost': round(ua_seg_failed * ua_price, 2),
            'cost_total': ua_cost,
            'cost_sent': round(ua_seg_sent * ua_price, 2),
            'cost_failed': round(ua_seg_failed * ua_price, 2),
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

    # Costes a nivel de cuenta personal (se factura por segmento, no por fila).
    my_acct_price = my_account_data.get('unit_price', get_sms_unit_price_for(account_user_id, db=db))
    my_account_data['total_cost'] = round(my_account_data.get('billed_segments', 0) * my_acct_price, 2)
    my_account_data['sent_cost'] = round(my_account_data.get('sent_segments', 0) * my_acct_price, 2)
    my_account_data['failed_cost'] = round(my_account_data.get('failed_segments', 0) * my_acct_price, 2)

    # Costes del equipo: suma de los costos por pais de cada cuenta (ya calculados).
    if my_team_data:
        team_members = my_team_data.get('members') or []
        if team_members:
            my_team_data['total_cost'] = round(sum(mm.get('cost', 0) for mm in team_members), 2)
            my_team_data['sent_cost'] = round(sum(mm.get('sent_segments', 0) * mm.get('unit_price', 0) for mm in team_members), 2)
            my_team_data['failed_cost'] = round(sum(mm.get('failed_segments', 0) * mm.get('unit_price', 0) for mm in team_members), 2)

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
    """Panel de liquidacion: consumo y facturacion por EQUIPO y por CUENTA,
    cruzando los 4 canales (SMS segmentado, voz, telefono web, correo) junto a
    estadisticas de acciones por cuenta. Solo administrador.

    Coste SMS = segmentos facturables x precio del pais de la cuenta
      (cada intento real por destinatario, incluso rechazos y tiempos de espera).
    Coste voz  = SUM(voice_records.price) para llamadas 'completed'.
    Coste web  = SUM(webphone_records.cost) de llamadas 'answered'.
    Coste mail = correos 'sent' x precio global de correo.
    """
    db = get_db()
    is_pg = getattr(db, 'db_type', 'sqlite') == 'postgres'
    date_from, date_to = date_range_params()

    def _norm_date(v):
        v = (v or '').strip()
        m = re.match(r'^(\d{4})-(\d{2})-(\d{2})', v)
        return m.group(0) if m else ''

    date_from, date_to = _norm_date(date_from), _norm_date(date_to)
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from

    # ---- all users (admin sees everyone) ----
    users = db.execute(
        "SELECT id, username, full_name, role, team_creator_id, country FROM users ORDER BY id"
    ).fetchall()

    def _date_cond(alias, col='created_at'):
        """Return (sql, params) filtering expr on the tr's alias + column,
        using the Venezuela local day (UTC-4) converted to naive-UTC bounds
        (half-open [start, next_start), so 23:59:59.999 still counts)."""
        cond, params = '', []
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
            'team_creator_id': u['team_creator_id'], 'team_id': _team_of(u),
            'sms_total': 0, 'sms_sent': 0, 'sms_segments': 0, 'sms_segments_sent': 0, 'sms_cost': 0.0,
            'voice_total': 0, 'voice_completed': 0, 'voice_duration': 0, 'voice_cost': 0.0,
            'web_total': 0, 'web_answered': 0, 'web_minutes': 0, 'web_cost': 0.0,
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
               COALESCE(SUM(CASE WHEN status IN ('sent','delivered') THEN billed_segments ELSE 0 END),0) AS segments_sent
        FROM sms_attempts sr
        WHERE sr.billed_segments>0 {sc} AND COALESCE(sr.api_msg,'') NOT LIKE '%simulado%'
        GROUP BY created_by
    """, sp).fetchall()
    unassigned = {'sms_total': 0, 'sms_segments': 0, 'sms_segments_sent': 0, 'sms_cost': 0.0}
    for r in sms_rows:
        if r['created_by'] is None:
            unassigned.update(sms_total=int(r['total']), sms_segments=int(r['segments']),
                              sms_segments_sent=int(r['segments_sent']),
                              sms_cost=round(int(r['segments']) * _unassigned_sms_price(db), 2))
            continue
        a = acc.get(r['created_by'])
        if not a:
            continue
        a['sms_total'] = int(r['total'] or 0)
        a['sms_sent'] = int(r['sent'] or 0)
        a['sms_segments'] = int(r['segments'] or 0)
        a['sms_segments_sent'] = int(r['segments_sent'] or 0)
        a['sms_cost'] = round(a['sms_segments'] * price_for(r['created_by']), 2)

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

    # ---- Web phone by account (sum cost on answered, minutes billed) ----
    wc, wp = _date_cond('wr')
    web_rows = db.execute(f"""
        SELECT created_by,
               COUNT(*) AS total,
               COALESCE(SUM(CASE WHEN outcome='answered' THEN 1 ELSE 0 END),0) AS answered,
               COALESCE(SUM(CASE WHEN outcome='answered' THEN duration ELSE 0 END),0) AS dur,
               COALESCE(SUM(CASE WHEN outcome='answered' THEN cost ELSE 0 END),0) AS cost
        FROM webphone_records wr
        WHERE 1=1 {wc}
        GROUP BY created_by
    """, wp).fetchall()
    for r in web_rows:
        a = acc.get(r['created_by'])
        if not a:
            continue
        a['web_total'] = int(r['total'] or 0)
        a['web_answered'] = int(r['answered'] or 0)
        a['web_minutes'] = webphone_answered_minutes(int(r['dur'] or 0))
        billed_cost = float(r['cost'] or 0)
        # Floor on the authoritative local per-minute price when the provider cost
        # column was never written (simulation / pre-billing states).
        if billed_cost <= 0:
            billed_cost = a['web_minutes'] * get_webphone_unit_price_for(r['created_by'], db=db)
        a['web_cost'] = round(billed_cost, 2)

    # ---- Email by account (sent only billed) ----
    ec, ep = _date_cond('er')
    mail_rows = db.execute(f"""
        SELECT created_by,
               COUNT(*) AS total,
               COALESCE(SUM(CASE WHEN status='sent' THEN 1 ELSE 0 END),0) AS sent
        FROM email_records er
        WHERE 1=1 {ec}
        GROUP BY created_by
    """, ep).fetchall()
    mail_unit = get_email_unit_price()
    for r in mail_rows:
        a = acc.get(r['created_by'])
        if not a:
            continue
        a['mail_total'] = int(r['total'] or 0)
        a['mail_sent'] = int(r['sent'] or 0)
        a['mail_cost'] = round(a['mail_sent'] * mail_unit, 2)

    # ---- total per account ----
    for a in acc.values():
        a['total_cost'] = round(a['sms_cost'] + a['voice_cost'] + a['web_cost'] + a['mail_cost'], 2)

    # ---- group accounts by team ----
    team_admin_ids = [u['id'] for u in users if u['role'] == 'team_admin']
    teams = []
    for ta_id in team_admin_ids:
        members = [a for a in acc.values() if a['team_id'] == ta_id]
        ta_row = next((u for u in users if u['id'] == ta_id), None)
        teams.append({
            'team_id': ta_id,
            'team_name': (ta_row['full_name'] or ta_row['username']) if ta_row else '',
            'team_username': ta_row['username'] if ta_row else '',
            'member_count': len(members),
            'sms_total': sum(m['sms_total'] for m in members),
            'sms_segments': sum(m['sms_segments'] for m in members),
            'sms_segments_sent': sum(m['sms_segments_sent'] for m in members),
            'sms_cost': round(sum(m['sms_cost'] for m in members), 2),
            'voice_completed': sum(m['voice_completed'] for m in members),
            'voice_duration': sum(m['voice_duration'] for m in members),
            'voice_cost': round(sum(m['voice_cost'] for m in members), 2),
            'web_answered': sum(m['web_answered'] for m in members),
            'web_minutes': sum(m['web_minutes'] for m in members),
            'web_cost': round(sum(m['web_cost'] for m in members), 2),
            'mail_sent': sum(m['mail_sent'] for m in members),
            'mail_cost': round(sum(m['mail_cost'] for m in members), 2),
            'total_cost': round(sum(m['total_cost'] for m in members), 2),
        })
    teams.sort(key=lambda t: t['total_cost'], reverse=True)

    # ---- action stats per account (counts of performed actions) ----
    # templates are shared platform-wide (no created_by, no owner), so template
    # creation is intentionally NOT counted. "Send-side" actions (sms/voice/web/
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
            'web_calls': a['web_total'],
            'email_sends': a['mail_total'],
            'groups_created': group_counts.get(a['user_id'], 0),
            'total_cost': a['total_cost'],
            'last_action': '',
        })
    actions.sort(key=lambda x: x['total_cost'], reverse=True)

    # ---- summary ----
    summary = {
        'member_count': len(acc),
        'sms_total': sum(a['sms_total'] for a in acc.values()),
        'sms_segments': sum(a['sms_segments'] for a in acc.values()),
        'sms_segments_sent': sum(a['sms_segments_sent'] for a in acc.values()),
        'sms_cost': round(sum(a['sms_cost'] for a in acc.values()), 2),
        'voice_completed': sum(a['voice_completed'] for a in acc.values()),
        'voice_duration': sum(a['voice_duration'] for a in acc.values()),
        'voice_cost': round(sum(a['voice_cost'] for a in acc.values()), 2),
        'web_answered': sum(a['web_answered'] for a in acc.values()),
        'web_minutes': sum(a['web_minutes'] for a in acc.values()),
        'web_cost': round(sum(a['web_cost'] for a in acc.values()), 2),
        'mail_sent': sum(a['mail_sent'] for a in acc.values()),
        'mail_cost': round(sum(a['mail_cost'] for a in acc.values()), 2),
        'total_cost': round(sum(a['total_cost'] for a in acc.values()), 2),
    }

    for key, value in unassigned.items():
        summary[key] = round(summary[key] + value, 2)
    summary['total_cost'] = round(summary['total_cost'] + unassigned['sms_cost'], 2)
    summary['unassigned_sms'] = unassigned
    return jsonify({
        'teams': teams,
        'accounts': sorted(acc.values(), key=lambda x: x['team_id']),
        'actions': actions,
        'summary': summary,
        'date_from': date_from, 'date_to': date_to,
    })


@app.route('/api/admin/work-quality', methods=['GET'])
@admin_required
def admin_work_quality():
    """Control de calidad del trabajo: detecta cuentas inactivas / seguimiento
    insuficiente y promesas de seguimiento vencidas. Solo administrador.

    Por cada contacto propio de la cuenta se calcula el ultimo contacto real
    (MAX entre sms_records / voice_records / webphone_records por la COLA de 10
    digitos del telefono, y email_records por correo) y se compara con la
    promesa contacts.next_follow_up_at:
      - promised_done   : promesa <= ahora y ult. contacto >= promesa
      - overdue         : promesa < ahora y ult. contacto < promesa (o sin tocar)
      - upcoming        : promesa futura (aun en plazo)
      - no_promise      : sin promesa registrada

    Riesgo por cuenta:
      rojo    : sin actividad en STALE_DAYS o tasa de vencidos alta
      amarillo: alguna promesa vencida o contactos estancados
      verde   : promesas al dia y actividad reciente

    Los valores de actividad solo miden la VENTANA [date_from, date_to]
    (defecto: ultimos 60 dias); la clasificacion de promesas usa el tiempo real.
    """
    db = get_db()
    is_pg = getattr(db, 'db_type', 'sqlite') == 'postgres'

    def _norm_date(v):
        m = re.match(r'^(\d{4})-(\d{2})-(\d{2})', (v or '').strip())
        return m.group(0) if m else ''

    date_from = _norm_date(request.args.get('date_from', ''))
    date_to = _norm_date(request.args.get('date_to', ''))
    if not date_to:
        date_to = datetime.utcnow().strftime('%Y-%m-%d')
    if not date_from:
        date_from = (datetime.utcnow() - timedelta(days=60)).strftime('%Y-%m-%d')
    if date_from > date_to:
        date_from, date_to = date_to, date_from

    stale_days = max(1, int(request.args.get('stale_days', 7) or 7))
    team_filter = request.args.get('team', '').strip()
    now = datetime.utcnow() - timedelta(hours=4)  # ahora en America/Caracas (naive), igual semantica que next_follow_up_at
    now_s = now.strftime('%Y-%m-%d %H:%M:%S')
    stale_cut = (now - timedelta(days=stale_days)).strftime('%Y-%m-%d %H:%M:%S')

    users = db.execute(
        "SELECT id, username, full_name, role, team_creator_id FROM users ORDER BY id"
    ).fetchall()

    def _team_of(u):
        return u['team_creator_id'] if (u['team_creator_id'] and u['role'] == 'team_member') else u['id']

    # ---- owned contacts (all history; promise classification is time-based) ----
    contacts = db.execute("""
        SELECT id, name, phone, email, created_by, next_follow_up_at, follow_up_note
        FROM contacts ORDER BY id
    """).fetchall()
    crows = []
    for c in contacts:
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

    def _win(table_alias):
        _lo_w, _hi_w = ve_day_utc_bounds(date_from, date_to)
        if not _lo_w:
            _lo_w = date_from + ' 00:00:00'
        if not _hi_w:
            _hi_w = (datetime.strptime(date_to, '%Y-%m-%d')
                     + timedelta(hours=4) + timedelta(days=1)).strftime('%Y-%m-%d %H:%M:%S')
        return (f" AND {table_alias}.created_at >= ? AND {table_alias}.created_at < ?",
                [_lo_w, _hi_w])

    # ---- last real touch per phone-key (last 10 digits), bounded to 180 days ----
    def _last_touch(table, alias):
        if is_pg:
            k = "RIGHT(REGEXP_REPLACE(COALESCE(%s.phone,''), '[^0-9]', '', 'g'), 10)" % alias
        else:
            k = ("substr(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE("
                 "COALESCE(%s.phone,''),'+',''),' ',''),'-',''),'(',''),')',''),'.',''),'#',''),'*',''),'/',''),',',''), -10)") % alias
        win = ("180 days" if is_pg else None)
        if is_pg:
            w = f"{alias}.created_at >= CURRENT_TIMESTAMP - INTERVAL '180 days'"
        else:
            w = f"{alias}.created_at >= datetime('now','-180 days')"
        q = f"SELECT {k} AS k, MAX({alias}.created_at) AS t FROM {table} {alias} WHERE {w} GROUP BY k"
        out = {}
        for r in db.execute(q).fetchall():
            tv = r['t']
            # created_at is naive UTC; the promise (next_follow_up_at) is stored as
            # naive Venezuela/local time, so shift touches to America/Caracas (UTC-4)
            # before comparing/bucketing them.
            s = tv.strftime('%Y-%m-%d %H:%M:%S') if hasattr(tv, 'strftime') else str(tv)[:19]
            try:
                s = (datetime.strptime(s, '%Y-%m-%d %H:%M:%S') - timedelta(hours=4)).strftime('%Y-%m-%d %H:%M:%S')
            except ValueError:
                pass
            out[r['k']] = s
        return out

    last_sms = _last_touch('sms_records', 'sr')
    last_voice = _last_touch('voice_records', 'vr')
    last_web = _last_touch('webphone_records', 'wr')

    # last email touch keyed by lowercased address (180-day window)
    if is_pg:
        ew = "er.created_at >= CURRENT_TIMESTAMP - INTERVAL '180 days'"
    else:
        ew = "er.created_at >= datetime('now','-180 days')"
    last_email = {}
    for r in db.execute(
        f"SELECT LOWER(TRIM(COALESCE(er.recipient_email,''))) AS k, MAX(er.created_at) AS t "
        f"FROM email_records er WHERE {ew} AND COALESCE(er.recipient_email,'')<>'' GROUP BY k"
    ).fetchall():
        tv = r['t']
        s = tv.strftime('%Y-%m-%d %H:%M:%S') if hasattr(tv, 'strftime') else str(tv)[:19]
        try:
            s = (datetime.strptime(s, '%Y-%m-%d %H:%M:%S') - timedelta(hours=4)).strftime('%Y-%m-%d %H:%M:%S')
        except ValueError:
            pass
        last_email[r['k']] = s

    def _max_touch(cd):
        cands = []
        if cd['_key']:
            cands += [last_sms.get(cd['_key']), last_voice.get(cd['_key']), last_web.get(cd['_key'])]
        if cd['_email']:
            cands.append(last_email.get(cd['_email']))
        cands = [x for x in cands if x]
        return max(cands) if cands else ''

    # ---- window activity counts per account ----
    def _window_counts(table, alias, extra=''):
        wc, wp = _win(alias)
        q = (f"SELECT {alias}.created_by AS u, COUNT(*) AS n FROM {table} {alias} "
             f"WHERE 1=1 {wc} {extra} GROUP BY {alias}.created_by")
        return {r['u']: int(r['n'] or 0) for r in db.execute(q, wp).fetchall()}

    sms_act = _window_counts('sms_records', 'sr', "AND COALESCE(sr.api_msg,'') NOT LIKE '%simulado%'")
    voice_act = _window_counts('voice_records', 'vr')
    web_act = _window_counts('webphone_records', 'wr')
    mail_act = _window_counts('email_records', 'er')

    # ---- per-account aggregation ----
    accounts = []
    for u in users:
        uid = u['id']
        mcs = owner_contacts.get(uid, [])
        promised_done = overdue = upcoming = no_promise = stale = touched_recent = 0
        overdue_days_max = 0
        overdue_list = []
        last_touch_overall = ''
        for cd in mcs:
            lt = _max_touch(cd)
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
        n_sms = sms_act.get(uid, 0)
        n_voice = voice_act.get(uid, 0)
        n_web = web_act.get(uid, 0)
        n_mail = mail_act.get(uid, 0)
        actions_total = n_sms + n_voice + n_web + n_mail
        inactive = actions_total == 0

        # ---- risk grading ----
        if inactive or overdue_rate >= 0.3 or (total_contacts > 0 and stale_rate >= 0.5):
            risk = 'red'
        elif overdue > 0 or stale > 0 or upcoming == 0 and total_contacts > 0:
            risk = 'yellow'
        else:
            risk = 'green'

        accounts.append({
            'user_id': uid, 'username': u['username'], 'full_name': u['full_name'],
            'role': u['role'], 'team_id': _team_of(u),
            'total_contacts': total_contacts,
            'promised': promised_total, 'promised_done': promised_done,
            'overdue': overdue, 'upcoming': upcoming, 'no_promise': no_promise,
            'overdue_rate': overdue_rate, 'overdue_days_max': overdue_days_max,
            'stale_contacts': stale, 'touched_recent': touched_recent, 'stale_rate': stale_rate,
            'sms_actions': n_sms, 'voice_actions': n_voice, 'web_actions': n_web,
            'mail_actions': n_mail, 'actions_total': actions_total, 'inactive': inactive,
            'last_touch': last_touch_overall,
            'risk': risk, 'overdue_list': overdue_list,
        })

    if team_filter:
        try:
            tf_id = int(team_filter)
        except ValueError:
            tf_id = -1
        accounts = [a for a in accounts if a['team_id'] == tf_id]

    # ---- team rollup ----
    team_ids = sorted({a['team_id'] for a in accounts})
    id_to_user = {u['id']: u for u in users}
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
        'teams': teams, 'accounts': accounts, 'summary': summary,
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
            COUNT(DISTINCT m.id) as member_count,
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
        "Correos enviados", "Costo correos", "Precio unitario correo"
    ]
    ws.append(headers)
    header_fill = PatternFill(start_color="2563EB", end_color="2563EB", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    for col in range(1, len(headers) + 1):
        c = ws.cell(row=1, column=col)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center")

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
        seg_cost = round(sum(round(r['total'] * price_for(uid), 2) for uid, r in segments.items()), 2)
        seg_sent_cost = round(sum(r['sent'] * price_for(uid) for uid, r in segments.items()), 2)
        seg_failed_cost = round(sum(r['failed'] * price_for(uid) for uid, r in segments.items()), 2)
        unit_price = round(seg_cost / _seg_total, 6) if _seg_total else 0
        ph = ','.join('?' * len(unit_ids))
        # Correos enviados (solo status='sent') y su costo (precio global).
        email_where_date = date_filter_r.replace('r.created_at', 'er.created_at')
        email_row = db.execute(
            f"SELECT COUNT(*) AS n FROM email_records er "
            f"WHERE er.created_by IN ({ph}) AND er.status='sent' "
            f"{email_where_date}",
            unit_ids + date_params
        ).fetchone()
        team_email_sent = int(email_row['n'] or 0) if email_row else 0
        email_unit_price = get_email_unit_price()
        team_email_cost = round(email_unit_price * team_email_sent, 6)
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
    """Get daily SMS statistics for the team (last 30 days)"""
    from datetime import datetime, timedelta
    db = get_db()
    user_id = session['user_id']
    role = session['role']
    user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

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

    # Get last 30 days daily stats (Venezuela local day, UTC-4)
    _u_day = tz_date_expr('created_at', -4)
    _cutoff = (datetime.utcnow() - timedelta(hours=4) - timedelta(days=29)).strftime('%Y-%m-%d')
    rows = db.execute(f"""
        SELECT
            {_u_day} as day,
            COUNT(*) as total,
            SUM(CASE WHEN status IN ('sent','delivered') THEN 1 ELSE 0 END) as sent,
            SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) as failed
        FROM sms_attempts
        WHERE {_u_day} >= ? {date_filter}
        GROUP BY {_u_day}
        ORDER BY day ASC
    """, [_cutoff] + list(params)).fetchall()

    # Fill in missing days with zeros
    # PG returns `day` as a date object while SQLite returns a str; the lookup
    # keys below are always 'YYYY-MM-DD' strings, so normalize the dict key via
    # str() to keep both backends identical (PG: date -> 'YYYY-MM-DD'; SQLite:
    # str of str is idempotent).
    stats = {}
    for row in rows:
        stats[str(row['day'])] = {'total': row['total'], 'sent': row['sent'], 'failed': row['failed']}

    _base_ve = datetime.utcnow() - timedelta(hours=4)
    _now_ve = _base_ve.strftime('%Y-%m-%d')
    result = []
    for i in range(29, -1, -1):
        day = (_base_ve - timedelta(days=i)).strftime('%Y-%m-%d')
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
        SELECT u.id, u.username, u.full_name, u.is_active, u.created_at,
               (SELECT COUNT(*) FROM users WHERE team_creator_id = u.id) as member_count,
               (SELECT daily_sms_limit FROM team_config WHERE team_admin_id = u.id) as daily_limit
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
            'daily_limit': ta['daily_limit'] if ta['daily_limit'] else 0,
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
    grand_members = sum(t['member_count'] for t in teams) + len(teams)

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
    """Obtener el limite diario (SMS y correo): global para admin, de equipo para team_admin.
    ?type=email devuelve solo el limite de correo; por defecto SMS."""
    db = get_db()
    user = g.user
    # NOTA: el lock de fila (lock_user_row) NO va aqui — este endpoint solo LEE
    # configuracion. El lock anti-TOCTOU vive en el envio real (send_sms /
    # send_email), donde se adquiere ANTES de leer el contador diario y se
    # mantiene hasta el COMMIT de la transaccion de encolado.
    is_email = request.args.get('type', 'sms') == 'email'
    g_limit = get_global_daily_email_limit(db) if is_email else get_global_daily_sms_limit(db)
    if user['role'] == 'admin':
        return jsonify({'daily_limit': g_limit, 'global_limit': g_limit})
    else:
        col = 'daily_email_limit' if is_email else 'daily_sms_limit'
        row = db.execute(
            "SELECT %s FROM team_config WHERE team_admin_id=?" % col,
            (user['id'],)
        ).fetchone()
        team_limit = int(row[col]) if row and row[col] else 0
        return jsonify({'daily_limit': team_limit, 'global_limit': g_limit})

@app.route('/api/config/daily-limit', methods=['POST'])
@manager_required
def set_daily_limit():
    """Establecer el limite diario (SMS por defecto; type=email para correo).
    Global para admin, de equipo para team_admin."""
    db = get_db()
    user = g.user
    data = request.get_json()
    limit = data.get('limit')
    is_email = data.get('type', 'sms') == 'email'

    if limit is None or not isinstance(limit, int) or limit < 0:
        return jsonify({'error': 'Proporcione un valor valido (entero no negativo)'}), 400

    if user['role'] == 'admin':
        if is_email:
            set_global_daily_email_limit(db, limit)
        else:
            set_global_daily_sms_limit(db, limit)
        return jsonify({'message': 'Limite global actualizado', 'daily_limit': limit})

    team_admin_id = user['id']
    col = 'daily_email_limit' if is_email else 'daily_sms_limit'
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
    """Get all teams with their daily SMS limit and the country-derived API.

    Since API config now follows each team admin's country automatically, this
    returns for each team its ADMIN COUNTRY and the SMS config row derived from
    it (if any). No manual api_config_id assignment is exposed.
    """
    db = get_db()
    user_rows = {r['id']: dict(r) for r in db.execute(
        "SELECT id, username, full_name, role, team_creator_id, country FROM users"
    ).fetchall()}
    teams = db.execute('''
        SELECT tc.id, tc.team_admin_id, tc.daily_sms_limit, tc.daily_email_limit,
               u.username as team_admin_name, u.full_name as team_admin_full_name,
               u.country as admin_country
        FROM team_config tc
        JOIN users u ON tc.team_admin_id = u.id
        WHERE u.role = 'team_admin'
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
            'daily_sms_limit': t['daily_sms_limit'],
            'daily_email_limit': t['daily_email_limit']
        })
    configs = db.execute("SELECT id, name, country FROM sms_api_configs WHERE is_active=1 ORDER BY name").fetchall()
    config_list = [{'id': c['id'], 'name': c['name'], 'country': c['country']} for c in configs]
    g_limit = get_global_daily_sms_limit(db)
    g_email_limit = get_global_daily_email_limit(db)
    return jsonify({
        'teams': team_list,
        'configs': config_list,
        'global_daily_limit': g_limit,
        'global_daily_email_limit': g_email_limit
    })

@app.route('/api/config/team-api-config', methods=['PUT'])
@admin_required
def update_team_api_config():
    """Update team's daily SMS limit.

    The API config is NO LONGER assigned per team: every account follows the
    country of its team admin automatically. api_config_id is accepted but
    ignored (kept for backwards compatibility); only the daily limit is stored.
    """
    db = get_db()
    data = request.get_json()
    team_admin_id = data.get('team_admin_id')
    daily_limit = data.get('daily_sms_limit', None)
    daily_email_limit = data.get('daily_email_limit', None)
    if not team_admin_id:
        return jsonify({'error': 'team_admin_id es requerido'}), 400
    if daily_limit is not None:
        if not isinstance(daily_limit, int) or daily_limit < 0:
            return jsonify({'error': 'daily_sms_limit debe ser un entero no negativo (0 = sin limite)'}), 400
    if daily_email_limit is not None:
        if not isinstance(daily_email_limit, int) or daily_email_limit < 0:
            return jsonify({'error': 'daily_email_limit debe ser un entero no negativo (0 = sin limite)'}), 400
    existing = db.execute(
        "SELECT id FROM team_config WHERE team_admin_id=?",
        (team_admin_id,)
    ).fetchone()
    if existing:
        if daily_limit is not None:
            db.execute(
                "UPDATE team_config SET daily_sms_limit=? WHERE team_admin_id=?",
                (daily_limit, team_admin_id)
            )
        if daily_email_limit is not None:
            db.execute(
                "UPDATE team_config SET daily_email_limit=? WHERE team_admin_id=?",
                (daily_email_limit, team_admin_id)
            )
    else:
        db.execute(
            "INSERT INTO team_config (team_admin_id, daily_sms_limit, daily_email_limit) VALUES (?, ?, ?)",
            (team_admin_id,
             daily_limit if daily_limit is not None else 100,
             daily_email_limit if daily_email_limit is not None else 0)
        )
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
    """Query delivery status for sent messages."""
    data = request.get_json()
    record_ids = data.get('record_ids', [])
    if not record_ids:
        return jsonify({'error': 'IDs de registros son requeridos'}), 400

    db = get_db()
    if not is_sms_api_configured():
        return jsonify({'error': 'API SMS no configurada'}), 400

    # Get msgids from records
    placeholders = ','.join(['?'] * len(record_ids))
    records = db.execute(
        f"SELECT id, msgid, phone FROM sms_records WHERE id IN ({placeholders}) AND msgid != ''",
        record_ids
    ).fetchall()

    if not records:
        return jsonify({'error': 'No se encontraron mensajes con ID de API'}), 404

    msgids = [r['msgid'] for r in records]
    result = sms_api_query_status(msgids)
    api_code = result.get('code', -1)

    if api_code == 0 and result.get('data'):
        # Apply provider delivery reports: 1 = delivered, 2 = failed,
        # anything else = still submitted (keep 'sent').
        updated = apply_delivery_reports(db, result['data'])
        db.commit()
        return jsonify({'message': f'{updated} estado(s) actualizado(s)',
                        'updates': [
                            {'msgid': it.get('msgid', ''),
                             'state': it.get('state', 0),
                             'state_name': SMS_DR_STATE_NAMES.get(it.get('state', 0), 'En proceso')}
                            for it in result['data']
                        ]})
    else:
        error_msg = SMS_STATUS_CODES.get(api_code, result.get('msg', 'Error'))
        return jsonify({'error': f'Error al consultar estado (codigo {api_code}): {error_msg}'}), 400

@app.route('/api/sms/check-charset', methods=['POST'])
@login_required
def check_sms_charset():
    """Check charset and billing info for SMS content."""
    data = request.get_json()
    content = data.get('content', '').strip()
    if not content:
        return jsonify({'error': 'Contenido es requerido'}), 400

    if not is_sms_api_configured():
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

    result = sms_api_check_charset(content)
    api_code = result.get('code', -1)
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


def apply_delivery_reports(db, items):
    """Apply provider /sms/state rows to sms_records.

    state 1 -> delivered (set delivered_at), state 2 -> failed,
    0/other -> keep 'sent' (still in flight). Always stamps dr_checked_at
    and dr_state. Returns number of rows whose status changed.
    """
    changed = 0
    now = datetime.utcnow().isoformat(sep=' ', timespec='seconds')
    # Sort deterministically so concurrent updaters would lock rows in the
    # same order (the scheduler already holds a cross-worker advisory lock;
    # this is defense in depth against deadlocks).
    items = sorted(items or [], key=lambda it: str(it.get('msgid', '') or ''))
    for item in items:
        msgid = str(item.get('msgid', '') or '').strip()
        if not msgid:
            continue
        state = item.get('state', 0)
        try:
            state = int(state)
        except (TypeError, ValueError):
            state = 0
        if state == 1:
            new_status, delivered_clause = 'delivered', "delivered_at=datetime('now'),"
        elif state == 2:
            new_status, delivered_clause = 'failed', ''
        else:
            new_status, delivered_clause = 'sent', ''
        cur = db.execute(
            f"UPDATE sms_records SET {delivered_clause} status=?, dr_state=?, dr_checked_at=? "
            "WHERE msgid=? AND status<>?",
            (new_status, state, now, msgid, new_status)
        )
        if cur.rowcount:
            changed += cur.rowcount
        else:
            # Still record the check time for in-flight messages so the
            # backoff window advances even when state stays 0.
            db.execute(
                "UPDATE sms_records SET dr_state=?, dr_checked_at=? WHERE msgid=? AND status='sent'",
                (state, now, msgid)
            )
    return changed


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
                WHERE status='sent' AND coalesce(msgid,'')<>''
                ORDER BY sent_at DESC LIMIT ?
                """,
                (limit,)
            ).fetchall()
        else:
            rows = db.execute(
                """
                SELECT id, msgid, api_config_id FROM sms_records
                WHERE status='sent' AND coalesce(msgid,'')<>''
                  AND sent_at >= ?
                ORDER BY sent_at DESC LIMIT ?
                """,
                ((datetime.utcnow() - timedelta(hours=DR_POLL_WINDOW_HOURS)).strftime('%Y-%m-%d %H:%M:%S'),
                 limit)
            ).fetchall()
        if not rows:
            return summary
        summary['pending'] = len(rows)

        # Group by channel; records without a stored channel fall back to
        # the team/global default config.
        groups = {}
        for r in rows:
            groups.setdefault(r['api_config_id'], []).append(r)

        for config_id, recs in groups.items():
            config = get_sms_api_config(config_id) if config_id else None
            if not config:
                config = get_sms_api_config(None)
            if not config or not config.get('domain'):
                summary['errors'].append('no_config')
                continue
            # Query in chunks of 100 (provider /sms/state single-call cap).
            for i in range(0, len(recs), 100):
                chunk = recs[i:i + 100]
                msgids = [c['msgid'] for c in chunk]
                try:
                    result = sms_api_query_status(msgids, config)
                except Exception as exc:  # network/provider hiccup
                    summary['errors'].append(str(exc)[:120])
                    continue
                if result.get('code') == 0 and result.get('data'):
                    before_del = db.execute(
                        "SELECT count(*) c FROM sms_records WHERE status='delivered'"
                    ).fetchone()['c']
                    before_fail = db.execute(
                        "SELECT count(*) c FROM sms_records WHERE status='failed'"
                    ).fetchone()['c']
                    apply_delivery_reports(db, result['data'])
                    db.commit()
                    after_del = db.execute(
                        "SELECT count(*) c FROM sms_records WHERE status='delivered'"
                    ).fetchone()['c']
                    after_fail = db.execute(
                        "SELECT count(*) c FROM sms_records WHERE status='failed'"
                    ).fetchone()['c']
                    summary['checked'] += len(result['data'])
                    summary['delivered'] += max(0, after_del - before_del)
                    summary['failed'] += max(0, after_fail - before_fail)
                    summary['channels'] += 1
                else:
                    summary['errors'].append(str(result.get('code', 'err')))
                time.sleep(0.4)  # be gentle with the provider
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
            f"SELECT id, content, COALESCE(billed_segments,1) AS old_seg "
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
            new_seg = sms_billing_segments(content)
            max_id = rid
            old_total += old_seg * attempts.get(rid, 0)
            new_total += new_seg * attempts.get(rid, 0)
            if int(new_seg) != int(old_seg):
                changes.append((new_seg, rid))
                changed += 1
        if changes:
            cur.executemany(
                "UPDATE sms_records SET billed_segments=%s WHERE id=%s"
                if is_pg else
                "UPDATE sms_records SET billed_segments=? WHERE id=?",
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
            'configured': bool(
                (d.get('provider') or '').strip().lower() == 'infin8linx'
                and (d.get('api_domain') or '') and (d.get('voice_appid') or '')
                and (d.get('voice_accesskey') or '')
            ),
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


def is_voice_configured(country=None):
    cfg = resolve_voice_config(country)
    if not cfg:
        return False
    if cfg['provider'] in ('', 'simulation', 'simulacion', 'none'):
        return False
    if cfg['provider'] == 'infin8linx':
        return bool(cfg['api_domain'] and cfg['voice_appid'] and cfg['voice_accesskey'])
    return False


def infin8linx_parse_response(resp):
    """Parse a standard infin8linx JSON envelope. Returns (ok, data, error_msg)."""
    if resp.status_code >= 300:
        return False, None, 'El servidor respondio HTTP %s (revisar URL/puerto)' % resp.status_code
    try:
        data = resp.json()
    except Exception:
        return False, None, 'Respuesta no JSON del servidor (revisar que la URL apunte al API de voz)'
    if int(data.get('ret', 0)) != 200:
        return False, data, str(data.get('msg') or 'Error ret=%s' % data.get('ret'))[:300]
    body = data.get('data') or {}
    if int(body.get('status', 1)) != 0:
        errs = body.get('errors') or {}
        return False, data, str(body.get('desc') or errs.get('codemsg') or 'Error en la operacion')[:300]
    return True, data, ''


def _twilio_tts_xml(script_text, lang='es-MX', voice='alice'):
    """Build TwiML <Say> response with the call script."""
    safe = (script_text or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Response><Say language="' + lang + '" voice="' + voice + '">'
        + safe + '</Say></Response>'
    )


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
        'callmethod': int(callmethod or 3),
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
        writer.writerow([('' if v is None else str(v)) for v in r])
    resp = _FlaskResponse(buf.getvalue(), mimetype='text/csv; charset=utf-8')
    meta = meta or {}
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


@app.route('/api/voice/cdr', methods=['GET'])
def voice_cdr_export():
    """话单明细（CDR，实时从 Infinity 拉取）：GET /api/voice/cdr
    Params: date_from/date_to (YYYY-MM-DD, default today), ext (分机过滤),
    country (mx/co/pe — 按国家选真实 Infinity 配置，缺省自动挑第一个真实配置),
    page/per_page (JSON 分页), export=1 → 与 Infinity 后台话单同格式 CSV.
    公开只读（无需登录）——仍要求已配置 Infinity 语音 API 才返回数据."""
    cfg, err_resp, err_code = _voice_cdr_require_infinity(request.args.get('country'))
    if err_resp is not None:
        return err_resp, err_code
    # Default to the Venezuela-calendar TODAY (UTC-4) so the page opens on the
    # current day like the Infinity backend; the caller can widen the range.
    _ve_today = (datetime.utcnow() - timedelta(hours=4)).strftime('%Y-%m-%d')
    date_from = (request.args.get('date_from') or '').strip() or _ve_today
    date_to = (request.args.get('date_to') or '').strip() or _ve_today
    try:
        _from_k, _to_k = voice_filter_bounds(date_from, date_to)
    except ValueError:
        return jsonify({'error': 'Formato de fecha/hora invalido (YYYY-MM-DD [HH:MM:SS])'}), 400
    ext = (request.args.get('ext') or '').strip()
    dest = (request.args.get('dest') or '').strip()
    answered = (request.args.get('answered') or '').strip()  # si/no/'' = all
    direccion_filter = (request.args.get('direccion') or '').strip()  # 1/2/'' = all
    metodo_filter = (request.args.get('metodo') or '').strip()  # 1..6/'' = all
    w_start, w_end = _voice_cdr_window(date_from, date_to)
    force_refresh = request.args.get('refresh') in ('1', 'true', 'yes')
    bills, err, cdr_meta = _infinity_walk_records(cfg, w_start, w_end, extnumber=ext,
                                                  force_refresh=force_refresh)
    if err:
        return jsonify({'error': err}), 502
    rows = []
    for b in bills:
        b = b or {}
        # Convert Infinity server-local times to Venezuela local, and keep
        # only records whose Venezuela timestamp falls in the requested range
        # (the server window was converted from VE so it covers the same span).
        ve_inicio = _voice_ts_to_ve(b.get('starttime'))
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
        return _voice_cdr_csv('cdr_voice_%s_%s.csv' % (date_from, date_to), headers, out,
                              {'truncated': cdr_meta.get('truncated', False),
                               'total': cdr_meta.get('total', 0),
                               'fetched': cdr_meta.get('fetched', len(out))})
    per_page = min(max(request.args.get('per_page', 50, type=int) or 50, 1), 500)
    page = max(request.args.get('page', 1, type=int) or 1, 1)
    start_i = (page - 1) * per_page
    return jsonify({
        'provider': 'infin8linx', 'date_from': date_from, 'date_to': date_to,
        'country': cfg.get('country') or '',
        'countries': voice_cdr_countries(),
        'total': len(rows), 'page': page, 'per_page': per_page,
        'records': rows[start_i:start_i + per_page],
        # 截断提示：运营商总记录数 / 实际拉取数（翻页时可能超过 5 万条上限）
        'provider_total': cdr_meta.get('total', 0),
        'fetched': cdr_meta.get('fetched', len(rows)),
        'truncated': cdr_meta.get('truncated', False),
    })


@app.route('/api/voice/extension-stats', methods=['GET'])
def voice_extension_stats():
    """分机话务统计（按 日期+分机 分组，实时从 Infinity 拉取）：
    GET /api/voice/extension-stats
    Params: date_from/date_to (YYYY-MM-DD, default today), ext 过滤,
    country (mx/co/pe — 按国家选真实 Infinity 配置，缺省自动挑第一个真实配置),
    export=1 → 与 Infinity 后台分机统计同格式 CSV.
    公开只读（无需登录）——仍要求已配置 Infinity 语音 API 才返回数据."""
    cfg, err_resp, err_code = _voice_cdr_require_infinity(request.args.get('country'))
    if err_resp is not None:
        return err_resp, err_code
    # Same "last 7 days by default" behaviour as the CDR table so the stats
    # page shows the most recent activity instead of an empty today.
    _ve_today = (datetime.utcnow() - timedelta(hours=4)).strftime('%Y-%m-%d')
    date_from = (request.args.get('date_from') or '').strip() or (
        datetime.utcnow() - timedelta(hours=4, days=6)).strftime('%Y-%m-%d')
    date_to = (request.args.get('date_to') or '').strip() or _ve_today
    try:
        _from_k, _to_k = voice_filter_bounds(date_from, date_to)
    except ValueError:
        return jsonify({'error': 'Formato de fecha/hora invalido (YYYY-MM-DD [HH:MM:SS])'}), 400
    ext = (request.args.get('ext') or '').strip()
    w_start, w_end = _voice_cdr_window(date_from, date_to)
    force_refresh = request.args.get('refresh') in ('1', 'true', 'yes')
    bills, err, cdr_meta = _infinity_walk_records(cfg, w_start, w_end, extnumber=ext,
                                                  force_refresh=force_refresh)
    if err:
        return jsonify({'error': err}), 502
    from collections import defaultdict
    agg = defaultdict(lambda: {'total': 0, 'contestadas': 0, 'seg': 0})
    for b in bills:
        b = b or {}
        ve_start = _voice_ts_to_ve(b.get('starttime'))
        # Keep only records whose Venezuela timestamp is inside the range.
        if not (_from_k <= ve_start[:19] <= _to_k):
            continue
        key = (ve_start[:10] or date_from, str(b.get('extnumber') or ''))
        agg[key]['total'] += 1
        if str(b.get('answertime') or '').strip():
            agg[key]['contestadas'] += 1
        agg[key]['seg'] += int(b.get('billsec') or 0)
    rows = [{
        'fecha': k[0], 'extension': k[1],
        'total': v['total'], 'contestadas': v['contestadas'],
        'no_contestadas': v['total'] - v['contestadas'],
        'tasa': round(v['contestadas'] * 100.0 / v['total'], 2) if v['total'] else 0,
        'duracion_total_seg': v['seg'],
    } for k, v in sorted(agg.items())]
    if request.args.get('export') in ('1', 'true', 'True'):
        headers = ['日期', '分机号码', '总呼叫次数', '接通次数', '未接通次数',
                   '接通率', '总通话时长(秒)']
        out = [[r['fecha'], r['extension'], r['total'], r['contestadas'],
                r['no_contestadas'], '%.2f%%' % r['tasa'], r['duracion_total_seg']]
               for r in rows]
        return _voice_cdr_csv('estadisticas_extensiones_%s_%s.csv' % (date_from, date_to),
                              headers, out, cdr_meta)
    return jsonify({'provider': 'infin8linx', 'date_from': date_from, 'date_to': date_to,
                    'country': cfg.get('country') or '',
                    'countries': voice_cdr_countries(),
                    'total': len(rows), 'rows': rows,
                    'provider_total': cdr_meta.get('total', 0),
                    'fetched': cdr_meta.get('fetched', len(rows)),
                    'truncated': cdr_meta.get('truncated', False)})


@app.route('/api/voice/extension-summary', methods=['GET'])
def voice_extension_summary():
    """话单分机汇总（Extensiones · 复现 Infinity 分机管理表）：GET /api/voice/extension-summary
    Params: country (mx/co/pe), date_from/date_to (YYYY-MM-DD, default last 7 VE days),
    ext filter. 公开只读（无需登录）——仍要求已配置 Infinity 语音 API.
    从 CDR 实时聚合每个分机（号码维度）：total/contestadas/no_contestadas/tasa/
    duracion_total_seg, today_total/today_contestadas (今日=VE 日历日),
    last_active (VE 本地最近一次通话时间), recorded_count (有录音文件的话单数).
    这与 Infinity 后台的"注册状态/分机密码/注册节点"不同——那些是本机私有
    状态无法经 API 获取，这里用"话单活跃度"近似（今日/近7天有呼叫=活跃）。"""
    cfg, err_resp, err_code = _voice_cdr_require_infinity(request.args.get('country'))
    if err_resp is not None:
        return err_resp, err_code
    _ve_today = (datetime.utcnow() - timedelta(hours=4)).strftime('%Y-%m-%d')
    date_from = (request.args.get('date_from') or '').strip() or (
        datetime.utcnow() - timedelta(hours=4, days=6)).strftime('%Y-%m-%d')
    date_to = (request.args.get('date_to') or '').strip() or _ve_today
    try:
        _from_k, _to_k = voice_filter_bounds(date_from, date_to)
    except ValueError:
        return jsonify({'error': 'Formato de fecha/hora invalido (YYYY-MM-DD [HH:MM:SS])'}), 400
    ext = (request.args.get('ext') or '').strip()
    w_start, w_end = _voice_cdr_window(date_from, date_to)
    force_refresh = request.args.get('refresh') in ('1', 'true', 'yes')
    bills, err, cdr_meta = _infinity_walk_records(cfg, w_start, w_end, extnumber=ext,
                                                  force_refresh=force_refresh)
    if err:
        return jsonify({'error': err}), 502
    from collections import defaultdict
    agg = defaultdict(lambda: {
        'total': 0, 'contestadas': 0, 'seg': 0, 'recorded': 0,
        'today_total': 0, 'today_answered': 0, 'last_active': '',
    })
    for b in bills:
        b = b or {}
        ve_start = _voice_ts_to_ve(b.get('starttime'))
        if not (_from_k <= ve_start[:19] <= _to_k):
            continue
        extnum = str(b.get('extnumber') or '')
        if not extnum:
            continue
        a = agg[extnum]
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
        'extension': k,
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
    return jsonify({'provider': 'infin8linx', 'date_from': date_from, 'date_to': date_to,
                    'country': cfg.get('country') or '',
                    'countries': voice_cdr_countries(),
                    've_today': _ve_today,
                    'total': len(rows), 'rows': rows,
                    'provider_total': cdr_meta.get('total', 0),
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


def voice_place_call(phone, script, config=None, contact_name='', forced_ext='', customuuid=''):
    """Place an outbound voice call that plays TTS script.

    Returns dict: {ok, call_sid, status, error_msg, price, duration, extnumber, customuuid}
    Provider 'simulation' does not hit any external API.
    forced_ext: si se indica (extension fija del agente/usuario que llama),
    infin8linx la utilizara en lugar de elegir una al azar del pool.
    customuuid: identificador propio que se envia a Infinity y regresa en el
    CDR/callback, permitiendo asociar la llamada con el registro local.
    """
    if config is None:
        config = get_voice_config()
    provider = (config or {}).get('provider', 'simulation') or 'simulation'
    normalized = normalize_phone(phone)
    forced_ext = (forced_ext or '').strip()
    if not customuuid:
        customuuid = 'VC' + uuid.uuid4().hex[:24]
    result = {
        'ok': False, 'call_sid': '', 'status': 'failed',
        'error_msg': '', 'price': 0.0, 'duration': 0, 'extnumber': forced_ext,
        'customuuid': customuuid,
    }

    if provider in ('', 'simulation', 'simulacion', 'none'):
        # Simulation: pseudo-random deterministic outcome so demos are reproducible
        digest = hashlib.sha256((normalized + script).encode()).hexdigest()
        bucket = int(digest[:6], 16) % 100
        if bucket < 10:
            result.update(status='no-answer', error_msg='Sin respuesta (simulacion)')
        elif bucket < 15:
            result.update(status='busy', error_msg='Ocupado (simulacion)')
        elif bucket < 20:
            result.update(status='failed', error_msg='Error de red (simulacion)')
        else:
            dur = 15 + (int(digest[6:10], 16) % 90)
            result.update(ok=True, call_sid='SIM' + digest[:14].upper(),
                          status='completed', duration=dur)
        return result

    if provider == 'twilio':
        try:
            from twilio.rest import Client
            from twilio.base.exceptions import TwilioRestException
            client = Client(config['account_sid'], config['auth_token'])
            twiml = _twilio_tts_xml(script)
            call = client.calls.create(
                to=normalized,
                from_=config['from_number'],
                twiml=twiml,
                status_callback_method='GET',
            )
            sid = getattr(call, 'sid', '') or ''
            status = (getattr(call, 'status', '') or 'initiated').lower()
            mapped = {
                'queued': 'initiated', 'initiated': 'initiated', 'ringing': 'ringing',
                'in-progress': 'answered', 'answered': 'answered',
                'completed': 'completed', 'busy': 'busy', 'failed': 'failed',
                'no-answer': 'no-answer', 'canceled': 'canceled',
            }.get(status, 'initiated')
            result.update(ok=mapped in ('initiated', 'ringing', 'answered', 'completed'),
                          call_sid=sid, status=mapped)
            if not result['ok']:
                result['error_msg'] = 'Estado Twilio: ' + status
            return result
        except ImportError:
            result['error_msg'] = 'Paquete twilio no instalado en el servidor'
            return result
        except Exception as e:
            # TwilioRestException has .msg / .code
            msg = getattr(e, 'msg', None) or str(e)
            result['error_msg'] = msg[:500]
            return result

    if provider == 'custom':
        # Generic JSON voice gateway. POST {to, from, text, callback}.
        try:
            payload = {
                'to': normalized,
                'from': config['from_number'],
                'text': script,
                'account_sid': config['account_sid'],
            }
            headers = {
                'Authorization': 'Bearer ' + config['auth_token'],
                'Content-Type': 'application/json',
            }
            url = config['api_domain'].rstrip('/') + '/call'
            resp = http_requests.post(url, json=payload, headers=headers, timeout=20)
            data = resp.json() if resp.content else {}
            if resp.status_code < 300 and str(data.get('code', 0)) in ('0', '200'):
                result.update(ok=True, call_sid=str(data.get('call_id') or data.get('sid') or ''),
                              status='initiated')
            else:
                result['error_msg'] = str(data.get('message') or data.get('msg') or ('HTTP ' + str(resp.status_code)))[:500]
            return result
        except Exception as e:
            result['error_msg'] = str(e)[:500]
            return result

    if provider == 'infin8linx':
        # infin8linx click-to-call: rings a SIP extension first, then connects
        # to destnumber. There is no TTS broadcast in this API; the agent on the
        # extension reads the script. If the calling user has a fixed extension
        # assigned (forced_ext), use it; otherwise pick randomly from the pool.
        ok, ref, err, used_ext = infin8linx_make_call(
            normalized, config, forced_ext=forced_ext, customuuid=customuuid)
        if ok:
            result.update(ok=True, call_sid=ref, status='initiated',
                          extnumber=used_ext)
        else:
            result['error_msg'] = err or 'Error al iniciar la llamada'
            result['extnumber'] = used_ext
        return result

    result['error_msg'] = 'Proveedor de voz no soportado: ' + provider
    return result


def voice_query_status(call_sid, config=None):
    """Query a call's live status from the provider. Returns dict or None."""
    if not call_sid or call_sid.startswith('SIM'):
        return None
    if config is None:
        config = get_voice_config()
    provider = (config or {}).get('provider', '')
    if provider == 'twilio':
        try:
            from twilio.rest import Client
            client = Client(config['account_sid'], config['auth_token'])
            call = client.calls(call_sid).fetch()
            status = (getattr(call, 'status', '') or '').lower()
            mapped = {
                'queued': 'initiated', 'initiated': 'initiated', 'ringing': 'ringing',
                'in-progress': 'answered', 'answered': 'answered',
                'completed': 'completed', 'busy': 'busy', 'failed': 'failed',
                'no-answer': 'no-answer', 'canceled': 'canceled',
            }.get(status, status)
            duration = 0
            try:
                duration = int(getattr(call, 'duration', 0) or 0)
            except Exception:
                duration = 0
            price = 0.0
            try:
                price = float(getattr(call, 'price', 0) or 0)
            except Exception:
                price = 0.0
            return {'status': mapped, 'duration': duration, 'price': abs(price)}
        except Exception:
            return None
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

@app.route('/api/voice/call', methods=['POST'])
@login_required
def voice_place_call_route():
    """Place one or more outbound voice calls with a TTS script."""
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

    # Resolve the voice config for the team admin's country. The country of a
    # call ALWAYS follows the team admin (administrador de equipo) that manages
    # the account; the system admin has no team and uses the global config.
    caller_country = get_user_api_country(g.user) if hasattr(g, 'user') else ''
    # Las cuentas no-admin deben seguir el pais de su Administrador de Equipo.
    # Si el equipo no tiene pais, o ese pais no tiene fila de voz configurada,
    # no se cae en fallback ni en la config global: se rechaza con 404.
    if g.user.get('role') != 'admin':
        if not caller_country:
            return jsonify({
                'error': 'Este equipo no tiene un pais asignado. El Administrador del Sistema debe definir el pais del Administrador de Equipo (Mexico/Colombia/Peru).'
            }), 404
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
    simulated = not is_voice_configured(caller_country)
    provider = (cfg or {}).get('provider', 'simulation')
    # Extension fija del agente que realiza la llamada.
    caller_ext = (g.user.get('extnumber') or '').strip() if hasattr(g, 'user') else ''
    # Con infin8linx (click-to-call real) cada agente DEBE tener su propia
    # extension fija asignada. Quien no la tiene no puede llamar.
    if not simulated and provider == 'infin8linx' and not caller_ext:
        return jsonify({'error': 'No tienes una extension/telefono fijo asignado. Contacta a un administrador para asignar tu extension antes de realizar llamadas.'}), 403
    db = get_db()
    contact_cache = build_contact_template_cache(db, phones)
    results = []
    errors = []
    for raw in phones:
        phone = normalize_phone(raw)
        name = contact_names.get(raw, '') or contact_names.get(phone, '')
        text = apply_template_vars(script, raw, contact_names, contact_cache)
        res = voice_place_call(phone, text, config=cfg, contact_name=name, forced_ext=caller_ext)
        status = res['status']
        db.execute(
            "INSERT INTO voice_records (phone, contact_name, script, status, call_sid, provider, extnumber, country, customuuid, duration, price, error_msg, initiated_at, finished_at, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), CASE WHEN ? IN ('completed','failed','no-answer','busy','canceled') THEN datetime('now') ELSE NULL END, ?)",
            (phone, name, text, status, res['call_sid'],
             (cfg or {}).get('provider', 'simulation'),
             res.get('extnumber', ''),
             caller_country or ((cfg or {}).get('country') or ''),
             res.get('customuuid', ''),
             res['duration'], res['price'], res['error_msg'],
             status, g.user['id'])
        )
        # Commit each call immediately: a fast Infinity CDR callback may arrive
        # before the whole batch finishes, and a late commit would drop it.
        db.commit()
        results.append({'phone': phone, 'status': status, 'call_sid': res['call_sid'],
                        'extnumber': res.get('extnumber', ''),
                        'customuuid': res.get('customuuid', ''),
                        'error': res['error_msg'], 'simulated': simulated})
        if status in ('failed', 'no-answer', 'busy'):
            errors.append(phone + ': ' + (res['error_msg'] or VOICE_STATUS_LABELS.get(status, status)))
    db.commit()
    log_send('voice_call', json.dumps({'count': len(results), 'user': g.user['username'],
                     'simulated': simulated, 'errors': errors[:5]}),
         'success' if not errors else ('partial' if results else 'error'))
    ok = sum(1 for r in results if r['status'] in ('completed', 'initiated', 'ringing', 'answered'))
    msg = f'{ok} llamada(s) iniciada(s)'
    if errors:
        msg += f', {len(errors)} fallida(s)'
    if simulated:
        msg += ' (modo simulacion - API de voz no configurada)'
    return jsonify({'message': msg, 'results': results, 'errors': errors[:10], 'simulated': simulated})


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
    vcfg = resolve_voice_config(caller_country)
    provider = (vcfg or {}).get('provider', 'simulation')
    caller_ext = (g.user.get('extnumber') or '').strip() if hasattr(g, 'user') else ''
    configured = is_voice_configured(caller_country)
    # Con infin8linx, el agente debe tener extension fija propia para llamar.
    can_call = True if not configured or provider != 'infin8linx' else bool(caller_ext)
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


# ---------------------------------------------------------------------------
# Web phone (SIP.js / Telefono Web) call records + statistics
# ---------------------------------------------------------------------------
# The in-page softphone (static/phone iframe) reports call lifecycle events to
# the SPA; the SPA posts them here so each web call is recorded and metered.
# Call records use the same role scope as SMS/voice.

WEBPHONE_OUTCOMES = {
    'answered', 'terminated', 'failed', 'rejected',
    'no-answer', 'busy', 'canceled', 'unknown',
}


def _sync_webphone_daily(user_id, stat_date):
    """Recompute + upsert the daily aggregate row for (account, date).

    Keeps webphone_daily_stats consistent with webphone_records so each account
    has exactly one row per day. Works on both SQLite and PostgreSQL.
    """
    db = get_db()
    agg = db.execute(
        "SELECT COUNT(*) AS total, "
        "COALESCE(SUM(CASE WHEN outcome='answered' THEN 1 ELSE 0 END),0) AS answered, "
        "COALESCE(SUM(CASE WHEN outcome='terminated' THEN 1 ELSE 0 END),0) AS terminated, "
        "COALESCE(SUM(CASE WHEN outcome IN ('failed','rejected','no-answer','busy','canceled') "
        "                 THEN 1 ELSE 0 END),0) AS failed, "
        "COALESCE(SUM(CASE WHEN outcome='answered' THEN duration ELSE 0 END),0) AS dur "
        "FROM webphone_records WHERE created_by=? AND "
        f"{tz_date_expr('initiated_at', -4)}=?",
        (user_id, stat_date)).fetchone()
    # Billing: only answered calls are charged, per caller country price/minute,
    # each answered call rounded up to its own minute so short calls still bill 1min.
    ans_dur = 0
    day_cost = 0.0
    uprice = get_webphone_unit_price_for(user_id, db=db)
    try:
        rows = db.execute(
            f"SELECT outcome, duration FROM webphone_records "
            f"WHERE created_by=? AND {tz_date_expr('initiated_at', -4)}=?",
            (user_id, stat_date)).fetchall()
        for r in rows:
            if r['outcome'] == 'answered':
                d = max(0, int(r['duration'] or 0))
                ans_dur += d
                day_cost += webphone_call_cost(uprice, d)
    except Exception:
        pass
    total = int(agg['total'] or 0)
    answered = int(agg['answered'] or 0)
    terminated = int(agg['terminated'] or 0)
    failed = int(agg['failed'] or 0)
    dur = int(agg['dur'] or 0)
    pg = (db.db_type == 'postgres')
    if pg:
        db.execute(
            "INSERT INTO webphone_daily_stats (user_id, stat_date, total_calls, answered, "
            "terminated, failed, total_duration, answered_duration, cost, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NOW()) "
            "ON CONFLICT (user_id, stat_date) DO UPDATE SET "
            "total_calls=EXCLUDED.total_calls, answered=EXCLUDED.answered, "
            "terminated=EXCLUDED.terminated, failed=EXCLUDED.failed, "
            "total_duration=EXCLUDED.total_duration, "
            "answered_duration=EXCLUDED.answered_duration, cost=EXCLUDED.cost, updated_at=NOW()",
            (user_id, stat_date, total, answered, terminated, failed, dur, ans_dur, day_cost))
    else:
        db.execute("""
            INSERT INTO webphone_daily_stats (user_id, stat_date, total_calls, answered,
              terminated, failed, total_duration, answered_duration, cost, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT (user_id, stat_date) DO UPDATE SET
              total_calls=excluded.total_calls, answered=excluded.answered,
              terminated=excluded.terminated, failed=excluded.failed,
              total_duration=excluded.total_duration,
              answered_duration=excluded.answered_duration, cost=excluded.cost,
              updated_at=datetime('now')""",
            (user_id, stat_date, total, answered, terminated, failed, dur, ans_dur, day_cost))
    db.commit()
    return stat_date


@app.route('/api/webphone/records', methods=['POST'])
@login_required
def webphone_record_create():
    """Persist a web-phone call event.

    A call is created once with a client-generated ``call_token``; subsequent
    events with the same token update the same row (answer -> finished). Body:
    {call_token, phone, contact_id, extnumber, outcome, duration, reason,
     initiated_at, finished_at}. Returns the saved row.
    """
    data = json_body()
    token = (data.get('call_token') or '').strip()[:40]
    phone = (data.get('phone') or '').strip()[:50]
    extnumber = (data.get('extnumber') or '').strip()[:100]
    outcome = (data.get('outcome') or 'unknown').strip()
    if outcome not in WEBPHONE_OUTCOMES:
        outcome = 'unknown'
    reason = (data.get('reason') or '').strip()[:255]
    try:
        duration = max(0, int(data.get('duration') or 0))
    except (TypeError, ValueError):
        duration = 0
    contact_id = data.get('contact_id') or None
    contact_name = (data.get('contact_name') or '').strip()[:255]
    now_ts = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
    initiated_at = data.get('initiated_at') or now_ts
    finished_at = data.get('finished_at') or (now_ts if outcome in ('answered', 'failed', 'rejected', 'no-answer', 'busy', 'canceled') else None)

    db = get_db()
    uid = g.user['id']
    uprice = get_webphone_unit_price_for(uid, db=db)
    call_price = uprice
    call_cost = webphone_call_cost(uprice, duration) if outcome == 'answered' else 0.0
    existing = None
    if token:
        existing = db.execute(
            "SELECT * FROM webphone_records WHERE call_token=? AND created_by=? LIMIT 1",
            (token, uid)).fetchone()

    if existing:
        # Merge: never downgrade an answered outcome, keep the earliest
        # initiated_at, take the larger duration.
        old = existing
        new_outcome = old['outcome']
        if outcome == 'answered' or (new_outcome != 'answered' and outcome != 'unknown'):
            new_outcome = outcome
        new_duration = max(int(old['duration'] or 0), duration)
        new_initiated = old['initiated_at'] or initiated_at
        new_finished = finished_at or old['finished_at']
        new_cost = webphone_call_cost(uprice, new_duration) if new_outcome == 'answered' else (old['cost'] or 0.0)
        db.execute(
            "UPDATE webphone_records SET phone=?, extnumber=?, outcome=?, duration=?, "
            "price=?, cost=?, reason=?, contact_id=COALESCE(?, contact_id), contact_name=?, "
            "initiated_at=?, finished_at=? WHERE id=?",
            (phone or old['phone'], extnumber or old['extnumber'], new_outcome,
             new_duration, uprice, new_cost, reason or old['reason'], contact_id,
             contact_name or old['contact_name'], new_initiated, new_finished,
             old['id']))
        db.commit()
        row = db.execute("SELECT * FROM webphone_records WHERE id=?", (old['id'],)).fetchone()
    else:
        if not token:
            token = 'WP' + uuid.uuid4().hex[:16]
        cur = db.execute(
            "INSERT INTO webphone_records (call_token, phone, contact_id, contact_name, "
            "extnumber, outcome, duration, price, cost, reason, initiated_at, finished_at, created_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (token, phone, contact_id, contact_name, extnumber, outcome, duration,
             call_price, call_cost, reason, initiated_at, finished_at, uid))
        db.commit()
        row = db.execute("SELECT * FROM webphone_records WHERE id=?", (cur.lastrowid,)).fetchone()
    # Correlate any Asterisk server-side recording (phone-<ext>-<ts>.wav) for
    # this call and store just the file name (a small basename) on the row so
    # the records list can later hand out an authenticated stream URL.
    try:
        disk = webphone_resolve_record_file(row['extnumber'], row['initiated_at'])
        if disk:
            fname = os.path.basename(disk)
            cur2 = db.execute("UPDATE webphone_records SET record_file=? WHERE id=?",
                              (fname, row['id']))
            db.commit()
            row = db.execute("SELECT * FROM webphone_records WHERE id=?", (row['id'],)).fetchone()
        elif row['record_file']:
            cur2 = db.execute("UPDATE webphone_records SET record_file='' WHERE id=?", (row['id'],))
            db.commit()
            row = db.execute("SELECT * FROM webphone_records WHERE id=?", (row['id'],)).fetchone()
    except Exception:
        pass
    # Keep the per-account per-day aggregate in sync.
    # NB: initiated_at is a datetime when read back from PostgreSQL (not a str as
    # in SQLite), so normalise to 'YYYY-MM-DD' before slicing. Bucket by the
    # Venezuela local day (UTC-4) so daily aggregates match the panel.
    raws = row['initiated_at'] or now_ts
    if hasattr(raws, 'strftime'):
        init_dt = raws if raws.tzinfo is None else raws.replace(tzinfo=None)
    else:
        init_dt = datetime.strptime(str(raws)[:19], '%Y-%m-%d %H:%M:%S')
    day = (init_dt - timedelta(hours=4)).strftime('%Y-%m-%d')
    try:
        _sync_webphone_daily(uid, day)
    except Exception:
        pass
    return jsonify({'record': dict(row)})


@app.route('/api/webphone/records', methods=['GET'])
@login_required
def webphone_records_list():
    """List web-phone call records with role-based scope and filters."""
    db = get_db()
    page = request.args.get('page', 1, type=int)
    per_page = min(request.args.get('per_page', 20, type=int), 500)
    outcome = request.args.get('outcome', '').strip()
    search = request.args.get('search', '').strip()
    date_from, date_to = date_range_params()
    scope_mode = request.args.get('scope', 'auto').strip()
    offset = (page - 1) * per_page

    where = ['1=1']
    params = []
    sw, sp = _scope_where('r', g.user['id'], g.user['role'], scope_mode)
    where.append(sw)
    params.extend(sp)
    if outcome:
        where.append('r.outcome = ?')
        params.append(outcome)
    if search:
        where.append('(r.phone LIKE ? OR r.contact_name LIKE ? OR r.extnumber LIKE ?)')
        like = f'%{search}%'
        params.extend([like, like, like])
    if date_from:
        where.append(f"{tz_date_expr('r.initiated_at', -4)} >= date(?)")
        params.append(date_from)
    if date_to:
        where.append(f"{tz_date_expr('r.initiated_at', -4)} <= date(?)")
        params.append(date_to)
    where_sql = ' AND '.join(where)

    total = db.execute(
        f"SELECT COUNT(*) AS c FROM webphone_records r WHERE {where_sql}", params
    ).fetchone()['c']
    rows = db.execute(
        f"SELECT r.*, u.username AS sender_username, u.full_name AS sender_full_name "
        f"FROM webphone_records r LEFT JOIN users u ON u.id=r.created_by "
        f"WHERE {where_sql} ORDER BY r.id DESC LIMIT ? OFFSET ?",
        params + [per_page, offset]).fetchall()
    items = [_row_with_dates(dict(r), ('initiated_at', 'finished_at', 'created_at'))
             for r in rows]
    return jsonify({'records': items, 'total': total, 'page': page, 'per_page': per_page})


@app.route('/api/webphone/recording', methods=['GET'])
@login_required
def webphone_recording():
    """Stream a web-phone call recording (Asterisk MixMonitor, shared volume).
    The row is resolved by record id and the caller must be allowed to see it
    via the same role scope as the records list."""
    rid = request.args.get('id', type=int)
    if not rid:
        return jsonify({'error': 'Falta el id del registro'}), 400
    db = get_db()
    sw, sp = _scope_where('r', g.user['id'], g.user['role'], 'auto')
    row = db.execute(
        f"SELECT r.* FROM webphone_records r WHERE r.id=? AND {sw}", [rid] + list(sp)
    ).fetchone()
    if not row:
        return jsonify({'error': 'Registro no encontrado'}), 404
    fname = (row['record_file'] if 'record_file' in row.keys() else '') or ''
    if not fname:
        return jsonify({'error': 'Sin grabacion para esta llamada'}), 404
    if os.path.basename(fname) != fname:
        return jsonify({'error': 'Nombre de grabacion invalido'}), 400
    path = os.path.join(_webphone_record_dir(), fname)
    if not os.path.isfile(path):
        return jsonify({'error': 'No existe el archivo de grabacion'}), 404
    return send_file(path, mimetype='audio/wav', as_attachment=False,
                     download_name=fname, conditional=True)


@app.route('/api/webphone/statistics', methods=['GET'])
@login_required
@stats_cache_namespace('webphone_stats')
def webphone_statistics():
    """Aggregate web-phone call stats within the caller's role scope."""
    db = get_db()
    scope_mode = request.args.get('scope', 'auto').strip()
    sw, sp = _scope_where('r', g.user['id'], g.user['role'], scope_mode)
    where_sql = '1=1 AND ' + sw
    scope_params = list(sp)

    total = db.execute(
        f"SELECT COUNT(*) AS c FROM webphone_records r WHERE {where_sql}", scope_params
    ).fetchone()['c']
    answered = db.execute(
        f"SELECT COUNT(*) AS c FROM webphone_records r WHERE {where_sql} "
        "AND r.outcome='answered'", scope_params).fetchone()['c']
    failed = db.execute(
        f"SELECT COUNT(*) AS c FROM webphone_records r WHERE {where_sql} "
        "AND r.outcome IN ('failed','rejected','no-answer','busy','canceled')",
        scope_params).fetchone()['c']
    terminated = db.execute(
        f"SELECT COUNT(*) AS c FROM webphone_records r WHERE {where_sql} "
        "AND r.outcome='terminated'", scope_params).fetchone()['c']
    total_duration = db.execute(
        f"SELECT COALESCE(SUM(duration),0) AS s FROM webphone_records r "
        f"WHERE {where_sql} AND r.outcome='answered'", scope_params).fetchone()['s'] or 0

    today = (datetime.utcnow() - timedelta(hours=4)).strftime('%Y-%m-%d')
    _wp_day_expr = tz_date_expr('r.initiated_at', -4)
    today_calls = db.execute(
        f"SELECT COUNT(*) AS c FROM webphone_records r WHERE {where_sql} "
        f"AND {_wp_day_expr}=?", scope_params + [today]).fetchone()['c']

    # Per-account aggregate rows (one row per account) — admin-oriented Datos por Cuenta.
    date_from, date_to = date_range_params()
    day_where = ["1=1"]
    day_params = []
    if date_from:
        day_where.append(f"{_wp_day_expr} >= date(?)")
        day_params.append(date_from)
    if date_to:
        day_where.append(f"{_wp_day_expr} <= date(?)")
        day_params.append(date_to)
    inner_sql = (f"SELECT r.created_by AS user_id, u.id AS uid, u.username, u.full_name, "
                 f"u.role AS role, "
                 f"COALESCE(rp.label, u.role) AS role_label, "
                 f"COUNT(*) AS total_calls, "
                 f"COALESCE(SUM(CASE WHEN r.outcome='answered' THEN 1 ELSE 0 END),0) AS answered, "
                 f"COALESCE(SUM(CASE WHEN r.outcome='terminated' THEN 1 ELSE 0 END),0) AS terminated, "
                 f"COALESCE(SUM(CASE WHEN r.outcome IN ('failed','rejected','no-answer','busy','canceled') "
                 f"THEN 1 ELSE 0 END),0) AS failed, "
                 f"COALESCE(SUM(CASE WHEN r.outcome='answered' THEN r.duration ELSE 0 END),0) AS total_duration, "
                 f"COALESCE(SUM(r.cost),0) AS cost, "
                 f"MAX(CASE WHEN r.outcome='answered' THEN COALESCE(r.price, 0.0) ELSE 0.0 END) AS unit_price, "
                 f"MAX(r.initiated_at) AS last_active_at "
                 f"FROM webphone_records r LEFT JOIN users u ON u.id=r.created_by "
                 f"LEFT JOIN role_permissions rp ON rp.role=u.role "
                 f"WHERE {where_sql} AND ({(' AND '.join(day_where))}) "
                 f"GROUP BY r.created_by, u.id, u.username, u.full_name, u.role, rp.label")
    full_params = list(scope_params) + day_params
    # filter date inside the grouped query (on the underlying r rows)
    account_total_sql = f"SELECT COUNT(*) AS c FROM ({inner_sql}) d"
    account_total = db.execute(account_total_sql, full_params).fetchone()['c']

    page = request.args.get('page', 1, type=int)
    per_page = min(request.args.get('per_page', 25, type=int), 200)
    offset = (page - 1) * per_page
    rows_sql = (f"SELECT * FROM ({inner_sql}) d "
                f"ORDER BY d.total_calls DESC, d.user_id ASC LIMIT ? OFFSET ?")
    rows = db.execute(rows_sql, full_params + [per_page, offset]).fetchall()
    total_cost = db.execute(
        f"SELECT COALESCE(SUM(cost),0) AS s FROM webphone_records r WHERE {where_sql}",
        scope_params).fetchone()['s'] or 0

    items = []
    for row in rows:
        it = dict(row)
        it['answer_rate'] = round((it['answered'] / it['total_calls'] * 100)
                                  if it['total_calls'] else 0, 1)
        try:
            it['cost'] = round(float(it['cost'] or 0), 6)
        except (TypeError, ValueError):
            it['cost'] = 0
        try:
            it['unit_price'] = round(float(it['unit_price'] or 0), 6)
        except (TypeError, ValueError):
            it['unit_price'] = 0
        items.append(it)

    last7 = []
    _base_ve = datetime.utcnow() - timedelta(hours=4)
    for i in range(6, -1, -1):
        day = (_base_ve - timedelta(days=i)).strftime('%Y-%m-%d')
        c = db.execute(
            f"SELECT COUNT(*) AS c FROM webphone_records r WHERE {where_sql} "
            f"AND {tz_date_expr('r.initiated_at', -4)}=?", scope_params + [day]).fetchone()['c']
        last7.append({'date': day, 'count': c})

    answer_rate = (answered / total * 100) if total else 0
    avg_duration = (total_duration / answered) if answered else 0
    return {
        'today_calls': today_calls, 'total': total, 'answered': answered,
        'failed': failed, 'terminated': terminated,
        'pending_outcome': max(0, total - answered - failed - terminated),
        'total_duration': int(total_duration),
        'avg_duration': round(avg_duration, 1),
        'answer_rate': round(answer_rate, 1),
        'total_cost': round(float(total_cost), 6),
        'last_7_days': last7,
        'account_rows': items, 'account_total': account_total,
        'page': page, 'per_page': per_page,
    }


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
    vcs = db.execute("SELECT country, provider, api_domain FROM voice_configs ORDER BY id").fetchall()
    countries = []
    for vc in vcs:
        d = dict(vc) if not isinstance(vc, tuple) else {'country': vc[0], 'provider': vc[1], 'api_domain': vc[2]}
        cc = (d.get('country') or '').strip()
        b = cc_agg.get(cc, {'country': cc, 'total': 0, 'completed': 0, 'stuck': 0})
        countries.append({
            'country': cc,
            'configured': bool((d.get('provider') or '').strip().lower() == 'infin8linx'
                               and (d.get('api_domain') or '')),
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
    # Only Infinity is exposed; when all three credentials are present treat the
    # row as a live Infinity config, otherwise fall back to simulation (like the
    # SMS "no credentials -> simulation" behavior).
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
        'configured': bool(api_domain.strip() and voice_appid.strip() and voice_accesskey.strip()),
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
# Carrier SIP IP trunks (online-managed, rendered to Asterisk dynamic files)
# ---------------------------------------------------------------------------

# Shared volume mounted in BOTH the app container and the asterisk container.
# The app writes generated pjsip/dialplan fragments here; the asterisk
# entrypoint watches the files and runs `pjsip reload` when they change.
SIP_TRUNK_CONFIG_DIR = os.environ.get('SIP_TRUNK_CONFIG_DIR', '/var/lib/sip-trunks')
SIP_TRUNK_PJSIP_FILE = os.path.join(SIP_TRUNK_CONFIG_DIR, 'pjsip-trunks.conf')
SIP_TRUNK_DIAL_FILE = os.path.join(SIP_TRUNK_CONFIG_DIR, 'dial-trunks.conf')
# Inbound CLIENT trunks (we resell/terminate lines to external systems).
SIP_CLIENT_PJSIP_FILE = os.path.join(SIP_TRUNK_CONFIG_DIR, 'pjsip-inbound.conf')
SIP_CLIENT_DIAL_FILE = os.path.join(SIP_TRUNK_CONFIG_DIR, 'dial-inbound.conf')

_ALLOWED_CODEC_ORDER = ['opus', 'alaw', 'ulaw']
_NAME_RE = re.compile(r'^[A-Za-z0-9_-]{1,40}$')
_HOST_RE = re.compile(
    r'^(?=.{1,253}$)(?:(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)\.?)+$|^\d{1,3}(?:\.\d{1,3}){3}$')


def _normalize_codecs(raw):
    """Return a cleaned, ordered, unique comma list of allowed codecs."""
    parts = [p.strip().lower() for p in re.split(r'[,\s]+', str(raw or '')) if p.strip()]
    seen = []
    for p in parts:
        if p in _ALLOWED_CODEC_ORDER and p not in seen:
            seen.append(p)
    if not seen:
        seen = ['alaw', 'ulaw']
    seen.sort(key=lambda c: _ALLOWED_CODEC_ORDER.index(c))
    return ','.join(seen)


def _normalize_prefix_list(raw):
    """Split match_prefix on comma/space/newline; keep digit-only tokens."""
    parts = [p.strip() for p in re.split(r'[,\s]+', str(raw or '')) if p.strip()]
    out = []
    for p in parts:
        p = ''.join(ch for ch in p if ch.isdigit())
        if p and p not in out:
            out.append(p)
    return ','.join(out)


def _digits_only(raw):
    return ''.join(ch for ch in str(raw or '') if ch.isdigit())


def list_sip_trunks(active_only=False):
    """Return all carrier trunks (dicts) ordered for routing."""
    db = get_db()
    sql = "SELECT * FROM sip_trunks"
    if active_only:
        sql += " WHERE is_active=1"
    sql += " ORDER BY sort_order ASC, id ASC"
    rows = db.execute(sql).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        out.append({
            'id': d.get('id'),
            'name': d.get('name') or '',
            'host': d.get('host') or '',
            'port': int(d.get('port') or 5060),
            'codecs': d.get('codecs') or 'alaw,ulaw',
            'dial_prefix': d.get('dial_prefix') or '',
            'match_prefix': d.get('match_prefix') or '',
            'sort_order': int(d.get('sort_order') or 100),
            'is_active': bool(d.get('is_active')),
            'note': d.get('note') or '',
            'updated_at': d.get('updated_at'),
        })
    return out


def _trunk_endpoint_name(name):
    return 'trunk-' + re.sub(r'[^A-Za-z0-9_-]', '-', name).strip('-').lower()


def get_vos3000_fallback_enabled():
    """Whether unmatched outbound calls may fall back to the static VOS3000
    trunk ([out] priority 3). Default True = legacy behavior."""
    try:
        db = get_db()
        row = db.execute("SELECT value FROM sip_settings WHERE key='vos3000_fallback'").fetchone()
        if not row:
            return True
        v = (row['value'] if isinstance(row, dict) else row[0])
        return str(v).strip().lower() not in ('0', 'false', 'off', 'no', '')
    except Exception:
        return True


def set_vos3000_fallback_enabled(enabled):
    db = get_db()
    val = '1' if enabled else '0'
    cur = db.execute("UPDATE sip_settings SET value=? WHERE key='vos3000_fallback'", (val,))
    if cur.rowcount == 0:
        db.execute("INSERT INTO sip_settings (key, value) VALUES ('vos3000_fallback', ?)", (val,))
    db.commit()


def render_sip_trunk_pjsip(trunks):
    """Build the pjsip endpoint/aor/identify blocks for all active trunks."""
    lines = [
        "; AUTO-GENERATED by app.py - do not edit by hand.",
        "; Active carrier SIP trunks managed from #/sip-trunks.",
        "",
    ]
    for t in trunks:
        ep = _trunk_endpoint_name(t['name'])
        codecs = t['codecs']
        host = t['host']
        port = int(t['port'] or 5060)
        lines += [
            "[%s]" % ep,
            "type=endpoint",
            "context=from-trunks",
            "disallow=all",
        ]
        for c in codecs.split(','):
            if c:
                lines.append("allow=%s" % c)
        lines += [
            "direct_media=no",
            "rtp_symmetric=yes",
            "force_rport=yes",
            "rewrite_contact=yes",
            "dtmf_mode=rfc4733",
            # NOTE: no jitterbuffer/jb_* here — those are chan_sip-era params;
            # res_pjsip REJECTS the whole endpoint on unknown options.
            "aors=%s" % ep,
            "",
            "[%s]" % ep,
            "type=aor",
            "contact=sip:%s:%d" % (host, port),
            "qualify_frequency=30",
            "",
            "[%s]" % ep,
            "type=identify",
            "endpoint=%s" % ep,
            "match=%s" % host,
            "",
        ]
    return "\n".join(lines) + "\n"


def render_sip_trunk_dial(trunks):
    """Build the routing jumps + per-trunk outbound dial contexts.

    Called from [out] BEFORE the static fallback. First matching match_prefix
    (by sort order) wins. A trunk with an EMPTY match_prefix is the catch-all
    default route: every call goes through it (and trunks listed after it are
    unreachable), so put catch-all trunks last (highest sort_order). If no
    prefix matches and no catch-all exists, we return to [out] priority 3
    (static rules, trunk-vos3000 fallback).
    """
    lines = [
        "; AUTO-GENERATED by app.py - do not edit by hand.",
        "; Routed to from [out] priority 2. Prefix matches jump to the trunk",
        "; context. A trunk WITHOUT match_prefix is the catch-all default route",
        "; (all calls). If none match: VOS3000 fallback (if enabled) else reject.",
        "",
        "[trunks-route]",
        "exten => _X.,1,NoOp(Evaluar lineas gestionadas para ${EXTEN})",
    ]
    prio = 2
    hit_catchall = False
    for t in trunks:
        ep = _trunk_endpoint_name(t['name'])
        prefixes = [p for p in (t.get('match_prefix') or '').split(',') if p]
        if not prefixes:
            # Catch-all default route: everything goes through this trunk.
            # Trunks after it in sort order are unreachable, so stop here.
            lines.append('same => n,Goto(%s,${EXTEN},1)' % ep)
            hit_catchall = True
            break
        for p in prefixes:
            lines.append(
                'same => n,GotoIf($["${EXTEN:0:%d}" = "%s"]?%s,${EXTEN},1)' % (len(p), p, ep))
            prio += 1
    if not hit_catchall:
        if get_vos3000_fallback_enabled():
            lines.append("same => n,Goto(out,${EXTEN},3)")
        else:
            lines.append('same => n,Verbose(2,Respaldo VOS3000 desactivado; se rechaza ${EXTEN})')
            lines.append('same => n,Hangup(34)')
    lines.append("")
    for t in trunks:
        ep = _trunk_endpoint_name(t['name'])
        host = t['host']
        port = int(t['port'] or 5060)
        prefix = t.get('dial_prefix') or ''
        lines += [
            "[%s]" % ep,
            "exten => _X.,1,NoOp(${EXTEN} via %s)" % t['name'],
            "same => n,Set(dest=%s${EXTEN})" % prefix,
            "same => n,Verbose(2,Dialing %s/${dest} (raw=${EXTEN}))" % ep,
            "same => n,Dial(PJSIP/%s/sip:${dest}@%s:%d,60,g)" % (ep, host, port),
            "same => n,Hangup()",
            "exten => i,1,Hangup(34)",
            "exten => s,1,Hangup(34)",
            "",
        ]
    return "\n".join(lines) + "\n"


def publish_sip_trunk_configs():
    """Render current active trunks and atomically write both config files."""
    trunks = list_sip_trunks(active_only=True)
    pjsip_text = render_sip_trunk_pjsip(trunks)
    dial_text = render_sip_trunk_dial(trunks)
    os.makedirs(SIP_TRUNK_CONFIG_DIR, exist_ok=True)

    def _atomic_write(path, text):
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            fh.write(text)
        os.replace(tmp, path)

    _atomic_write(SIP_TRUNK_PJSIP_FILE, pjsip_text)
    _atomic_write(SIP_TRUNK_DIAL_FILE, dial_text)
    return {'trunks': len(trunks),
            'pjsip_file': SIP_TRUNK_PJSIP_FILE,
            'dial_file': SIP_TRUNK_DIAL_FILE}


def _probe_sip_trunk(host, port, timeout=2.0):
    """UDP-probe a carrier by sending a SIP OPTIONS and awaiting any reply.

    Returns (reachable, detail). A reply (even an error) proves host:port is
    reachable; silence means packets were dropped or nothing is listening.
    """
    import socket as _socket
    branch = 'z9hG4bK%032x' % int.from_bytes(os.urandom(16), 'little')
    cid = ''.join('0123456789abcdef'[b % 16] for b in os.urandom(16))
    sock = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, int(port)))
        laddr, lport = sock.getsockname()
        msg = (
            "OPTIONS sip:{host}:{port} SIP/2.0\r\n"
            "Via: SIP/2.0/UDP {laddr}:{lport};branch={branch};rport\r\n"
            "Max-Forwards: 70\r\n"
            "From: <sip:probe@pagoserve.com>;tag=probe\r\n"
            "To: <sip:{host}:{port}>\r\n"
            "Call-ID: {cid}@pagoserve.com\r\n"
            "CSeq: 1 OPTIONS\r\n"
            "User-Agent: pagoserve-trunk-probe\r\n"
            "Content-Length: 0\r\n\r\n"
        )
        payload = msg.format(host=host, port=port, laddr=laddr, lport=lport,
                             branch=branch, cid=cid)
        sock.sendall(payload.encode('utf-8'))
        data, _ = sock.recvfrom(2048)
        first = data.decode('utf-8', 'ignore').splitlines()[0] if data else ''
        return True, (first or 'Respuesta recibida')
    except Exception as exc:
        return False, str(exc)
    finally:
        sock.close()


@app.route('/api/config/sip-trunks', methods=['GET'])
@admin_required
def sip_trunks_list():
    return jsonify({'trunks': list_sip_trunks(),
                    'vos3000_fallback': get_vos3000_fallback_enabled(),
                    'vos3000': {'host': os.environ.get('VOS3000_HOST', ''),
                                'port': int(os.environ.get('VOS3000_PORT') or 5060)}})


@app.route('/api/config/sip-trunks/vos3000-fallback', methods=['POST'])
@admin_required
def sip_trunks_vos3000_fallback():
    """Toggle the static VOS3000 fallback route on/off. When off, outbound
    calls that match no managed trunk (and no catch-all exists) are rejected
    with Hangup(34) instead of falling through to the static VOS3000 rules."""
    data = request.get_json() or {}
    enabled = bool(data.get('enabled', True))
    set_vos3000_fallback_enabled(enabled)
    info = publish_sip_trunk_configs()
    return jsonify({'message': ('Respaldo VOS3000 activado' if enabled
                                else 'Respaldo VOS3000 desactivado: las llamadas sin linea se rechazan'),
                    'enabled': enabled, 'config': info})


@app.route('/api/config/sip-trunks', methods=['POST'])
@admin_required
def sip_trunks_create():
    data = request.get_json() or {}
    name = (data.get('name') or '').strip()
    host = (data.get('host') or '').strip()
    if not _NAME_RE.match(name):
        return jsonify({'error': 'Nombre: solo letras, numeros, guion y subrayado (1-40)'}), 400
    if not host or not _HOST_RE.match(host):
        return jsonify({'error': 'Host/IP invalido'}), 400
    try:
        port = int(data.get('port') or 5060)
        if not (1 <= port <= 65535):
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({'error': 'Puerto invalido (1-65535)'}), 400
    db = get_db()
    dup = db.execute("SELECT id FROM sip_trunks WHERE lower(name)=lower(?)", (name,)).fetchone()
    if dup:
        return jsonify({'error': 'Ya existe una linea con ese nombre'}), 409
    cur = db.execute(
        "INSERT INTO sip_trunks (name, host, port, codecs, dial_prefix, match_prefix, "
        "sort_order, is_active, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (name, host, port, _normalize_codecs(data.get('codecs')),
         _digits_only(data.get('dial_prefix')), _normalize_prefix_list(data.get('match_prefix')),
         int(data.get('sort_order') or 100),
         bool(data.get('is_active', True)),
         (data.get('note') or '').strip()[:255])
    )
    db.commit()
    info = publish_sip_trunk_configs()
    return jsonify({'message': 'Linea creada', 'id': cur.lastrowid, 'config': info}), 201


@app.route('/api/config/sip-trunks/<int:trunk_id>', methods=['PUT'])
@admin_required
def sip_trunks_update(trunk_id):
    data = request.get_json() or {}
    db = get_db()
    row = db.execute("SELECT * FROM sip_trunks WHERE id=?", (trunk_id,)).fetchone()
    if not row:
        return jsonify({'error': 'Linea no encontrada'}), 404
    row = dict(row)
    name = (data.get('name', row.get('name')) or '').strip()
    host = (data.get('host', row.get('host')) or '').strip()
    if not _NAME_RE.match(name):
        return jsonify({'error': 'Nombre: solo letras, numeros, guion y subrayado (1-40)'}), 400
    if not host or not _HOST_RE.match(host):
        return jsonify({'error': 'Host/IP invalido'}), 400
    try:
        port = int(data.get('port', row.get('port')) or 5060)
        if not (1 <= port <= 65535):
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({'error': 'Puerto invalido (1-65535)'}), 400
    dup = db.execute("SELECT id FROM sip_trunks WHERE lower(name)=lower(?) AND id<>?",
                     (name, trunk_id)).fetchone()
    if dup:
        return jsonify({'error': 'Ya existe otra linea con ese nombre'}), 409
    db.execute(
        "UPDATE sip_trunks SET name=?, host=?, port=?, codecs=?, dial_prefix=?, "
        "match_prefix=?, sort_order=?, is_active=?, note=?, updated_at=datetime('now') "
        "WHERE id=?",
        (name, host, port, _normalize_codecs(data.get('codecs', row.get('codecs'))),
         _digits_only(data.get('dial_prefix', row.get('dial_prefix'))),
         _normalize_prefix_list(data.get('match_prefix', row.get('match_prefix'))),
         int(data.get('sort_order', row.get('sort_order')) or 100),
         bool(data.get('is_active', bool(row.get('is_active')))),
         (data.get('note', row.get('note')) or '').strip()[:255], trunk_id)
    )
    db.commit()
    info = publish_sip_trunk_configs()
    return jsonify({'message': 'Linea actualizada', 'config': info})


@app.route('/api/config/sip-trunks/<int:trunk_id>', methods=['DELETE'])
@admin_required
def sip_trunks_delete(trunk_id):
    db = get_db()
    row = db.execute("SELECT id FROM sip_trunks WHERE id=?", (trunk_id,)).fetchone()
    if not row:
        return jsonify({'error': 'Linea no encontrada'}), 404
    db.execute("DELETE FROM sip_trunks WHERE id=?", (trunk_id,))
    db.commit()
    info = publish_sip_trunk_configs()
    return jsonify({'message': 'Linea eliminada', 'config': info})


@app.route('/api/config/sip-trunks/<int:trunk_id>/test', methods=['POST'])
@admin_required
def sip_trunks_test(trunk_id):
    db = get_db()
    row = db.execute("SELECT * FROM sip_trunks WHERE id=?", (trunk_id,)).fetchone()
    if not row:
        return jsonify({'error': 'Linea no encontrada'}), 404
    row = dict(row)
    ok, detail = _probe_sip_trunk(row['host'], int(row['port'] or 5060))
    if ok:
        return jsonify({'success': True, 'message': 'Alcanzable: %s' % detail[:160]})
    return jsonify({'success': False,
                    'error': 'Sin respuesta en %s:%s (%s). Revise que el operador '
                             'acepte trafico desde esta IP y que el firewall de salida '
                             'UDP este abierto.'
                             % (row['host'], row['port'], detail[:120])}), 200


@app.route('/api/config/sip-trunks/reload', methods=['POST'])
@admin_required
def sip_trunks_reload():
    """Re-render files from DB and report; the asterisk watcher auto-reloads."""
    info = publish_sip_trunk_configs()
    return jsonify({'message': 'Configuracion publicada; Asterisk recargara en unos segundos',
                    'config': info})


# ---------------------------------------------------------------------------
# Inbound CLIENT SIP trunks (we provide/terminate IP lines to external systems)
# ---------------------------------------------------------------------------
# An external customer PBX/call-center authenticates by its static source IP
# (PJSIP identify, no registration). Its INVITE lands in a dedicated
# [from-customer-<name>] context that enforces a destination-prefix whitelist
# (default: only Mexico 52) and an optional per-customer channel cap, then re-
# originates the call through the shared [out] router (VOS3000 / managed trunks).

_IP_OR_CIDR_RE = re.compile(r'^\d{1,3}(?:\.\d{1,3}){3}(?:/\d{1,2})?$')


def _normalize_ip_list(raw):
    """Split an IP whitelist on comma/space/newline; validate IPv4 or CIDR."""
    parts = [p.strip() for p in str(raw or '').replace('\n', ',').split(',') if p.strip()]
    out = []
    for p in parts:
        p = p.replace(' ', '')
        if not _IP_OR_CIDR_RE.match(p):
            raise ValueError('IP invalida (use IPv4 o CIDR, ej. 203.0.113.4 o 198.51.100.0/24): %s' % p)
        if '/' in p:
            network, bits = p.split('/')
            if not (0 <= int(bits) <= 32) or any(not (0 <= int(o) <= 255) for o in network.split('.')):
                raise ValueError('CIDR invalida: %s' % p)
        elif any(not (0 <= int(o) <= 255) for o in p.split('.')):
            raise ValueError('IP invalida: %s' % p)
        if p not in out:
            out.append(p)
    return ','.join(out)


def _client_endpoint_name(name):
    return 'cust-' + re.sub(r'[^A-Za-z0-9_-]', '-', name).strip('-').lower()


def list_sip_client_trunks(active_only=False):
    """Return all inbound client trunks (dicts)."""
    db = get_db()
    sql = "SELECT * FROM sip_client_trunks"
    if active_only:
        sql += " WHERE is_active=1"
    sql += " ORDER BY sort_order ASC, id ASC"
    rows = db.execute(sql).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        out.append({
            'id': d.get('id'),
            'name': d.get('name') or '',
            'ip_whitelist': d.get('ip_whitelist') or '',
            'codecs': d.get('codecs') or 'alaw,ulaw',
            'allow_prefix': d.get('allow_prefix') or '52',
            'dial_prefix': d.get('dial_prefix') or '',
            'caller_id': d.get('caller_id') or '',
            'max_channels': int(d.get('max_channels') or 0),
            'sort_order': int(d.get('sort_order') or 100),
            'is_active': bool(d.get('is_active')),
            'note': d.get('note') or '',
            'updated_at': d.get('updated_at'),
        })
    return out


def render_sip_client_pjsip(clients):
    """Build inbound endpoint + identify blocks for active client trunks.

    Inbound-only endpoints need no AOR: the identify block matches the source
    IP and maps the INVITE to the endpoint (same model as a static-IP carrier).
    """
    lines = [
        "; AUTO-GENERATED by app.py - do not edit by hand.",
        "; Inbound CLIENT trunks (we provide/terminate lines). IP whitelist auth.",
        "",
    ]
    for c in clients:
        ep = _client_endpoint_name(c['name'])
        ips = [p for p in (c.get('ip_whitelist') or '').split(',') if p]
        if not ips:
            continue
        lines += [
            "[%s]" % ep,
            "type=endpoint",
            "transport=transport-udp",
            "context=from-customer-%s" % ep,
            "disallow=all",
        ]
        for codec in c['codecs'].split(','):
            if codec:
                lines.append("allow=%s" % codec)
        lines += [
            "direct_media=no",
            "rtp_symmetric=yes",
            "force_rport=yes",
            "rewrite_contact=yes",
            "dtmf_mode=rfc4733",
            "trust_id_inbound=no",
            "",
        ]
        for ip in ips:
            lines += [
                "[%s]" % ep,
                "type=identify",
                "endpoint=%s" % ep,
                "match=%s" % ip,
                "",
            ]
    return "\n".join(lines) + "\n"


def render_sip_client_dial(clients):
    """Build the per-customer inbound contexts with whitelist + channel cap.

    Only destinations whose leading digits match the customer's allow_prefix
    list are accepted; everything else is rejected (anti-toll-fraud). Accepted
    calls are normalized and routed via the shared [out] router.
    """
    lines = [
        "; AUTO-GENERATED by app.py - do not edit by hand.",
        "; Inbound CLIENT trunks: prefix whitelist + per-customer channel cap,",
        "; then Goto(normalize) -> [out] (VOS3000 / managed carrier trunks).",
        "",
    ]
    for c in clients:
        ep = _client_endpoint_name(c['name'])
        ips = [p for p in (c.get('ip_whitelist') or '').split(',') if p]
        if not ips:
            continue
        prefixes = [p for p in (c.get('allow_prefix') or '52').split(',') if p]
        # Customer dial code(s) stripped BEFORE the whitelist, e.g. dial 821 + 52XXXX
        # -> strip 821 -> 52XXXX -> whitelist 52 -> normalize. Longest first so a
        # code that is a prefix of another matches correctly.
        dial_codes = sorted(
            {p for p in (c.get('dial_prefix') or '').replace(';', ',').split(',') if p.isdigit()},
            key=len, reverse=True)
        max_ch = int(c.get('max_channels') or 0)
        cid = (c.get('caller_id') or '').strip()
        lines += [
            "[from-customer-%s]" % ep,
            # Strip a leading '+' (E.164) right away so one chain handles both
            # "+52..." and "52..."/digits; then continue at priority 2.
            "exten => _+X.,1,Goto(${CONTEXT},${FILTER(0-9,${EXTEN:1})},2)",
            "exten => _X.,1,NoOp(Cliente %s entrante de ${CHANNEL(recvip)} -> ${EXTEN})" % c['name'],
        ]
        if cid.isdigit():
            lines.append("same => n,Set(CALLERID(num)=%s)" % cid)
        if max_ch > 0:
            # Count live channels tagged for this customer; reject when at cap.
            lines.append("same => n,Set(GROUP()=%s)" % ep)
            lines.append('same => n,GotoIf($[${GROUP_COUNT(%s@)}>=%d]?rechazar,1)' % (ep, max_ch))
        # Default the working destination to the dialed number, then strip the first
        # (longest) matching customer dial code. Each strip label jumps to the
        # whitelist; with no dial code the number passes through unchanged.
        lines.append("same => n,Set(dest=${EXTEN})")
        if dial_codes:
            for i, code in enumerate(dial_codes, start=1):
                lines.append(
                    'same => n,GotoIf($["${EXTEN:0:%d}" = "%s"]?strip%d,1)' % (len(code), code, i))
        lines.append("same => n,Goto(wl,1)")
        for i, code in enumerate(dial_codes, start=1):
            lines.append("exten => strip%d,1,Set(dest=${EXTEN:%d})" % (i, len(code)))
            lines.append("same => n,NoOp(Cliente %s: quite prefijo %s -> ${dest})" % (c['name'], code))
            lines.append("same => n,Goto(wl,1)")
        # Whitelist on the STRIPPED destination: empty or non-whitelisted is rejected.
        lines.append("exten => wl,1,NoOp(Validando destino cliente %s: ${dest})" % c['name'])
        lines.append('same => n,GotoIf($[${LEN(dest)}=0]?rechazar,1)')
        for p in prefixes:
            lines.append(
                'same => n,GotoIf($["${dest:0:%d}" = "%s"]?permitido,1)' % (len(p), p))
        lines.append("same => n,Verbose(1,Rechazado por lista blanca cliente %s: ${EXTEN} -> ${dest})" % c['name'])
        lines.append("same => n,Hangup(57)")  # 57 = bearer capability not authorized
        lines.append("exten => permitido,1,NoOp(Destino permitido, normalizando ${dest})")
        lines.append("same => n,Goto(normalize,${dest},1)")
        lines.append("exten => rechazar,1,Playtones(congestion)")
        lines.append("same => n,Hangup(34)")
        lines.append("")
    return "\n".join(lines) + "\n"


def publish_sip_client_configs():
    """Render active client trunks and atomically write both inbound files."""
    clients = list_sip_client_trunks(active_only=True)
    pjsip_text = render_sip_client_pjsip(clients)
    dial_text = render_sip_client_dial(clients)
    os.makedirs(SIP_TRUNK_CONFIG_DIR, exist_ok=True)

    def _atomic_write(path, text):
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            fh.write(text)
        os.replace(tmp, path)

    _atomic_write(SIP_CLIENT_PJSIP_FILE, pjsip_text)
    _atomic_write(SIP_CLIENT_DIAL_FILE, dial_text)
    return {'clients': len(clients),
            'pjsip_file': SIP_CLIENT_PJSIP_FILE,
            'dial_file': SIP_CLIENT_DIAL_FILE}


@app.route('/api/config/client-trunks', methods=['GET'])
@admin_required
def client_trunks_list():
    return jsonify({'trunks': list_sip_client_trunks()})


@app.route('/api/config/client-trunks', methods=['POST'])
@admin_required
def client_trunks_create():
    data = request.get_json() or {}
    name = (data.get('name') or '').strip()
    if not _NAME_RE.match(name):
        return jsonify({'error': 'Nombre: solo letras, numeros, guion y subrayado (1-40)'}), 400
    try:
        ip_whitelist = _normalize_ip_list(data.get('ip_whitelist'))
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if not ip_whitelist:
        return jsonify({'error': 'Indique al menos una IP/CIDR en la lista blanca'}), 400
    allow_prefix = _normalize_prefix_list(data.get('allow_prefix') or '52') or '52'
    dial_prefix = _normalize_prefix_list(data.get('dial_prefix') or '')
    try:
        max_channels = int(data.get('max_channels') or 0)
        if max_channels < 0 or max_channels > 100000:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({'error': 'Limite de canales invalido (0 = sin limite)'}), 400
    caller_id = _digits_only(data.get('caller_id'))
    db = get_db()
    dup = db.execute("SELECT id FROM sip_client_trunks WHERE lower(name)=lower(?)", (name,)).fetchone()
    if dup:
        return jsonify({'error': 'Ya existe un cliente con ese nombre'}), 409
    cur = db.execute(
        "INSERT INTO sip_client_trunks (name, ip_whitelist, codecs, allow_prefix, dial_prefix, "
        "caller_id, max_channels, sort_order, is_active, note) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (name, ip_whitelist, _normalize_codecs(data.get('codecs')), allow_prefix, dial_prefix,
         caller_id, max_channels, int(data.get('sort_order') or 100),
         bool(data.get('is_active', True)),
         (data.get('note') or '').strip()[:255])
    )
    db.commit()
    info = publish_sip_client_configs()
    return jsonify({'message': 'Cliente creado', 'id': cur.lastrowid, 'config': info}), 201


@app.route('/api/config/client-trunks/<int:trunk_id>', methods=['PUT'])
@admin_required
def client_trunks_update(trunk_id):
    data = request.get_json() or {}
    db = get_db()
    row = db.execute("SELECT * FROM sip_client_trunks WHERE id=?", (trunk_id,)).fetchone()
    if not row:
        return jsonify({'error': 'Cliente no encontrado'}), 404
    row = dict(row)
    name = (data.get('name', row.get('name')) or '').strip()
    if not _NAME_RE.match(name):
        return jsonify({'error': 'Nombre: solo letras, numeros, guion y subrayado (1-40)'}), 400
    try:
        ip_whitelist = _normalize_ip_list(data.get('ip_whitelist', row.get('ip_whitelist')))
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if not ip_whitelist:
        return jsonify({'error': 'Indique al menos una IP/CIDR en la lista blanca'}), 400
    allow_prefix = _normalize_prefix_list(
        data.get('allow_prefix', row.get('allow_prefix')) or '52') or '52'
    dial_prefix = _normalize_prefix_list(
        data.get('dial_prefix', row.get('dial_prefix')) or '')
    try:
        max_channels = int(data.get('max_channels', row.get('max_channels')) or 0)
        if max_channels < 0 or max_channels > 100000:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({'error': 'Limite de canales invalido (0 = sin limite)'}), 400
    caller_id = _digits_only(data.get('caller_id', row.get('caller_id')))
    dup = db.execute("SELECT id FROM sip_client_trunks WHERE lower(name)=lower(?) AND id<>?",
                     (name, trunk_id)).fetchone()
    if dup:
        return jsonify({'error': 'Ya existe otro cliente con ese nombre'}), 409
    db.execute(
        "UPDATE sip_client_trunks SET name=?, ip_whitelist=?, codecs=?, allow_prefix=?, "
        "dial_prefix=?, caller_id=?, max_channels=?, sort_order=?, is_active=?, note=?, "
        "updated_at=datetime('now') WHERE id=?",
        (name, ip_whitelist, _normalize_codecs(data.get('codecs', row.get('codecs'))),
         allow_prefix, dial_prefix, caller_id, max_channels,
         int(data.get('sort_order', row.get('sort_order')) or 100),
         bool(data.get('is_active', bool(row.get('is_active')))),
         (data.get('note', row.get('note')) or '').strip()[:255], trunk_id)
    )
    db.commit()
    info = publish_sip_client_configs()
    return jsonify({'message': 'Cliente actualizado', 'config': info})


@app.route('/api/config/client-trunks/<int:trunk_id>', methods=['DELETE'])
@admin_required
def client_trunks_delete(trunk_id):
    db = get_db()
    row = db.execute("SELECT id FROM sip_client_trunks WHERE id=?", (trunk_id,)).fetchone()
    if not row:
        return jsonify({'error': 'Cliente no encontrado'}), 404
    db.execute("DELETE FROM sip_client_trunks WHERE id=?", (trunk_id,))
    db.commit()
    info = publish_sip_client_configs()
    return jsonify({'message': 'Cliente eliminado', 'config': info})


@app.route('/api/config/client-trunks/reload', methods=['POST'])
@admin_required
def client_trunks_reload():
    """Re-render inbound files from DB; the asterisk watcher auto-reloads."""
    info = publish_sip_client_configs()
    return jsonify({'message': 'Configuracion de clientes publicada; Asterisk recargara en unos segundos',
                    'config': info})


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
        "u.username AS agent_username, u.full_name AS agent_full_name "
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
    """Download an Excel template (.xlsx) listing extensions to upload.

    The file has a single column 'Extension' with a few example rows. The
    uploaded country is taken from the active tab, so the template itself
    does not carry a country.
    """
    import io
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = 'Extensiones'
    ws.append(['Extension'])
    for sample in ('8001', '8002', '8003'):
        ws.append([sample])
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


def _parse_extensions_from_upload(file_storage):
    """Parse an uploaded file (.xlsx/.xls/.csv/.txt) into a list of raw extension
    strings. Raises ValueError with a user-facing Spanish message on failure.
    """
    filename = (file_storage.filename or '').lower()
    if filename.endswith('.xlsx'):
        try:
            from openpyxl import load_workbook
        except ImportError:
            raise ValueError('El servidor no tiene openpyxl instalado')
        try:
            wb = load_workbook(file_storage, read_only=True, data_only=True)
        except Exception as e:
            raise ValueError('No se pudo leer el archivo Excel: %s' % e)
        values = []
        for ws in wb.worksheets:
            for row in ws.iter_rows(values_only=True):
                for cell in row:
                    if cell is None:
                        continue
                    val = str(cell).strip()
                    # Excel may store whole numbers as floats (8001.0)
                    if val.endswith('.0') and val[:-2].isdigit():
                        val = val[:-2]
                    # A single cell may hold several comma/semicolon-separated values
                    for piece in val.replace(';', ',').replace('\t', ',').split(','):
                        values.append(piece)
        return values
    if filename.endswith('.xls'):
        raise ValueError('El formato .xls (Excel antiguo) no es compatible. Guarde el archivo como .xlsx y vuelva a intentarlo.')
    # .csv / .txt / any text
    try:
        raw = file_storage.read()
        text = raw.decode('utf-8-sig', errors='replace') if isinstance(raw, (bytes, bytearray)) else str(raw)
    except Exception as e:
        raise ValueError('No se pudo leer el archivo: %s' % e)
    return text.replace(';', ',').replace('\n', ',').replace('\r', ',').replace('\t', ',').split(',')


def _bulk_insert_extensions(country, candidates):
    """Shared insertion logic for bulk-adding extensions.

    Returns (added, duplicates, invalid). Each candidate is normalized,
    de-duplicated (case-insensitive, globally across countries), and linked
    to an existing active user that already holds the extension.
    """
    parsed = []
    seen = set()
    for c in candidates:
        ext = _normalize_extnumber(c)
        if not ext:
            continue
        key = ext.lower()
        if key in seen:
            continue
        seen.add(key)
        parsed.append(ext)
    _extensions_seed_from_config()
    db = get_db()
    added = []
    duplicates = []
    invalid = []
    for ext in parsed:
        clash = db.execute(
            "SELECT country FROM extensions WHERE LOWER(TRIM(extnumber))=LOWER(?)",
            (ext,)
        ).fetchone()
        if clash:
            duplicates.append({'extnumber': ext, 'country': (clash['country'] if not isinstance(clash, tuple) else clash[0])})
            continue
        owner = _find_user_by_extnumber(ext)
        try:
            db.execute(
                "INSERT INTO extensions (extnumber, country, assigned_to) VALUES (?,?,?)",
                (ext, country, owner['id'] if owner else None)
            )
            added.append({'extnumber': ext, 'auto_linked': bool(owner)})
        except Exception as e:
            invalid.append({'extnumber': ext, 'error': str(e)})
    db.commit()
    return added, duplicates, invalid


@app.route('/api/extensions', methods=['POST'])
@admin_required
def add_extensions():
    """Bulk add extensions for a country.

    Accepts either:
      - multipart/form-data with an uploaded file (file=<...>) plus country;
        supports .xlsx, .csv and .txt (one column/list of extensions).
      - JSON {country, extensions: "8001, 8002"} or {country, extensions:[...]}.
    Duplicates (within the request or already stored) are reported and skipped.
    """
    country = normalize_country(
        request.form.get('country') if request.files else (json_body()).get('country')
    )
    if request.files and 'file' in request.files:
        up = request.files['file']
        if not up or not up.filename:
            return jsonify({'error': 'No se selecciono ningun archivo'}), 400
        try:
            candidates = _parse_extensions_from_upload(up)
        except ValueError as ve:
            return jsonify({'error': str(ve)}), 400
    else:
        data = json_body()
        raw = data.get('extensions', '')
        if isinstance(raw, list):
            candidates = [str(x) for x in raw]
        else:
            candidates = str(raw).replace(';', ',').replace('\n', ',').replace('\t', ',').split(',')
    added, duplicates, invalid = _bulk_insert_extensions(country, candidates)
    if not added and not duplicates and not invalid:
        return jsonify({'error': 'Debe proporcionar al menos una extension valida'}), 400
    return jsonify({
        'message': 'Extensiones procesadas',
        'added_count': len(added),
        'duplicate_count': len(duplicates),
        'invalid_count': len(invalid),
        'added': added,
        'duplicates': duplicates,
        'invalid': invalid,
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
    db.execute("DELETE FROM extensions WHERE id=?", (ext_id,))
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


def is_email_configured():
    cfg = get_email_config()
    return bool(cfg and cfg.get('host') and cfg.get('username') and cfg.get('password')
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


def resolve_app_sender(app_name, cfg=None, team_creator_id=None):
    """Return (from_email, from_name) to use for a contact.

    Resolution precedence for a contact owned by team <team_creator_id>:
      1) that team's APP sender (team rows);
      2) the global default APP sender (NULL team), if any;
      3) the global SMTP from address.
    """
    cfg = cfg if cfg is not None else get_email_config()
    key = (app_name or '').strip().lower()
    if key:
        db = get_db()
        clauses = []
        params = []
        # Team mapping first (when a team is given).
        if team_creator_id is not None:
            clauses.append("team_creator_id = ?")
            params.append(team_creator_id)
            clauses.append("is_active = 1 AND LOWER(TRIM(app_name)) = ?")
            params.append(key)
            row = db.execute(
                "SELECT from_email, from_name FROM email_app_senders WHERE " + " AND ".join(clauses),
                params
            ).fetchone()
            if row and (row['from_email'] or '').strip():
                return (row['from_email'].strip(), (row['from_name'] or '').strip())
        # Global default APP sender.
        row = db.execute(
            "SELECT from_email, from_name FROM email_app_senders "
            "WHERE LOWER(TRIM(app_name))=? AND is_active=1 AND team_creator_id IS NULL",
            (key,)
        ).fetchone()
        if row and (row['from_email'] or '').strip():
            return (row['from_email'].strip(), (row['from_name'] or '').strip())
    if cfg:
        return ((cfg.get('from_email') or '').strip(), (cfg.get('from_name') or '').strip())
    return ('', '')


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


@app.route('/api/config/email', methods=['GET'])
@admin_required
def get_email_config_api():
    cfg = get_email_config()
    if not cfg:
        return jsonify({'configured': False, 'has_password': False})
    cfg.pop('password', None)
    cfg['configured'] = is_email_configured()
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
    is_active = bool(data.get('is_active', True))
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
            "username=?, password=?, from_email=?, from_name=?, unit_price=?, is_active=?, updated_at=? "
            "WHERE id=?",
            (provider, host, port, use_ssl, use_tls, username, new_pwd,
             from_email, from_name, unit_price, is_active, now, row['id'])
        )
    else:
        db.execute(
            "INSERT INTO email_config (provider, host, port, use_ssl, use_tls, username, password, "
            "from_email, from_name, unit_price, is_active, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (provider, host, port, use_ssl, use_tls, username,
             password or '', from_email, from_name, unit_price, is_active, now)
        )
    db.commit()
    return jsonify({'message': 'Configuracion de correo guardada'})


@app.route('/api/config/email/test', methods=['POST'])
@admin_required
def test_email_config_api():
    cfg = get_email_config()
    if not cfg:
        return jsonify({'error': 'El correo no esta configurado'}), 400
    data = json_body()
    to = (data.get('to') or cfg.get('from_email') or '').strip()
    if not EMAIL_RE.match(to or ''):
        return jsonify({'error': 'Correo de prueba invalido'}), 400
    # Optional APP: the test goes out with that APP's sender address so an
    # admin can verify the exact mailbox a real bulk send would use. Without
    # it the test always uses the global default From.
    app_name = (data.get('app_name') or '').strip()
    from_email = from_name = None
    if app_name:
        row = get_db().execute(
            "SELECT from_email, from_name FROM email_app_senders "
            "WHERE LOWER(TRIM(app_name))=? AND is_active=1 ORDER BY id LIMIT 1",
            (app_name.lower(),)).fetchone()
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
        "SELECT id, app_name, from_email, from_name, team_creator_id, is_active, created_at, updated_at "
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
    if db.execute("SELECT 1 FROM email_app_senders WHERE LOWER(TRIM(app_name))=?",
                  (app_name.lower(),)).fetchone():
        return jsonify({'error': 'Ya existe una direccion para esta APP'}), 409
    own_team_id, is_admin = _sender_scope(g.user)
    # Team admins always create rows scoped to their own team. Admins create a
    # global default (NULL team) unless they explicitly target a team.
    if is_admin:
        team_creator_id = data.get('team_creator_id') or None
        if data.get('team_creator_id') == '':
            team_creator_id = None
    else:
        team_creator_id = own_team_id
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
    dup = db.execute(
        "SELECT 1 FROM email_app_senders WHERE LOWER(TRIM(app_name))=? AND id<>?",
        (app_name.lower(), sid)
    ).fetchone()
    if dup:
        return jsonify({'error': 'Ya existe otra direccion para esta APP'}), 409
    # Admins may also move a mapping to another team (or global with NULL).
    new_team = row['team_creator_id']
    if is_admin:
        if 'team_creator_id' in data:
            new_team = data.get('team_creator_id') or None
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

    # Existing rows keyed by lower app name (case-insensitive uniqueness).
    clause, params = _sender_team_clause(own_team_id)
    existing = {}
    for r in db.execute(
        "SELECT id, app_name, team_creator_id FROM email_app_senders WHERE " + clause,
        params
    ).fetchall():
        existing[(r['app_name'] or '').strip().lower()] = r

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
    return jsonify({'unit_price': get_email_unit_price()})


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


def _ensure_webphone_pricing_table():
    """Self-healing guard: (re)create webphone_billing_prices if missing so the
    Telefono Web pricing UI works even if the container predates the feature."""
    db = get_db()
    try:
        db.execute("SELECT 1 FROM webphone_billing_prices LIMIT 1").fetchone()
        return True
    except Exception as e:
        msg = str(e).lower()
        if 'does not exist' not in msg and 'no such table' not in msg and 'undefinedtable' not in msg:
            return False
    if get_db_type() == 'postgres':
        try:
            db.execute("""
                CREATE TABLE IF NOT EXISTS webphone_billing_prices (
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
            CREATE TABLE IF NOT EXISTS webphone_billing_prices (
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


@app.route('/api/config/webphone/pricing', methods=['GET'])
@admin_required
def list_webphone_pricing():
    try:
        _ensure_webphone_pricing_table()
        db = get_db()
        rows = db.execute(
            "SELECT id, country, country_name, unit_price, is_active, updated_at "
            "FROM webphone_billing_prices ORDER BY country"
        ).fetchall()
    except Exception as e:
        return db_error(e)
    configs = []
    for r in rows:
        up = r['updated_at']
        upd = up.strftime('%Y-%m-%d %H:%M:%S') if hasattr(up, 'strftime') else str(up or '')
        configs.append({
            'id': r['id'], 'country': r['country'], 'country_name': r['country_name'] or '',
            'unit_price': float(r['unit_price'] or 0), 'is_active': bool(r['is_active']),
            'updated_at': upd
        })
    return jsonify({'configs': configs})


@app.route('/api/config/webphone/pricing', methods=['POST'])
@admin_required
def add_webphone_pricing():
    data = json_body()
    country = str(data.get('country') or '').strip().upper()
    country_name = str(data.get('country_name') or '').strip()
    if not country:
        return jsonify({'error': 'Debe seleccionar un pais'}), 400
    unit_price, price_err = parse_unit_price(data)
    if price_err:
        return jsonify({'error': price_err}), 400
    try:
        _ensure_webphone_pricing_table()
        db = get_db()
        dup = db.execute(
            "SELECT id FROM webphone_billing_prices WHERE UPPER(country)=UPPER(?)", (country,)).fetchone()
    except Exception as e:
        return db_error(e)
    if dup:
        return jsonify({'error': 'Ya existe un precio para ese pais'}), 409
    try:
        db.execute(
            "INSERT INTO webphone_billing_prices (country, country_name, unit_price, is_active, updated_at) "
            "VALUES (?, ?, ?, ?, ?)", (country, country_name, unit_price, True, datetime.utcnow()))
        db.commit()
    except Exception as e:
        return db_error(e)
    return jsonify({'message': 'Precio creado'})


@app.route('/api/config/webphone/pricing/<int:pid>', methods=['PUT'])
@admin_required
def update_webphone_pricing(pid):
    data = json_body()
    try:
        _ensure_webphone_pricing_table()
        db = get_db()
        row = db.execute("SELECT id FROM webphone_billing_prices WHERE id=?", (pid,)).fetchone()
    except Exception as e:
        return db_error(e)
    if not row:
        return jsonify({'error': 'No encontrado'}), 404
    if 'is_active' in data:
        db.execute("UPDATE webphone_billing_prices SET is_active=?, updated_at=? WHERE id=?",
                   (1 if data.get('is_active') else 0, datetime.utcnow(), pid))
        db.commit()
        return jsonify({'message': 'Estado actualizado'})
    unit_price, price_err = parse_unit_price(data)
    if price_err:
        return jsonify({'error': price_err}), 400
    country = str(data.get('country') or '').strip().upper()
    country_name = str(data.get('country_name') or '').strip()
    db.execute(
        "UPDATE webphone_billing_prices SET unit_price=?, country_name=?, updated_at=? WHERE id=?",
        (unit_price, country_name, datetime.utcnow(), pid))
    db.commit()
    return jsonify({'message': 'Precio actualizado'})


@app.route('/api/config/webphone/pricing/<int:pid>', methods=['DELETE'])
@admin_required
def delete_webphone_pricing(pid):
    try:
        _ensure_webphone_pricing_table()
        db = get_db()
        row = db.execute("SELECT id FROM webphone_billing_prices WHERE id=?", (pid,)).fetchone()
    except Exception as e:
        return db_error(e)
    if not row:
        return jsonify({'error': 'No encontrado'}), 404
    db.execute("DELETE FROM webphone_billing_prices WHERE id=?", (pid,))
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
    suppressed_set = {row['email'].lower() for row in db.execute(
        "SELECT LOWER(email) AS email FROM email_suppressions").fetchall()}
    cfg = get_email_config()
    resolve_sender = _make_email_sender_resolver(db, g.user, cfg)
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

    # Suppression list (SES bounces/complaints + manual) is skipped, not failed.
    # NB: alias + dict access — PG rows are RealDictRow and do not support
    # row[0] (raised KeyError: 0 as soon as the table had its first row).
    suppressed_set = {row['email'].lower() for row in db.execute(
        "SELECT LOWER(email) AS email FROM email_suppressions").fetchall()}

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

    cfg = get_email_config()
    simulated = not (cfg and is_email_configured())
    # Per-APP sender override, resolved per recipient's team: a contact whose
    # APP has a mapping in ITS team goes out through that team's mailbox; if
    # the team has no mapping (or for a global NULL-team sender) the global
    # default applies; otherwise the global SMTP From address. Shared with the
    # sender-preview endpoint; loaded even in simulation mode so records
    # preview the real mailbox.
    resolve_sender = _make_email_sender_resolver(db, user, cfg)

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
                "VALUES (?,?,?,?,?,?,'suppressed','En lista de supresion (bounce/queja)',?,?,0,?,?)",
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
            db.execute(
                "INSERT INTO email_records (recipient_email, contact_name, subject, body, from_email, app_name, "
                "status, error_msg, created_by, job_id, attempts, created_at, sent_at) "
                "VALUES (?,?,?,?,?,?,'pending','',?,?,0,?,NULL)",
                (email, c.get('name') or '', subj, html, from_email, app_name, uid, job_id, now)
            )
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


def _suppressed_emails_lower():
    db = get_db()
    return {row['email'].lower() for row in db.execute(
        "SELECT LOWER(email) AS email FROM email_suppressions").fetchall()}


class _PersistentSmtp:
    """One authenticated SMTP connection reused across many messages, with
    transparent reconnect after a dropped socket."""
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

    def send(self, msg):
        last = None
        for _ in range(2):
            try:
                if self.server is None:
                    self._connect()
                self.server.send_message(msg)
                return
            except Exception as e:  # reconnect once on a stale connection
                last = e
                self.close()
        raise last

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
    from urllib.parse import quote
    base = _short_link_base()
    email = (email or '').strip().lower()
    if not base or not email:
        return ''
    return f"{base}/api/email/unsubscribe?e={quote(email)}&s={_unsub_signature(email)}"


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
        if not cfg or not is_email_configured():
            # Release the lock before returning; otherwise this PG session holds
            # the advisory lock forever and no other worker can ever drain.
            _release_lock()
            return 0
        pending = db.execute(
            "SELECT r.id, r.recipient_email, r.subject, r.body, r.from_email, r.attempts, "
            "CASE WHEN s.email IS NOT NULL THEN 1 ELSE 0 END AS blocked "
            "FROM email_records r "
            "LEFT JOIN email_suppressions s ON LOWER(s.email) = LOWER(r.recipient_email) "
            "WHERE r.status='pending' ORDER BY r.id LIMIT 200"
        ).fetchall()
        if not pending:
            return 0
        # System-level hard block: never send to a blacklisted address, even if
        # it was suppressed (bounce/complaint) AFTER this job was enqueued. Flip
        # these rows to 'suppressed' up front so they are not handed to SMTP.
        blocked_rows = [r for r in pending if r['blocked']]
        if blocked_rows:
            now_b = datetime.utcnow()
            for r in blocked_rows:
                db.execute(
                    "UPDATE email_records SET status='suppressed', "
                    "error_msg='Direccion en lista negra (queja/rebote)', sent_at=? WHERE id=?",
                    (now_b, r['id']))
        to_send = [r for r in pending if not r['blocked']]
        # Snapshot of blocked addresses for a final in-worker guard.
        blocked_set = {r['recipient_email'].strip().lower() for r in blocked_rows}
        sendable = to_send
        # From display name per sender mailbox (APP mapping may be edited after
        # enqueue; records only store the address).
        sender_names = {}
        for srow in db.execute(
                "SELECT from_email, from_name FROM email_app_senders WHERE is_active=1").fetchall():
            sender_names[(srow['from_email'] or '').strip().lower()] = (srow['from_name'] or '').strip()
        # Mark job as processing.
        db.execute("UPDATE email_jobs SET status='processing', started_at=COALESCE(started_at, ?) "
                   "WHERE status='queued'", (datetime.utcnow(),))
        db.commit()

        import threading
        from concurrent.futures import ThreadPoolExecutor
        rate_interval = 1.0 / EMAIL_RATE_PER_SEC
        gate = threading.Lock()
        next_slot = [time.time()]
        local = threading.local()

        def get_smtp():
            if not hasattr(local, 'smtp'):
                local.smtp = _PersistentSmtp(cfg)
            return local.smtp

        def deliver(rec):
            rid = rec['id']
            to_email = rec['recipient_email']
            subject = rec['subject']
            html = rec['body']
            attempts = rec['attempts'] or 0
            from_email = (rec['from_email'] or '').strip() or cfg['from_email'].strip()
            from_name = sender_names.get(from_email.lower())
            # Final in-worker guard against the black list.
            if (to_email or '').strip().lower() in blocked_set:
                return rid, 'suppressed', 'Direccion en lista negra (queja/rebote)', attempts
            # Simple global rate limiter (token start-time spacing).
            with gate:
                now = time.time()
                wait = next_slot[0] - now
                if wait > 0:
                    time.sleep(wait)
                next_slot[0] = max(now, next_slot[0]) + rate_interval
            err = ''
            try:
                msg = _build_email_message(cfg, to_email, subject, html,
                                           from_email=from_email, from_name=from_name)
                get_smtp().send(msg)
                return rid, 'sent', '', attempts + 1
            except Exception as e:
                err = str(e)[:500]
                nxt = attempts + 1
                status = 'failed' if nxt >= EMAIL_MAX_ATTEMPTS else 'pending'
                return rid, status, err, nxt

        results = []
        try:
            with ThreadPoolExecutor(max_workers=EMAIL_WORKERS) as ex:
                for r in ex.map(deliver, sendable):
                    results.append(r)
        finally:
            # Best-effort close of this thread's connection; pool threads die here.
            pass

        now = datetime.utcnow()
        sent = failed = 0
        for rid, status, err, att in results:
            if status == 'sent':
                db.execute("UPDATE email_records SET status='sent', error_msg='', attempts=?, sent_at=? WHERE id=?",
                           (att, now, rid))
                sent += 1
            elif status == 'failed':
                db.execute("UPDATE email_records SET status='failed', error_msg=?, attempts=? WHERE id=?",
                           (err, att, rid))
                failed += 1
            elif status == 'suppressed':
                # Caught by the final guard; ensure it is not sent.
                db.execute("UPDATE email_records SET status='suppressed', error_msg=?, attempts=? WHERE id=?",
                           (err, att, rid))
            else:  # retry later, exponential-ish backoff via attempts; remains pending
                db.execute("UPDATE email_records SET error_msg=?, attempts=? WHERE id=?", (err, att, rid))
        # Roll up counters for every affected job (native ? placeholders are
        # translated to %s for PostgreSQL by the wrapper).
        job_rows = db.execute(
            "SELECT DISTINCT job_id FROM email_records WHERE id IN (" +
            ','.join(['?'] * len(pending)) + ")", [r['id'] for r in pending]
        ).fetchall()
        for jr in job_rows:
            jid = jr['job_id']
            agg = db.execute(
                "SELECT COUNT(*) total, "
                "COALESCE(SUM(CASE WHEN status='sent' OR status='simulated' THEN 1 ELSE 0 END),0) sent, "
                "COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END),0) failed, "
                "COALESCE(SUM(CASE WHEN status='suppressed' THEN 1 ELSE 0 END),0) suppressed, "
                "COALESCE(SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END),0) pending "
                "FROM email_records WHERE job_id=?", (jid,)).fetchone()
            total, jsent, jfail, jsup, jpend = (agg['total'], agg['sent'], agg['failed'],
                                                agg['suppressed'], agg['pending'])
            if jpend > 0:
                jstatus = 'processing'
            elif jfail > 0:
                jstatus = 'completed_with_errors'
            else:
                jstatus = 'completed'
            db.execute("UPDATE email_jobs SET total=?, sent=?, failed=?, suppressed=?, status=?, finished_at=? "
                       "WHERE job_id=?", (total, jsent, jfail, jsup, jstatus,
                                          now if jstatus != 'processing' else None, jid))
        db.commit()
        return len(results)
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
    if (not email or not sig or not EMAIL_RE.match(email)
            or not _hmac.compare_digest(sig, _unsub_signature(email))):
        return ('', 404)  # uniform 404: never leak which addresses are valid
    _add_suppression(email, 'unsubscribe', 'List-Unsubscribe one-click')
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
        db.execute(
            "INSERT INTO email_suppressions (email, reason, detail, created_at) VALUES (?,?,?,?) "
            "ON CONFLICT(email) DO UPDATE SET reason=EXCLUDED.reason, "
            "detail=EXCLUDED.detail, created_at=EXCLUDED.created_at",
            (email, reason, (detail or '')[:500], datetime.utcnow())
        )
        db.commit()
        return True
    except Exception:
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
    _add_suppression(email, reason, data.get('detail') or 'Alta manual')
    return jsonify({'message': 'Correo agregado a la lista de supresion'})


@app.route('/api/email/suppressions/<int:sid>', methods=['DELETE'])
@admin_required
def email_suppressions_delete(sid):
    db = get_db()
    db.execute("DELETE FROM email_suppressions WHERE id=?", (sid,))
    db.commit()
    return jsonify({'message': 'Correo retirado de la lista de supresion'})


@app.route('/api/email/sns/callback', methods=['POST'])
def email_sns_callback():
    """Amazon SES SNS webhook: subscription confirmation + bounce/complaint
    notifications. Public (SNS signs messages; we validate shape, not the
    AWS signature). Addresses are added to the suppression list and their
    most recent in-flight email record is marked failed."""
    import json as _json
    try:
        payload = request.get_json(force=True, silent=True) or {}
    except Exception:
        return jsonify({'error': 'bad payload'}), 400
    mtype = payload.get('Type')
    if mtype == 'SubscriptionConfirmation':
        url = payload.get('SubscribeURL')
        if url and url.startswith('https://'):
            try:
                urllib.request.urlopen(url, timeout=10).read()
            except Exception:
                pass
        return jsonify({'message': 'subscribed'})
    if mtype != 'Notification':
        return jsonify({'message': 'ignored'})
    try:
        msg = _json.loads(payload.get('Message') or '{}')
    except Exception:
        return jsonify({'error': 'bad message'}), 400
    ntype = msg.get('notificationType')
    recipients = []
    reason = 'bounce'
    detail = ntype or ''
    if ntype == 'Bounce':
        reason = 'bounce'
        recipients = [b.get('emailAddress') for b in
                      (msg.get('bounce') or {}).get('bouncedRecipients', [])]
        detail = (msg.get('bounce') or {}).get('bounceType', 'Bounce')
    elif ntype == 'Complaint':
        reason = 'complaint'
        recipients = [c.get('emailAddress') for c in
                      (msg.get('complaint') or {}).get('complainedRecipients', [])]
        detail = 'Complaint'
    if recipients:
        with app.app_context():
            db = get_db()
            for addr in recipients:
                if _add_suppression(addr, reason, detail):
                    db.execute(
                        "UPDATE email_records SET status='failed', "
                        "error_msg=COALESCE(NULLIF(error_msg,''), ?) WHERE recipient_email=? AND status='sent'",
                        (f'SES {detail}', addr.strip().lower()))
            db.commit()
    return jsonify({'message': 'ok'})


# ----- Inbound email replies (SES Email receiving -> SNS) ------------------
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
        'sender_email': (saddr or '').strip(),
        'sender_name': (sname or '').strip(),
        'recipient_email': rcpt.strip(),
        'subject': subject.strip(),
        'body': body,
        'message_id': message_id,
    }


def _store_email_reply(db, info):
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
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (info['sender_email'], info['sender_name'], info['recipient_email'],
         info['subject'][:500], info['body'], original_record_id, created_by,
         contact_id, False, info['message_id'], now))
    db.commit()
    return getattr(cur, 'lastrowid', None)


@app.route('/api/email/inbound/sns', methods=['POST'])
def email_inbound_sns():
    """Public webhook for SES Email receiving -> SNS. The receipt rule must use
    an SNS action with 'Include original email headers' (raw content) enabled."""
    import json as _json
    try:
        payload = request.get_json(force=True, silent=True) or {}
    except Exception:
        return jsonify({'error': 'bad payload'}), 400
    mtype = payload.get('Type')
    if mtype == 'SubscriptionConfirmation':
        url = payload.get('SubscribeURL')
        if url and url.startswith('https://'):
            try:
                urllib.request.urlopen(url, timeout=10).read()
            except Exception:
                pass
        return jsonify({'message': 'subscribed'})
    if mtype != 'Notification':
        return jsonify({'message': 'ignored'})

    content = payload.get('content')
    if not content:
        # Some configurations wrap the raw mail inside the SNS Message JSON.
        try:
            inner = _json.loads(payload.get('Message') or '{}')
            content = inner.get('content') or inner.get('rawMessage')
        except Exception:
            content = None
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
        rid = _store_email_reply(db, info)
    return jsonify({'message': 'stored' if rid else 'duplicate', 'id': rid})


@app.route('/api/email/replies', methods=['GET'])
@login_required
def email_replies_api():
    """List inbound replies with the same role scope as outbound records."""
    db = get_db()
    user = g.user
    page = max(1, int(request.args.get('page', 1)))
    per_page = min(200, max(1, int(request.args.get('per_page', 20))))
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
    offset = (page - 1) * per_page
    rows = db.execute(
        "SELECT x.*, er.subject AS original_subject, er.sent_at AS original_sent_at, "
        "er.created_at AS original_created_at, er.from_email AS original_from_email, "
        "er.app_name AS original_app_name, uu.username AS sent_by_username, "
        "ct.name AS contact_name, ct.phone AS contact_phone, ct.email AS contact_email, "
        "ct.app_name AS contact_app "
        "FROM email_replies x "
        "LEFT JOIN email_records er ON er.id = x.original_record_id "
        "LEFT JOIN users uu ON uu.id = er.created_by "
        "LEFT JOIN contacts ct ON ct.id = x.contact_id "
        f"WHERE {where} ORDER BY x.id DESC LIMIT ? OFFSET ?",
        params + [per_page, offset]).fetchall()
    unread = db.execute(
        "SELECT COUNT(*) AS n FROM email_replies x WHERE " + where + " AND x.is_read = ?",
        params + [False]).fetchone()['n']
    # Auto-resolve a matching contact by sender email for replies not explicitly
    # linked (so every reply surfaces its contact without manual action). Prefer a
    # contact whose app matches the original outbound app, else the lowest id.
    rows = [dict(r) for r in rows]
    missing_ids = [r['id'] for r in rows if not r['contact_id'] and r['sender_email']]
    resolved = {}
    if missing_ids:
        emails = sorted({(r['sender_email'] or '').strip().lower() for r in rows if not r['contact_id'] and r['sender_email']})
        if emails:
            ph = ','.join('?' * len(emails))
            cands = db.execute(
                f"SELECT id, name, phone, email, app_name FROM contacts "
                f"WHERE LOWER(email) IN ({ph})", emails).fetchall()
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
            cands = db.execute(
                "SELECT id, name, phone, email, app_name FROM contacts "
                "WHERE LOWER(email)=? ORDER BY id", [eml]).fetchall()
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
    db = get_db()
    user = g.user
    page = max(1, int(request.args.get('page', 1)))
    per_page = min(200, max(1, int(request.args.get('per_page', 20))))
    search = request.args.get('search', '').strip()
    status = request.args.get('status', '').strip()
    date_from, date_to = date_range_params()
    scope = request.args.get('scope', 'auto').strip()
    mode = scope if scope in ('own', 'team') else 'auto'
    where, params = _email_scope_where(user, 'r', mode)
    team_where, team_params = _resolve_team_scope_filter(
        request.args.get('team', '').strip(), request.args.get('sender', '').strip(),
        user['id'], user['role'])
    if team_where:
        where += " AND " + team_where
        params += team_params
    if search:
        where += " AND (r.recipient_email LIKE ? OR r.contact_name LIKE ? OR r.subject LIKE ?)"
        params += [f'%{search}%'] * 3
    if status in ('sent', 'simulated', 'failed', 'pending', 'suppressed'):
        where += " AND r.status = ?"
        params.append(status)
    if date_from or date_to:
        _lo_em, _hi_em = ve_day_utc_bounds(date_from, date_to)
        if _lo_em:
            where += " AND r.created_at >= ?"
            params.append(_lo_em)
        if _hi_em:
            where += " AND r.created_at < ?"
            params.append(_hi_em)
    total = db.execute(f"SELECT COUNT(*) AS total FROM email_records r WHERE {where}", params).fetchone()['total']
    offset = (page - 1) * per_page
    rows = db.execute(
        f"SELECT r.*, u.username AS sender_username, u.full_name AS sender_full_name "
        f"FROM email_records r LEFT JOIN users u ON u.id=r.created_by "
        f"WHERE {where} ORDER BY r.created_at DESC LIMIT ? OFFSET ?",
        params + [per_page, offset]
    ).fetchall()
    out_records = [_row_with_dates(r, ('created_at', 'sent_at')) for r in rows]
    return jsonify({
        'records': out_records, 'total': total, 'page': page,
        'per_page': per_page, 'total_pages': (total + per_page - 1) // per_page,
    })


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
    # Billing: a record is billed once (1 email = 1 billing unit) when actually
    # sent (status='sent', NOT simulated). Cost = global unit_price * sent count
    # (facturacion global, no por pais). Simulated/pending/failed/suppressed are
    # excluded so pre-configuration test sends don't inflate the total.
    unit_price = get_email_unit_price()
    sent_count = db.execute(
        f"SELECT COUNT(*) AS n FROM email_records r WHERE {where} AND r.status='sent'",
        params
    ).fetchone()
    sent_n = int(sent_count['n'] or 0)
    total_cost = round(unit_price * sent_n, 6)
    return jsonify({
        'total': total, 'sent': sent, 'failed': failed,
        'pending': pending, 'suppressed': suppressed,
        'success_rate': round(sent * 100.0 / total, 1) if total else 0.0,
        'configured': is_email_configured(),
        'cost': total_cost,
        'unit_price': unit_price,
        'last_7_days': [{'date': r['d'], 'count': int(r['n'] or 0)} for r in chart],
    })


# init_db() runs migrations that query schema via get_db()/table_columns(),
# which require a Flask app context (they read flask.g). At import time there
# is no request context, so wrap the call explicitly: without this, on a
# fresh install every migration silently fails with "Working outside of
# application context" and the users table is left missing login-columns,
# breaking login with a 500.
with app.app_context():
    init_db()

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
