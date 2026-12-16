#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared fixtures for the voice CDR integration tests (P1-03).

These tests exercise the REAL business functions and the REAL Flask routes
against a throwaway SQLite database (not the development instance DB), then
assert the final rows in the database — unlike the previous suite that
re-implemented business logic or grepped source strings.

Usage (each test file):
    import voice_test_util as V
    V.setup_db()            # fresh temp SQLite + schema + app.config
    ...                     # run checks through V.app.test_client()
    V.teardown_db()
"""
import os
import sys
import tempfile
import shutil

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Force SQLite BEFORE importing app (a DATABASE_URL set in the environment
# would make app connect to PostgreSQL instead).
if 'DATABASE_URL' in os.environ:
    del os.environ['DATABASE_URL']
os.environ.setdefault('COZE_PROJECT_ENV', 'DEV')

# Tests drive queues explicitly. Import-time workers must not race the temporary
# schemas or contact providers while another test swaps the connection pool.
from unittest.mock import patch
with patch("threading.Thread.start"):
    import app as A  # noqa: E402

_TMP_DIR = None
_TMP_DB = None
_orig_db = None

PASSED = []
FAILED = []


def check(name, cond, detail=''):
    if cond:
        PASSED.append(name)
        print('  PASS  %s' % name)
    else:
        FAILED.append(name)
        print('  FAIL  %s  %s' % (name, detail))


def setup_db():
    """Point the app at a fresh temporary SQLite DB and rebuild the schema.
    Seeds a minimal voice_configs row (real Infinity config shape with an
    obviously fake domain — enough for request routing, not for real calls)."""
    global _TMP_DIR, _TMP_DB, _orig_db
    _TMP_DIR = tempfile.mkdtemp(prefix='voice_test_')
    _TMP_DB = os.path.join(_TMP_DIR, 'test.db')
    _orig_db = A.app.config['DATABASE']
    A.app.config['DATABASE'] = _TMP_DB
    A.app.config['TESTING'] = True
    with A.app.app_context():
        A.init_db()
    return A


def teardown_db():
    global _TMP_DIR, _TMP_DB, _orig_db
    if _orig_db is not None:
        A.app.config['DATABASE'] = _orig_db
    if _TMP_DIR and os.path.isdir(_TMP_DIR):
        shutil.rmtree(_TMP_DIR, ignore_errors=True)
    _TMP_DIR = _TMP_DB = None


def insert_voice_record(**kw):
    """Insert a voice_records row with the real wrapper; returns its id."""
    with A.app.app_context():
        db = A.get_db()
        sql = ("INSERT INTO voice_records (phone, contact_name, script, status, call_sid, "
               "provider, extnumber, country, customuuid, provider_uuid, record_file, "
               "hangupcause, answer_at, duration, price, error_msg, initiated_at, "
               "finished_at, callback_received_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
        defaults = {
            'phone': '5215500000000', 'contact_name': '', 'script': 'prueba', 'status': 'initiated',
            'call_sid': '', 'provider': 'infin8linx', 'extnumber': '1001', 'country': 'mx',
            'customuuid': '', 'provider_uuid': '', 'record_file': '', 'hangupcause': 0,
            'answer_at': None, 'duration': 0, 'price': 0.0, 'error_msg': '', 'initiated_at': None,
            'finished_at': None, 'callback_received_at': None,
        }
        defaults.update({k: v for k, v in kw.items() if k in defaults})
        cur = db.execute(sql, tuple(defaults[k] for k in (
            'phone', 'contact_name', 'script', 'status', 'call_sid', 'provider', 'extnumber',
            'country', 'customuuid', 'provider_uuid', 'record_file', 'hangupcause', 'answer_at',
            'duration', 'price', 'error_msg', 'initiated_at', 'finished_at', 'callback_received_at')))
        db.commit()
        return cur.lastrowid


def default_ctx():
    """Context manager that pushes the Flask app context (needed to call
    get_db() directly outside a request/test_client)."""
    from contextlib import contextmanager

    @contextmanager
    def _ctx():
        with A.app.app_context():
            yield A.get_db()
    return _ctx()


def fetch_record(rid):
    """Fetch a voice_records row as a dict-like for assertions."""
    with A.app.app_context():
        db = A.get_db()
        return db.execute("SELECT * FROM voice_records WHERE id=?", (rid,)).fetchone()


def post_cdr(payload, country=''):
    """POST /api/voice/cdr through the real route (Flask test client)."""
    url = '/api/voice/cdr'
    if country:
        url += '?country=%s' % country
    client = A.app.test_client()
    return client.post(url, json=payload)


def post_cdr_status(payload, country=''):
    """POST /api/voice/cdr/status through the real route."""
    url = '/api/voice/cdr/status'
    if country:
        url += '?country=%s' % country
    client = A.app.test_client()
    return client.post(url, json=payload)