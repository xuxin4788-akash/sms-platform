#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1-03 test 7/8 — PostgreSQL callback write compatibility (review P0-01).

This is the regression the reviewers hit: on PostgreSQL,
    COALESCE(NULLIF(?, ''), answer_at)
fails with "COALESCE types text and timestamp without time zone cannot be
matched" because the NULLIF branch yields text against a TIMESTAMP column.

The fix binds a REAL datetime/None from Python (`_parse_cdr_datetime` →
naive UTC datetime → `_voice_db_dt`) and uses `COALESCE(col, ?)`, so the
placeholder type matches the column type.

Set TEST_POSTGRES_URL to a dedicated test database with CREATE SCHEMA
permissions. The same Flask requests run on SQLite and a fresh PostgreSQL
schema. Missing configuration is fatal on CI, optional for local runs.

Run:  python tests/test_voice_postgresql.py
"""
import os
import sys
import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import voice_test_util as V  # noqa: E402


# --------------------------------------------------------------------------
# Shape probes that run on EVERY database (they assert the fixed SQL shape,
# i.e. that the code no longer emits the type-mismatching pattern), plus
# semantic probes against the shared SQLite sandbox.
# --------------------------------------------------------------------------
def test_callback_no_longer_emits_type_mismatch_pattern():
    import app as A
    from voice import callbacks
    src = open(callbacks.__file__, encoding='utf-8').read()
    # The exact P0-01 pattern must be gone from the callback UPDATE statements.
    bad_ts_pattern = "COALESCE(NULLIF(?, ''), answer_at)"
    bad_ts_pattern2 = "COALESCE(NULLIF(?, ''), finished_at)"
    V.check('P0-01: NULLIF(?, \'\') on TIMESTAMP columns removed',
            bad_ts_pattern not in src and bad_ts_pattern2 not in src,
            'callback still binds text against timestamp column')
    # The safe old-value-first shape must be present.
    V.check('P0-01: COALESCE(answer_at, ?) old-value-first present',
            'COALESCE(answer_at, ?)' in src)
    V.check('P0-04: COALESCE(NULLIF(provider_uuid, \'\'), NULLIF(?, \'\')) present',
            'COALESCE(NULLIF(provider_uuid, \'\'), NULLIF(?, \'\'))' in src)
    V.check('P0-04: COALESCE(NULLIF(hangupcause, 0), NULLIF(?, 0), 0) present',
            'COALESCE(NULLIF(hangupcause, 0), NULLIF(?, 0), 0)' in src)


def test_timestamp_value_is_real_datetime():
    """`_parse_cdr_datetime` returns a naive UTC datetime (not a string), so a
    PG driver binds a real timestamp and never a text-typed NULLIF branch."""
    import app as A
    dt = A._parse_cdr_datetime('2026-12-14 20:00:00')   # operator +8 → 12:00 UTC
    V.check('parses to datetime', isinstance(dt, datetime.datetime))
    if isinstance(dt, datetime.datetime):
        V.check('tzinfo stripped (naive UTC)', dt.tzinfo is None)
        V.check('correct UTC value', dt.strftime('%Y-%m-%d %H:%M:%S') == '2026-12-14 12:00:00',
                'got %s' % dt)
    # _voice_db_dt: SQLite → string, PG → datetime.
    from app import __dict__ as _d
    ds = A._voice_db_dt(dt)
    V.check('_voice_db_dt returns non-empty value', bool(ds))
    V.check('_voice_db_dt(None) is None (missing time preserved as NULL)',
            A._voice_db_dt(None) is None)


def test_end_to_end_callback_landing():
    """End-to-end on the sandbox database: insert an initiated row, fire a REAL
    callback through the Flask route, then assert the DB row got completed and
    the timestamps are the converted ones (proves the whole chain, not a mock)."""
    app = V.A
    user_id = V.insert_voice_record(
        customuuid='pgsql-e2e-1214-01',
        phone='5215500000001',
        extnumber='1005',
        country='mx',
        status='initiated',
    )
    payload = {
        'customuuid': 'pgsql-e2e-1214-01',
        'destnumber': '15500000001',
        'extnumber': '1005',
        'uuid': 'inf-bill-1214-01',
        'recordfilename': 'rec-1214-01.mp3',
        'hangupcause': '101',
        'billsec': '42',
        'answertime': '2026-12-14 20:00:00',
        'endtime': '2026-12-14 20:00:45',
    }
    resp = app.app.test_client().post('/api/voice/cdr?country=mx', json=payload)
    j = resp.get_json(silent=True) or {}
    V.check('callback returns ok', resp.status_code == 200 and j.get('ok') is True,
            'status=%s body=%r' % (resp.status_code, j))
    with app.app.app_context():
        row = app.get_db().execute(
            'SELECT status, provider_uuid, record_file, hangupcause, duration, answer_at, finished_at, country '
            'FROM voice_records WHERE id=?', (user_id,)).fetchone()
    V.check('row completed', row and row['status'] == 'completed',
            'status=%r' % (row['status'] if row else None))
    V.check('provider_uuid set', row and row['provider_uuid'] == 'inf-bill-1214-01')
    V.check('record_file set', row and row['record_file'] == 'rec-1214-01.mp3')
    V.check('hangupcause stored', row and row['hangupcause'] == 101)
    V.check('duration = billsec', row and row['duration'] == 42)
    V.check('answer_at = 12:00:00 UTC', row and str(row['answer_at'])[:19] == '2026-12-14 12:00:00',
            'answer_at=%r' % (row['answer_at'] if row else None))
    V.check('finished_at = 12:00:45 UTC', row and str(row['finished_at'])[:19] == '2026-12-14 12:00:45',
            'finished_at=%r' % (row['finished_at'] if row else None))
    V.check('country = mx', row and row['country'] == 'mx')


def test_correlation_and_completion():
    from unittest.mock import patch
    A = V.A
    rid = V.insert_voice_record(customuuid='local', provider_uuid='remote', call_sid='INF-local',
                                initiated_at='2026-12-14 04:05:00', country='ar')
    bill = dict(customuuid='local', uuid='remote', destnumber='5215500000000', extnumber='1001',
                endtime='2026-12-14 12:05:32', billsec=30)
    before = dict(V.fetch_record(rid))
    for changes, country in [({'uuid': 'wrong'}, 'ar'), ({'customuuid': 'wrong'}, 'ar'),
                             ({'customuuid': 'other', 'uuid': 'other'}, 'ar'),
                             ({'extnumber': '9999'}, 'ar'), ({}, 'mx')]:
        data = dict(bill, **changes)
        for post in (V.post_cdr, V.post_cdr_status):
            res = post(dict(data, status='answer', callee=bill['destnumber']), country).get_json()
            V.check('conflict rejected %s %s %s' % (post.__name__, changes, country),
                    res.get('matched') is False and dict(V.fetch_record(rid)) == before, str(res))
    client = A.app.test_client()
    with V.default_ctx() as db:
        user = db.execute("SELECT id FROM users WHERE role='admin' LIMIT 1").fetchone()
        db.execute("UPDATE users SET session_token=? WHERE id=?", ('test-session', user['id']))
        db.commit()
    with client.session_transaction() as session:
        session.update(user_id=user['id'], session_token='test-session')

    def query(*bills):
        cfg = dict(provider='infin8linx', country='ar')
        with patch.object(A, 'get_voice_config', return_value=cfg), \
             patch.object(A, 'resolve_voice_config', return_value=cfg), \
             patch.object(A, 'infin8linx_get_records', return_value=(bills, len(bills), '')):
            result = client.post('/api/voice/query-status', json={'call_sid': 'INF-local'})
            assert result.status_code == 200, result.data
            return result.get_json()

    for bills in [(dict(bill, customuuid='other', uuid='other', billsec=99),),
                  (dict(bill, uuid='other'),), (bill, bill), (dict(bill, country='mx'),)]:
        res = query(*bills)
        V.check('query rejected ambiguous or conflicting bill', res.get('live_status_supported') is False
                and dict(V.fetch_record(rid)) == before, str(res))
    partial = dict(customuuid='local', uuid='remote')
    for fields in [{}, {'billsec': 0}, {'billsec': None}, {'billsec': 'bad'}, {'billsec': -1}]:
        res = V.post_cdr(dict(partial, **fields), 'ar').get_json()
        V.check('missing/invalid seconds remain provisional', res.get('incomplete')
                and V.fetch_record(rid)['status'] == 'initiated', str(res))
    res = query(partial)
    V.check('partial query cannot finalize', res.get('incomplete') and res.get('status') == 'initiated')
    res = V.post_cdr(bill, 'ar').get_json()
    row = V.fetch_record(rid)
    V.check('late complete bill settles call', row['status'] == 'completed' and row['duration'] == 30
            and str(row['finished_at']) == '2026-12-14 04:05:32', str(res))
    res = query(dict(bill, billsec=99))
    V.post_cdr(partial, 'ar')
    V.check('late query and incomplete push preserve confirmed duration',
            res.get('duration') == 30 and V.fetch_record(rid)['duration'] == 30, str(res))
    missed = V.insert_voice_record(customuuid='missed', country='ar')
    V.post_cdr(dict(bill, customuuid='missed', uuid='missed-id', billsec=0), 'ar')
    V.post_cdr(dict(bill, customuuid='missed', uuid='missed-id'), 'ar')
    row = V.fetch_record(missed)
    V.check('confirmed no-answer stays final', row['status'] == 'no-answer' and row['duration'] == 0)
    other = V.insert_voice_record(customuuid='second', initiated_at='2026-12-14 04:05:00', country='ar')
    fallback = dict(bill, customuuid='0', uuid='new')
    V.check('unique composite learns new UUID', V.post_cdr(fallback, 'ar').get_json().get('matched')
            and V.fetch_record(other)['provider_uuid'] == 'new')
    settled = dict(V.fetch_record(other))
    res = V.post_cdr(dict(bill, uuid='new'), 'ar').get_json()
    V.check('IDs resolving to two records rejected', res.get('matched') is False
            and dict(V.fetch_record(other)) == settled)
    for key in ('third', 'fourth'):
        V.insert_voice_record(customuuid=key, initiated_at='2026-12-14 04:05:00', country='ar')
    for end in ('2026-12-14 12:05:32', '2026-12-14 13:05:32'):
        res = V.post_cdr(dict(fallback, uuid='unbound', endtime=end), 'ar').get_json()
        V.check('ambiguous or stale fallback rejected', res.get('matched') is False, str(res))


def test_postgresql_live_when_configured():
    """Never use the application DSN. Bootstrap a disposable, isolated schema."""
    import uuid
    url = os.environ.get('TEST_POSTGRES_URL', '').strip()
    if not url:
        if os.environ.get('CI') or os.environ.get('REQUIRE_POSTGRES_TESTS'):
            raise RuntimeError('TEST_POSTGRES_URL required for PostgreSQL integration')
        print('  SKIP  PostgreSQL live test (set TEST_POSTGRES_URL)')
        return
    if not url.startswith(('postgresql://', 'postgres://')):
        raise ValueError('TEST_POSTGRES_URL must be a PostgreSQL URL')
    import psycopg2
    schema = 'voice_test_' + uuid.uuid4().hex
    A = V.A
    previous_url, previous_pool = A.app.config['DATABASE_URL'], A._pg_pool
    conn = psycopg2.connect(url)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute('CREATE SCHEMA ' + schema)
        A._pg_pool = None
        A.app.config['DATABASE_URL'] = url + ('&' if '?' in url else '?') + 'options=-csearch_path%3D' + schema
        A.init_db()
        with V.default_ctx() as db:
            assert db.db_type == 'postgres' and db.execute('SELECT current_schema() AS name').fetchone()['name'] == schema
        print('  LIVE PostgreSQL integration')
        test_end_to_end_callback_landing()
        test_correlation_and_completion()
    finally:
        if A._pg_pool is not None and A._pg_pool is not previous_pool:
            A._pg_pool.closeall()
        A.app.config['DATABASE_URL'], A._pg_pool = previous_url, previous_pool
        with conn.cursor() as cur:
            cur.execute('DROP SCHEMA IF EXISTS ' + schema + ' CASCADE')
        conn.close()


def main():
    V.setup_db()
    try:
        test_callback_no_longer_emits_type_mismatch_pattern()
        test_timestamp_value_is_real_datetime()
        test_end_to_end_callback_landing()
        test_correlation_and_completion()
        test_postgresql_live_when_configured()
    finally:
        V.teardown_db()
    print('\n=> %d passed, %d failed' % (len(V.PASSED), len(V.FAILED)))
    if V.FAILED:
        print('FAILED: %s' % ', '.join(V.FAILED))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())