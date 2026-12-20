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
from sms import api as sms_api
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


def _job_wait(stop, seconds):
    if stop is None:
        time.sleep(seconds)
        return False
    return stop.wait(seconds)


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


# ============================================================
# Daily auto-clear contacts (background thread)
# ============================================================
AUTO_CLEAR_LOCK_ID = 82347109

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


# Keep transport, scope and recovery hooks late-bound for workers and callers.
_sms = sms_api.install(app, SimpleNamespace(
    export_limit=lambda: SMS_EXPORT_MAX_ROWS,
    _COUNTRY_CALLING_CODES=_COUNTRY_CALLING_CODES,
    _contact_scope_for_group=lambda *a, **kw: _contact_scope_for_group(*a, **kw),
    _drain_billing_recompute=lambda *a, **kw: _drain_billing_recompute(*a, **kw),
    _ensure_sms_pricing_table=_ensure_sms_pricing_table,
    _export_filename=_export_filename,
    _fmt_money=_fmt_money,
    _job_wait=_job_wait,
    _log_error=_log_error,
    _random_short_code=lambda *a, **kw: _random_short_code(*a, **kw),
    _real_infin8linx_rows=lambda *a, **kw: _real_infin8linx_rows(*a, **kw),
    _record_scope_ids=_record_scope_ids,
    _row_with_dates=_row_with_dates,
    _scope_where=_scope_where,
    _setting_get=_setting_get,
    _setting_set=_setting_set,
    _short_link_base=lambda *a, **kw: _short_link_base(*a, **kw),
    _sms_pending_recovery_once=lambda *a, **kw: _sms_pending_recovery_once(*a, **kw),
    _sms_phase2_send=lambda *a, **kw: _sms_phase2_send(*a, **kw),
    _sms_report_source=_sms_report_source,
    _team_scope_owner_id=_team_scope_owner_id,
    _utc_to_ve=lambda *a, **kw: _utc_to_ve(*a, **kw),
    admin_required=admin_required,
    db_error=db_error,
    get_db=lambda *a, **kw: get_db(*a, **kw),
    get_db_type=get_db_type,
    get_sms_unit_price=lambda *a, **kw: get_sms_unit_price(*a, **kw),
    get_team_sms_config=lambda *a, **kw: get_team_sms_config(*a, **kw),
    has_page_permission=has_page_permission,
    internal_error=internal_error,
    invalidate_stats_cache=invalidate_stats_cache,
    is_sms_api_configured=lambda *a, **kw: is_sms_api_configured(*a, **kw),
    lock_user_row=lock_user_row,
    log_send=log_send,
    login_required=login_required,
    normalize_country=normalize_country,
    normalize_phone=normalize_phone,
    sms_api_check_charset=lambda *a, **kw: sms_api_check_charset(*a, **kw),
    sms_api_query_status=lambda *a, **kw: sms_api_query_status(*a, **kw),
    sms_api_send_batch=lambda *a, **kw: sms_api_send_batch(*a, **kw),
    sms_api_send_single=lambda *a, **kw: sms_api_send_single(*a, **kw),
))
BILLING_RULE_VERSION = _sms.BILLING_RULE_VERSION
BILLING_RULE_VERSION_KEY = _sms.BILLING_RULE_VERSION_KEY
DR_BATCH_LIMIT = _sms.DR_BATCH_LIMIT
DR_LOCK_ID = _sms.DR_LOCK_ID
DR_POLL_WINDOW_HOURS = _sms.DR_POLL_WINDOW_HOURS
RECOVERY_INTERVAL_SECONDS = _sms.RECOVERY_INTERVAL_SECONDS
RECOVERY_STALE_MIN = _sms.RECOVERY_STALE_MIN
SHORT_ALPHABET = _sms.SHORT_ALPHABET
SMS_DR_STATE_NAMES = _sms.SMS_DR_STATE_NAMES
SMS_RETENTION_LOCK_ID = _sms.SMS_RETENTION_LOCK_ID
SMS_STATUS_CODES = _sms.SMS_STATUS_CODES
SMS_UNKNOWN_CODES = _sms.SMS_UNKNOWN_CODES
_CJK_RE = _sms._CJK_RE
_NON_ASCII_RE = _sms._NON_ASCII_RE
_SMS_ASCII_MAP = _sms._SMS_ASCII_MAP
_SPANISH_ACCENT_RE = _sms._SPANISH_ACCENT_RE
_activity_cap = _sms._activity_cap
_activity_csv = _sms._activity_csv
_auto_billing_recompute_once = _sms._auto_billing_recompute_once
_drain_billing_recompute = _sms._drain_billing_recompute
_export_records = _sms._export_records
_pg_sms_page = _sms._pg_sms_page
_poll_sms_receipts = _sms._poll_sms_receipts
_random_short_code = _sms._random_short_code
_record_list = _sms._record_list
_record_query = _sms._record_query
_retry_payload_check = _sms._retry_payload_check
_route_micros = _sms._route_micros
_route_phone = _sms._route_phone
_routed_recipients = _sms._routed_recipients
_short_code_for_url = _sms._short_code_for_url
_short_link_base = _sms._short_link_base
_sms_code = _sms._sms_code
_sms_connection_error = _sms._sms_connection_error
_sms_contacts = _sms._sms_contacts
_sms_dial_country = _sms._sms_dial_country
_sms_dr_sync_impl = _sms._sms_dr_sync_impl
_sms_mid = _sms._sms_mid
_sms_pending_recovery_loop = _sms._sms_pending_recovery_loop
_sms_pending_recovery_once = _sms._sms_pending_recovery_once
_sms_phase2_send = _sms._sms_phase2_send
_sms_provider_result = _sms._sms_provider_result
_sms_review = _sms._sms_review
_sms_row_matches_country = _sms._sms_row_matches_country
_sms_selection = _sms._sms_selection
_sms_status_from_code = _sms._sms_status_from_code
_team_user_ids = _sms._team_user_ids
activity_feed = _sms.activity_feed
add_sms_pricing = _sms.add_sms_pricing
api_sms_dr_sync = _sms.api_sms_dr_sync
api_sms_recompute_billing = _sms.api_sms_recompute_billing
apply_delivery_reports = _sms.apply_delivery_reports
apply_template_vars = _sms.apply_template_vars
build_sms_message = _sms.build_sms_message
check_sms_charset = _sms.check_sms_charset
count_today_sms = _sms.count_today_sms
create_or_get_short_link = _sms.create_or_get_short_link
create_sms_config = _sms.create_sms_config
create_template = _sms.create_template
delete_sms_config = _sms.delete_sms_config
delete_sms_pricing = _sms.delete_sms_pricing
delete_template = _sms.delete_template
effective_daily_sms_limit = _sms.effective_daily_sms_limit
export_sms_records = _sms.export_sms_records
generate_api_pwd = _sms.generate_api_pwd
get_sms_api_config = _sms.get_sms_api_config
get_sms_config_for_country = _sms.get_sms_config_for_country
get_sms_configs = _sms.get_sms_configs
get_team_sms_config = _sms.get_team_sms_config
is_sms_api_configured = _sms.is_sms_api_configured
list_sms_pricing = _sms.list_sms_pricing
list_sms_records = _sms.list_sms_records
list_templates = _sms.list_templates
member_sms_quota = _sms.member_sms_quota
normalize_sms_text = _sms.normalize_sms_text
phone_to_das = _sms.phone_to_das
query_sms_status_endpoint = _sms.query_sms_status_endpoint
recompute_billed_segments_batch = _sms.recompute_billed_segments_batch
records_filters_api = _sms.records_filters_api
run_sms_dr_sync = _sms.run_sms_dr_sync
run_sms_retention = _sms.run_sms_retention
send_sms = _sms.send_sms
short_link_redirect = _sms.short_link_redirect
shorten_payment_link = _sms.shorten_payment_link
sms_api_check_charset = _sms.sms_api_check_charset
sms_api_query_status = _sms.sms_api_query_status
sms_api_send_batch = _sms.sms_api_send_batch
sms_api_send_single = _sms.sms_api_send_single
sms_billing_class = _sms.sms_billing_class
sms_billing_segments = _sms.sms_billing_segments
sms_billing_segments_short = _sms.sms_billing_segments_short
sms_carrier_report = _sms.sms_carrier_report
sms_dr_loop = _sms.sms_dr_loop
sms_retention_loop = _sms.sms_retention_loop
str_to_hex = _sms.str_to_hex
test_sms_config = _sms.test_sms_config
update_sms_config = _sms.update_sms_config
update_sms_pricing = _sms.update_sms_pricing
update_template = _sms.update_template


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
