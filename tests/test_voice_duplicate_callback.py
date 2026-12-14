#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1-03 test 2/8 — real-DB integration: 100 identical duplicate CDR pushes.

Review P0-04 acceptance: 同一话单重复推送 100 次，仅保留一条记录；重复推送
不改变已确认的 UUID/时间/时长；允许补充原为空的录音/时间/国家。

Run:  python tests/test_voice_duplicate_callback.py
"""
import sys
import json
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import voice_test_util as V  # noqa: E402


def test_100_duplicates_keep_single_record():
    print('[1] 100 duplicate pushes → one row, values never clobbered')
    rid = V.insert_voice_record(
        phone='5215500000100', extnumber='1010', country='mx', status='initiated',
        customuuid='cu-dup-1', initiated_at='2026-12-14 00:00:00')
    first = {'customuuid': 'cu-dup-1', 'destnumber': '5215500000100',
             'extnumber': '1010', 'uuid': 'uuid-final', 'recordfilename': 'final.wav',
             'hangupcause': 16, 'billsec': 99, 'answertime': '2026-12-14 12:00:05',
             'endtime': '2026-12-14 12:01:44'}
    deduped_count = 0
    matched_count = 0
    for i in range(100):
        payload = dict(first)
        if i > 0 and i % 3 == 0:
            # Slightly different push on duplicate rounds → must stay old-first.
            payload.update({'uuid': 'uuid-other-%d' % i,
                            'recordfilename': 'other-%d.wav' % i,
                            'billsec': 999 + i})
        r = V.post_cdr(payload, country='mx')
        body = r.get_json()
        if body.get('deduped'):
            deduped_count += 1
        if body.get('matched'):
            matched_count += 1
    V.check('all 100 returned 200 matched', matched_count == 100,
            'matched=%d' % matched_count)
    V.check('duplicates mostly deduped (>=99)',
            deduped_count >= 99, 'deduped=%d' % deduped_count)
    # Only ONE row still exists for this customuuid.
    with V.A.app.app_context():
        db = V.A.get_db()
        n = db.execute("SELECT COUNT(*) AS n FROM voice_records WHERE customuuid=?",
                       ('cu-dup-1',)).fetchone()['n']
    V.check('exactly one row after 100 pushes', int(n) == 1, 'rows=%d' % n)
    row = V.fetch_record(rid)
    V.check('uuid stays first-confirmed', (row['provider_uuid'] or '') == 'uuid-final',
            'got %r' % row['provider_uuid'])
    V.check('record stays first-confirmed', (row['record_file'] or '') == 'final.wav',
            'got %r' % row['record_file'])
    V.check('duration stays first (billsec not re-accumulated)',
            int(row['duration'] or 0) == 99, 'got %r' % row['duration'])
    V.check('answer_at stable', (row['answer_at'] or '') == '2026-12-14 04:00:05',
            'got %r' % row['answer_at'])
    V.check('finished_at stable', (row['finished_at'] or '') == '2026-12-14 04:01:44',
            'got %r' % row['finished_at'])


def test_duplicate_can_backfill_missing_meta():
    print('[2] duplicate may fill metadata that was still NULL')
    rid = V.insert_voice_record(
        phone='5215500000101', extnumber='1011', country='mx', status='initiated',
        customuuid='cu-dup-2', initiated_at='2026-12-14 00:00:00')
    # First: no record_file / no provider_uuid, no times.
    V.post_cdr({'customuuid': 'cu-dup-2', 'destnumber': '5215500000101',
                'extnumber': '1011', 'hangupcause': 16, 'billsec': 0}, country='mx')
    # Second: complete.
    V.post_cdr({'customuuid': 'cu-dup-2', 'destnumber': '5215500000101',
                'extnumber': '1011', 'uuid': 'uuid-backfill',
                'recordfilename': 'back.wav', 'hangupcause': 16, 'billsec': 0,
                'answertime': '2026-12-14 12:00:05',
                'endtime': '2026-12-14 12:00:05'}, country='mx')
    row = V.fetch_record(rid)
    V.check('missing uuid backfilled', (row['provider_uuid'] or '') == 'uuid-backfill',
            'got %r' % row['provider_uuid'])
    V.check('missing record backfilled', (row['record_file'] or '') == 'back.wav',
            'got %r' % row['record_file'])
    V.check('missing answer backfilled', (row['answer_at'] or '') == '2026-12-14 04:00:05',
            'got %r' % row['answer_at'])
    V.check('missing finished backfilled', (row['finished_at'] or '') == '2026-12-14 04:00:05',
            'got %r' % row['finished_at'])


def main():
    V.setup_db()
    try:
        test_100_duplicates_keep_single_record()
        test_duplicate_can_backfill_missing_meta()
    finally:
        V.teardown_db()
    print('\n=> %d passed, %d failed' % (len(V.PASSED), len(V.FAILED)))
    if V.FAILED:
        print('FAILED: %s' % ', '.join(V.FAILED))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())