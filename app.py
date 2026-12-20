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
from types import SimpleNamespace

from core.assets import panel_assets
from core import time_utils
from core.time_utils import REPORT_TZ, REPORT_TZ_CHOICES, VE_TZ, ve_day_utc_bounds, _today_range_sql
from core.http_utils import date_range_params, json_body, pagination_params, parse_unit_price
from core import errors
from functools import wraps
import access_policy
from database.core import Database, CursorWrapper, translate
from database import connections, provider_secrets
from reports import api as reports_api
from mailer import api as mailer_api
from voice import api as voice_api
from staff import api as staff_api
from staff import schema as staff_schema
import work_watch
from users import api as users_api
from users.batch import _lock_batch, _password_file
from users.permissions import (AVAILABLE_PAGES, ADMIN_ONLY_PAGES, DEFAULT_ROLE_PERMISSIONS,
                               AUTO_GRANT_PAGES, RETIRED_PAGE_IDS, ROLE_MENU_IDS, ROLE_MENU_KEY)
from contacts import api as contacts_api
import business_policy
import infinity_archive
import report_refresh
import sys
from flask import Flask, request, jsonify, render_template, session, g, send_from_directory, send_file, redirect, Response
from flask import has_request_context
from database.locks import advisory_lock, job_lock, lock_users
from auth.passwords import MAX_PASSWORD_LENGTH, hash_batch, hash_password, verify_and_upgrade
from auth.security import configure as configure_security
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

configure_security(app)

# Ensure instance folder exists
os.makedirs(app.instance_path, exist_ok=True)

def _log_error(cause):
    return errors.log_error(cause, logger=app.logger)


@app.errorhandler(500)
def internal_error(exc):
    return errors.internal_error(exc, logger=app.logger)


@app.errorhandler(provider_secrets.SecretError)
def provider_key_error(exc):
    return jsonify(error='Revise la clave de proveedores', error_id=_log_error(exc)), 503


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
def tz_date_expr(col, offset_hours=None):
    return time_utils.tz_date_expr(col, offset_hours, db_type=get_db_type())


def _halfhour_bucket_expr(col, offset_hours=None):
    return time_utils._halfhour_bucket_expr(col, offset_hours, db_type=get_db_type())


def db_error(exc, db=None):
    """Uniform 500 DB-error response with best-effort rollback."""
    try:
        (db or get_db()).rollback()
    except Exception:
        pass
    return internal_error(exc)


def log_send(action, details, status='success'):
    """Append a row to the send_logs audit table and commit."""
    db = get_db()
    db.execute(
        "INSERT INTO send_logs (action, details, status) VALUES (?, ?, ?)",
        (action, details, status)
    )
    db.commit()


def table_columns(table):
    """Return the ordered column names of a table on the current backend."""
    db = get_db()
    if db.db_type == 'postgres':
        rows = db.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND table_name=? ORDER BY ordinal_position", (table,)).fetchall()
        return [r['column_name'] if isinstance(r, dict) else r[0] for r in rows]
    return [r[1] for r in db.execute(f"PRAGMA table_info({table})").fetchall()]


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


_BIND_TABLE = re.compile(r'\s*(?:INSERT\s+INTO|DELETE\s+FROM|UPDATE)\s+(extensions|business_access|users)\b', re.I)
_BIND_FIELD = re.compile(r'\b(extnumber|role|team_creator_id|country|is_active|deleted_at|username)\b', re.I)
_WHERE = re.compile(r'\bWHERE\b', re.I)


class DBWrapper(Database):
    def before_execute(self, query):
        if self.binding_change or query.lstrip()[:6].upper() == 'SELECT':
            return
        match = _BIND_TABLE.match(query)
        if match and (match[1].lower() != 'users' or _BIND_FIELD.search(_WHERE.split(query, 1)[0])):
            self.binding_change = True

    def before_binding_commit(self):
        infinity_archive.capture(SimpleNamespace(
            _normalize_extnumber=_normalize_extnumber, normalize_country=normalize_country), self)


# Preserve the existing per-worker handle for tools using isolated schemas.
_pg_pool = None
_pg_init_lock = threading.Lock()


def _get_pg_pool():
    global _pg_pool
    with _pg_init_lock:
        if _pg_pool is None:
            _pg_pool = connections.new_pool(app.config['DATABASE_URL'])
        return _pg_pool


def get_db():
    if 'db' not in g:
        db_type = get_db_type()
        if db_type == 'postgres':
            pool = _get_pg_pool()
            g.db = DBWrapper(connections.borrow(pool), db_type)
            g.db.pool = g._db_from_pool = pool
            if (has_request_context() and request.method == 'GET' and request.endpoint
                    and ('report' in request.endpoint or 'export' in request.endpoint
                         or request.endpoint.endswith(('_stats', '_settlement', '_overview')))):
                g.db.execute("SET LOCAL statement_timeout='60s'")
        else:
            g.db = DBWrapper(connections.sqlite(app.config['DATABASE']), db_type)
    return g.db


@app.teardown_appcontext
def close_db(exception):
    db = g.pop('db', None)
    pool = g.pop('_db_from_pool', None)
    if db is not None and not db.discarded:
        if pool is not None:
            connections.release(pool, db.conn)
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
                password TEXT DEFAULT '',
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
                api_pwd TEXT DEFAULT '',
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
                voice_accesskey TEXT DEFAULT '',
                from_number VARCHAR(100) DEFAULT '',
                dest_prefix VARCHAR(20) DEFAULT '',
                voice_scheme VARCHAR(10) NOT NULL DEFAULT 'https',
                voice_token TEXT DEFAULT '',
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
            pw_hash = hash_password('admin123')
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
                            (old[0] or '', old[1] or '', provider_secrets.seal('sms_api_configs.api_pwd', old[2] or ''), old[3] or ''))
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
                    (name, cc, provider, domain, appid, provider_secrets.seal('voice_configs.voice_accesskey', accesskey),
                     from_num, provider_secrets.seal('voice_configs.voice_token', token), token_exp)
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
            pw_hash = hash_password('admin123')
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
                    (name, cc, provider, domain, appid, provider_secrets.seal('voice_configs.voice_accesskey', accesskey),
                     from_num, provider_secrets.seal('voice_configs.voice_token', token), token_exp)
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
                        (old_config['domain'] or '', old_config['spid'] or '', provider_secrets.seal('sms_api_configs.api_pwd', old_config['api_pwd'] or ''), old_config['sender_name'] or ''))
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


def _make_sms_price_resolver(db):
    """Request-scoped per-account SMS unit-price resolver.

    Same semantics as get_sms_unit_price_for() (own users.country, else the
    team_config default country, else the global price), but bulk-loads
    users.country and both price sources once per request."""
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
    # First row by id in each source, billing prices before provider defaults.
    country_price = {}
    for source in ('sms_billing_prices WHERE is_active=1', 'sms_api_configs'):
        seen = set()
        for row in db.execute(f"SELECT country, unit_price FROM {source} ORDER BY id").fetchall():
            code = (row['country'] or '').upper()
            if code in seen or code in country_price:
                continue
            seen.add(code)
            try:
                country_price[code] = round(float(row['unit_price']), 6)
            except (ValueError, TypeError):
                continue
    global_price = get_sms_unit_price(db)

    def price_for(uid):
        c = users_country.get(uid, '') or team_default
        price = country_price.get(c, 0) if c else 0
        return price if price > 0 else global_price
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


_SUPPORTED_COUNTRIES = ('mx', 'co', 'pe', 'ar')


def normalize_country(country):
    """Normalize a country code to one of mx/co/pe/ar or ''."""
    c = (country or '').strip().lower()
    return c if c in _SUPPORTED_COUNTRIES else ''


# International calling codes used to strip a leading country code before
# applying a per-trunk dial-plan prefix (see infin8linx_make_call).
_COUNTRY_CALLING_CODES = {'mx': '52', 'co': '57', 'pe': '51', 'ar': '54'}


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
                _sync_services(), request.headers['X-Report-Refresh'] == 'start',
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
        **panel_assets(app.static_folder),
        app_environment=app.config['APP_ENVIRONMENT'],
        app_label=app.config['APP_LABEL'],
    )


@app.route('/panel')
@app.route('/login')
def panel():
    return render_template(
        'index.html',
        **panel_assets(app.static_folder),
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
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    username = data.get('username')
    password = data.get('password')
    username = username.strip() if isinstance(username, str) else ''
    if not isinstance(password, str):
        password = ''
    if not username or not password or len(password) > MAX_PASSWORD_LENGTH or re.search(r'[\x00\ud800-\udfff]', username + password):
        return jsonify({'error': 'Usuario y contrasena son requeridos'}), 400
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE username=? AND deleted_at IS NULL", (username,)).fetchone()
    valid, upgraded = verify_and_upgrade(user['password_hash'], password) if user else (False, None)
    if not valid:
        return jsonify({'error': 'Credenciales invalidas'}), 401
    if not user['is_active']:
        return jsonify({'error': 'Cuenta desactivada. Contacte al administrador.'}), 403

    # Single-session policy: generate a new token for this login.
    # Any older session with a different token is invalidated.
    session_token = secrets.token_urlsafe(32)

    # Record login IP and rotate session token
    login_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
    changed = db.execute(
        "UPDATE users SET last_login_ip=?, last_login_at=datetime('now'), session_token=?"
        + (", password_hash=?" if upgraded else "")
        + " WHERE id=? AND deleted_at IS NULL AND is_active=1 AND password_hash=?",
        (login_ip, session_token) + ((upgraded,) if upgraded else ()) + (user['id'], user['password_hash'])
    )
    if not changed.rowcount:
        session.clear()
        return jsonify({'error': 'Credenciales invalidas'}), 401
    work_watch.pulse(db, user, work_watch.now_ms(), login=True)
    db.commit()
    session.update(user_id=user['id'], role=user['role'], session_token=session_token,
                   login_ms=work_watch.now_ms())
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


# Shared team visibility for contacts, messaging and reports.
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


def _phone_digits_tail(phone, n=10):
    """Return the last n digits of a phone number for loose matching."""
    digits = re.sub(r'\D', '', str(phone or ''))
    return digits[-n:] if len(digits) >= n else digits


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
    lock_users(db, user_id)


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


def _job_wait(stop, seconds):
    if stop is None:
        time.sleep(seconds)
        return False
    return stop.wait(seconds)


def _sms_pending_recovery_loop(stop=None):
    while not _job_wait(stop, RECOVERY_INTERVAL_SECONDS):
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
                    pcur.execute("SET LOCAL statement_timeout='60s'")
                    pcur.execute(*translate(count_sql, params))
                    count = pcur.fetchone()[0]
                cursor = conn.cursor(name='record_export', cursor_factory=RealDictCursor)
                cursor.execute(*translate(sql, params + [export_limit]))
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
    try:
        with job_lock(db, SMS_RETENTION_LOCK_ID, 'sms_retention', transaction=True) as lock_acquired:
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
        return {'deleted': 0, 'retention_days': days, 'enabled': True, 'error': 'Error de limpieza', 'error_id': _log_error(exc)}


def sms_retention_loop(stop=None):
    """Background worker: delete old sms_records every 6 hours when enabled."""
    app.logger.info('[sms-retention] background loop started')
    delay = 30
    while not _job_wait(stop, delay):
        delay = 21600
        try:
            with app.app_context():
                days = int(os.environ.get('SMS_RETENTION_DAYS', '0') or 0)
                if days > 0:
                    run_sms_retention('scheduler')
        except Exception as exc:
            app.logger.warning('[sms-retention] loop error: %s', exc)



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
    with job_lock(db, DR_LOCK_ID, 'sms_dr_sync') as lock_acquired:
        if not lock_acquired:
            return {'skipped': 'lock'}

        return _sms_dr_sync_impl(triggered_by, backfill=backfill, max_records=max_records)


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
        return internal_error(exc)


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
            with advisory_lock(db, 'sms_platform_auto_billing') as acquired:
                if acquired and _setting_get(BILLING_RULE_VERSION_KEY) != BILLING_RULE_VERSION:
                    _drain_billing_recompute()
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
        return internal_error(exc)


def sms_dr_loop(stop=None):
    """Background worker: reconcile delivery reports every 5 minutes."""
    delay = 20
    while not _job_wait(stop, delay):
        delay = 300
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


def _archive_reader():
    return SimpleNamespace(_real_infin8linx_rows=_real_infin8linx_rows, _utc_to_ve=_utc_to_ve)


def _sync_services():
    return SimpleNamespace(
        app=app, get_db=get_db, _real_infin8linx_rows=_real_infin8linx_rows,
        _normalize_extnumber=_normalize_extnumber, normalize_country=normalize_country,
        _parse_cdr_datetime=_parse_cdr_datetime, _voice_id=_voice_id,
        _voice_server_tz_hours=_voice_server_tz_hours, _infinity_walk_records=_infinity_walk_records,
        get_voice_config=get_voice_config, _infinity_ready=_infinity_ready,
        _voice_cfg_to_dict=_voice_cfg_to_dict)


def _audit_infinity(day):
    reader = _archive_reader()
    reader.app = app
    reader.get_db = get_db
    reader._settlement_report = _settlement_report
    reader.ve_day_utc_bounds = ve_day_utc_bounds
    reader.access_policy = SimpleNamespace(voice_members=access_policy.voice_members)
    return infinity_archive.audit_day(reader, day)


def audit_member_routes():
    from cli import audit_member_routes as audit
    return audit(get_db(), normalize_country=normalize_country,
                 get_sms_config_for_country=get_sms_config_for_country, member_sms_quota=member_sms_quota,
                 get_team_sms_config=get_team_sms_config, normalize_extnumber=_normalize_extnumber,
                 resolve_voice_config=resolve_voice_config, voice_binding_valid=_voice_binding_valid,
                 infinity_ready=_infinity_ready)


# Voice services share a single per-app cache. Keep the legacy tuning hooks.
_last_cache_gc = time.time()


def _set_voice_cache_gc(stamp):
    global _last_cache_gc
    _last_cache_gc = stamp


_voice = voice_api.install(app, SimpleNamespace(
    clock=lambda: datetime,
    last_gc=lambda: _last_cache_gc,
    set_last_gc=_set_voice_cache_gc,
    cache_rows_max=lambda: VOICE_CDR_CACHE_ROWS_MAX,
    COUNTRY_LABELS=COUNTRY_LABELS,
    _COUNTRY_CALLING_CODES=_COUNTRY_CALLING_CODES,
    _extensions_mark_assigned=lambda *a, **kw: _extensions_mark_assigned(*a, **kw),
    _infinity_walk_records=lambda *a, **kw: _infinity_walk_records(*a, **kw),
    _is_group_lead=lambda *a, **kw: _is_group_lead(*a, **kw),
    _lock_batch=lambda *a, **kw: _lock_batch(*a, **kw),
    _log_error=_log_error,
    _real_infin8linx_rows=lambda *a, **kw: _real_infin8linx_rows(*a, **kw),
    _role_menu=lambda *a, **kw: _role_menu(*a, **kw),
    _routed_recipients=_routed_recipients,
    _scope_where=_scope_where,
    _scope_where_unnamed=_scope_where_unnamed,
    _voice_cdr_require_infinity=lambda *a, **kw: _voice_cdr_require_infinity(*a, **kw),
    _voice_server_tz_hours=lambda *a, **kw: _voice_server_tz_hours(*a, **kw),
    admin_required=admin_required,
    apply_template_vars=apply_template_vars,
    build_contact_template_cache=build_contact_template_cache,
    get_db=lambda *a, **kw: get_db(*a, **kw),
    get_db_type=get_db_type,
    get_voice_config=lambda *a, **kw: get_voice_config(*a, **kw),
    infin8linx_get_record_url=lambda *a, **kw: infin8linx_get_record_url(*a, **kw),
    infin8linx_get_records=lambda *a, **kw: infin8linx_get_records(*a, **kw),
    infin8linx_get_token=lambda *a, **kw: infin8linx_get_token(*a, **kw),
    infin8linx_hangup=lambda *a, **kw: infin8linx_hangup(*a, **kw),
    infin8linx_make_call=lambda *a, **kw: infin8linx_make_call(*a, **kw),
    log_send=log_send,
    login_required=login_required,
    manager_required=manager_required,
    normalize_country=normalize_country,
    normalize_phone=normalize_phone,
    resolve_voice_config=lambda *a, **kw: resolve_voice_config(*a, **kw),
    tz_date_expr=tz_date_expr,
    voice_place_call=lambda *a, **kw: voice_place_call(*a, **kw),
))
EXT_COUNTRIES = _voice.EXT_COUNTRIES
VOICE_CDR_CACHE_MAX = _voice.VOICE_CDR_CACHE_MAX
VOICE_CDR_CACHE_ROWS_MAX = _voice.VOICE_CDR_CACHE_ROWS_MAX
VOICE_CDR_CACHE_SKIP_ROWS = _voice.VOICE_CDR_CACHE_SKIP_ROWS
VOICE_CDR_CACHE_TTL = _voice.VOICE_CDR_CACHE_TTL
VOICE_STATUS_LABELS = _voice.VOICE_STATUS_LABELS
_CDR_LIST_KEYS = _voice._CDR_LIST_KEYS
_CDR_TOTAL_KEYS = _voice._CDR_TOTAL_KEYS
_INFIN_TOKEN_CACHE = _voice._INFIN_TOKEN_CACHE
_VOICE_CDR_DIR_LABEL = _voice._VOICE_CDR_DIR_LABEL
_VOICE_CDR_HANGUP_LABEL = _voice._VOICE_CDR_HANGUP_LABEL
_VOICE_CDR_MAX_ROWS = _voice._VOICE_CDR_MAX_ROWS
_VOICE_CDR_METHOD_LABEL = _voice._VOICE_CDR_METHOD_LABEL
_VOICE_MATCH_WINDOW = _voice._VOICE_MATCH_WINDOW
_append_voice_accounts_csv = _voice._append_voice_accounts_csv
_bulk_insert_extensions = _voice._bulk_insert_extensions
_cdr_report_dates = _voice._cdr_report_dates
_extensions_allocate = _voice._extensions_allocate
_extensions_mark_assigned = _voice._extensions_mark_assigned
_extensions_release = _voice._extensions_release
_extensions_seed_from_config = _voice._extensions_seed_from_config
_extensions_table_ready = _voice._extensions_table_ready
_filter_voice_accounts = _voice._filter_voice_accounts
_find_user_by_extnumber = _voice._find_user_by_extnumber
_free_extensions = _voice._free_extensions
_get_extension_pool = _voice._get_extension_pool
_infinity_ready = _voice._infinity_ready
_infinity_walk_records = _voice._infinity_walk_records
_map_infinity_cdr_status = _voice._map_infinity_cdr_status
_normalize_extnumber = _voice._normalize_extnumber
_parse_cdr_datetime = _voice._parse_cdr_datetime
_parse_cdr_result = _voice._parse_cdr_result
_parse_extension_pool = _voice._parse_extension_pool
_parse_infin_login_response = _voice._parse_infin_login_response
_persist_voice_scheme_and_token = _voice._persist_voice_scheme_and_token
_phone_country = _voice._phone_country
_real_infin8linx_rows = _voice._real_infin8linx_rows
_token_cache_key = _voice._token_cache_key
_token_db_columns = _voice._token_db_columns
_utc_to_ve = _voice._utc_to_ve
_voice_account_label = _voice._voice_account_label
_voice_api_url = _voice._voice_api_url
_voice_bill_outcome = _voice._voice_bill_outcome
_voice_bill_time = _voice._voice_bill_time
_voice_binding_valid = _voice._voice_binding_valid
_voice_cache_get = _voice._voice_cache_get
_voice_cache_set = _voice._voice_cache_set
_voice_cache_total_rows = _voice._voice_cache_total_rows
_voice_cdr_cache = _voice._voice_cdr_cache
_voice_cdr_cache_lock = _voice._voice_cdr_cache_lock
_voice_cdr_callback_url = _voice._voice_cdr_callback_url
_voice_cdr_csv = _voice._voice_cdr_csv
_voice_cdr_require_infinity = _voice._voice_cdr_require_infinity
_voice_cdr_window = _voice._voice_cdr_window
_voice_cfg_to_dict = _voice._voice_cfg_to_dict
_voice_db_dt = _voice._voice_db_dt
_voice_espera_seg = _voice._voice_espera_seg
_voice_find_record = _voice._voice_find_record
_voice_id = _voice._voice_id
_voice_invalidate_cdr_cache = _voice._voice_invalidate_cdr_cache
_voice_match_bill = _voice._voice_match_bill
_voice_owner_fields = _voice._voice_owner_fields
_voice_probe_host = _voice._voice_probe_host
_voice_report_bills = _voice._voice_report_bills
_voice_save_bill = _voice._voice_save_bill
_voice_server_tz_hours = _voice._voice_server_tz_hours
_voice_ts_to_ve = _voice._voice_ts_to_ve
_voice_ve_bounds = _voice._voice_ve_bounds
add_extensions = _voice.add_extensions
admin_voice_extension_summary = _voice.admin_voice_extension_summary
admin_voice_report = _voice.admin_voice_report
agent_voice = _voice.agent_voice
allocate_extension = _voice.allocate_extension
delete_extension = _voice.delete_extension
download_extensions_template = _voice.download_extensions_template
get_voice_config = _voice.get_voice_config
infin8linx_get_record_url = _voice.infin8linx_get_record_url
infin8linx_get_records = _voice.infin8linx_get_records
infin8linx_get_token = _voice.infin8linx_get_token
infin8linx_hangup = _voice.infin8linx_hangup
infin8linx_make_call = _voice.infin8linx_make_call
infin8linx_pick_extension = _voice.infin8linx_pick_extension
is_voice_configured = _voice.is_voice_configured
list_extensions = _voice.list_extensions
list_voice_configs = _voice.list_voice_configs
my_extension = _voice.my_extension
parse_infinity_time = _voice.parse_infinity_time
refill_extensions = _voice.refill_extensions
resolve_voice_config = _voice.resolve_voice_config
voice_cdr_callback = _voice.voice_cdr_callback
voice_cdr_countries = _voice.voice_cdr_countries
voice_cdr_export = _voice.voice_cdr_export
voice_cdr_recording_url = _voice.voice_cdr_recording_url
voice_cdr_status_callback = _voice.voice_cdr_status_callback
voice_create_config = _voice.voice_create_config
voice_delete_config = _voice.voice_delete_config
voice_extension_stats = _voice.voice_extension_stats
voice_extension_summary = _voice.voice_extension_summary
voice_filter_bounds = _voice.voice_filter_bounds
voice_get_config = _voice.voice_get_config
voice_hangup_route = _voice.voice_hangup_route
voice_list_records = _voice.voice_list_records
voice_monitor = _voice.voice_monitor
voice_place_call = _voice.voice_place_call
voice_place_call_route = _voice.voice_place_call_route
voice_query_status = _voice.voice_query_status
voice_query_status_route = _voice.voice_query_status_route
voice_recording_url = _voice.voice_recording_url
voice_test_config = _voice.voice_test_config
voice_update_config = _voice.voice_update_config


_users = users_api.install(app, SimpleNamespace(
    COUNTRY_LABELS=COUNTRY_LABELS, ROLE_LABELS=ROLE_LABELS, _SUPPORTED_COUNTRIES=_SUPPORTED_COUNTRIES,
    _extensions_mark_assigned=lambda *args, **kw: _extensions_mark_assigned(*args, **kw),
    _extensions_release=_extensions_release,
    _extensions_seed_from_config=_extensions_seed_from_config,
    _extensions_table_ready=_extensions_table_ready, _free_extensions=_free_extensions,
    _get_extension_pool=_get_extension_pool, _normalize_extnumber=_normalize_extnumber,
    _phone_country=_phone_country, _scope_user_ids=_scope_user_ids, _setting_get=_setting_get,
    _setting_set=_setting_set, _team_scope_owner_id=_team_scope_owner_id, _utc_to_ve=_utc_to_ve,
    admin_required=admin_required, allocate_extension=lambda *args, **kw: allocate_extension(*args, **kw),
    db_error=db_error,
    generate_password=generate_password, get_db_type=get_db_type,
    get_sms_config_for_country=get_sms_config_for_country, hash_password=hash_password,
    invalidate_stats_cache=invalidate_stats_cache, lock_user_row=lock_user_row,
    login_required=login_required, manager_required=manager_required, normalize_country=normalize_country,
    get_db=lambda: get_db(),
    # Resolve at call time for credential delivery and post-hash session revalidation.
    hash_batch=lambda passwords: hash_batch(passwords),
    _lock_batch=lambda *args: _lock_batch(*args),
    _password_file=lambda rows: _password_file(rows),
))
_agent_pages = _users._agent_pages
_is_group_lead = _users._is_group_lead
_role_menu = _users._role_menu
get_user_categories = _users.get_user_categories
_users_for_export = _users._users_for_export
_bulk_create_users_core = _users._bulk_create_users_core
_create_batch = _users._create_batch
_build_users_workbook = _users._build_users_workbook
_parse_excel_users = _users._parse_excel_users

# Contact scope is registered next. Resolve it and the transport hooks at call time.
_mailer = mailer_api.install(app, SimpleNamespace(
    email_workers=lambda: EMAIL_WORKERS,
    get_email_config=lambda: get_email_config(),
    email_paused=lambda cfg: email_paused(cfg),
    _test_recipient_allowed=lambda cfg, to: _test_recipient_allowed(cfg, to),
    _add_suppression=lambda *a, **kw: _add_suppression(*a, **kw),
    _contact_scope_for_group=lambda *a, **kw: _contact_scope_for_group(*a, **kw),
    _contact_stats_map=lambda *a, **kw: _contact_stats_map(*a, **kw),
    _contact_visible_where=lambda *a, **kw: _contact_visible_where(*a, **kw),
    _export_records=_export_records,
    _fmt_money=_fmt_money,
    _job_wait=_job_wait,
    _log_error=_log_error,
    _phone_digits_tail=_phone_digits_tail,
    _record_list=_record_list,
    _row_with_dates=_row_with_dates,
    _scope_where=_scope_where,
    _setting_set=_setting_set,
    _short_link_base=lambda *a, **kw: _short_link_base(*a, **kw),
    admin_required=admin_required,
    count_today_emails=count_today_emails,
    effective_daily_email_limit=effective_daily_email_limit,
    get_db=lambda *a, **kw: get_db(*a, **kw),
    has_page_permission=has_page_permission,
    invalidate_stats_cache=invalidate_stats_cache,
    lock_user_row=lambda *a, **kw: lock_user_row(*a, **kw),
    login_required=login_required,
    manager_required=manager_required,
    send_email_via_smtp=lambda *a, **kw: send_email_via_smtp(*a, **kw),
    shorten_payment_link=lambda *a, **kw: shorten_payment_link(*a, **kw),
))
EMAIL_MAX_ATTEMPTS = _mailer.EMAIL_MAX_ATTEMPTS
EMAIL_PAUSED = _mailer.EMAIL_PAUSED
EMAIL_PROVIDER_PRESETS = _mailer.EMAIL_PROVIDER_PRESETS
EMAIL_QUEUE_LOCK_ID = _mailer.EMAIL_QUEUE_LOCK_ID
EMAIL_QUEUE_POLL_SECONDS = _mailer.EMAIL_QUEUE_POLL_SECONDS
EMAIL_RATE_PER_SEC = _mailer.EMAIL_RATE_PER_SEC
EMAIL_RE = _mailer.EMAIL_RE
EMAIL_WORKERS = _mailer.EMAIL_WORKERS
test_email_config_api = app.view_functions["test_email_config_api"]
_PersistentSmtp = _mailer._PersistentSmtp
_add_suppression = _mailer._add_suppression
_app_senders_map = _mailer._app_senders_map
_build_email_message = _mailer._build_email_message
_email_scope_where = _mailer._email_scope_where
_mail_amounts = _mailer._mail_amounts
_mail_baseline = _mailer._mail_baseline
_mail_micros = _mailer._mail_micros
_parse_inbound_email = _mailer._parse_inbound_email
_process_email_queue_once = _mailer._process_email_queue_once
_process_locked_emails = _mailer._process_locked_emails
_sender_scope = _mailer._sender_scope
_sender_team_clause = _mailer._sender_team_clause
_store_email_reply = _mailer._store_email_reply
_test_recipient_allowed = _mailer._test_recipient_allowed
_unsub_cipher = _mailer._unsub_cipher
_unsub_signature = _mailer._unsub_signature
_unsub_url = _mailer._unsub_url
email_paused = _mailer.email_paused
email_queue_loop = _mailer.email_queue_loop
get_email_config = _mailer.get_email_config
get_email_config_row = _mailer.get_email_config_row
get_email_fixed_template = _mailer.get_email_fixed_template
get_email_fixed_template_row = _mailer.get_email_fixed_template_row
get_email_unit_price = _mailer.get_email_unit_price
is_email_configured = _mailer.is_email_configured
send_email_via_smtp = _mailer.send_email_via_smtp

_contacts = contacts_api.install(app, SimpleNamespace(
    AUTO_CLEAR_LOCK_ID=AUTO_CLEAR_LOCK_ID, UNCATEGORIZED_RETENTION_DAYS=UNCATEGORIZED_RETENTION_DAYS,
    _contact_country=_contact_country, _contact_phone=_contact_phone, _job_wait=_job_wait,
    _log_error=_log_error, _parse_hhmm=_parse_hhmm, _phone_digits_tail=_phone_digits_tail,
    _row_with_dates=_row_with_dates, _scope_where=_scope_where, _scope_where_unnamed=_scope_where_unnamed,
    _sender_scope=_sender_scope, _sender_team_clause=_sender_team_clause, _setting_get=_setting_get,
    _setting_set=_setting_set, _team_member_ids=_team_member_ids,
    _team_scope_owner_id=_team_scope_owner_id, admin_required=admin_required, get_db_type=get_db_type,
    has_page_permission=has_page_permission, internal_error=internal_error, lock_user_row=lock_user_row,
    log_send=log_send, login_required=login_required,
    get_db=lambda: get_db(),
))
_contact_scope_for_group = _contacts._contact_scope_for_group
_contact_stats_map = _contacts._contact_stats_map
_contact_visible_where = _contacts._contact_visible_where
_group_visible_where = _contacts._group_visible_where
_group_assignable = _contacts._group_assignable
import_contacts = _contacts.import_contacts
_auto_clear_loop = _contacts._auto_clear_loop
run_auto_clear_contacts = _contacts.run_auto_clear_contacts
get_auto_clear_config = _contacts.get_auto_clear_config
set_auto_clear_config = _contacts.set_auto_clear_config

_reports = reports_api.install(app, SimpleNamespace(
    Alignment=Alignment,
    Font=Font,
    OPENPYXL_AVAILABLE=OPENPYXL_AVAILABLE,
    PatternFill=PatternFill,
    ROLE_LABELS=ROLE_LABELS,
    Workbook=Workbook,
    _archive_reader=lambda *args, **kw: _archive_reader(*args, **kw),
    _date_range_sql=_date_range_sql,
    _email_scope_where=_email_scope_where,
    _halfhour_bucket_expr=_halfhour_bucket_expr,
    _log_error=_log_error,
    _mail_amounts=_mail_amounts,
    _mail_baseline=_mail_baseline,
    _mail_micros=_mail_micros,
    _make_sms_price_resolver=_make_sms_price_resolver,
    _phone_digits_tail=_phone_digits_tail,
    _real_infin8linx_rows=lambda *args, **kw: _real_infin8linx_rows(*args, **kw),
    _scope_user_ids=_scope_user_ids,
    _team_scope_owner_id=_team_scope_owner_id,
    _unassigned_sms_price=_unassigned_sms_price,
    _utc_to_ve=_utc_to_ve,
    _voice_binding_valid=_voice_binding_valid,
    admin_required=admin_required,
    email_paused=lambda *args, **kw: email_paused(*args, **kw),
    get_column_letter=get_column_letter,
    get_db=lambda *args, **kw: get_db(*args, **kw),
    get_effective_sms_country=get_effective_sms_country,
    get_email_config=lambda *args, **kw: get_email_config(*args, **kw),
    get_email_unit_price=lambda *args, **kw: get_email_unit_price(*args, **kw),
    get_sms_unit_price=lambda *args, **kw: get_sms_unit_price(*args, **kw),
    internal_error=internal_error,
    is_email_configured=is_email_configured,
    is_voice_configured=is_voice_configured,
    login_required=login_required,
    manager_required=manager_required,
    normalize_country=normalize_country,
    resolve_voice_config=lambda *args, **kw: resolve_voice_config(*args, **kw),
    sms_segment_breakdown_grouped=sms_segment_breakdown_grouped,
    stats_cache_namespace=stats_cache_namespace,
    table_columns=table_columns,
    tz_date_expr=tz_date_expr,
))
_sms_hourly_series = _reports._sms_hourly_series
_recon_scope_sql = _reports._recon_scope_sql
_recon_scope_params = _reports._recon_scope_params
_sms_reconciliation_block = _reports._sms_reconciliation_block
_settlement_report = _reports._settlement_report
_quality_voice_gaps = _reports._quality_voice_gaps
_quality_touches = _reports._quality_touches
_admin_team_rows = _reports._admin_team_rows

staff_api.install(app, get_db, login_required, admin_required, lock_user_row, _resolve_user_permissions)
work_watch.install(app, get_db, login_required, lock_user_row, _resolve_user_permissions)
business_policy.install(SimpleNamespace(
    app=app, get_db=get_db, admin_required=admin_required, manager_required=manager_required,
    get_sms_config_for_country=get_sms_config_for_country, get_voice_config=get_voice_config,
    get_team_sms_config=get_team_sms_config, _infinity_ready=_infinity_ready,
    sms_audit=SimpleNamespace(ready=sms_audit.ready), work_watch=SimpleNamespace(stop_many=work_watch.stop_many),
    invalidate_stats_cache=invalidate_stats_cache, _sms_row_matches_country=_sms_row_matches_country,
    normalize_country=normalize_country, AVAILABLE_PAGES=AVAILABLE_PAGES, ADMIN_ONLY_PAGES=ADMIN_ONLY_PAGES,
    _resolve_user_permissions=_resolve_user_permissions, effective_daily_sms_limit=effective_daily_sms_limit,
    effective_daily_email_limit=effective_daily_email_limit, VE_TZ=VE_TZ, _utc_to_ve=_utc_to_ve,
    date_range_params=date_range_params, ve_day_utc_bounds=ve_day_utc_bounds,
    get_email_config=get_email_config, email_paused=email_paused,
), lambda _policy, *args: infinity_archive.report(_archive_reader(), *args))
access_policy.install(app, get_db, manager_required, login_required, lock_user_row,
                      ve_day_utc_bounds, _utc_to_ve, resolve_voice_config, lambda *args: infin8linx_get_record_url(*args),
                      lambda: _real_infin8linx_rows(), _resolve_user_permissions, hash_password, _parse_cdr_datetime)

def _prepare_database(db_mode):
    # Called inside an application context, including maintenance processes.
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
        provider_secrets.check_runtime(db)
        db.execute(staff_schema.contract())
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

if __name__ == '__main__' and sys.argv[1:]:
    import cli
    with app.app_context():
        sys.exit(cli.main(sys.argv[1:], prepare=_prepare_database, get_db=get_db,
                          audit_routes=audit_member_routes, audit_infinity=_audit_infinity,
                          watch=lambda: work_watch.serve(app, get_db, _real_infin8linx_rows, _parse_cdr_datetime),
                          scan=lambda: work_watch.scan(get_db(), _real_infin8linx_rows, _parse_cdr_datetime),
                          close=lambda: close_db(None), sync=lambda: report_refresh.scheduled(_sync_services())))


with app.app_context():
    _prepare_database(os.getenv('SMS_DB_MODE', 'legacy'))


def start_background_jobs(stop=None):
    # One startup-only billing check plus five recurring jobs. In-process mode
    # keeps the original daemon lifecycle for single-process installations.
    jobs = (
        ('auto-clear-contacts', _auto_clear_loop),
        ('sms-dr-sync', sms_dr_loop),
        ('email-queue', email_queue_loop),
        ('sms-retention', sms_retention_loop),
        ('sms-pending-recovery', _sms_pending_recovery_loop),
        ('sms-billing-autorecompute', _auto_billing_recompute_once),
    )
    threads = []
    for name, target in jobs:
        args = () if name == 'sms-billing-autorecompute' else (stop,)
        thread = threading.Thread(target=target, args=args, name=name, daemon=stop is None)
        thread.start()
        threads.append(thread)
    return threads


worker_mode = os.getenv('ENABLE_IN_PROCESS_WORKERS', '1')
if worker_mode not in ('0','1'):
    raise RuntimeError('ENABLE_IN_PROCESS_WORKERS must be 0 or 1')
if worker_mode == '1':
    start_background_jobs()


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

if __name__ == '__main__':
    port = int(os.environ.get('DEPLOY_RUN_PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False)
