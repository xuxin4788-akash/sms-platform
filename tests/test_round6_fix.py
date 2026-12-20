#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Round-6 acceptance tests — billing correctness, disabled guards, auto re-rate.

Covers the review findings on commit e5fe76c, reproduced on BOTH SQLite and
PostgreSQL (set TEST_POSTGRES_URL to run the live-PG section):

  P0-1  A submission that never reached the carrier (connection error -3,
        unexpected exception -4) is NEVER billed: `not_submitted` responses
        skip `record_submission` so `submitted_at` stays NULL, and the
        `sms_attempts` billing CASE (verifying counts ONLY with api_code=-2
        TIMEOUT) charges 0 segments even for legacy rows with a written
        timestamp. A real timeout (-2, request left our network) still bills.
  P0-2  A disabled SMS channel blocks sending: a team member whose country has
        only `is_active=0` rows gets HTTP 503 (not 404, not simulation) and the
        carrier is never called; an admin with only disabled rows also 503s
        instead of silently dropping to simulation.
  P1-3  The pending-recovery sweep re-checks `users.is_active` per group: for a
        deactivated account it marks the rows verifying ("resultado no
        confirmado") and never invokes the carrier.
  P1-4  Historical segment re-rating runs automatically at startup (version
        fence) and is idempotent: a 161-char Latin row stored as 1 segment is
        re-rated to 2 and a second run changes nothing.
  Quota  A carrier-refused row (`failed`) counts toward the daily quota so
        re-submitting refused batches cannot accumulate billing without
        consuming the cap.

Run:  python tests/test_round6_fix.py
Set TEST_POSTGRES_URL to also run the live-PostgreSQL section.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop('DATABASE_URL', None)
os.environ.setdefault('COZE_PROJECT_ENV', 'DEV')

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


def _cleanup():
    db = A.get_db()
    db.execute("DELETE FROM sms_records")
    db.execute("DELETE FROM sms_api_configs WHERE spid LIKE 'r6-%'")
    db.execute("DELETE FROM business_access WHERE uid IN (SELECT id FROM users WHERE username IN ('r6_ta','r6_tm'))")
    db.execute("DELETE FROM users WHERE username IN ('r6_ta','r6_tm')")
    db.execute("DELETE FROM team_config WHERE team_admin_id NOT IN (SELECT id FROM users)")
    db.execute("DELETE FROM system_settings WHERE key=?", (A.BILLING_RULE_VERSION_KEY,))
    db.commit()


def _seed_member(country='MX'):
    """team_admin (country) + team_member, both with a real password hash so
    the member can log in. Returns (ta_id, uid, password)."""
    db = A.get_db()
    db.execute(
        "INSERT INTO users (username, password_hash, full_name, role, country) "
        "VALUES ('r6_ta',?,?, 'team_admin', ?)",
        (A.hash_password('pw'), 'TA', country))
    ta_id = db.execute("SELECT id FROM users WHERE username='r6_ta'").fetchone()['id']
    db.execute(
        "INSERT INTO users (username, password_hash, full_name, role, team_creator_id, daily_limit) "
        "VALUES ('r6_tm',?,?, 'team_member', ?, 0)",
        (A.hash_password('pw'), 'TM', ta_id))
    uid = db.execute("SELECT id FROM users WHERE username='r6_tm'").fetchone()['id']
    db.commit()
    return ta_id, uid, 'pw'


def _login(username, password):
    client = A.app.test_client()
    resp = client.post('/api/auth/login', json={'username': username, 'password': password})
    ok = resp.status_code == 200
    return client, ok


# ---------------------------------------------------------------------------
# P0-1: never-billed submissions
# ---------------------------------------------------------------------------
def _expire_test_guard(db, channel):
    # Transport faults open a 30-second circuit. Keep independent cases isolated.
    assert A.sms_audit.blocked(db, channel)
    db.execute("UPDATE sms_channel_guard SET blocked_until='2000-01-01' WHERE channel_id=?", (channel,))
    db.commit()


def test_p0_unsubmitted_never_billed():
    print('  [P0-1] not_submitted (-3/-4) billed 0, timeout (-2) billed')
    from unittest.mock import patch
    with A.app.app_context():
        db = A.get_db()
        _cleanup()
        uid = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()['id']
        client, ok = _login('admin', 'admin123')
        assert ok

        def send(ref, single_ret):
            with patch.object(A, 'is_sms_api_configured', return_value=True), \
                    patch.object(A, 'get_team_sms_config', return_value={'id': 1,'domain':'test.invalid','spid':'test','api_pwd':'test'}), \
                    patch.object(A, 'sms_api_send_single', return_value=single_ret) as mock:
                resp = client.post('/api/sms/send', json={
                    'phones': ['+521234567001'], 'content': 'hola {nombre}'.replace(' {nombre}', ''),
                    'contact_names': {}, 'client_ref': ref})
                return resp, mock

        # 1) connection error: NOT submitted -> no timestamp, never billed
        resp, _ = send('r6-conn-err', {'code': -3, 'msg': 'Error de conexion con el proveedor',
                                       'data': None, 'not_submitted': True})
        row = db.execute("SELECT * FROM sms_records WHERE request_id='r6-conn-err'").fetchone()
        view = db.execute("SELECT billed_segments FROM sms_attempts WHERE id=?", (row['id'],)).fetchone()
        check('connection error: row verifying + no submitted_at',
              resp.status_code == 200 and row and row['status'] == 'verifying'
              and row['submitted_at'] is None and row['api_code'] == -3,
              'code=%s row=%r' % (resp.status_code, dict(row) if row else None))
        check('connection error: charged 0 segments in billing view',
              int(view['billed_segments']) == 0, 'billed=%r' % view)

        # 2) unexpected exception: NOT submitted -> no timestamp, never billed
        _expire_test_guard(db, 1)
        resp, _ = send('r6-exc', {'code': -4, 'msg': 'Error: boom', 'data': None, 'not_submitted': True})
        row = db.execute("SELECT * FROM sms_records WHERE request_id='r6-exc'").fetchone()
        view = db.execute("SELECT billed_segments FROM sms_attempts WHERE id=?", (row['id'],)).fetchone()
        check('exception: row verifying + no submitted_at',
              resp.status_code == 200 and row['status'] == 'verifying'
              and row['submitted_at'] is None and row['api_code'] == -4,
              'row=%r' % dict(row))
        check('exception: charged 0 segments in billing view',
              int(view['billed_segments']) == 0, 'billed=%r' % view)

        # 3) timeout: request DID leave our network -> still billed 1 segment
        _expire_test_guard(db, 1)
        resp, _ = send('r6-timeout', {'code': -2, 'msg': 'timeout', 'data': None})
        row = db.execute("SELECT * FROM sms_records WHERE request_id='r6-timeout'").fetchone()
        view = db.execute("SELECT billed_segments FROM sms_attempts WHERE id=?", (row['id'],)).fetchone()
        check('timeout: row verifying WITH submitted_at (real submission)',
              resp.status_code == 200 and row['status'] == 'verifying'
              and row['submitted_at'] is not None and row['api_code'] == -2,
              'row=%r' % dict(row))
        check('timeout: charged full segment in billing view',
              int(view['billed_segments']) == row['billed_segments'], 'view=%r row=%r' % (view, row))

        # 4) aggregate: only the timeout counts toward billable segments
        segs = A.sms_segments_for_scope('created_by=?', [uid], db)
        check('P0-1 aggregate: -3/-4 = 0, timeout = 1 segment',
              segs == int(row['billed_segments']), 'segs=%r' % segs)
        db.execute("DELETE FROM sms_records")
        db.commit()


# ---------------------------------------------------------------------------
# P0-2: disabled channel rejects before any carrier call
# ---------------------------------------------------------------------------
def test_p0_disabled_channel_rejects():
    print('  [P0-2] disabled channel -> 503, carrier never called')
    from unittest.mock import patch
    with A.app.app_context():
        db = A.get_db()
        _cleanup()
        team, uid, _ = _seed_member('MX')
        # Remove the empty active MX/CO defaults from this isolated schema.
        # Otherwise the 503 might be from an incomplete config instead.
        db.execute("DELETE FROM sms_api_configs")
        # a channel row EXISTS but is disabled
        db.execute(
            "INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name, is_active, unit_price) "
            "VALUES ('r6-off','MX','provider.invalid','r6-off','x','X',FALSE,0.3)")
        channel = db.execute("SELECT id FROM sms_api_configs").fetchone()['id']
        db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
                   (team,team,'{"sms_cap":2,"sms_countries":["mx"]}'))
        db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
                   (uid,team,'{"channel_id":%d}' % channel))
        db.commit()
        client, ok = _login('r6_tm', 'pw')
        assert ok, 'member login failed'
        with patch.object(A, 'sms_api_send_single') as single_mock, \
                patch.object(A, 'sms_api_send_batch') as batch_mock:
            resp = client.post('/api/sms/send', json={
                'phones': ['+521234567002'], 'content': 'hola', 'contact_names': {}})
        body = resp.get_json() or {}
        check('disabled channel: 503 canal desactivado',
              resp.status_code == 503 and 'Canal SMS no disponible' in body.get('error', ''),
              'code=%s body=%r' % (resp.status_code, body))
        check('disabled channel: carrier never invoked',
              single_mock.call_count == 0 and batch_mock.call_count == 0,
              'single=%d batch=%d' % (single_mock.call_count, batch_mock.call_count))
        cnt = db.execute("SELECT COUNT(*) AS c FROM sms_records WHERE created_by IN "
                         "(SELECT id FROM users WHERE username='r6_tm')").fetchone()['c']
        check('disabled channel: no record created', cnt == 0, 'cnt=%r' % cnt)

        # admin with only-disabled rows must NOT silently fall back to simulation
        _cleanup_disabled_admin()
        db.execute(
            "INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name, is_active, unit_price) "
            "VALUES ('r6-off2','','provider.invalid','r6-off2','x','X',FALSE,0.3)")
        db.commit()
        admin_client, aok = _login('admin', 'admin123')
        assert aok
        with patch.object(A, 'sms_api_send_single') as single_mock, \
                patch.object(A, 'sms_api_send_batch') as batch_mock:
            resp2 = admin_client.post('/api/sms/send', json={
                'phones': ['+521234567003'], 'content': 'hola', 'contact_names': {}})
        check('disabled channel: admin also 503 (never simulation)',
              resp2.status_code == 503 and single_mock.call_count == 0 and batch_mock.call_count == 0,
              'code=%s body=%r' % (resp2.status_code, resp2.get_json()))
        _cleanup()


def _cleanup_disabled_admin():
    db = A.get_db()
    db.execute("DELETE FROM sms_records")
    db.execute("DELETE FROM sms_api_configs WHERE spid LIKE 'r6-%'")
    db.commit()


# ---------------------------------------------------------------------------
# P1-3: recovery never re-sends for a deactivated account
# ---------------------------------------------------------------------------
def test_p1_recovery_skips_deactivated_user():
    print('  [P1-3] disabled account: recovery marks verifying, no carrier call')
    from unittest.mock import patch
    with A.app.app_context():
        db = A.get_db()
        _cleanup()
        _, uid, _ = _seed_member('MX')
        db.execute(
            "INSERT INTO sms_records (phone, content, status, created_by, dispatch_state, dispatch_token, "
            "dispatch_at, quota_reserved_at, api_config_id) "
            "VALUES ('+521234567004','recover-me','pending',?,'queued','r6-tok','2001-01-01 00:00:00',"
            "datetime('now'), 1)",
            (uid,))
        db.commit()
        # deactivate the account
        db.execute("UPDATE users SET is_active=0 WHERE id=?", (uid,))
        db.commit()
        with patch.object(A, 'get_team_sms_config', return_value={'id': 1,'domain':'test.invalid','spid':'test','api_pwd':'test'}), \
                patch.object(A, 'is_sms_api_configured', return_value=True), \
                patch.object(A, 'sms_api_send_single') as single_mock, \
                patch.object(A, 'sms_api_send_batch') as batch_mock:
            A._sms_pending_recovery_once()
        row = db.execute("SELECT * FROM sms_records WHERE phone='+521234567004'").fetchone()
        check('disabled account: recovery did not call carrier',
              single_mock.call_count == 0 and batch_mock.call_count == 0,
              'single=%d batch=%d' % (single_mock.call_count, batch_mock.call_count))
        check('disabled account: pending row -> verifying (no fake completion)',
              row is not None and row['status'] == 'verifying'
              and 'no confirmado' in (row['api_msg'] or '').lower(),
              'row=%r' % (dict(row) if row else None))
        db.execute("UPDATE users SET is_active=1 WHERE id=?", (uid,))
        db.commit()


# ---------------------------------------------------------------------------
# P1-4: automatic, idempotent historical re-rating
# ---------------------------------------------------------------------------
def test_p1_auto_recompute_161():
    print('  [P1-4] 161-char Latin stored as 1 -> auto re-rate to 2, idempotent')
    with A.app.app_context():
        db = A.get_db()
        _cleanup()
        uid = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()['id']
        content = 'x' * 161
        db.execute(
            "INSERT INTO sms_records (phone, content, status, created_by, billed_segments, sent_at) "
            "VALUES ('+521234567005',?, 'sent', ?, 1, datetime('now'))",
            (content, uid))
        db.commit()
        # sanity: the rule itself says 161 Latin chars = 2 parts
        check('rule: 161 Latin chars = 2 segments', A.sms_billing_segments(content) == 2,
              'parts=%r' % A.sms_billing_segments(content))
        # version fence is absent -> the auto routine should drain the table
        A._auto_billing_recompute_once()
        row = db.execute("SELECT billed_segments FROM sms_records WHERE phone='+521234567005'").fetchone()
        check('auto re-rate: 161-char row now 2 segments', int(row['billed_segments']) == 2,
              'billed=%r' % row)
        sentinel = A._setting_get(A.BILLING_RULE_VERSION_KEY, '')
        check('auto re-rate: version sentinel recorded', sentinel == A.BILLING_RULE_VERSION,
              'sentinel=%r' % sentinel)
        # second run changes nothing (idempotency)
        first = A.recompute_billed_segments_batch()
        second = A.recompute_billed_segments_batch()
        check('idempotent: repeated recompute changes nothing',
              first['changed'] == 0 and second['changed'] == 0,
              'first=%r second=%r' % (first, second))
        db.execute("DELETE FROM sms_records")
        db.commit()


# ---------------------------------------------------------------------------
# Quota suggestion: failed/rejected rows consume the daily cap
# ---------------------------------------------------------------------------
def test_failed_counts_toward_quota():
    print('  [quota] failed/rejected rows consume the daily quota')
    with A.app.app_context():
        db = A.get_db()
        _cleanup()
        _, uid, _ = _seed_member('MX')
        base = A.count_today_sms(db, uid)
        db.execute(
            "INSERT INTO sms_records (phone, content, status, created_by, created_at) "
            "VALUES ('+584120000066','f',?,?,datetime('now'))",
            ('failed', uid))
        db.commit()
        used = A.count_today_sms(db, uid)
        check('failed row consumes daily quota', used == base + 1, 'base=%r used=%r' % (base, used))
        db.execute("DELETE FROM sms_records WHERE created_by=?", (uid,))
        db.commit()


# ---------------------------------------------------------------------------
# PostgreSQL live section (replicates the exact same scenarios on PG)
# ---------------------------------------------------------------------------
def test_retry_cap_and_transport():
    """Exercise real HTTP handlers and provider adapters without network I/O."""
    from unittest.mock import patch
    with A.app.app_context():
        db = A.get_db()
        _cleanup()
        team, uid, password = _seed_member()
        db.execute("DELETE FROM sms_api_configs")
        db.execute("INSERT INTO sms_api_configs (name,country,domain,spid,api_pwd,sender_name,is_active) "
                   "VALUES ('r6-live','MX','provider.invalid','r6-live','x','X',TRUE)")
        channel = db.execute("SELECT id FROM sms_api_configs").fetchone()['id']
        db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
                   (team,team,'{"sms_cap":2,"sms_countries":["mx"]}'))
        db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
                   (uid,team,'{"channel_id":%d}' % channel))
        db.commit()
        client, ok = _login('r6_tm', password)
        assert ok
        payload = dict(phones=['+521234567101'], content='hola', client_ref='same-retry')
        with patch.object(A.http_requests, 'get') as carrier:
            carrier.return_value.json.return_value = {'code': 10, 'msg': 'refused'}
            codes = [client.post('/api/sms/send', json=payload).status_code for _ in range(4)]
            check('limit 2 stops repeated refusals before carrier call 3',
                  codes == [200, 200, 429, 429] and carrier.call_count == 2, str(codes))
        quota = client.get('/api/my/send-quota').get_json()['sms']
        check('two billed attempts consume two slots despite reusing one row',
              quota['used'] == 2 and quota['remaining'] == 0 and
              A.sms_segments_for_scope('created_by=?', [uid], db) == 2, str(quota))
        db.rollback()
        db.execute("UPDATE business_access SET settings=? WHERE uid=?", ('{"sms_cap":20,"sms_countries":["mx"]}',team))
        db.commit()
        for method, phones in [('get', payload['phones']), ('post', payload['phones'] + ['+521234567102'])]:
            for exc, code, parts in [(A.http_requests.exceptions.ConnectTimeout, -3, 0),
                                     (A.http_requests.exceptions.ReadTimeout, -2, 1)]:
                if code == -2:
                    _expire_test_guard(db, channel)
                ref = method + exc.__name__
                with patch.object(A.http_requests, method, side_effect=exc()) as carrier:
                    body = dict(payload, phones=phones, client_ref=ref)
                    assert client.post('/api/sms/send', json=body).status_code == 200
                    assert client.post('/api/sms/send', json=body).get_json()['verifying']
                rows = db.execute(
                    "SELECT a.api_code,a.billed_segments,r.submitted_at FROM sms_attempts a "
                    "JOIN sms_records r ON a.id=r.id WHERE a.request_id=?", (ref,)).fetchall()
                check(ref + ' classification, billing and no duplicate dispatch',
                      carrier.call_count == 1 and len(rows) == len(phones) and
                      all(r['api_code'] == code and r['billed_segments'] == parts and
                          (r['submitted_at'] is not None) == bool(parts) for r in rows), str(rows))
        _cleanup()


def test_pg_billing_lock(conn):
    """An independent session must be able to lock after both exit paths."""
    from unittest.mock import patch

    def check_available(label):
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(hashtext('sms_platform_auto_billing'))")
            acquired = cur.fetchone()[0]
            if acquired:
                cur.execute("SELECT pg_advisory_unlock(hashtext('sms_platform_auto_billing'))")
            check(label, acquired, 'startup session retained the billing lock')

    def fail_in_transaction():
        A.get_db().execute('SELECT 1/0')

    check_available('PG auto billing releases lock on success')
    with A.app.app_context():
        _cleanup()
        with patch.object(A, '_drain_billing_recompute', side_effect=fail_in_transaction) as drain, \
                patch.object(A.app.logger, 'exception') as logged:
            A._auto_billing_recompute_once()
            check('PG aborted batch does not mark version complete',
                  drain.called and logged.called and not A._setting_get(A.BILLING_RULE_VERSION_KEY), '')
        check_available('PG releases lock after SQL error')
        A._auto_billing_recompute_once()
        check('PG recompute can resume after failure',
              A._setting_get(A.BILLING_RULE_VERSION_KEY) == A.BILLING_RULE_VERSION, '')


def _run_pg_section():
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
    schema = 'r6_test_' + _uuid.uuid4().hex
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
        with A.app.app_context():
            db = A.get_db()
            db.execute("INSERT INTO users (username, password_hash, full_name, role) "
                       "VALUES ('admin',?, 'Admin','admin') "
                       "ON CONFLICT DO NOTHING", (A.hash_password('admin123'),))
            db.commit()
        test_p0_unsubmitted_never_billed()
        test_p0_disabled_channel_rejects()
        test_p1_auto_recompute_161()
        test_pg_billing_lock(conn)
        test_failed_counts_toward_quota()
        test_retry_cap_and_transport()
        test_p1_recovery_skips_deactivated_user()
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
            print('SQLite:')
            test_p0_unsubmitted_never_billed()
            test_p0_disabled_channel_rejects()
            test_p1_recovery_skips_deactivated_user()
            test_p1_auto_recompute_161()
            test_failed_counts_toward_quota()
            test_retry_cap_and_transport()
        _run_pg_section()
    finally:
        V.teardown_db()
    print('\n=> %d passed, %d failed' % (len(PASSED), len(FAILED)))
    if FAILED:
        print('FAILED: %s' % ', '.join(FAILED))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
