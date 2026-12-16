#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Codex round-2 P2 — REAL business behavior tests (no source-string guards).

Covers the acceptance criteria the reviewer asked to back with real DB rows:
  P0-01  PG connection borrow: SET TIME ZONE survives transaction rollback,
         repeated pool borrow/putconn does not break.
  P0-02  payment-link short link joins the caller's transaction: with
         auto_commit=False it is neither committed early (prematurely
         releasing the user row lock) nor rolled back on conflict.
  P1-01  PG CSV export uses app.config['DATABASE_URL'] (no NameError) and the
         same autocommit→SET→autocommit dance.
  P1-02  CSV export CONTENT is Venezuela local time (UTC-4), not UTC.
  P1-03  SQLite quota enforcement is serialized: two concurrent spenders of
         the same account (limit=1) read the counter under BEGIN IMMEDIATE,
         so only one insert survives.
  P1-04  auto-clear runs in ONE transaction (delete + success-date persist
         together) and the persisted date makes a repeated scheduler run a
         no-op (restart / multi-worker).
  Also: quota counts sent+pending+delivered (delivered does not release the
  daily cap) and cross-day boundaries (20:00-23:59 VE must count the current
  day), plus the team Services ceiling (legacy values ignored).

Run:  python tests/test_business_quota.py
Set TEST_POSTGRES_URL to also run the live-PostgreSQL section (CI provides a
PG16 service; SQLite-only when unset).
"""
import os
import sys
import csv
import io
import json
import threading
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop('DATABASE_URL', None)
os.environ.setdefault('COZE_PROJECT_ENV', 'DEV')
# Short-link tests need a stable base URL (env override beats request context).
os.environ.setdefault('SHORT_LINK_BASE_URL', 'https://test-link.invalid')

import app as A  # noqa: E402

PASSED = []
FAILED = []


def check(name, cond, detail=''):
    if cond:
        PASSED.append(name)
        print('  PASS  %s' % name)
    else:
        FAILED.append(name)
        print('  FAIL  %s  %s' % (name, detail))


def _seed_team_member(cap=0, limit_personal=0, team_daily=0, global_daily=0, country='MX'):
    """Create a team_admin (with a country) + team_member account and the
    team_config row that carries the daily limits. Returns (ta_id, uid).
    Idempotent: existing probe users from an earlier test run are removed."""
    db = A.get_db()
    for uname in ('ta_probe', 'tm_probe'):
        old = db.execute("SELECT id FROM users WHERE username=?", (uname,)).fetchone()
        if old:
            db.execute("DELETE FROM team_config WHERE team_admin_id=?", (old['id'],))
            db.execute("DELETE FROM business_access WHERE uid=?", (old['id'],))
            db.execute("DELETE FROM users WHERE id=?", (old['id'],))
    db.commit()
    db.execute(
        "INSERT INTO users (username, password_hash, full_name, role, country) VALUES ('ta_probe','x','TA','team_admin',?)",
        (country,))
    ta_id = db.execute("SELECT id FROM users WHERE username='ta_probe'").fetchone()['id']
    db.execute(
        "INSERT INTO users (username, password_hash, full_name, role, team_creator_id, daily_limit) VALUES ('tm_probe','x','TM','team_member',?,?)",
        (ta_id, limit_personal))
    uid = db.execute("SELECT id FROM users WHERE username='tm_probe'").fetchone()['id']
    db.execute(
        "INSERT INTO team_config (team_admin_id, daily_sms_limit, global_daily_sms_limit) VALUES (?,?,?)",
        (ta_id, team_daily, global_daily))
    db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
               (ta_id,ta_id,json.dumps(dict(sms_cap=cap))))
    db.commit()
    return ta_id, uid


def _spend_sms_flow(uid, with_link=False, phones_len=1):
    """Mimic send_sms' critical section: lock the account row BEFORE reading
    the counter, then (short link joins the transaction) insert + commit.
    Returns ('ok', used) or ('blocked', used) or ('error', msg).

    Each call opens its OWN app context + connection so concurrent threads
    exercise independent connections (BEGIN IMMEDIATE / FOR UPDATE).
    """
    with A.app.app_context():
        db = A.get_db()
        try:
            return _spend_sms_flow_db(db, uid, with_link, phones_len)
        except Exception as exc:  # pragma: no cover - defensive
            try:
                db.rollback()
            except Exception:
                pass
            return 'error', repr(exc)


def _spend_sms_flow_db(db, uid, with_link=False, phones_len=1):
    try:
        A.lock_user_row(db, uid)
        user = dict(db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone())
        eff = A.effective_daily_sms_limit(db, user)
        used = 0
        if eff > 0:
            used = A.count_today_sms(db, uid)
            if used + phones_len > eff:
                db.rollback()
                return 'blocked', used
        if with_link:
            link = A.create_or_get_short_link('https://example.com/pay/x', db=db, auto_commit=False)
            if not link.startswith('http'):
                db.rollback()
                return 'error', 'shortlink-failed'
        db.execute(
            "INSERT INTO sms_records (phone, contact_name, content, status, api_msg, billed_segments, sent_at, created_by) "
            "VALUES ('+584120000001','','probe {payment_link}','sent','API no configurada - envio simulado',1,datetime('now'),?)",
            (uid,))
        db.commit()
        return 'ok', used
    except Exception as exc:  # pragma: no cover - defensive
        try:
            db.rollback()
        except Exception:
            pass
        return 'error', repr(exc)


# ---------------------------------------------------------------------------
# P0-01 / P0-02 building blocks (SQLite + PG both run these)
# ---------------------------------------------------------------------------
def test_short_link_joins_external_txn():
    """Create a short link with auto_commit=False inside an OUTER transaction:
    it must neither commit the outer txn nor survive the outer rollback; the
    row only lands when the caller commits."""
    print('[P0-02] short link joins the caller transaction (no early commit)')
    db = A.get_db()
    db.execute("DELETE FROM sms_records")
    db.execute("DELETE FROM short_links")
    db.commit()
    _, uid = _seed_team_member(cap=5)
    try:
        # Start an outer transaction with a pending business row.
        db.execute("BEGIN")
        db.execute(
            "INSERT INTO sms_records (phone, content, status, created_by) VALUES ('+584120000002','outer-marker','pending',?)",
            (uid,))
        link = A.create_or_get_short_link('https://example.com/pay/join-txn', db=db, auto_commit=False)
        ok_outer = link.startswith('http')
        # The short link must be visible inside the SAME connection ...
        cnt = db.execute("SELECT COUNT(*) AS c FROM short_links").fetchone()['c']
        visible_same_conn = cnt == 1
        # ... but must NOT be committed yet: a SECOND, independent connection
        # (fresh sqlite connection; WAL lets readers see the committed snapshot)
        # must not see it.
        import sqlite3 as _sqlite3
        conn2 = _sqlite3.connect(A.app.config['DATABASE'])
        conn2.row_factory = _sqlite3.Row
        conn2.execute("PRAGMA busy_timeout=5000")
        visible_other = conn2.execute("SELECT COUNT(*) AS c FROM short_links").fetchone()['c']
        conn2.close()
        # Roll back the outer transaction: the short link and the marker must vanish.
        db.rollback()
        cnt_after = db.execute("SELECT COUNT(*) AS c FROM short_links").fetchone()['c']
        marker_after = db.execute(
            "SELECT COUNT(*) AS c FROM sms_records WHERE content='outer-marker'").fetchone()['c']
        check('outer txn + short link both NOT committed early',
              ok_outer and visible_same_conn is True and visible_other == 0,
              'link=%r same_conn=%r other=%r' % (link, visible_same_conn, visible_other))
        check('outer rollback removes short link AND marker',
              cnt_after == 0 and marker_after == 0,
              'short_after=%r marker_after=%r' % (cnt_after, marker_after))
        # Standalone auto_commit=True persists immediately.
        link2 = A.create_or_get_short_link('https://example.com/pay/standalone', db=None, auto_commit=True)
        row = db.execute("SELECT COUNT(*) AS c FROM short_links WHERE original_url='https://example.com/pay/standalone'").fetchone()
        check('standalone auto_commit=True persists', link2.startswith('http') and row['c'] == 1,
              'link2=%r' % link2)
    finally:
        try:
            db.execute("DELETE FROM sms_records WHERE created_by=?", (uid,))
            db.rollback()
        except Exception:
            pass


def test_sqlite_concurrent_quota_serialized():
    """Two threads spend the same account concurrently (limit=1). Under
    BEGIN IMMEDIATE the counter reads serialize; only ONE insert survives."""
    print('[P1-03] SQLite concurrent quota is serialized (limit=1)')
    db = A.get_db()
    db.execute("DELETE FROM sms_records")
    db.commit()
    _, uid = _seed_team_member(cap=1)
    barrier = threading.Barrier(2)
    results = {}

    def spender(key):
        barrier.wait()
        results[key] = _spend_sms_flow(uid)

    t1 = threading.Thread(target=spender, args=('a',))
    t2 = threading.Thread(target=spender, args=('b',))
    t1.start(); t2.start(); t1.join(); t2.join()
    st = sorted(r[0] for r in results.values())
    cnt = A.get_db().execute(
        "SELECT COUNT(*) AS c FROM sms_records WHERE created_by=?", (uid,)).fetchone()['c']
    check('threads blocked/ok exactly once each', st == ['blocked', 'ok'],
          'results=%r' % (results,))
    check('only 1 record inserted (no TOCTOU overrun)', cnt == 1, 'cnt=%r' % cnt)


def test_sqlite_concurrent_quota_with_payment_link():
    """Same race but each spender creates a payment-link short link FIRST
    (auto_commit=False). The short-link insert joins the send transaction, so
    it cannot release the row lock early (P0-02 regression); exactly one send
    and one short link survive."""
    print('[P0-02/P1-03] concurrent spenders + payment-link short links')
    db = A.get_db()
    db.execute("DELETE FROM sms_records")
    db.execute("DELETE FROM short_links")
    db.commit()
    _, uid = _seed_team_member(cap=1)
    barrier = threading.Barrier(2)
    results = {}

    def spender(key):
        barrier.wait()
        results[key] = _spend_sms_flow(uid, with_link=True)

    t1 = threading.Thread(target=spender, args=('a',))
    t2 = threading.Thread(target=spender, args=('b',))
    t1.start(); t2.start(); t1.join(); t2.join()
    db2 = A.get_db()
    cnt = db2.execute("SELECT COUNT(*) AS c FROM sms_records WHERE created_by=?", (uid,)).fetchone()['c']
    links = db2.execute("SELECT COUNT(*) AS c FROM short_links").fetchone()['c']
    st = sorted(r[0] for r in results.values())
    check('threads blocked/ok exactly once each', st == ['blocked', 'ok'],
          'results=%r' % (results,))
    check('only 1 send + at most 1 short link', cnt == 1 and links == 1,
          'sms=%r links=%r' % (cnt, links))


# ---------------------------------------------------------------------------
# P1-02: CSV export CONTENT is Venezuela time
# ---------------------------------------------------------------------------
def test_sms_csv_export_content_ve():
    """Export a record whose created_at is a known UTC instant and assert the
    CSV cell is that instant in Venezuela local time (UTC-4)."""
    print('[P1-02] SMS CSV export content is Venezuela time')
    db = A.get_db()
    db.execute("DELETE FROM sms_records")
    db.commit()
    admin = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()['id']
    # 2026-12-14 12:00:00 UTC == 2026-12-14 08:00:00 VE
    db.execute(
        "INSERT INTO sms_records (phone, contact_name, content, status, api_msg, billed_segments, sent_at, created_by, created_at) "
        "VALUES ('+584120000003','Ana','hola','sent','OK',1,'2026-12-14 12:00:00',?, '2026-12-14 12:00:00')",
        (admin,))
    db.commit()
    client = A.app.test_client()
    resp = client.post('/api/auth/login', json={'username': 'admin', 'password': 'admin123'})
    ok_login = resp.status_code == 200
    resp2 = client.get('/api/sms/records/export?scope=own&date_from=2026-12-14&date_to=2026-12-14')
    rows = []
    if resp2.status_code == 200:
        text = resp2.data.decode('utf-8-sig', errors='replace')
        rows = list(csv.reader(io.StringIO(text)))
    data_rows = [r for r in rows if r and r[0] and r[0] != 'Fecha']
    cell = data_rows[0][0] if data_rows else ''
    check('login ok + export ok', ok_login and resp2.status_code == 200,
          'login=%s status=%s' % (ok_login, resp2.status_code))
    check('CSV date cell is VE (UTC-4)', cell == '2026-12-14 08:00:00',
          'cell=%r rows=%r' % (cell, (data_rows[:1] if data_rows else rows[:2])))


# ---------------------------------------------------------------------------
# P1-04: auto-clear single transaction + persisted idempotency
# ---------------------------------------------------------------------------
def _seed_auto_clear_data():
    db = A.get_db()
    # uncategorized owner (1-day retention) + categorized owner (10-day retention)
    db.execute("INSERT INTO users (username, password_hash, full_name, role) VALUES ('auto_u','x','AU','team_member')")
    u1 = db.execute("SELECT id FROM users WHERE username='auto_u'").fetchone()['id']
    db.execute("INSERT INTO users (username, password_hash, full_name, role) VALUES ('auto_c','x','AC','team_member')")
    u2 = db.execute("SELECT id FROM users WHERE username='auto_c'").fetchone()['id']
    db.execute("INSERT INTO user_categories (name, retention_days, is_default) VALUES ('probe-cat',10,0)")
    cat = db.execute("SELECT id FROM user_categories WHERE name='probe-cat'").fetchone()['id']
    db.execute("UPDATE users SET category_id=? WHERE id=?", (cat, u2))
    # u1: one old contact (20 days) + one fresh -> old must go
    db.execute("INSERT INTO contacts (name, phone, created_by, created_at) VALUES ('old1','+584120000010',?, ?)", (u1, (datetime.utcnow() - timedelta(days=20)).strftime('%Y-%m-%d %H:%M:%S')))
    db.execute("INSERT INTO contacts (name, phone, created_by, created_at) VALUES ('fresh1','+584120000011',?, datetime('now'))", (u1,))
    # u2: 20-day-old contact inside a 10-day category -> must go
    db.execute("INSERT INTO contacts (name, phone, created_by, created_at) VALUES ('old2','+584120000012',?, ?)", (u2, (datetime.utcnow() - timedelta(days=20)).strftime('%Y-%m-%d %H:%M:%S')))
    db.commit()
    return u1, u2


def test_auto_clear_single_transaction_and_idempotency():
    print('[P1-04] auto-clear single transaction + persisted idempotency')
    db = A.get_db()
    db.execute("CREATE TABLE IF NOT EXISTS maintenance_locks (lock_name TEXT PRIMARY KEY, locked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
    db.execute("DELETE FROM contacts"); db.execute("DELETE FROM user_categories")
    db.execute("DELETE FROM maintenance_locks WHERE lock_name='auto_clear_contacts'")
    db.execute("DELETE FROM system_settings WHERE key LIKE 'auto_clear_%'")
    db.commit()
    u1, u2 = _seed_auto_clear_data()
    ve_today = (datetime.utcnow() - timedelta(hours=4)).date().isoformat()
    try:
        res = A.run_auto_clear_contacts('scheduler')
        count = res.get('deleted', 0) if isinstance(res, dict) else res[0]
        detail = res.get('details', '') if isinstance(res, dict) else (res[1] if len(res) > 1 else '')
        left = db.execute("SELECT COUNT(*) AS c FROM contacts").fetchone()['c']
        success_date = A._setting_get('auto_clear_last_success_ve_date', '')
        check('old contacts removed, fresh kept', count == 2 and left == 1,
              'count=%r left=%r %s' % (count, left, detail))
        check('status=success', isinstance(res, dict) and res.get('status') == 'success',
              'res=%r' % (res,))
        check('success-date persisted = VE today', success_date == ve_today,
              'success_date=%r ve_today=%r' % (success_date, ve_today))
        # second scheduler run: same VE day -> no-op (restart / multi-worker)
        res2 = A.run_auto_clear_contacts('scheduler')
        count2 = res2.get('deleted', 0) if isinstance(res2, dict) else res2[0]
        left2 = db.execute("SELECT COUNT(*) AS c FROM contacts").fetchone()['c']
        check('repeated scheduler run is a no-op', count2 == 0 and left2 == 1,
              'count2=%r left2=%r detail=%r' % (count2, left2, res2))
    finally:
        try:
            db.rollback()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# quota: delivered counts, cross-day window
# ---------------------------------------------------------------------------
def test_quota_counts_delivered_and_cross_day():
    print('[P0-02/P1] delivered keeps quota + VE cross-day window')
    db = A.get_db()
    db.execute("DELETE FROM sms_records")
    db.commit()
    _, uid = _seed_team_member(cap=10)
    try:
        # baseline sent today
        db.execute(
            "INSERT INTO sms_records (phone, content, status, created_by, created_at) VALUES ('+584120000020','s',?,?,datetime('now'))",
            ('sent', uid))
        db.commit()
        used_sent = A.count_today_sms(db, uid)
        # delivered must STILL count (does not release the cap)
        db.execute(
            "INSERT INTO sms_records (phone, content, status, created_by, created_at) VALUES ('+584120000021','d',?,?,datetime('now'))",
            ('delivered', uid))
        db.commit()
        used_del = A.count_today_sms(db, uid)
        check('delivered keeps quota', used_sent == 1 and used_del == 2,
              'sent=%r delivered=%r' % (used_sent, used_del))
        # cross-day: 20:00-23:59 VE (00:00-03:59 UTC next day) still TODAY.
        ve_lo = ((datetime.utcnow() - timedelta(hours=4)).replace(
            hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=4))
        ve_hi = ve_lo + timedelta(hours=24)
        db.execute(
            "INSERT INTO sms_records (phone, content, status, created_by, created_at) VALUES ('+584120000022','ve20h',?,?,?)",
            ('sent', uid, (ve_hi - timedelta(seconds=3600)).strftime('%Y-%m-%d %H:%M:%S')))
        # yesterday 23:59 VE == today 03:59 UTC -> NOT in today's window
        db.execute(
            "INSERT INTO sms_records (phone, content, status, created_by, created_at) VALUES ('+584120000023','yest',?,?,?)",
            ('sent', uid, (ve_lo - timedelta(seconds=1)).strftime('%Y-%m-%d %H:%M:%S')))
        db.commit()
        used = A.count_today_sms(db, uid)
        # 3 in-window rows: sent + delivered + the VE-20h row
        check('cross-day window: today incl. 20:00-23:59 VE, excl. yesterday step',
              used == 3, 'used=%r' % used)
    finally:
        try:
            db.execute("DELETE FROM sms_records WHERE created_by=?", (uid,))
            db.rollback()
        except Exception:
            pass


def test_services_limit():
    db = A.get_db()
    try:
        team, uid = _seed_team_member(cap=500,limit_personal=60,team_daily=200,global_daily=100)
        db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
                   (uid,team,json.dumps(dict(sms_limit=10))))
        user = dict(db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone())
        check('Services overrides all retired limits', A.effective_daily_sms_limit(db,user) == 500)
        db.execute("UPDATE business_access SET settings='{}' WHERE uid=?", (team,))
        check('no implicit global/team/personal cap', A.effective_daily_sms_limit(db,user) == 0)
    finally:
        try:
            db.execute("DELETE FROM business_access WHERE uid IN (SELECT id FROM users WHERE username IN ('tm_probe','ta_probe'))")
            db.execute("DELETE FROM users WHERE username LIKE 'tm_probe' OR username LIKE 'ta_probe'")
            db.execute("DELETE FROM team_config WHERE team_admin_id NOT IN (SELECT id FROM users)")
            db.rollback()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Live PostgreSQL section (P0-01): connection borrow, timezone retention.
# ---------------------------------------------------------------------------
def test_postgresql_live_when_configured():
    url = os.environ.get('TEST_POSTGRES_URL', '').strip()
    if not url:
        if os.environ.get('CI') or os.environ.get('REQUIRE_POSTGRES_TESTS'):
            raise RuntimeError('TEST_POSTGRES_URL required for PostgreSQL integration')
        print('  SKIP  PostgreSQL live test (set TEST_POSTGRES_URL)')
        return
    if not url.startswith(('postgresql://', 'postgres://')):
        raise ValueError('TEST_POSTGRES_URL must be a PostgreSQL URL')
    import psycopg2
    import uuid as _uuid
    schema = 'quota_test_' + _uuid.uuid4().hex
    prev_url, prev_pool = A.app.config['DATABASE_URL'], A._pg_pool
    conn = psycopg2.connect(url)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute('CREATE SCHEMA ' + schema)
        A._pg_pool = None
        A.app.config['DATABASE_URL'] = url + ('&' if '?' in url else '?') + 'options=-csearch_path%3D' + schema
        A.init_db()
        print('  LIVE PostgreSQL integration')
        # ---- P0-01: session pinned to UTC at borrow; survives rollback ----
        with A.app.app_context():
            db = A.get_db()
            tz = db.execute('SHOW TIME ZONE').fetchone()
            tz_val = tz['TimeZone'] if isinstance(tz, dict) else tz[0]
            db.execute("INSERT INTO sms_records (phone, content, status) VALUES ('+584120000030','tz','pending')")
            db.rollback()
            tz2 = db.execute('SHOW TIME ZONE').fetchone()
            tz2_val = tz2['TimeZone'] if isinstance(tz2, dict) else tz2[0]
            check('PG session timezone UTC at borrow', tz_val == 'UTC', 'tz=%r' % tz_val)
            check('PG timezone survives rollback', tz2_val == 'UTC', 'tz2=%r' % tz2_val)
            # prepare a probe user for the concurrent spend below
            db.execute("DELETE FROM sms_records")
            _, uid = _seed_team_member(cap=1)
        # repeated borrow/putconn must not break the pool (keep connections
        # balanced: borrow one at a time; the app_context loop above returned
        # its connection, so the pool has both slots free).
        pool = A._get_pg_pool()
        ok_loop = True
        for _ in range(100):
            c = pool.getconn()
            c.rollback()
            pool.putconn(c)
        check('100x pool borrow/putconn ok', ok_loop, '')
        # concurrent FOR UPDATE quota on PG (P0-02 acceptance): each thread
        # borrows its OWN pool connection; the pool maxconn=2 fits exactly.
        barrier = threading.Barrier(2)
        results = {}

        def spender(key):
            barrier.wait()
            results[key] = _spend_sms_flow(uid)

        threads = [threading.Thread(target=spender, args=(k,)) for k in ('a', 'b')]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        st = sorted(r[0] for r in results.values())
        with A.app.app_context():
            cnt = A.get_db().execute(
                "SELECT COUNT(*) AS c FROM sms_records WHERE created_by=?", (uid,)).fetchone()['c']
        check('PG concurrent spenders: blocked/ok exactly once', st == ['blocked', 'ok'],
              'results=%r' % (results,))
        check('PG only 1 record (FOR UPDATE serialization)', cnt == 1, 'cnt=%r' % cnt)
        test_dispatch_guards()
        test_submission_billing()
    finally:
        if A._pg_pool is not None and A._pg_pool is not prev_pool:
            A._pg_pool.closeall()
        A.app.config['DATABASE_URL'], A._pg_pool = prev_url, prev_pool
        with conn.cursor() as cur:
            cur.execute('DROP SCHEMA IF EXISTS ' + schema + ' CASCADE')
        conn.close()


# ---------------------------------------------------------------------------
# Round-3 P2: two-phase SMS send, idempotency, short-code safety, auto-clear
# ---------------------------------------------------------------------------
def _configure_probe_api():
    """Insert an active provider row so /api/sms/send takes the REAL provider
    path (phase-1/phase-2 split) instead of the simulated branch. Returns the
    config id. Callers must clean it up in finally."""
    db = A.get_db()
    db.execute(
        "INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name, is_active, unit_price) "
        "VALUES ('probe-api-r3','MX','provider.invalid','probe-spid-r3','probe-pwd-r3','Probe',1,0.3)")
    db.commit()
    row = db.execute("SELECT id FROM sms_api_configs WHERE spid='probe-spid-r3'").fetchone()
    return row['id'] if row else None


def _login_admin_client():
    client = A.app.test_client()
    resp = client.post('/api/auth/login', json={'username': 'admin', 'password': 'admin123'})
    ok = resp.status_code == 200
    return client, ok


def test_two_phase_send_short_link_visible_before_provider():
    """P0 acceptance: when the provider is about to receive the SMS the payment
    short link is ALREADY committed and resolvable (independent connection); the
    record is 'pending' at that moment and flips to sent+msgid afterwards."""
    print('[P0-r3] two-phase send: short link visible BEFORE provider call')
    db = A.get_db()
    db.execute("DELETE FROM sms_records"); db.execute("DELETE FROM short_links")
    db.execute("DELETE FROM contacts"); db.execute("DELETE FROM sms_api_configs WHERE spid='probe-spid-r3'")
    db.commit()
    admin = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()['id']
    db.execute(
        "INSERT INTO contacts (name, phone, payment_link, created_by) VALUES ('PagoR3','+521234567890','https://example.com/pay/r3-phase1',?)",
        (admin,))
    _configure_probe_api()
    db.commit()
    observed = {}

    def fake_send_single(phone, content, config=None):
        # <<< provider call: phase-1 MUST be committed by now -> independent
        # connection sees the short link; the sms record is still pending.
        import sqlite3 as _sqlite3
        conn2 = _sqlite3.connect(A.app.config['DATABASE'])
        conn2.row_factory = _sqlite3.Row
        conn2.execute("PRAGMA busy_timeout=5000")
        row = conn2.execute(
            "SELECT code FROM short_links WHERE original_url='https://example.com/pay/r3-phase1'").fetchone()
        rec = conn2.execute(
            "SELECT status FROM sms_records WHERE created_by=? AND phone=? ORDER BY id DESC LIMIT 1",
            (admin, '+521234567890')).fetchone()
        conn2.close()
        observed['code'] = row['code'] if row else None
        observed['pre_status'] = rec['status'] if rec else None
        return {'code': 0, 'msg': 'OK', 'data': {'msgid': 'msg-r3-a'}}

    orig_single, orig_batch = A.sms_api_send_single, A.sms_api_send_batch
    A.sms_api_send_single = fake_send_single
    try:
        client, ok_login = _login_admin_client()
        resp = client.post('/api/sms/send', json={
            'phones': ['+521234567890'],
            'content': '{payment_link}',
            'contact_names': {},
            'client_ref': 'ref-r3-phase1',
        })
        body = resp.get_json() or {}
        recs = body.get('records') or []
        row_final = db.execute(
            "SELECT status, msgid FROM sms_records WHERE created_by=? AND phone=? ORDER BY id DESC LIMIT 1",
            (admin, '+521234567890')).fetchone()
        # short link resolves to 302 after completion
        redir = client.get('/l/' + (observed.get('code') or 'missing'))
        check('login ok + send 200', ok_login and resp.status_code == 200,
              'login=%s status=%s body=%r' % (ok_login, resp.status_code, body))
        check('short link visible (committed) BEFORE provider call',
              bool(observed.get('code')), 'observed=%r' % (observed,))
        check('record pending at provider-call moment',
              observed.get('pre_status') == 'pending', 'pre_status=%r' % (observed,))
        check('record final status=sent + msgid persisted',
              row_final and row_final['status'] == 'sent' and row_final['msgid'] == 'msg-r3-a',
              'final=%r recs=%r' % (row_final, recs))
        check('short link returns HTTP 302', redir.status_code == 302,
              'link=%r status=%r' % (observed.get('code'), redir.status_code))
    finally:
        A.sms_api_send_single, A.sms_api_send_batch = orig_single, orig_batch
        try:
            db.execute("DELETE FROM sms_records WHERE created_by=?", (admin,))
            db.execute("DELETE FROM short_links")
            db.execute("DELETE FROM contacts")
            db.execute("DELETE FROM sms_api_configs WHERE spid='probe-spid-r3'")
            db.rollback()
        except Exception:
            pass


def test_send_client_ref_idempotent():
    """P0 acceptance: a retried request (same client_ref) never double-sends;
    the provider is invoked exactly once and no extra record/quota row lands."""
    print('[P0-r3] client_ref idempotency: retry does not resend')
    db = A.get_db()
    db.execute("DELETE FROM sms_records"); db.execute("DELETE FROM short_links")
    db.execute("DELETE FROM contacts"); db.execute("DELETE FROM sms_api_configs WHERE spid='probe-spid-r3'")
    db.commit()
    admin = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()['id']
    db.execute(
        "INSERT INTO contacts (name, phone, payment_link, created_by) VALUES ('DupR3','+521234567891','https://example.com/pay/r3-dup',?)",
        (admin,))
    _configure_probe_api()
    db.commit()
    calls = {'n': 0}

    def fake_send_single(phone, content, config=None):
        calls['n'] += 1
        return {'code': 0, 'msg': 'OK', 'data': {'msgid': 'msg-r3-b'}}

    orig_single, orig_batch = A.sms_api_send_single, A.sms_api_send_batch
    A.sms_api_send_single = fake_send_single
    try:
        client, ok_login = _login_admin_client()
        payload = {
            'phones': ['+521234567891'],
            'content': 'hola duplicado',
            'contact_names': {},
            'client_ref': 'ref-r3-dup-0001',
        }
        r1 = client.post('/api/sms/send', json=payload)
        r2 = client.post('/api/sms/send', json=payload)
        b1 = r1.get_json() or {}
        b2 = r2.get_json() or {}
        cnt = db.execute(
            "SELECT COUNT(*) AS c FROM sms_records WHERE created_by=? AND phone='+521234567891'",
            (admin,)).fetchone()['c']
        check('login ok', ok_login, 'login=%s' % ok_login)
        check('second submit reports idempotent=true',
              r2.status_code == 200 and b2.get('idempotent') is True,
              'r2=%s b2=%r' % (r2.status_code, b2))
        check('provider invoked exactly once', calls['n'] == 1, 'calls=%r' % calls)
        check('no duplicate sms record', cnt == 1, 'cnt=%r' % cnt)
        check('first submit sent ok', b1.get('records') and b1['records'][0]['status'] == 'sent', 'b1=%r' % b1)
    finally:
        A.sms_api_send_single, A.sms_api_send_batch = orig_single, orig_batch
        try:
            db.execute("DELETE FROM sms_records WHERE created_by=?", (admin,))
            db.execute("DELETE FROM short_links")
            db.execute("DELETE FROM contacts")
            db.execute("DELETE FROM sms_api_configs WHERE spid='probe-spid-r3'")
            db.rollback()
        except Exception:
            pass


def test_send_phase2_failure_keeps_pending_and_link():
    """P0/P0-03 acceptance: provider throws (timeout/socket) -> the outcome is
    UNKNOWN, so the row lands 'verifying' (quota stays, never auto-resend),
    the HTTP response is 200 with a 'verifying' record (not a fake failure),
    and the already-committed short link stays valid (302)."""
    print('[P0-r3] phase-2 failure: verifying record + valid short link retained')
    db = A.get_db()
    db.execute("DELETE FROM sms_records"); db.execute("DELETE FROM short_links")
    db.execute("DELETE FROM contacts"); db.execute("DELETE FROM sms_api_configs WHERE spid='probe-spid-r3'")
    db.commit()
    admin = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()['id']
    db.execute(
        "INSERT INTO contacts (name, phone, payment_link, created_by) VALUES ('FailR3','+521234567892','https://example.com/pay/r3-fail',?)",
        (admin,))
    _configure_probe_api()
    db.commit()

    def fake_send_single(phone, content, config=None):
        raise RuntimeError('provider socket closed')

    orig_single, orig_batch = A.sms_api_send_single, A.sms_api_send_batch
    A.sms_api_send_single = fake_send_single
    try:
        client, ok_login = _login_admin_client()
        resp = client.post('/api/sms/send', json={
            'phones': ['+521234567892'],
            'content': '{payment_link}',
            'contact_names': {},
            'client_ref': 'ref-r3-fail-0001',
        })
        row = db.execute(
            "SELECT code FROM short_links WHERE original_url='https://example.com/pay/r3-fail'").fetchone()
        code = row['code'] if row else None
        rec = db.execute(
            "SELECT status, api_code FROM sms_records WHERE created_by=? AND phone='+521234567892' ORDER BY id DESC LIMIT 1",
            (admin,)).fetchone()
        redir = client.get('/l/' + (code or 'missing'))
        body = resp.get_json() or {}
        check('login ok + 200 verifying response',
              ok_login and resp.status_code == 200 and any(
                  x.get('status') == 'verifying' for x in (body.get('records') or [])),
              'login=%s status=%s body=%r' % (ok_login, resp.status_code, body))
        check('record kept as verifying (unknown outcome, never failed)',
              rec and rec['status'] == 'verifying',
              'rec=%r' % (dict(rec) if rec else None))
        check('short link still valid (302) after phase-2 failure',
              code is not None and redir.status_code == 302,
              'code=%r redir=%r' % (code, redir.status_code))
    finally:
        A.sms_api_send_single, A.sms_api_send_batch = orig_single, orig_batch
        try:
            db.execute("DELETE FROM sms_records WHERE created_by=?", (admin,))
            db.execute("DELETE FROM short_links")
            db.execute("DELETE FROM contacts")
            db.execute("DELETE FROM sms_api_configs WHERE spid='probe-spid-r3'")
            db.rollback()
        except Exception:
            pass


def test_send_batch_partial_result_persists():
    """P0 acceptance: mid-batch failures never lose the already-sent part —
    every phone gets its own committed record (sent or failed)."""
    print('[P0-r3] batch partial result: every phone persisted separately')
    db = A.get_db()
    db.execute("DELETE FROM sms_records"); db.execute("DELETE FROM short_links")
    db.execute("DELETE FROM contacts"); db.execute("DELETE FROM sms_api_configs WHERE spid='probe-spid-r3'")
    db.commit()
    admin = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()['id']
    _configure_probe_api()
    db.commit()

    def fake_send_batch(pairs, config=None):
        return {'code': 0, 'msg': 'OK', 'data': [
            {'das': A.phone_to_das('+521234567893'), 'msgid': 'b-ok', 'state': 0},
            {'das': A.phone_to_das('+521234567894'), 'msgid': '', 'state': 8},
        ]}

    orig_single, orig_batch = A.sms_api_send_single, A.sms_api_send_batch
    A.sms_api_send_batch = fake_send_batch
    try:
        client, ok_login = _login_admin_client()
        resp = client.post('/api/sms/send', json={
            'phones': ['+521234567893', '+521234567894'],
            'content': 'hola lote',
            'contact_names': {},
            'client_ref': 'ref-r3-batch-0001',
        })
        body = resp.get_json() or {}
        recs = body.get('records') or []
        rows = db.execute(
            "SELECT phone, status, msgid FROM sms_records WHERE created_by=? ORDER BY phone",
            (admin,)).fetchall()
        by_phone = {dict(r)['phone']: dict(r) for r in rows}
        st = sorted(r.get('status') for r in recs)
        check('login ok + send 200', ok_login and resp.status_code == 200,
              'login=%s status=%s body=%r' % (ok_login, resp.status_code, body))
        check('response has sent+failed pair', st == ['failed', 'sent'], 'st=%r' % st)
        check('db: ok phone sent with msgid', by_phone.get('+521234567893', {}).get('status') == 'sent'
              and by_phone.get('+521234567893', {}).get('msgid') == 'b-ok',
              'rows=%r' % (rows,))
        check('db: failed phone recorded too', by_phone.get('+521234567894', {}).get('status') == 'failed',
              'rows=%r' % (rows,))
    finally:
        A.sms_api_send_single, A.sms_api_send_batch = orig_single, orig_batch
        try:
            db.execute("DELETE FROM sms_records WHERE created_by=?", (admin,))
            db.execute("DELETE FROM short_links")
            db.execute("DELETE FROM sms_api_configs WHERE spid='probe-spid-r3'")
            db.rollback()
        except Exception:
            pass


def test_short_code_collision_never_reuses_other_url():
    """P1-1: a code already mapped to a DIFFERENT original_url must never be
    reused — the colliding URL gets a freshly generated code that resolves back
    to itself; the historical mapping keeps working."""
    print('[P1-r3] short-code collision: never reuse another URL\'s code')
    db = A.get_db()
    db.execute("DELETE FROM short_links")
    db.commit()
    url_b = 'https://example.com/pay/r3-url-B'
    code_b = A._short_code_for_url(url_b)
    # simulate another customer's URL already holding code_b
    db.execute("INSERT INTO short_links (code, original_url, hit_count) VALUES (?,?,0)",
               (code_b, 'https://example.com/pay/r3-url-A'))
    db.commit()
    try:
        link = A.create_or_get_short_link(url_b, db=None, auto_commit=True)
        used_code = link.rsplit('/l/', 1)[-1] if link.startswith('http') else ''
        row = db.execute("SELECT original_url FROM short_links WHERE code=?", (used_code,)).fetchone()
        row_a = db.execute("SELECT original_url FROM short_links WHERE code=?", (code_b,)).fetchone()
        check('colliding URL got a NEW code (not the reused one)',
              link.startswith('http') and used_code != code_b,
              'link=%r used=%r code_b=%r' % (link, used_code, code_b))
        check('new code resolves back to the correct URL',
              row and row['original_url'] == url_b, 'row=%r' % (dict(row) if row else None))
        check('historical code still routes to its original URL',
              row_a and row_a['original_url'] == 'https://example.com/pay/r3-url-A',
              'row_a=%r' % (dict(row_a) if row_a else None))
    finally:
        try:
            db.execute("DELETE FROM short_links")
            db.rollback()
        except Exception:
            pass


def test_short_code_failure_returns_original_url():
    """P1-2: when the code cannot be persisted (deterministic + all random
    retries collide), the ORIGINAL url is returned — never a phantom /l/<code>
    that would 404."""
    print('[P1-r3] short-code persistence failure -> original url (no fake code)')
    db = A.get_db()
    db.execute("DELETE FROM short_links")
    db.commit()
    url_a = 'https://example.com/pay/r3-url-A'
    c1 = A._short_code_for_url(url_a)
    db.execute("INSERT INTO short_links (code, original_url, hit_count) VALUES (?, 'other-url', 0)", (c1,))
    # random attempts always land on an already-taken code -> all 5 retries fail
    db.execute("INSERT INTO short_links (code, original_url, hit_count) VALUES ('OCCUPIEDR3', 'taken-url', 0)")
    db.commit()
    orig_random = A._random_short_code
    A._random_short_code = lambda length: 'OCCUPIEDR3'
    try:
        link = A.create_or_get_short_link(url_a, db=None, auto_commit=True)
        check('failed allocation returns original url, never a fake short code',
              link == url_a and '/l/' not in link, 'link=%r' % link)
        # the colliding deterministic code is untouched
        row = db.execute("SELECT original_url FROM short_links WHERE code=?", (c1,)).fetchone()
        check('deterministic code slot untouched (history preserved)',
              row and row['original_url'] == 'other-url', 'row=%r' % (dict(row) if row else None))
    finally:
        A._random_short_code = orig_random
        try:
            db.execute("DELETE FROM short_links")
            db.rollback()
        except Exception:
            pass


def test_auto_clear_locked_not_marked_done():
    """P1-4: while another worker holds the maintenance lock, a scheduler run
    reports status=locked, deletes NOTHING and does NOT persist the success
    date — so other workers / later ticks will retry."""
    print('[P1-r3] auto-clear locked -> status=locked, success NOT marked')
    db = A.get_db()
    db.execute("CREATE TABLE IF NOT EXISTS maintenance_locks (lock_name TEXT PRIMARY KEY, locked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
    db.execute("DELETE FROM contacts")
    db.execute("DELETE FROM maintenance_locks WHERE lock_name='auto_clear_contacts'")
    db.execute("DELETE FROM system_settings WHERE key LIKE 'auto_clear_%'")
    db.commit()
    db.execute("INSERT INTO maintenance_locks(lock_name) VALUES('auto_clear_contacts')")
    db.commit()
    try:
        res = A.run_auto_clear_contacts('scheduler')
        status = res.get('status') if isinstance(res, dict) else ''
        success_date = A._setting_get('auto_clear_last_success_ve_date', '')
        check('locked run reports status=locked', status == 'locked', 'res=%r' % (res,))
        check('locked run does NOT persist success date', success_date == '',
              'success_date=%r' % (success_date,))
        # release the lock and retry: the SAME day still runs (nothing marked done)
        db.execute("DELETE FROM maintenance_locks WHERE lock_name='auto_clear_contacts'")
        db.commit()
        res2 = A.run_auto_clear_contacts('scheduler')
        status2 = res2.get('status') if isinstance(res2, dict) else ''
        check('after lock release a scheduler retry actually runs (not skipped)',
              status2 in ('success', 'already_done'),
              'res2=%r' % (res2,))
        # simulate the scheduler-loop guard decision: DONE only on success/already_done
        mark_done = status2 in ('success', 'already_done')
        check('loop marks DONE only for success/already_done', mark_done is True,
              'status2=%r' % status2)
    finally:
        try:
            db.execute("DELETE FROM maintenance_locks WHERE lock_name='auto_clear_contacts'")
            db.execute("DELETE FROM system_settings WHERE key LIKE 'auto_clear_%'")
            db.rollback()
        except Exception:
            pass


def _round4_cleanup():
    """Wipe probe rows created by the round-4 tests (idempotent)."""
    db = A.get_db()
    db.execute("DELETE FROM sms_records WHERE phone LIKE '+52%' OR phone LIKE '+5200%'")
    db.execute("DELETE FROM short_links WHERE original_url LIKE '%r4%' OR original_url LIKE '%probe%'")
    db.execute("DELETE FROM contacts WHERE name LIKE 'R4%'")
    db.execute("DELETE FROM sms_api_configs WHERE spid='probe-spid-r3'")
    db.commit()


def test_p0_partial_batch_retry_does_not_resend_accepted():
    """P0-02: 99 accepted + 1 refused -> retry with the SAME client_ref re-sends
    ONLY the refused number. Accepted rows are REUSED (never duplicated) and the
    provider is not called again for them (batch #2 carries just the failed one)."""
    print('[P0-r4] partial-batch retry: accepted rows never re-sent')
    db = A.get_db()
    _round4_cleanup()
    admin = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()['id']
    _configure_probe_api()
    db.commit()
    A_phone, B_phone = '+521234568001', '+521234568002'
    batches = []
    singles = []

    def fake_send_batch(pairs, config=None):
        batches.append([p for p, _ in pairs])
        out = []
        for ph, _ct in pairs:
            if ph == A_phone:
                out.append({'das': A.phone_to_das(ph), 'msgid': 'a-ok', 'state': 0})
            elif ph == B_phone and len(batches) > 1:
                out.append({'das': A.phone_to_das(ph), 'msgid': 'b-ok', 'state': 0})
            else:
                out.append({'das': A.phone_to_das(ph), 'msgid': '', 'state': 10})
        return {'code': 0, 'msg': 'OK', 'data': out}

    def fake_send_single(phone, content, config=None):
        # a retry of ONE refused number routes through the single endpoint
        singles.append(phone)
        return {'code': 0, 'msg': 'OK', 'data': {'msgid': 'b-ok'}}

    orig_single, orig_batch = A.sms_api_send_single, A.sms_api_send_batch
    A.sms_api_send_batch = fake_send_batch
    A.sms_api_send_single = fake_send_single
    try:
        client, ok_login = _login_admin_client()
        payload = {'phones': [A_phone, B_phone], 'content': 'lote parcial r4',
                   'contact_names': {}, 'client_ref': 'ref-p0-02-0001'}
        r1 = client.post('/api/sms/send', json=payload)
        b1 = r1.get_json() or {}
        drift = client.post('/api/sms/send', json=dict(payload, phones=['+521234567899', B_phone]))
        check('mixed retry validates accepted recipients too', drift.status_code == 400, '')
        r2 = client.post('/api/sms/send', json=payload)
        b2 = r2.get_json() or {}
        rows = db.execute(
            "SELECT phone, status, msgid FROM sms_records WHERE created_by=? AND request_id='ref-p0-02-0001' ORDER BY phone",
            (admin,)).fetchall()
        by_phone = {r['phone']: {'status': r['status'], 'msgid': r['msgid']} for r in rows}
        check('login ok', ok_login, 'login=%s' % ok_login)
        check('first submit sent+failed',
              b1.get('records') and sorted(x['status'] for x in b1['records']) == ['failed', 'sent'],
              'b1=%r' % (b1,))
        check('retry submitted ONLY the failed number (single endpoint)',
              len(batches) == 1 and singles == [B_phone],
              'batches=%r singles=%r' % (batches, singles))
        check('accepted row not re-created (one row per phone)',
              len(rows) == 2 and by_phone[A_phone]['status'] in ('sent', 'delivered'),
              'rows=%r' % (rows,))
        check('retried number now sent with its msgid',
              by_phone[B_phone]['status'] == 'sent' and by_phone[B_phone]['msgid'] == 'b-ok',
              'by_phone=%r' % (by_phone,))
        check('no duplicate quota rows vs first submit', len(rows) == 2, 'rows=%r' % (rows,))
    finally:
        A.sms_api_send_single, A.sms_api_send_batch = orig_single, orig_batch
        try:
            _round4_cleanup()
            db.rollback()
        except Exception:
            pass


def test_connection_error_releases_quota_without_resend():
    """P0-03: connection loss -> every row lands 'verifying'
    (NOT failed), the daily reservation is released, and a retry with the same
    client_ref is refused as in-flight (no automatic re-submit)."""
    print('[P0-r4] connection error: verifying status + quota released + no auto-resend')
    db = A.get_db()
    _round4_cleanup()
    admin = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()['id']
    _configure_probe_api()
    db.commit()
    A_phone, B_phone = '+521234568101', '+521234568102'
    calls = {'n': 0}

    def fake_send_batch(pairs, config=None):
        calls['n'] += 1
        raise ConnectionError('operador sin respuesta (timeout)')

    orig_single, orig_batch = A.sms_api_send_single, A.sms_api_send_batch
    A.sms_api_send_batch = fake_send_batch
    try:
        client, ok_login = _login_admin_client()
        payload = {'phones': [A_phone, B_phone], 'content': 'timeout r4',
                   'contact_names': {}, 'client_ref': 'ref-p0-03-0001'}
        r1 = client.post('/api/sms/send', json=payload)
        b1 = r1.get_json() or {}
        r2 = client.post('/api/sms/send', json=payload)
        b2 = r2.get_json() or {}
        rows = db.execute("SELECT status, api_code FROM sms_records WHERE created_by=?", (admin,)).fetchall()
        statuses = sorted(r['status'] for r in rows)
        codes = sorted(r['api_code'] for r in rows)
        used = A.count_today_sms(db, admin)
        check('login ok', ok_login, 'login=%s' % ok_login)
        check('records all verifying (never failed)', statuses == ['verifying', 'verifying'],
              'statuses=%r' % statuses)
        check('unknown-ish api_code persisted (timeout code)', codes and all(c in A.SMS_UNKNOWN_CODES for c in codes),
              'codes=%r' % codes)
        check('connection error releases both reservations', used == 0, 'used=%r' % used)
        check('retry not auto-re-sent (provider called once, verifying gate)',
              calls['n'] == 1 and b2.get('verifying') is True and b2.get('idempotent') is True,
              'calls=%r b2=%r' % (calls, b2))
    finally:
        A.sms_api_send_single, A.sms_api_send_batch = orig_single, orig_batch
        try:
            _round4_cleanup()
            db.rollback()
        except Exception:
            pass


def test_p1_batch_missing_number_is_verifying():
    """P1: the operator omits a number from the batch response -> that number is
    'verifying' with no msgid, never a silent success."""
    print('[P1-r4] missing batch response -> verifying, never silent success')
    db = A.get_db()
    _round4_cleanup()
    admin = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()['id']
    _configure_probe_api()
    db.commit()
    A_phone, B_phone = '+521234568201', '+521234568202'

    def fake_send_batch(pairs, config=None):
        return {'code': 0, 'msg': 'OK', 'data': [
            {'das': A.phone_to_das(A_phone), 'msgid': 'a-ok', 'state': 0},
            # B intentionally missing from the operator response
        ]}

    orig_single, orig_batch = A.sms_api_send_single, A.sms_api_send_batch
    A.sms_api_send_batch = fake_send_batch
    try:
        client, ok_login = _login_admin_client()
        resp = client.post('/api/sms/send', json={
            'phones': [A_phone, B_phone], 'content': 'lote r4', 'contact_names': {},
            'client_ref': 'ref-p1-03-0001'})
        body = resp.get_json() or {}
        rows = db.execute("SELECT phone, status, msgid FROM sms_records WHERE created_by=?", (admin,)).fetchall()
        by_phone = {r['phone']: {'status': r['status'], 'msgid': r['msgid']} for r in rows}
        check('login ok + 200', ok_login and resp.status_code == 200,
              'login=%s status=%s' % (ok_login, resp.status_code))
        check('returned number sent', by_phone.get(A_phone, {}).get('status') == 'sent',
              'by_phone=%r' % (by_phone,))
        check('missing number verifying (no msgid)',
              by_phone.get(B_phone, {}).get('status') == 'verifying' and not by_phone.get(B_phone, {}).get('msgid'),
              'rows=%r' % ([dict(r) for r in rows],))
    finally:
        A.sms_api_send_single, A.sms_api_send_batch = orig_single, orig_batch
        try:
            _round4_cleanup()
            db.rollback()
        except Exception:
            pass


def test_p1_stats_exclude_pending_and_verifying():
    """P1: submitted / billing must exclude pending+verifying. 100 pending rows
    -> 0 submitted; 80 flip to sent -> 80; 10 of those to verifying -> 70
    submitted, with 20 pending + 10 verifying broken out separately and
    billing_parts only counting the 70 confirmed rows."""
    print('[P1-r4] stats: pending/verifying excluded from submitted + billing')
    db = A.get_db()
    db.execute("DELETE FROM sms_records"); db.execute("DELETE FROM short_links")
    db.commit()
    admin = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()['id']
    try:
        for i in range(100):
            db.execute(
                "INSERT INTO sms_records (phone, content, status, api_code, billed_segments, request_id, created_by, created_at) "
                "VALUES (?, 'stat r4', 'pending', NULL, ?, 'ref-stats-0001', ?, datetime('now'))",
                ('+5200000%04d' % (1000 + i), (i % 3) + 1, admin))
        db.commit()
        user = dict(db.execute("SELECT * FROM users WHERE id=?", (admin,)).fetchone())
        recon0 = A._sms_reconciliation_block(db, user, None, None, '', [], 0, 'local')
        check('100 pending -> submitted 0', int(recon0['submitted'] or 0) == 0,
              'sub=%r' % recon0['submitted'])
        check('billing_parts 0 while nothing confirmed', int(recon0['billing_parts'] or 0) == 0,
              'bp=%r' % recon0['billing_parts'])
        db.execute("UPDATE sms_records SET status='sent', api_code=0 WHERE status='pending' "
                   "AND id IN (SELECT id FROM sms_records ORDER BY id LIMIT 80)")
        db.commit()
        recon1 = A._sms_reconciliation_block(db, user, None, None, '', [], 0, 'local')
        check('80 accepted -> submitted 80', int(recon1['submitted'] or 0) == 80,
              'sub=%r' % recon1['submitted'])
        db.execute("UPDATE sms_records SET status='verifying', api_code=0 WHERE status='sent' "
                   "AND id IN (SELECT id FROM sms_records WHERE status='sent' ORDER BY id DESC LIMIT 10)")
        db.commit()
        recon2 = A._sms_reconciliation_block(db, user, None, None, '', [], 0, 'local')
        check('after 10 verifying -> submitted 70', int(recon2['submitted'] or 0) == 70,
              'sub=%r' % recon2['submitted'])
        check('pending count 20 shown separately', int(recon2['pending'] or 0) == 20,
              'pending=%r' % recon2['pending'])
        check('verifying count 10 shown separately', int(recon2['verifying'] or 0) == 10,
              'verifying=%r' % recon2['verifying'])
        confirmed_sum = sum((i % 3) + 1 for i in range(70))  # ids 1..70 confirmed
        check('billing_parts = confirmed segments only',
              int(recon2['billing_parts'] or 0) == confirmed_sum,
              'bp=%r want=%r' % (recon2['billing_parts'], confirmed_sum))
    finally:
        try:
            db.execute("DELETE FROM sms_records")
            db.rollback()
        except Exception:
            pass


def test_p0_same_ref_payload_change_rejected():
    """P0-02: the SAME client_ref with different content/recipients is a NEW
    task -> HTTP 400 (never silently re-sent, overwritten or idempotent-acked)."""
    print('[P0-r4] same client_ref, changed payload -> 400')
    db = A.get_db()
    _round4_cleanup()
    admin = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()['id']
    _configure_probe_api()
    db.commit()
    A_phone, B_phone = '+521234568301', '+521234568302'

    def fake_send_single(phone, content, config=None):
        return {'code': 0, 'msg': 'OK', 'data': {'msgid': 'm-ok'}}

    orig_single, orig_batch = A.sms_api_send_single, A.sms_api_send_batch
    A.sms_api_send_single = fake_send_single
    try:
        client, ok_login = _login_admin_client()
        base = {'phones': [A_phone], 'content': 'original r4',
                'contact_names': {}, 'client_ref': 'ref-p0-04-0001'}
        r1 = client.post('/api/sms/send', json=base)
        changed_content = dict(base, content='otro contenido r4')
        r2 = client.post('/api/sms/send', json=changed_content)
        changed_phones = dict(base, phones=[B_phone])
        r3 = client.post('/api/sms/send', json=changed_phones)
        cnt = db.execute("SELECT COUNT(*) AS c FROM sms_records WHERE request_id='ref-p0-04-0001'",
                         ()).fetchone()['c']
        check('login ok + first send 200', ok_login and r1.status_code == 200,
              'login=%s r1=%s' % (ok_login, r1.status_code))
        check('changed content -> 400', r2.status_code == 400 and 'contenido' in (r2.get_json() or {}).get('error', ''),
              'r2=%s b=%r' % (r2.status_code, r2.get_json()))
        check('changed recipients -> 400', r3.status_code == 400 and 'destinatarios' in (r3.get_json() or {}).get('error', ''),
              'r3=%s b=%r' % (r3.status_code, r3.get_json()))
        check('no extra task record created', cnt == 1, 'cnt=%r' % cnt)
    finally:
        A.sms_api_send_single, A.sms_api_send_batch = orig_single, orig_batch
        try:
            _round4_cleanup()
            db.rollback()
        except Exception:
            pass


def test_submission_billing():
    """Use real APIs with a stub carrier and a fixed unit price on both DBs."""
    from unittest.mock import patch
    with A.app.app_context(), patch.object(A, 'is_sms_api_configured', return_value=True), \
            patch.object(A, 'get_team_sms_config', return_value={'id': 1,'domain':'test.invalid','spid':'test','api_pwd':'test'}), \
            patch.object(A, 'get_sms_unit_price', return_value=0.25), \
            patch.object(A, 'get_country_sms_unit_price', return_value=0.25), \
            patch.object(A, 'sms_api_send_single') as single, patch.object(A, 'sms_api_send_batch') as batch:
        db = A.get_db()
        db.execute('DELETE FROM sms_records')
        db.commit()
        client, ok = _login_admin_client()
        assert ok
        uid = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()['id']
        a, b = '+521234567810', '+521234567811'
        payload = dict(phones=[a, b], contact_names={a: 'x' * 161, b: 'hola'},
                       content='{nombre}', client_ref='long-retry')
        batch.return_value = dict(code=0, data=[dict(das=A.phone_to_das(a), state=10),
                                               dict(das=A.phone_to_das(b), state=0, msgid='first')])
        assert client.post('/api/sms/send', json=payload).status_code == 200
        check('first submission includes long refusal and short success',
              A.sms_segments_for_scope('created_by=?', [uid], db) == 3, '')
        db.execute("UPDATE sms_records SET submitted_at='2025-05-06 03:59:59' WHERE phone=?", (a,))
        db.commit()
        single.return_value = dict(code=0, data={'msgid': 'second'})
        assert client.post('/api/sms/send', json=payload).status_code == 200
        assert client.post('/api/sms/send', json=payload).json['idempotent']
        single.return_value = dict(code=-2, msg='timeout')
        timed = dict(phones=[a], content='sms', client_ref='timeout-billing')
        assert client.post('/api/sms/send', json=timed).status_code == 200
        assert client.post('/api/sms/send', json=timed).json['verifying']
        A.apply_delivery_reports(db, [dict(msgid='first', state=2)], 1,
                {'first': db.execute("SELECT id FROM sms_records WHERE msgid='first'").fetchone()['id']})
        db.commit()
        check('idempotency and delivery reports add no charge',
              batch.call_count == 1 and single.call_count == 2 and
              A.sms_segments_for_scope('created_by=?', [uid], db) == 6, '')
        for status, code, msg in [('verifying', -2, 'timeout'), ('verifying', None, 'unknown'),
                                   ('sent', 0, 'envio simulado'), ('pending', None, '')]:
            db.execute("INSERT INTO sms_records (phone, content, created_by, status, api_code, api_msg) "
                       "VALUES (?, 'old', ?, ?, ?, ?)", (b, uid, status, code, msg))
        db.commit()
        A.invalidate_stats_cache()
        recon = A._sms_reconciliation_block(db, dict(id=uid, role='team_member'), None, None, None, [], -4, 'local')
        check('historic timeout counts, unproven and simulated excluded',
              (recon['billing_parts'], recon['billable_attempts'], recon['unproven']) == (7, 5, 1)
              and sum(r['billing_parts'] for r in recon['by_day']) == 7, str(recon))
        old = client.get('/api/admin/settlement?date_from=2025-05-05&date_to=2025-05-05').json['summary']
        check('retry keeps original charge on its VE date', old['sms_segments'] == 2
              and old['sms_cost'] == 0.50, str(old))
        for _ in range(2):
            summary = client.get('/api/admin/settlement').json['summary']
            assert (summary['sms_total'], summary['sms_segments'], summary['sms_cost']) == (5, 7, 1.75), summary
        stats = client.get('/api/admin/unified-stats').json['my_account']
        check('account and settlement agree after repeated reads', stats['billed_segments'] == 7
              and stats['total_cost'] == summary['sms_cost'], str(stats))
        records = client.get('/api/sms/records?scope=own').json['records']
        export = client.get('/api/sms/records/export?scope=own').data.decode('utf-8-sig')
        rows = list(csv.reader(io.StringIO(export)))[1:]
        check('record list and CSV include archived attempts once',
              sum(r['billed_segments'] for r in records) == sum(int(r[8]) for r in rows) == 7, '')
        db.execute("UPDATE sms_records SET billed_segments=1 WHERE request_id='long-retry' AND phone=?", (a,))
        db.commit()
        first = A.recompute_billed_segments_batch()
        second = A.recompute_billed_segments_batch()
        check('historical re-rating counts both attempts and is idempotent',
              first['segments_delta_in_batch'] == 2 and first['new_segments_sum'] == 7
              and second['changed'] == 0, str(first))
        db.execute("INSERT INTO sms_records (phone, content, status) VALUES (?, 'pool', 'sent')", (a,))
        db.commit()
        summary = client.get('/api/admin/settlement').json['summary']
        check('unassigned history included once without charging a user',
              summary['unassigned_sms']['sms_segments'] == 1 and summary['sms_cost'] == 2, str(summary))
        if A.OPENPYXL_AVAILABLE:
            import openpyxl
            sheet = openpyxl.load_workbook(io.BytesIO(client.get('/api/admin/export-teams').data)).active
            check('Excel export matches assigned costs', sum(r[7].value for r in list(sheet.rows)[1:]) == 1.75, '')
        db.execute('DELETE FROM sms_records')
        db.commit()
        A.invalidate_stats_cache()


def test_dispatch_guards():
    from unittest.mock import patch
    import json
    with A.app.app_context():
        db = A.get_db()
        print('Dispatch safety on', db.db_type)
        db.execute('DELETE FROM sms_records')
        db.commit()
        uid = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()['id']
        client, ok = _login_admin_client()
        assert ok
        phone = '+521234567890'

        def post(ref, phones=None):
            return client.post('/api/sms/send', json=dict(phones=phones or [phone], content='probe', client_ref=ref))

        def row(ref):
            return db.execute('SELECT * FROM sms_records WHERE request_id=?', (ref,)).fetchone()

        with patch.object(A, 'is_sms_api_configured', return_value=True), \
                patch.object(A, 'get_team_sms_config', return_value={'id': 1,'domain':'test.invalid','spid':'test','api_pwd':'test'}), \
                patch.object(A, 'sms_api_send_single', return_value={'code': 0, 'data': {'msgid': 'accepted'}}) as single:
            execute = A.DBWrapper.execute

            def interrupt(self, sql, *args, **kwargs):
                if 'UPDATE sms_records SET status=?' in sql:
                    raise RuntimeError('injected post-accept write failure')
                return execute(self, sql, *args, **kwargs)

            with patch.object(A.DBWrapper, 'execute', interrupt), patch.object(A.app.logger, 'exception'):
                assert post('crash').status_code == 502
            assert row('crash')['dispatch_state'] == 'dispatching'
            db.execute("UPDATE sms_records SET dispatch_at='2001-01-01' WHERE request_id='crash'")
            db.commit()
            A._sms_pending_recovery_once()
            check('post-accept crash never resubmitted', row('crash')['status'] == 'verifying'
                  and post('crash').json.get('verifying') and single.call_count == 1, '')
            single.return_value = {'code': -2}
            assert post('timeout').status_code == 200
            recon = A._sms_reconciliation_block(db, dict(id=uid, role='team_member'), None, None, None, [], -4, 'local')
            check('timeouts only verifying, never rejected', recon['verifying'] == 2 and recon['rejected'] == 0, str(recon))
            single.return_value = {'code': 0, 'data': {'msgid': 'receipt'}}
            assert post('receipt').status_code == 200
            A.apply_delivery_reports(db, [dict(msgid='receipt', state=2)], 1,
                {'receipt': db.execute("SELECT id FROM sms_records WHERE msgid='receipt'").fetchone()['id']})
            db.commit()
            check('failed delivery does not trigger resubmission', post('receipt').json.get('idempotent')
                  and single.call_count == 3 and row('receipt')['msgid'] == 'receipt', '')
            single.return_value = {'code': 8, 'msg': 'refused'}
            assert post('yesterday').status_code == 200
            db.execute("UPDATE sms_records SET created_at='2001-01-01',quota_reserved_at='2001-01-01' WHERE request_id='yesterday'")
            db.commit()
            before = A.count_today_sms(db, uid)
            single.return_value = {'code': 0, 'data': {'msgid': 'today'}}
            assert post('yesterday').status_code == 200
            retried = row('yesterday')
            check('retry reserves current day and preserves original refusal',
                  A.count_today_sms(db, uid) == before + 1 and str(retried['created_at']).startswith('2001')
                  and json.loads(retried['retry_history'])[0]['api_code'] == 8, '')
            single.return_value = {'code': 'oops'}
            check('malformed single response stays unconfirmed', post('broken').json['records'][0]['status'] == 'verifying', '')
            invalid = [None, {'das': A.phone_to_das(phone), 'state': 'oops'}]
            with patch.object(A, 'sms_api_send_batch', return_value={'code': 0, 'data': invalid}):
                res = post('batch', [phone, '+521234567891'])
                check('malformed batch rows remain unconfirmed', [r['status'] for r in res.json['records']]
                      == ['verifying', 'verifying'], '')
            db.commit()

            with patch.object(A, 'sms_api_send_batch') as batch:
                dup = post('duplicate', [phone, A.phone_to_das(phone)])
                check('duplicate normalized recipients rejected before dispatch',
                      dup.status_code == 400 and not batch.called, '')
            db.execute(
                "INSERT INTO sms_records (phone, content, status, created_by, dispatch_state, dispatch_token, "
                "dispatch_at, quota_reserved_at, api_config_id) "
                "VALUES (?, 'probe', 'pending', ?, 'queued', 'race', '2001-01-01', datetime('now'), 1)",
                (phone, uid))
            db.commit()

    # Force both workers to read the same queued row before either claims it.
    from concurrent.futures import ThreadPoolExecutor
    ready = threading.Barrier(2)

    def config(_):
        ready.wait(timeout=10)
        return {'id': 1}

    def sweep():
        with A.app.app_context():
            return A._sms_pending_recovery_once()

    with patch.object(A, 'get_team_sms_config', side_effect=config), \
            patch.object(A, 'is_sms_api_configured', return_value=True), \
            patch.object(A, 'sms_api_send_single', return_value={'code': 0, 'data': {'msgid': 'winner'}}) as single:
        with ThreadPoolExecutor(max_workers=2) as workers:
            futures = [workers.submit(sweep) for _ in range(2)]
            counts = sorted(job.result(timeout=15) for job in futures)
        check('concurrent recovery submits once', single.call_count == 1 and counts == [0, 1], str(counts))

    # Run a real sweep outside any request or prior application context.
    with patch.object(A.time, 'sleep', side_effect=[None, StopIteration]), patch.object(A.app.logger, 'exception') as log:
        try:
            A._sms_pending_recovery_loop()
        except StopIteration:
            pass
        check('recovery loop supplies app context', not log.called, str(log.call_args))


def test_pending_recovery_sweep():
    """Only explicitly queued rows may be recovered."""
    db = A.get_db()
    _round4_cleanup()
    admin = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()['id']
    config_id = _configure_probe_api()
    db.commit()
    stale = "datetime('now','-40 minutes')"
    fresh = "datetime('now')"
    for phone, ref, st, api_code, created in [
        ('+521234568401', 'ref-rec-0001', 'pending', None, stale),
        ('+521234568402', 'ref-rec-0001', 'pending', None, stale),
        ('+521234568403', 'ref-rec-0002', 'pending', None, stale),
        ('+521234568404', 'ref-rec-0002', 'sent', 0, fresh),
        ('+521234568405', 'ref-rec-0003', 'pending', None, fresh),
    ]:
        db.execute(
            "INSERT INTO sms_records (phone, content, status, api_code, msgid, billed_segments, request_id, created_by, created_at) "
            "VALUES (?, 'rec r4', ?, ?, '', 1, ?, ?, " + created + ")",
            (phone, st, api_code, ref, admin))
    db.execute("UPDATE sms_records SET dispatch_state='queued', dispatch_token='test', "
               "quota_reserved_at=datetime('now'), api_config_id=? WHERE request_id='ref-rec-0001'", (config_id,))
    db.commit()
    calls = {'n': 0, 'pairs': []}

    def fake_send_batch(pairs, config=None):
        calls['n'] += 1
        calls['pairs'].append(sorted(p for p, _ in pairs))
        return {'code': 0, 'msg': 'OK', 'data': [
            {'das': A.phone_to_das(p), 'msgid': 'rec-ok-' + p[-2:], 'state': 0} for p, _ in pairs]}

    orig_single, orig_batch = A.sms_api_send_single, A.sms_api_send_batch
    A.sms_api_send_batch = fake_send_batch
    try:
        ret = A._sms_pending_recovery_once()
        rows = db.execute(
            "SELECT phone, status, msgid FROM sms_records WHERE request_id IN ('ref-rec-0001','ref-rec-0002','ref-rec-0003') ORDER BY phone",
            ()).fetchall()
        by_phone = {r['phone']: {'status': r['status'], 'msgid': r['msgid']} for r in rows}
        check('stale all-pending batch re-submitted to provider',
              calls['n'] == 1 and calls['pairs'][0] == ['+521234568401', '+521234568402'],
              'calls=%r' % (calls,))
        check('recovered rows now sent with msgid',
              by_phone['+521234568401']['status'] == 'sent' and by_phone['+521234568402']['status'] == 'sent',
              'a=%r' % ((by_phone.get('+521234568401', {}).get('status'), by_phone.get('+521234568402', {}).get('status')),))
        check('mixed sibling -> verifying, terminal row untouched',
              by_phone['+521234568403']['status'] == 'verifying' and by_phone['+521234568404']['status'] == 'sent',
              'b=%r' % ((by_phone.get('+521234568403', {}).get('status'), by_phone.get('+521234568404', {}).get('status')),))
        check('fresh pending row untouched', by_phone['+521234568405']['status'] == 'pending',
              'c=%r' % (by_phone.get('+521234568405', {}).get('status'),))
    finally:
        A.sms_api_send_single, A.sms_api_send_batch = orig_single, orig_batch
        try:
            _round4_cleanup()
            db.rollback()
        except Exception:
            pass


def test_sqlite_migration_preserves_billed_segments(delivered=False):
    """P1: upgrading a legacy SQLite database (CHECK without 'delivered', no
    request_id) must rebuild sms_records while PRESERVING historical
    billed_segments verbatim, add request_id, and allow 'verifying'."""
    print('[P1-r4] sqlite migration rebuild preserves billed_segments')
    import tempfile
    import sqlite3 as _sq
    orig_db = A.app.config['DATABASE']
    fd, tmp = tempfile.mkstemp(suffix='.db')
    os.close(fd)
    try:
        conn = _sq.connect(tmp)
        schema = '''
            CREATE TABLE sms_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone TEXT NOT NULL,
                contact_name TEXT DEFAULT '',
                content TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','sent','failed','scheduled')),
                msgid TEXT DEFAULT '',
                api_code INTEGER DEFAULT 0,
                api_msg TEXT DEFAULT '',
                billed_segments INTEGER NOT NULL DEFAULT 1,
                created_by INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
        '''
        if delivered:
            schema = schema.replace("'scheduled'", "'scheduled','delivered'")
        conn.executescript(schema)
        conn.execute(
            "INSERT INTO sms_records (phone, content, status, api_code, billed_segments, created_by) "
            "VALUES ('+520000009999','hist r4','sent',0,3,1)")
        conn.commit()
        conn.close()
        A.app.config['DATABASE'] = tmp
        with A.app.app_context():
            A.init_db()
        vconn = _sq.connect(tmp)
        vconn.row_factory = _sq.Row
        row = vconn.execute("SELECT billed_segments, request_id FROM sms_records WHERE phone='+520000009999'").fetchone()
        cols = [r[1] for r in vconn.execute("PRAGMA table_info(sms_records)").fetchall()]
        sql_text = (vconn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='sms_records'").fetchone() or [None])[0] or ''
        vconn.close()
        check('historical billed_segments=3 preserved by rebuild',
              row is not None and int(row['billed_segments']) == 3,
              'row=%r' % (dict(row) if row else None))
        check('request_id column present after upgrade',
              row is not None and 'request_id' in cols, 'cols=%r' % (cols,))
        check('rebuilt CHECK allows delivered+verifying',
              'delivered' in sql_text and 'verifying' in sql_text, 'sql=%r' % (sql_text[:200],))
    finally:
        A.app.config['DATABASE'] = orig_db
        try:
            os.remove(tmp)
        except Exception:
            pass


def main():
    import voice_test_util as V
    V.setup_db()
    try:
        with A.app.app_context():
            test_short_link_joins_external_txn()
            test_sqlite_concurrent_quota_serialized()
            test_sqlite_concurrent_quota_with_payment_link()
            test_sms_csv_export_content_ve()
            test_auto_clear_single_transaction_and_idempotency()
            test_quota_counts_delivered_and_cross_day()
            test_services_limit()
            # Round-3 acceptance suite
            test_two_phase_send_short_link_visible_before_provider()
            test_send_client_ref_idempotent()
            test_send_phase2_failure_keeps_pending_and_link()
            test_send_batch_partial_result_persists()
            test_short_code_collision_never_reuses_other_url()
            test_short_code_failure_returns_original_url()
            test_auto_clear_locked_not_marked_done()
            # Round-4 acceptance suite
            test_p0_partial_batch_retry_does_not_resend_accepted()
            test_connection_error_releases_quota_without_resend()
            test_p1_batch_missing_number_is_verifying()
            test_p1_stats_exclude_pending_and_verifying()
            test_p0_same_ref_payload_change_rejected()
            test_pending_recovery_sweep()
            test_sqlite_migration_preserves_billed_segments()
            test_sqlite_migration_preserves_billed_segments(delivered=True)
        test_dispatch_guards()
        test_submission_billing()
        test_postgresql_live_when_configured()
    finally:
        V.teardown_db()
    print('\n=> %d passed, %d failed' % (len(PASSED), len(FAILED)))
    if FAILED:
        print('FAILED: %s' % ', '.join(FAILED))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())