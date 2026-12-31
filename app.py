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
from staff import api as staff_api, schedule as staff_schedule
from cases import routes as case_routes
from payroll import routes as payroll_routes
from desktop_watch import routes as desktop_routes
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

from database import runtime as database_runtime
from reports import cache as reports_cache
from reports import pricing as reports_pricing
from contacts import normalization as contacts_normalization
from auth import scope as auth_scope
from settings import prices as settings_prices
from settings import limits as settings_limits
from auth import api as auth_api
from database import legacy_schema as database_legacy_schema
from settings import api as settings_api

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


def _rollback_open_db():
    db = g.get('db')
    if db is not None and not db.discarded:
        try:
            db.rollback()
        except Exception:
            pass


@app.errorhandler(500)
def internal_error(exc):
    _rollback_open_db()
    return errors.internal_error(exc, logger=app.logger)


@app.errorhandler(provider_secrets.SecretError)
def provider_key_error(exc):
    _rollback_open_db()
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


def _sms_report_source():
    """Filterable subset of sms_attempts. Retrieve full billing fields only after paging."""
    previous, number, _, _, retry_from = sms_billing._attempt_history_sql(True)
    return f"""(SELECT id,created_by,phone,contact_name,content,status,
                 COALESCE(submitted_at,sent_at,created_at) AS created_at,0::bigint AS retry_index
                 FROM sms_records
                 UNION ALL
                 SELECT s.id,s.created_by,s.phone,s.contact_name,s.content,'failed',
                        {previous},{number} {retry_from})"""


# ============================================================
# Frontend route
# ============================================================

@app.get('/api/app/android-version')
def android_version():
    raw = os.getenv('ANDROID_APP_VERSION_CODE', '')
    code = int(raw) if re.fullmatch('[1-9][0-9]{0,9}', raw) else 2
    return jsonify(
        version_code=code if code <= 2147483647 else 2,
        version_name=os.getenv('ANDROID_APP_VERSION_NAME', '').strip() or '1.1',
        download_url=os.getenv('ANDROID_APP_DOWNLOAD_URL', '').strip() or
            'https://github.com/xuxin4788-akash/sms-platform/releases/latest/download/sms-marketing-android.apk',
        release_notes_es='Cámara en /empleado, modo horizontal, pantalla completa y descarga de archivos.',
        release_notes_zh='支持 /empleado 实拍相机、横屏切换、报表全屏与原生文件导出保存。',
    )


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
    if request.path.startswith(('/api/staff/apply/','/apply/','/api/staff-portal/payout-capture/')):
        response.headers['Cache-Control'] = 'no-store, private'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response
    if request.path.startswith(('/capture/','/api/staff/capture/')):
        response.headers['Cache-Control'] = 'no-store, private'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Content-Security-Policy'] = "default-src 'self'; img-src 'self' blob:; media-src 'self' blob:; frame-ancestors 'none'"
        return response
    if request.path in ('/', '/home', '/login', '/panel', '/empleado') or request.path.startswith('/api/'):
        if (request.path.startswith(('/api/work/desktop-','/api/payroll/','/api/staff-portal/','/api/staff/roster','/api/staff/change-requests','/api/staff/lead-roster','/api/staff/schedule'))
                or (request.endpoint == 'agent_report' and request.args.get('kind') == 'promises')
                or request.endpoint in ('staff_archive','staff_retention','staff_candidates','staff_review','staff_directory','training_accounts','trainer_passwords','lead_password','case_stage_export','case_client_template')
                or request.path in ('/api/voice/cdr-recording', '/api/agent/voice/cdr-recording')):
            response.headers['Cache-Control'] = 'private, no-store'
            response.headers['X-Content-Type-Options'] = 'nosniff'
        elif request.endpoint in ('staff_attachment','staff_documents'):
            response.headers['Cache-Control'] = 'no-store, private'
            response.headers['X-Content-Type-Options'] = 'nosniff'
        else:
            response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    elif request.path.startswith('/static/'):
        response.headers['Cache-Control'] = 'public, max-age=3600'
    return response

def _job_wait(stop, seconds):
    if stop is None:
        time.sleep(seconds)
        return False
    return stop.wait(seconds)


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


_SMS_PRICING_ENGINE_HINT = get_db_type()
OPENAI_API_KEY = os.environ.get('OPENAI_API_KEY', '').strip()
OPENAI_BASE_URL = os.environ.get('OPENAI_BASE_URL', 'https://api.openai.com/v1').strip().rstrip('/')
OPENAI_MODEL = os.environ.get('OPENAI_MODEL', 'gpt-4o-mini').strip()


def _publish_names(service, names):
    """Whitelist historical aliases without exposing private domain state."""
    for name in names.split():
        globals()[name] = getattr(service, name)


def _publish(exports):
    """Keep the explicitly exported service names available to CLI and test callers."""
    for name, value in vars(exports).items():
        if name in globals():
            raise RuntimeError(f'Duplicate service export: {name}')
        globals()[name] = value


_publish(database_runtime.install(app, SimpleNamespace(
    _mail_baseline=lambda db: _mail_baseline(db),
    get_db=lambda *a, **kw: get_db(*a, **kw),
    get_db_type=get_db_type,
    init_db=lambda *a, **kw: init_db(*a, **kw),
    internal_error=internal_error,
)))

_publish(reports_cache.install(app, SimpleNamespace(
    get_db=lambda *a, **kw: get_db(*a, **kw),
    get_db_type=get_db_type,
)))

_publish(settings_prices.install(app, SimpleNamespace(
    get_db=lambda *a, **kw: get_db(*a, **kw),
    invalidate_stats_cache=invalidate_stats_cache,
)))

# Resolve the current configured prices on each call, including legacy overrides.
_publish(reports_pricing.install(app, SimpleNamespace(
    get_db=lambda *a, **kw: get_db(*a, **kw),
    get_sms_unit_price=lambda *a, **kw: get_sms_unit_price(*a, **kw),
    get_country_sms_unit_price=lambda *a, **kw: get_country_sms_unit_price(*a, **kw),
)))

_publish(contacts_normalization.install(app, SimpleNamespace(
    _contact_scope_for_group=lambda *a, **kw: _contact_scope_for_group(*a, **kw),
    _sms_dial_country=lambda *a, **kw: _sms_dial_country(*a, **kw),
)))

_publish(auth_scope.install(app, SimpleNamespace(
    _team_user_ids=lambda *a, **kw: _team_user_ids(*a, **kw),
    get_db=lambda *a, **kw: get_db(*a, **kw),
)))

_publish(settings_limits.install(app, SimpleNamespace(
    get_db=lambda *a, **kw: get_db(*a, **kw),
    get_db_type=get_db_type,
)))

_publish(auth_api.install(app, SimpleNamespace(
    UNCATEGORIZED_RETENTION_DAYS=UNCATEGORIZED_RETENTION_DAYS,
    _COUNTRY_CALLING_CODES=_COUNTRY_CALLING_CODES,
    _agent_pages=lambda *a, **kw: _agent_pages(*a, **kw),
    _is_group_lead=lambda *a, **kw: _is_group_lead(*a, **kw),
    _role_menu=lambda *a, **kw: _role_menu(*a, **kw),
    _sms_dial_country=lambda *a, **kw: _sms_dial_country(*a, **kw),
    count_today_emails=count_today_emails,
    count_today_sms=lambda *a, **kw: count_today_sms(*a, **kw),
    effective_daily_email_limit=effective_daily_email_limit,
    get_db=lambda *a, **kw: get_db(*a, **kw),
    get_team_sms_config=lambda *a, **kw: get_team_sms_config(*a, **kw),
    lock_user_row=lock_user_row,
    member_sms_quota=lambda *a, **kw: member_sms_quota(*a, **kw),
    normalize_country=normalize_country,
    verify_and_upgrade=lambda *a, **kw: verify_and_upgrade(*a, **kw),
)))

_publish(database_legacy_schema.install(app, SimpleNamespace(
    DBWrapper=DBWrapper,
    _SMS_PRICING_ENGINE_HINT=_SMS_PRICING_ENGINE_HINT,
    get_db=lambda *a, **kw: get_db(*a, **kw),
    get_db_type=get_db_type,
    hash_password=lambda *a, **kw: hash_password(*a, **kw),
    sms_billing_segments=lambda *a, **kw: sms_billing_segments(*a, **kw),
    table_columns=table_columns,
)))

_publish(settings_api.install(app, SimpleNamespace(
    OPENAI_API_KEY=lambda: OPENAI_API_KEY,
    OPENAI_BASE_URL=lambda: OPENAI_BASE_URL,
    OPENAI_MODEL=lambda: OPENAI_MODEL,
    _log_error=_log_error,
    admin_required=admin_required,
    get_db=lambda *a, **kw: get_db(*a, **kw),
    get_global_daily_email_limit=get_global_daily_email_limit,
    get_sms_config_for_country=lambda *a, **kw: get_sms_config_for_country(*a, **kw),
    get_sms_unit_price=lambda *a, **kw: get_sms_unit_price(*a, **kw),
    log_send=log_send,
    login_required=login_required,
    manager_required=manager_required,
    set_global_daily_email_limit=set_global_daily_email_limit,
    set_sms_unit_price=set_sms_unit_price,
)))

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
_publish_names(_sms, """
    BILLING_RULE_VERSION BILLING_RULE_VERSION_KEY DR_BATCH_LIMIT DR_LOCK_ID DR_POLL_WINDOW_HOURS
    RECOVERY_INTERVAL_SECONDS RECOVERY_STALE_MIN SHORT_ALPHABET SMS_DR_STATE_NAMES
    SMS_RETENTION_LOCK_ID SMS_STATUS_CODES SMS_UNKNOWN_CODES _CJK_RE _NON_ASCII_RE _SMS_ASCII_MAP
    _SPANISH_ACCENT_RE _activity_cap _activity_csv _auto_billing_recompute_once
    _drain_billing_recompute _export_records _pg_sms_page _poll_sms_receipts _random_short_code
    _record_list _record_query _retry_payload_check _route_micros _route_phone _routed_recipients
    _short_code_for_url _short_link_base _sms_code _sms_connection_error _sms_contacts
    _sms_dial_country _sms_dr_sync_impl _sms_mid _sms_pending_recovery_loop
    _sms_pending_recovery_once _sms_phase2_send _sms_provider_result _sms_review
    _sms_row_matches_country _sms_selection _sms_status_from_code _team_user_ids activity_feed
    add_sms_pricing api_sms_dr_sync api_sms_recompute_billing apply_delivery_reports
    apply_template_vars build_sms_message check_sms_charset count_today_sms create_or_get_short_link
    create_sms_config create_template delete_sms_config delete_sms_pricing delete_template
    effective_daily_sms_limit export_sms_records generate_api_pwd get_sms_api_config
    get_sms_config_for_country get_sms_configs get_team_sms_config is_sms_api_configured
    list_sms_pricing list_sms_records list_templates member_sms_quota normalize_sms_text
    phone_to_das query_sms_status_endpoint recompute_billed_segments_batch records_filters_api
    run_sms_dr_sync run_sms_retention send_sms short_link_redirect shorten_payment_link
    sms_api_check_charset sms_api_query_status sms_api_send_batch sms_api_send_single
    sms_billing_class sms_billing_segments sms_billing_segments_short sms_carrier_report sms_dr_loop
    sms_retention_loop str_to_hex test_sms_config update_sms_config update_sms_pricing
    update_template
""")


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
_publish_names(_voice, """
    EXT_COUNTRIES VOICE_CDR_CACHE_MAX VOICE_CDR_CACHE_ROWS_MAX VOICE_CDR_CACHE_SKIP_ROWS
    VOICE_CDR_CACHE_TTL VOICE_STATUS_LABELS _CDR_LIST_KEYS _CDR_TOTAL_KEYS _INFIN_TOKEN_CACHE
    _VOICE_CDR_DIR_LABEL _VOICE_CDR_HANGUP_LABEL _VOICE_CDR_MAX_ROWS _VOICE_CDR_METHOD_LABEL
    _VOICE_MATCH_WINDOW _append_voice_accounts_csv _bulk_insert_extensions _cdr_report_dates
    _extensions_allocate _extensions_mark_assigned _extensions_release _extensions_seed_from_config
    _extensions_table_ready _filter_voice_accounts _find_user_by_extnumber _free_extensions
    _get_extension_pool _infinity_ready _infinity_walk_records _map_infinity_cdr_status
    _normalize_extnumber _parse_cdr_datetime _parse_cdr_result _parse_extension_pool
    _parse_infin_login_response _persist_voice_scheme_and_token _phone_country _real_infin8linx_rows
    _token_cache_key _token_db_columns _utc_to_ve _voice_account_label _voice_api_url
    _voice_bill_outcome _voice_bill_time _voice_binding_valid _voice_cache_get _voice_cache_set
    _voice_cache_total_rows _voice_cdr_cache _voice_cdr_cache_lock _voice_cdr_callback_url
    _voice_cdr_csv _voice_cdr_require_infinity _voice_cdr_window _voice_cfg_to_dict _voice_db_dt
    _voice_espera_seg _voice_find_record _voice_id _voice_invalidate_cdr_cache _voice_match_bill
    _voice_owner_fields _voice_probe_host _voice_report_bills _voice_save_bill
    _voice_server_tz_hours _voice_ts_to_ve _voice_ve_bounds add_extensions
    admin_voice_extension_summary admin_voice_report agent_voice allocate_extension delete_extension
    download_extensions_template get_voice_config infin8linx_get_record_url infin8linx_get_records
    infin8linx_get_token infin8linx_hangup infin8linx_make_call infin8linx_pick_extension
    is_voice_configured list_extensions list_voice_configs my_extension parse_infinity_time
    refill_extensions resolve_voice_config voice_cdr_callback voice_cdr_countries voice_cdr_export
    voice_cdr_recording_url voice_cdr_status_callback voice_create_config voice_delete_config
    voice_extension_stats voice_extension_summary voice_filter_bounds voice_get_config
    voice_hangup_route voice_list_records voice_monitor voice_place_call voice_place_call_route
    voice_query_status voice_query_status_route voice_recording_url voice_test_config
    voice_update_config
""")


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
_publish_names(_users, """
    _agent_pages _is_group_lead _role_menu get_user_categories _users_for_export
    _bulk_create_users_core _create_batch _build_users_workbook _parse_excel_users
""")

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
_publish_names(_mailer, """
    EMAIL_MAX_ATTEMPTS EMAIL_PAUSED EMAIL_PROVIDER_PRESETS EMAIL_QUEUE_LOCK_ID
    EMAIL_QUEUE_POLL_SECONDS EMAIL_RATE_PER_SEC EMAIL_RE EMAIL_WORKERS
""")
test_email_config_api = app.view_functions["test_email_config_api"]
_publish_names(_mailer, """
    _PersistentSmtp _add_suppression _app_senders_map _build_email_message _email_scope_where
    _mail_amounts _mail_baseline _mail_micros _parse_inbound_email _process_email_queue_once
    _process_locked_emails _sender_scope _sender_team_clause _store_email_reply
    _test_recipient_allowed _unsub_cipher _unsub_signature _unsub_url email_paused email_queue_loop
    get_email_config get_email_config_row get_email_fixed_template get_email_fixed_template_row
    get_email_unit_price is_email_configured send_email_via_smtp
""")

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
_publish_names(_contacts, """
    _contact_scope_for_group _contact_stats_map _contact_visible_where _group_visible_where
    _group_assignable import_contacts _auto_clear_loop run_auto_clear_contacts get_auto_clear_config
    set_auto_clear_config
""")

_reports = reports_api.install(app, SimpleNamespace(
    has_page_permission=has_page_permission,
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
_publish_names(_reports, """
    _sms_hourly_series _recon_scope_sql _recon_scope_params _sms_reconciliation_block
    _settlement_report _quality_voice_gaps _quality_touches _admin_team_rows
""")

staff_api.install(app, get_db, login_required, admin_required, lock_user_row, _resolve_user_permissions, payroll_routes.write_ruling)
case_routes.install(app, get_db, login_required)
payroll_routes.install(app, get_db, login_required)
desktop_routes.install(app, get_db, login_required, _resolve_user_permissions)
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

if __name__ == '__main__' and sys.argv[1:]:
    import cli
    with app.app_context():
        sys.exit(cli.main(sys.argv[1:], prepare=_prepare_database, get_db=get_db,
                          audit_routes=audit_member_routes, audit_infinity=_audit_infinity,
                          watch=lambda: work_watch.serve(app, get_db, _real_infin8linx_rows, _parse_cdr_datetime, enforce=staff_schedule.enforce_daily),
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


OPENAI_API_KEY = os.environ.get('OPENAI_API_KEY', '').strip()
OPENAI_BASE_URL = os.environ.get('OPENAI_BASE_URL', 'https://api.openai.com/v1').strip().rstrip('/')
OPENAI_MODEL = os.environ.get('OPENAI_MODEL', 'gpt-4o-mini').strip()


if __name__ == '__main__':
    port = int(os.environ.get('DEPLOY_RUN_PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False)
