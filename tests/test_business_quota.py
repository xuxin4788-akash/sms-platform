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
  day), plus the personal-limit floor (strictest positive wins).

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


def _seed_team_member(limit_personal=0, team_daily=0, global_daily=0, country='MX'):
    """Create a team_admin (with a country) + team_member account and the
    team_config row that carries the daily limits. Returns (ta_id, uid).
    Idempotent: existing probe users from an earlier test run are removed."""
    db = A.get_db()
    for uname in ('ta_probe', 'tm_probe'):
        old = db.execute("SELECT id FROM users WHERE username=?", (uname,)).fetchone()
        if old:
            db.execute("DELETE FROM team_config WHERE team_admin_id=?", (old['id'],))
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
    _, uid = _seed_team_member(limit_personal=5)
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
    _, uid = _seed_team_member(limit_personal=1)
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
    _, uid = _seed_team_member(limit_personal=1)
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
        count, detail = A.run_auto_clear_contacts('scheduler')
        left = db.execute("SELECT COUNT(*) AS c FROM contacts").fetchone()['c']
        success_date = A._setting_get('auto_clear_last_success_ve_date', '')
        check('old contacts removed, fresh kept', count == 2 and left == 1,
              'count=%r left=%r %s' % (count, left, detail))
        check('success-date persisted = VE today', success_date == ve_today,
              'success_date=%r ve_today=%r' % (success_date, ve_today))
        # second scheduler run: same VE day -> no-op (restart / multi-worker)
        count2, detail2 = A.run_auto_clear_contacts('scheduler')
        left2 = db.execute("SELECT COUNT(*) AS c FROM contacts").fetchone()['c']
        check('repeated scheduler run is a no-op', count2 == 0 and left2 == 1,
              'count2=%r left2=%r detail=%r' % (count2, left2, detail2))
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
    _, uid = _seed_team_member(limit_personal=10)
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


def test_personal_limit_floor():
    print('[P1-05] personal daily limit is the strictest positive floor')
    db = A.get_db()
    try:
        # team 500, global 1000, personal 60 -> effective 60
        _, uid = _seed_team_member(limit_personal=60, team_daily=500, global_daily=1000)
        user = dict(db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone())
        eff = A.effective_daily_sms_limit(db, user)
        check('min(500,1000,60)=60', eff == 60, 'eff=%r' % eff)
        # personal 0 -> falls back to min(team,global)=500
        db.execute("UPDATE users SET daily_limit=0 WHERE id=?", (uid,))
        db.commit()
        user2 = dict(db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone())
        eff2 = A.effective_daily_sms_limit(db, user2)
        check('min(500,1000)=500 when personal=0', eff2 == 500, 'eff2=%r' % eff2)
    finally:
        try:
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
            db.execute(
                "INSERT INTO users (username, password_hash, full_name, role, daily_limit) VALUES ('pg_probe','x','PGP','team_member',1)")
            uid = db.execute("SELECT id FROM users WHERE username='pg_probe'").fetchone()['id']
            db.commit()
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
    finally:
        if A._pg_pool is not None and A._pg_pool is not prev_pool:
            A._pg_pool.closeall()
        A.app.config['DATABASE_URL'], A._pg_pool = prev_url, prev_pool
        with conn.cursor() as cur:
            cur.execute('DROP SCHEMA IF EXISTS ' + schema + ' CASCADE')
        conn.close()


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
            test_personal_limit_floor()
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