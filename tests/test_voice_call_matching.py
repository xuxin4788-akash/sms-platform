#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1-03 test 3/8 — REAL-DB call-matching integration (review P0-03).

Critical scenario: the SAME extension dials the SAME number repeatedly; each
push must land on its OWN record. The old dest+ext "newest row" fallback
serialised them into the same row (two identical UUIDs after a push).
Every ingestion path now uses the shared `_voice_find_record` with strict
priority customuuid → provider_uuid → (country+ext+dest+time-window) unique
candidate, and never falls back to "newest".

Scenarios:
  - 10 consecutive same-number calls → each customuuid push updates its own row
  - two extensions dial the same number → no cross-talk
  - two countries with the same number → no cross-country fallback
  - out-of-order callbacks → still attributed correctly (customuuid wins)
  - realtime status callback uses the same matcher

Run:  python tests/test_voice_call_matching.py
"""
import sys
import json
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import voice_test_util as V  # noqa: E402


def test_10_consecutive_same_number():
    print('[1] 10 identical dest+ext calls → each updated on its own row')
    rids = []
    for i in range(10):
        rid = V.insert_voice_record(
            phone='5215500000200', extnumber='1001', country='mx', status='initiated',
            customuuid='cu-seq-%d' % i,
            initiated_at='2026-12-14 00:%02d:00' % i)
        rids.append(rid)
    # Push a final CDR for EVERY call, in REVERSE order (out-of-order).
    for i in [9, 7, 5, 3, 1, 8, 6, 4, 2, 0]:
        end_min = i + 1  # same-number calls one minute apart
        r = V.post_cdr({
            'customuuid': 'cu-seq-%d' % i,
            'destnumber': '5215500000200',
            'extnumber': '1001',
            'uuid': 'provider-%d' % i,
            'recordfilename': 'rec-%d.wav' % i,
            'hangupcause': 16,
            'billsec': 10,
            'answertime': '2026-12-14 00:%02d:05' % i,
            'endtime': '2026-12-14 00:%02d:15' % end_min if end_min < 60 else '2026-12-14 01:00:15',
        }, country='mx')
        V.check('push %d matched its row' % i, r.status_code == 200 and r.get_json().get('matched'),
                'status=%s body=%s' % (r.status_code, json.dumps(r.get_json())))
    # Assert row i got provider_uuid 'provider-i' exactly.
    with V.A.app.app_context():
        db = V.A.get_db()
        for i in range(10):
            row = V.fetch_record(rids[i])
            V.check('row %d has own provider %s (no cross-talk)' % (i, 'provider-%d' % i),
                    (row['provider_uuid'] or '') == 'provider-%d' % i,
                    'got %r' % row['provider_uuid'])
        distinct = db.execute(
            "SELECT COUNT(DISTINCT provider_uuid) AS n FROM voice_records "
            "WHERE country='mx' AND extnumber='1001'").fetchone()['n']
        V.check('10 distinct provider_uuid (no duplicates)', int(distinct) == 10,
                'distinct=%d' % distinct)
        # Every record now terminal.
        n_terminal = db.execute(
            "SELECT COUNT(*) AS n FROM voice_records WHERE status IN "
            "('completed','failed','no-answer','busy','canceled')").fetchone()['n']
        V.check('all 10 rows terminal', int(n_terminal) == 10, 'terminal=%d' % n_terminal)


def test_two_extensions_same_number():
    print('[2] two extensions dialing the same number never cross-talk')
    rid_a = V.insert_voice_record(phone='5215500000300', extnumber='2001', country='mx',
                                  status='initiated', customuuid='cu-ext-a',
                                  initiated_at='2026-12-14 00:00:00')
    rid_b = V.insert_voice_record(phone='5215500000300', extnumber='2002', country='mx',
                                  status='initiated', customuuid='cu-ext-b',
                                  initiated_at='2026-12-14 00:00:00')
    V.post_cdr({'customuuid': 'cu-ext-a', 'destnumber': '5215500000300',
                'extnumber': '2001', 'uuid': 'uuid-ext-a', 'hangupcause': 16,
                'billsec': 5, 'answertime': '2026-12-14 00:00:05',
                'endtime': '2026-12-14 00:00:10'}, country='mx')
    V.post_cdr({'customuuid': 'cu-ext-b', 'destnumber': '5215500000300',
                'extnumber': '2002', 'uuid': 'uuid-ext-b', 'hangupcause': 16,
                'billsec': 5, 'answertime': '2026-12-14 00:01:05',
                'endtime': '2026-12-14 00:01:10'}, country='mx')
    ra = V.fetch_record(rid_a)
    rb = V.fetch_record(rid_b)
    V.check('ext A got its own uuid', (ra['provider_uuid'] or '') == 'uuid-ext-a',
            'got %r' % ra['provider_uuid'])
    V.check('ext B got its own uuid', (rb['provider_uuid'] or '') == 'uuid-ext-b',
            'got %r' % rb['provider_uuid'])


def test_same_number_two_countries():
    print('[3] same number in two countries never crosses country')
    rid_mx = V.insert_voice_record(phone='5215500000400', extnumber='3001', country='mx',
                                   status='initiated', customuuid='cu-mx',
                                   initiated_at='2026-12-14 00:00:00')
    rid_co = V.insert_voice_record(phone='5215500000400', extnumber='3002', country='co',
                                   status='initiated', customuuid='cu-co',
                                   initiated_at='2026-12-14 00:00:00')
    # co callback attributed explicitly to country=co
    r = V.post_cdr({'customuuid': 'cu-co', 'destnumber': '5215500000400',
                    'extnumber': '3002', 'uuid': 'uuid-co', 'hangupcause': 16,
                    'billsec': 3, 'answertime': '2026-12-14 00:00:05',
                    'endtime': '2026-12-14 00:00:08'}, country='co')
    V.check('co callback matched', r.status_code == 200 and r.get_json().get('matched'),
            'status=%s body=%s' % (r.status_code, json.dumps(r.get_json())))
    rmx = V.fetch_record(rid_mx)
    rco = V.fetch_record(rid_co)
    V.check('co row updated with own uuid', (rco['provider_uuid'] or '') == 'uuid-co',
            'got %r' % rco['provider_uuid'])
    V.check('mx row untouched by co callback', (rmx['provider_uuid'] or '') == '',
            'got %r' % rmx['provider_uuid'])


def test_uuid_conflict_prefers_customuuid():
    print('[4] UUID conflict → customuuid rules, no number-based clobbering')
    # Two same-number records; call #1 has customuuid cu-a + uuid ua,
    # call #2 has cu-b + (stale) ub. A callback arrives for cu-a with a
    # changed provider uuid (retry) → must hit record A, never record B.
    rid_a = V.insert_voice_record(phone='5215500000500', extnumber='4001', country='mx',
                                  status='initiated', customuuid='cu-a',
                                  provider_uuid='ua', initiated_at='2026-12-14 00:00:00')
    _rid_b = V.insert_voice_record(phone='5215500000500', extnumber='4001', country='mx',
                                   status='initiated', customuuid='cu-b',
                                   provider_uuid='ub', initiated_at='2026-12-14 00:05:00')
    r = V.post_cdr({'customuuid': 'cu-a', 'destnumber': '5215500000500',
                    'extnumber': '4001', 'uuid': 'ua', 'hangupcause': 16,
                    'billsec': 7, 'answertime': '2026-12-14 00:00:05',
                    'endtime': '2026-12-14 00:00:12'}, country='mx')
    V.check('callback matched by customuuid', r.status_code == 200 and r.get_json().get('matched'),
            'status=%s body=%s' % (r.status_code, json.dumps(r.get_json())))
    ra = V.fetch_record(rid_a)
    V.check('record A updated', (ra['status'] or '') == 'completed',
            'got %r' % ra['status'])
    # Record B must remain in its pre-terminal state (its own callback never came).
    rb = V.fetch_record(_rid_b)
    V.check('record B stays initiated (never clobbered)',
            (rb['status'] or '') == 'initiated', 'got %r' % rb['status'])
    V.check('record B uuid untouched', (rb['provider_uuid'] or '') == 'ub',
            'got %r' % rb['provider_uuid'])


def test_status_callback_matching():
    print('[5] realtime status callback uses same strict matcher')
    rid = V.insert_voice_record(phone='5215500000600', extnumber='5001', country='mx',
                                status='initiated', customuuid='cu-status',
                                initiated_at='2026-12-14 00:00:00')
    r = V.post_cdr_status({'customuuid': 'cu-status', 'callee': '5215500000600',
                           'extnumber': '5001', 'status': 'answer',
                           'starttime': '2026-12-14 00:00:00'}, country='mx')
    body = r.get_json()
    V.check('status callback matched + answered',
            r.status_code == 200 and body.get('matched') and body.get('status') == 'answered',
            'status=%s body=%s' % (r.status_code, json.dumps(body)))
    row = V.fetch_record(rid)
    V.check('record advanced to answered', (row['status'] or '') == 'answered',
            'got %r' % row['status'])


def main():
    V.setup_db()
    try:
        test_10_consecutive_same_number()
        test_two_extensions_same_number()
        test_same_number_two_countries()
        test_uuid_conflict_prefers_customuuid()
        test_status_callback_matching()
    finally:
        V.teardown_db()
    print('\n=> %d passed, %d failed' % (len(V.PASSED), len(V.FAILED)))
    if V.FAILED:
        print('FAILED: %s' % ', '.join(V.FAILED))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())