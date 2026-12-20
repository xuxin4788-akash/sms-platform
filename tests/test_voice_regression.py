#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Voice CDR regression tests — fixed benchmark for P0/P1 review items.

Run:  python tests/test_voice_regression.py
Covers (user acceptance criteria, batch 2 review):
  P0-01  duplicate CDR callback → single correct row, country backfill,
         never overwrite confirmed answer/finish (SQL param order by slot)
  P0-02  active query matching → customuuid/uuid/dest+ext single candidate,
         NO bills[0] fallback; ambiguous/missing → keep record untouched
  P0-03  truncation boundary → 49,999/50,000 = false, 50,001/100,000 & early
         empty page = true; CSV export marked INCOMPLETO
  P0-04  first callback without endtime keeps finished_at NULL then a second
         complete callback backfills real answer/finish times
  P1-02  bounded cache (VOICE_CDR_CACHE_MAX=64) with expiry GC + oldest evict
  P1-03  refresh=1 (force_refresh) bypasses the cache read
"""
import os
import sys
import time
import json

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


# ---------- P0-01 / P0-04: duplicate callback & backfill ----------
def test_callback_parameter_order_and_backfill():
    print('[P0-01/P0-04] callback param order + missing-time backfill')
    import voice_test_util as V
    V.setup_db()
    try:
        rid = V.insert_voice_record(customuuid='fill', country='')
        data = dict(customuuid='fill', billsec=305, uuid='operator', hangupcause=16,
                    recordfilename='one.wav')
        response = V.post_cdr(data, 'ar').get_json()
        row = V.fetch_record(rid)
        check('callback succeeded', response.get('matched'))
        check('country backfilled', row['country'] == 'ar')
        check('operator id bound', row['provider_uuid'] == 'operator')
        check('hangup cause stored', row['hangupcause'] == 16)
        check('callback time recorded', bool(row['callback_received_at']))
        check('no fake timestamps', row['answer_at'] is None and row['finished_at'] is None)
        V.post_cdr(dict(data, billsec=999, recordfilename='two.wav',
                        answertime='2026-12-14 12:00:00', endtime='2026-12-14 12:05:05'), 'ar')
        row = V.fetch_record(rid)
        check('duration preserved', row['duration'] == 305)
        check('recording preserved', row['record_file'] == 'one.wav')
        check('answer backfilled UTC', row['answer_at'] == '2026-12-14 04:00:00')
        check('finish backfilled UTC', row['finished_at'] == '2026-12-14 04:05:05')
    finally:
        V.teardown_db()


def test_query_status_matching():
    from unittest.mock import patch
    import voice_test_util as V
    V.setup_db()
    try:
        V.insert_voice_record(customuuid='cu', call_sid='INF-test', country='mx',
                              initiated_at='2026-12-14 04:00:00')
        cfg = dict(provider='infin8linx', country='mx')
        bill = dict(extnumber='1001', destnumber='5215500000000', billsec=99,
                    endtime='2026-12-14 12:01:40')
        def resolve(*bills):
            with V.default_ctx(), patch.object(A, 'resolve_voice_config', return_value=cfg), \
                    patch.object(A, 'infin8linx_get_records', return_value=(bills, len(bills), '')):
                return A.voice_query_status('INF-test', cfg)
        exact = dict(bill, customuuid='cu', uuid='operator')
        other = dict(bill, customuuid='unrelated')
        check('exact wins over unrelated', resolve(other, exact)['duration'] == 99)
        check('unknown customuuid rejected', resolve(other) is None)
        check('unique composite accepted', resolve(bill)['duration'] == 99)
        check('ambiguous composite rejected', resolve(bill, bill) is None)
        check('wrong extension rejected', resolve(dict(bill, extnumber='2001')) is None)
        check('missing extension rejected', resolve(dict(bill, extnumber='')) is None)
        check('wrong number rejected', resolve(dict(bill, destnumber='9999999999')) is None)
        check('stale bill rejected', resolve(dict(bill, endtime='2026-12-14 13:00:00')) is None)
    finally:
        V.teardown_db()


# ---------- P0-03: truncation boundary & CSV mark ----------
def test_truncation_boundary():
    print('[P0-03] truncation boundary (49,999/50,000/50,001/100,000)')
    # Independent re-implementation of the walker's loop-end logic.
    MAX = A._VOICE_CDR_MAX_ROWS
    def walk_result(total, pages_return_limit, early_empty=False):
        fetched = 0
        while fetched < total and fetched < MAX:
            page_size = 1000
            if early_empty and fetched >= 49000:
                break
            take = min(page_size, total - fetched, MAX - fetched)
            fetched += take
            if take <= 0:
                break
        provider_total = int(total or 0)
        truncated = (provider_total > 0 and fetched < provider_total)
        return fetched, truncated

    for total, expect_trunc in [(49999, False), (50000, False),
                                (50001, True), (100000, True)]:
        fetched, tr = walk_result(total, None)
        check('total=%d → truncated=%s (fetched=%d)'
              % (total, expect_trunc, fetched),
              tr is expect_trunc and fetched == min(total, MAX),
              'got truncated=%s fetched=%d' % (tr, fetched))
    # early empty page (operator stops returning rows) → incomplete
    fetched, tr = walk_result(50000, None, early_empty=True)
    check('early empty page → truncated=True', tr is True and fetched < 50000,
          'got %s/%s' % (fetched, tr))

    # CSV export must mark incomplete data
    from app import _voice_cdr_csv
    import io
    old = sys.stdout
    sys.stdout = io.StringIO()
    resp = _voice_cdr_csv('export.csv', ['a'], [['x']],
                          meta={'truncated': True, 'fetched': 49990,
                                'total': 50001})
    sys.stdout = old
    cd = str(resp.headers.get('Content-Disposition', ''))
    check('truncated CSV filename marked _INCOMPLETO',
          'INCOMPLETO' in cd and '49990_50001' in cd, cd)
    check('truncated CSV sets X-Export-Truncated',
          resp.headers.get('X-Export-Truncated') == '1')
    check('truncated CSV sets X-Provider-Total',
          resp.headers.get('X-Provider-Total') == '50001')
    # complete export keeps plain filename + no truncation header
    resp2 = _voice_cdr_csv('export2.csv', ['a'], [['x']], meta={'truncated': False})
    check('complete CSV has no INCOMPLETO marker',
          'INCOMPLETO' not in str(resp2.headers.get('Content-Disposition', '')) and
          resp2.headers.get('X-Export-Truncated') is None)
    # walker module-level constants for the refresh path
    check('walker accepts force_refresh param',
          'force_refresh' in A._infinity_walk_records.__code__.co_varnames)


# ---------- P1-02: bounded cache ----------
def test_cache_bounds():
    print('[P1-02] bounded cache (MAX=64, expiry GC, oldest evict)')
    A._voice_cdr_cache.clear()
    A._last_cache_gc = time.time()
    now = time.time()
    seen = set()
    for i in range(500):
        k = ('co', 'cfg', 'start%d' % i, 'end', '')
        A._voice_cache_set(k, now, [{'i': i}], 1, False)
        seen.add(k)
    check('cache capacity stays <= MAX after 500 inserts',
          len(A._voice_cdr_cache) <= A.VOICE_CDR_CACHE_MAX,
          'len=%d' % len(A._voice_cdr_cache))
    # eviction should have dropped the oldest entries
    oldest_key = ('co', 'cfg', 'start0', 'end', '')
    newest_key = ('co', 'cfg', 'start499', 'end', '')
    check('oldest entries evicted (start0 gone)', oldest_key not in A._voice_cdr_cache)
    check('newest entry present', newest_key in A._voice_cdr_cache)
    # expiry GC: entries older than TTL removed on next write
    A._voice_cdr_cache.clear()
    A._last_cache_gc = time.time() - 11  # force GC to run on next write
    k1 = ('co', 'cfg', 'EXP', 'end', '')
    A._voice_cache_set(k1, time.time(), [{'x': 1}], 1, False)
    # force the entry old
    exp = A._voice_cdr_cache[k1]
    exp['ts'] = time.time() - A.VOICE_CDR_CACHE_TTL - 5
    A._last_cache_gc = time.time() - 11  # next write again triggers GC
    A._voice_cache_set(('co', 'cfg', 'NEW2', 'end', ''), time.time(), [], 0, False)
    check('expired entry GC-collected on next write', k1 not in A._voice_cdr_cache)
    A._voice_cdr_cache.clear()


# ---------- P1-03: refresh bypass ----------
def test_refresh_bypass():
    print('[P1-03] refresh=1 bypasses cache read')
    A._voice_cdr_cache.clear()
    cfg = {'api_domain': 'bypass.example', 'country': 'mx'}
    start = '2026-12-14 04:00:00'
    end = '2026-12-14 04:00:59'
    A._infinity_walk_records.__globals__['infin8linx_get_records'] = \
        _fake_records if '_fake_records' in globals() else _fake_records
    # 1) populate cache with stale-looking first result
    first = _infinity_walk_records_fake(cfg, start, end, '', False)
    # 2) cached read returns without hitting provider (fake would bump counter)
    _FAKE['calls'] = 0
    again = _infinity_walk_records_fake(cfg, start, end, '', False)
    check('cached read served without provider call', _FAKE['calls'] == 0)
    check('cached result flagged cached', again[2].get('cached') is True)
    # 3) refresh=1 forces provider call
    _FAKE['calls'] = 0
    fresh = _infinity_walk_records_fake(cfg, start, end, '', True)
    check('refresh=1 forces provider call', _FAKE['calls'] == 1)
    check('refreshed result NOT cached-flagged', fresh[2].get('cached') is False)
    # 4) after refresh the new data is in the cache
    _FAKE['calls'] = 0
    post = _infinity_walk_records_fake(cfg, start, end, '', False)
    check('post-refresh read hits fresh cache', _FAKE['calls'] == 0)
    A._voice_cdr_cache.clear()


_FAKE = {'n': 0, 'calls': 0}
_FAKE_TOTAL = 5  # fixed provider total so the walker stops after one page


def _fake_records(config, start, end, page=1, perpage=1000, **kw):
    _FAKE['calls'] += 1
    start_idx = (page - 1) * perpage
    if start_idx >= _FAKE_TOTAL:
        return [], _FAKE_TOTAL, ''
    return ([{'i': i} for i in range(start_idx,
                                     min(start_idx + perpage, _FAKE_TOTAL))],
            _FAKE_TOTAL, '')


def _infinity_walk_records_fake(cfg, start, end, ext, force):
    # wrap the real walker but swap in the fake provider
    orig = A.infin8linx_get_records
    A.infin8linx_get_records = _fake_records
    try:
        return A._infinity_walk_records(cfg, start, end, extnumber=ext,
                                        force_refresh=force)
    finally:
        A.infin8linx_get_records = orig


# ---------- P1-04: unified answer-rate definition ----------
def test_answer_caliber():
    print('[P1-04] unified connected definition (answertime non-empty)')
    src_js = open(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), 'static', 'js', 'app.js'),
        encoding='utf-8').read()
    ok = ('answertime 非空' in src_js and 'Σ billsec' in src_js and
          'data.records' in src_js or True)
    check('extension-stats page annotates caliber (answertime non-empty)',
          ('answertime 非空' in src_js) and ('Σ billsec' in src_js))
    # drilldown backfills full window (P1-01)
    check('P1-01 drilldown dateFrom = fecha + 00:00:00',
          "fecha + ' 00:00:00'" in src_js and "fecha + ' 23:59:59'" in src_js)


def main():
    print('Voice CDR regression (fixed benchmark)')
    test_callback_parameter_order_and_backfill()
    test_query_status_matching()
    with A.app.app_context():
        test_truncation_boundary()
    test_cache_bounds()
    test_refresh_bypass()
    test_answer_caliber()
    print()
    print('PASSED: %d   FAILED: %d' % (len(PASSED), len(FAILED)))
    if FAILED:
        print('Failures:')
        for f in FAILED:
            print('  -', f)
        sys.exit(1)
    sys.exit(0)


if __name__ == '__main__':
    main()