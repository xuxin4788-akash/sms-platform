#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1-03 test 4/8 — timezone integrity (review section 5.3 acceptance table).

Uses the REAL conversion chain:
  parse_infinity_time (operator-local → aware UTC) → astimezone(VE_TZ) →
  _utc_to_ve (DB naive UTC → Venezuela display).

Acceptance table (Beijing/operator +8 → Venezuela UTC-4, net -12h):
  2026-12-14 11:59:59  →  2026-12-13 23:59:59
  2026-12-14 12:00:00  →  2026-12-14 00:00:00
  2026-12-15 11:59:59  →  2026-12-14 23:59:59
  2026-12-15 12:00:00  →  2026-12-15 00:00:00
Also checks _parse_cdr_datetime returns a naive UTC datetime (PG-safe binding)
and _voice_db_dt adapts it per engine.

Run:  python tests/test_voice_timezone.py
"""
import sys
import os
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('DATABASE_URL', '')
os.environ.setdefault('COZE_PROJECT_ENV', 'DEV')
import app as A  # noqa: E402


def ts(tzname, s):
    from zoneinfo import ZoneInfo
    return datetime.strptime(s, '%Y-%m-%d %H:%M:%S').replace(tzinfo=ZoneInfo(tzname))


def main():
    tz_table = [
        ('2026-12-14 11:59:59', '2026-12-13 23:59:59'),
        ('2026-12-14 12:00:00', '2026-12-14 00:00:00'),
        ('2026-12-15 11:59:59', '2026-12-14 23:59:59'),
        ('2026-12-15 12:00:00', '2026-12-15 00:00:00'),
    ]
    ok = True
    for src, expect in tz_table:
        # operator-local naive (+8 default) → aware UTC
        utc = A.parse_infinity_time(src)
        assert utc is not None, 'parse failed for %s' % src
        # UTC → Venezuela display
        ve = utc.astimezone(A.VE_TZ).strftime('%Y-%m-%d %H:%M:%S')
        good = ve == expect
        ok = ok and good
        print('  %s%s  +8 -> VE  %s (expect %s)' % ('PASS ' if good else 'FAIL ', src, ve, expect))

    # DB-stored naive UTC → VE display via the route's own converter.
    utc_noon = A.parse_infinity_time('2026-12-14 12:00:00')  # 04:00 UTC
    db_naive = utc_noon.astimezone(timezone.utc).replace(tzinfo=None)
    s = A._utc_to_ve(db_naive.strftime('%Y-%m-%d %H:%M:%S'))
    print('  %s  _utc_to_ve(04:00 UTC) = %s (expect 00:00:00 same VE day)' % ('PASS' if s == '2026-12-14 00:00:00' else 'FAIL', s))
    ok = ok and s == '2026-12-14 00:00:00'

    # _parse_cdr_datetime → naive UTC datetime object (PG-safe binding type).
    parsed = A._parse_cdr_datetime('2026-12-14 12:00:00')
    print('  %s  _parse_cdr_datetime naive & UTC: %r (tzinfo=%r)' % (
        'PASS' if parsed and parsed.tzinfo is None and parsed.hour == 4 else 'FAIL',
        parsed, parsed.tzinfo if parsed else None))
    ok = ok and parsed is not None and parsed.tzinfo is None and parsed.hour == 4

    # _voice_db_dt: SQLite string form (canonical storage).
    A.app.config['DATABASE_URL'] = ''
    got_sqlite = A._voice_db_dt(parsed)
    print('  %s  _voice_db_dt SQLite = %r (expect %r)' % (
        'PASS' if got_sqlite == '2026-12-14 04:00:00' else 'FAIL',
        got_sqlite, '2026-12-14 04:00:00'))
    ok = ok and got_sqlite == '2026-12-14 04:00:00'

    print('\n=> %s' % ('ALL PASS' if ok else 'FAILURES PRESENT'))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())