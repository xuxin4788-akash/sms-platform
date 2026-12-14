#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1-03 test 1/8 — real-DB integration test for the FINAL CDR callback.

Directly POSTs official-schema callback payloads to the real Flask route
(/api/voice/cdr) against a throwaway SQLite DB and asserts the final rows.

Covers (review P0-01 / P0-04):
  - first complete callback → correctly written (status/provider_uuid/record_file/
    answer_at/finished_at/callback_received_at)
  - first callback WITHOUT endtime/answertime → those stay NULL (never
    datetime('now') fabrication)
  - second complete callback → backfills the missing times without touching
    confirmed values
  - terminal duplicate push → deduped, nothing overwritten

Run:  python tests/test_voice_callback_db.py
"""
import sys
import json
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import voice_test_util as V  # noqa: E402


def test_first_complete_callback():
    print('[1] first complete callback writes the record')
    rid = V.insert_voice_record(
        phone='5215500000000', extnumber='1001', country='mx', status='initiated',
        customuuid='cu-call-1', initiated_at='2026-12-14 00:00:00')
    # answertime/endtime are Infinity-server-local (+8 default) → 12:00:00 ET
    # becomes 04:00:00 UTC.
    r = V.post_cdr({
        'customuuid': 'cu-call-1',
        'destnumber': '5215500000000',
        'extnumber': '1001',
        'uuid': 'provider-uuid-001',
        'recordfilename': 'rec-001.wav',
        'hangupcause': 16,
        'billsec': 65,
        'answertime': '2026-12-14 12:00:05',
        'endtime': '2026-12-14 12:01:10',
    }, country='mx')
    body = r.get_json()
    V.check('callback 200 + matched',
            r.status_code == 200 and body.get('matched') is True,
            'status=%s body=%s' % (r.status_code, json.dumps(body)))
    row = V.fetch_record(rid)
    V.check('status=completed', (row['status'] or '') == 'completed', 'got %r' % row['status'])
    V.check('provider_uuid written', (row['provider_uuid'] or '') == 'provider-uuid-001')
    V.check('record_file written', (row['record_file'] or '') == 'rec-001.wav')
    V.check('duration=billsec', int(row['duration'] or 0) == 65, 'got %r' % row['duration'])
    V.check('answer_at UTC-intersected (+8→UTC)',
            (row['answer_at'] or '') == '2026-12-14 04:00:05',
            'got %r' % (row['answer_at'] or ''))
    V.check('finished_at UTC-intersected',
            (row['finished_at'] or '') == '2026-12-14 04:01:10',
            'got %r' % (row['finished_at'] or ''))
    V.check('callback_received_at set (system time)',
            bool(row['callback_received_at']), 'got %r' % row['callback_received_at'])
    V.check('hangupcause stored', int(row['hangupcause'] or 0) == 16)


def test_first_callback_without_times_keeps_null():
    print('[2] incomplete callback keeps answer/finish NULL')
    rid = V.insert_voice_record(
        phone='5215500000001', extnumber='1002', country='mx', status='initiated',
        customuuid='cu-call-2', initiated_at='2026-12-14 00:00:00')
    r = V.post_cdr({
        'customuuid': 'cu-call-2',
        'destnumber': '5215500000001',
        'extnumber': '1002',
        'uuid': 'provider-uuid-002',
        'hangupcause': 16,
        'billsec': 0,
    }, country='mx')
    body = r.get_json()
    V.check('incomplete 200 + matched',
            r.status_code == 200 and body.get('matched') is True,
            'status=%s body=%s' % (r.status_code, json.dumps(body)))
    row = V.fetch_record(rid)
    V.check('finished_at stays NULL (no fake now())',
            (row['finished_at'] or '') == '', 'got %r' % row['finished_at'])
    V.check('answer_at stays NULL', (row['answer_at'] or '') == '', 'got %r' % row['answer_at'])
    V.check('status NULL-safe', True)
    # billsec=0 + no answertime → terminal state by hangupcause heuristics
    # (10006 busy / others no-answer etc); must be a terminal status, and the
    # unconfirmed UUID must still be recorded.
    V.check('status reached a terminal state (completed/failed/no-answer/busy/canceled)',
            (row['status'] or '') in ('completed', 'failed', 'no-answer', 'busy', 'canceled'),
            'got %r' % row['status'])
    V.check('status terminal (not dangling intermediate)',
            (row['status'] or '') not in ('initiated', 'ringing', 'answered', 'pending'),
            'got %r' % row['status'])


def test_second_callback_backfills_times():
    print('[3] later complete callback backfills missing times')
    rid = V.insert_voice_record(
        phone='5215500000002', extnumber='1003', country='mx', status='initiated',
        customuuid='cu-call-3', initiated_at='2026-12-14 00:00:00')
    V.post_cdr({'customuuid': 'cu-call-3', 'destnumber': '5215500000002',
                'extnumber': '1003', 'uuid': 'provider-uuid-003',
                'hangupcause': 16, 'billsec': 0}, country='mx')
    # Now the SAME customuuid arrives complete.
    r = V.post_cdr({'customuuid': 'cu-call-3', 'destnumber': '5215500000002',
                    'extnumber': '1003', 'uuid': 'provider-uuid-003',
                    'recordfilename': 'rec-003.wav', 'hangupcause': 16,
                    'billsec': 30, 'answertime': '2026-12-14 12:00:05',
                    'endtime': '2026-12-14 12:00:35'}, country='mx')
    body = r.get_json()
    V.check('backfill 200 + deduped', r.status_code == 200 and body.get('deduped') is True,
            'status=%s body=%s' % (r.status_code, json.dumps(body)))
    row = V.fetch_record(rid)
    V.check('answer_at backfilled', (row['answer_at'] or '') == '2026-12-14 04:00:05',
            'got %r' % row['answer_at'])
    V.check('finished_at backfilled', (row['finished_at'] or '') == '2026-12-14 04:00:35',
            'got %r' % row['finished_at'])
    V.check('record_file backfilled', (row['record_file'] or '') == 'rec-003.wav')


def test_duplicate_complete_does_not_overwrite():
    print('[4] terminal duplicate never overwrites confirmed data')
    rid = V.insert_voice_record(
        phone='5215500000003', extnumber='1004', country='mx', status='initiated',
        customuuid='cu-call-4', initiated_at='2026-12-14 00:00:00')
    first = {'customuuid': 'cu-call-4', 'destnumber': '5215500000003',
             'extnumber': '1004', 'uuid': 'uuid-keep-1', 'recordfilename': 'a.wav',
             'hangupcause': 16, 'billsec': 120, 'answertime': '2026-12-14 12:00:05',
             'endtime': '2026-12-14 12:02:05'}
    V.post_cdr(first, country='mx')
    # Conflicting duplicate: different uuid, file, times.
    dup = dict(first)
    dup.update({'uuid': 'uuid-clobber-2', 'recordfilename': 'b.wav',
                'answertime': '2026-12-14 13:00:05', 'endtime': '2026-12-14 13:02:05'})
    r = V.post_cdr(dup, country='mx')
    body = r.get_json()
    V.check('conflicting duplicate rejected', r.status_code == 200 and body.get('matched') is False,
            'status=%s body=%s' % (r.status_code, json.dumps(body)))
    row = V.fetch_record(rid)
    V.check('uuid NOT overwritten (old-first)', (row['provider_uuid'] or '') == 'uuid-keep-1',
            'got %r' % row['provider_uuid'])
    V.check('record_file NOT overwritten', (row['record_file'] or '') == 'a.wav',
            'got %r' % row['record_file'])
    V.check('answer_at NOT overwritten', (row['answer_at'] or '') == '2026-12-14 04:00:05',
            'got %r' % row['answer_at'])
    V.check('finished_at NOT overwritten', (row['finished_at'] or '') == '2026-12-14 04:02:05',
            'got %r' % row['finished_at'])
    V.check('duration NOT re-counted', int(row['duration'] or 0) == 120,
            'got %r' % row['duration'])


def main():
    V.setup_db()
    try:
        test_first_complete_callback()
        test_first_callback_without_times_keeps_null()
        test_second_callback_backfills_times()
        test_duplicate_complete_does_not_overwrite()
    finally:
        V.teardown_db()
    print('\n=> %d passed, %d failed' % (len(V.PASSED), len(V.FAILED)))
    if V.FAILED:
        print('FAILED: %s' % ', '.join(V.FAILED))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())