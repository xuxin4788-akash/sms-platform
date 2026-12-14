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

This test is NOT a source-string grep: when DATABASE_URL points at a real
PostgreSQL it opens a live connection and runs the exact DDL + UPDATE shapes
used by the callback; when no PG is available it exits with SKIP (exit 0) —
the SQLite + SQL-shape checks below still run everywhere.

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
    src = open(A.__file__, encoding='utf-8').read()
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


def test_sqlite_end_to_end_callback_landing():
    """End-to-end on the sandbox SQLite: insert an initiated row, fire a REAL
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
    V.check('answer_at = 12:00:00 UTC', row and (row['answer_at'] or '')[:19] == '2026-12-14 12:00:00',
            'answer_at=%r' % (row['answer_at'] if row else None))
    V.check('finished_at = 12:00:45 UTC', row and (row['finished_at'] or '')[:19] == '2026-12-14 12:00:45',
            'finished_at=%r' % (row['finished_at'] if row else None))
    V.check('country = mx', row and row['country'] == 'mx')


def test_postgresql_live_when_configured():
    """When DATABASE_URL points at a real PostgreSQL, prove the exact callback
    UPDATE shape executes without the COALESCE type error and that datetime /
    None bindings round-trip. Skipped (exit 0) when no PG is configured."""
    url = os.environ.get('DATABASE_URL', '').strip()
    if not url or 'postgres' not in url:
        print('  SKIP  PostgreSQL live test (set DATABASE_URL to a real PG to run)')
        return
    import psycopg2
    try:
        conn = psycopg2.connect(url)
    except Exception as exc:  # pragma: no cover
        print('  SKIP  PostgreSQL unreachable: %r' % exc)
        return
    cur = conn.cursor()
    try:
        cur.execute('DROP TABLE IF EXISTS __voice_pg_probe')
        cur.execute("""
            CREATE TABLE __voice_pg_probe (
                id SERIAL PRIMARY KEY,
                provider_uuid VARCHAR(64) DEFAULT '',
                hangupcause INTEGER DEFAULT 0,
                answer_at TIMESTAMP,
                finished_at TIMESTAMP,
                callback_received_at TIMESTAMP,
                record_file VARCHAR(255) DEFAULT ''
            )
        """)
        conn.commit()
        # P0-01 fixed shape: COALESCE(col, ?) with real datetime/None bindings.
        cur.execute("""
            UPDATE __voice_pg_probe SET
              provider_uuid = COALESCE(NULLIF(provider_uuid, ''), NULLIF(%s, '')),
              record_file   = COALESCE(NULLIF(record_file, ''), NULLIF(%s, '')),
              hangupcause   = COALESCE(NULLIF(hangupcause, 0), NULLIF(%s, 0), 0),
              answer_at     = COALESCE(answer_at, %s),
              finished_at   = COALESCE(finished_at, %s),
              callback_received_at = %s
            WHERE id = %s
        """, ('inf-uuid-probe', 'rec-probe.mp3', 101,
              datetime.datetime(2026, 12, 14, 12, 0, 0),
              datetime.datetime(2026, 12, 14, 12, 0, 45),
              datetime.datetime(2026, 12, 14, 12, 0, 46), 1))
        conn.commit()
        cur.execute('SELECT provider_uuid, answer_at, finished_at FROM __voice_pg_probe WHERE id=1')
        r = cur.fetchone()
        V.check('PG: COALESCE(old-first) executes without type error', r is not None)
        V.check('PG: answer_at round-trips as timestamp',
                r and r[1] == datetime.datetime(2026, 12, 14, 12, 0, 0), 'got %r' % (r[1] if r else None))
        # Missing time (None) also works → NULL preserved.
        cur.execute("""
            UPDATE __voice_pg_probe SET
              answer_at = COALESCE(answer_at, %s), finished_at = COALESCE(finished_at, %s)
            WHERE id = 1
        """, (None, None))
        conn.commit()
        cur.execute('SELECT answer_at, finished_at FROM __voice_pg_probe WHERE id=1')
        r2 = cur.fetchone()
        V.check('PG: existing timestamps NOT overwritten by NULL',
                r2 and r2[0] == datetime.datetime(2026, 12, 14, 12, 0, 0)
                and r2[1] == datetime.datetime(2026, 12, 14, 12, 0, 45))
    finally:
        try:
            cur.execute('DROP TABLE IF EXISTS __voice_pg_probe')
            conn.commit()
        except Exception:
            pass
        cur.close()
        conn.close()


def main():
    V.setup_db()
    try:
        test_callback_no_longer_emits_type_mismatch_pattern()
        test_timestamp_value_is_real_datetime()
        test_sqlite_end_to_end_callback_landing()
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