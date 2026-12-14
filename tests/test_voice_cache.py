#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1-03 test 6/8 — bounded cache semantics (review P1-02).

Exercises the REAL `_voice_cache_set`/`_voice_cache_get`/`_voice_invalidate_cdr_cache`
(with the lock held internally) against capacity boundaries:
  - entry-count cap (VOICE_CDR_CACHE_MAX)
  - aggregate row-count cap (VOICE_CDR_CACHE_ROWS_MAX) — evicts the LARGEST entry
  - oversized single walk (> VOICE_CDR_CACHE_SKIP_ROWS) → NOT cached at all
  - TTL expiry (set with overlapping timestamps)
  - country-scoped invalidation (CDR callback path)
  - thread-safety (parallel writers do not corrupt the dict)

Run:  python tests/test_voice_cache.py
"""
import sys
import time
import threading
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import voice_test_util as V  # noqa: E402


def _fill(n, prefix, now=None, rows=1):
    now = now if now is not None else time.time()
    for i in range(n):
        V.A._voice_cache_set(('mx', 'cfg1', 's', 'e', '%s%d' % (prefix, i)),
                             now, [{'i': i} for _ in range(rows)], rows, False)


def test_entry_cap():
    print('[1] entry-count cap (VOICE_CDR_CACHE_MAX)')
    cache = V.A._voice_cdr_cache
    cache.clear()
    cap = V.A.VOICE_CDR_CACHE_MAX
    _fill(cap + 10, 'k')
    V.check('entry count <= cap', len(cache) <= cap, 'len=%d cap=%d' % (len(cache), cap))


def test_row_cap_evicts_largest():
    print('[2] aggregate row cap evicts the LARGEST entry')
    cache = V.A._voice_cdr_cache
    cache.clear()
    saved = V.A.VOICE_CDR_CACHE_ROWS_MAX
    V.A.VOICE_CDR_CACHE_ROWS_MAX = 120   # small cap for the test
    try:
        # A=100 rows, B=50 rows → 150 > 120 → evict A (largest), keep B.
        V.A._voice_cache_set(('mx', 'c1', 's1', 'e1', 'A'), time.time(),
                             [{'i': i} for i in range(100)], 100, False)
        V.A._voice_cache_set(('mx', 'c1', 's2', 'e2', 'B'), time.time(),
                             [{'i': i} for i in range(50)], 50, False)
        V.check('largest (A=100) evicted, B kept',
                'B' in {k[4] for k in cache} and 'A' not in {k[4] for k in cache},
                'keys=%r' % [k[4] for k in cache])
        total = sum(len(v['bills']) for v in cache.values())
        V.check('row total bounded after eviction', total <= 120, 'total=%d' % total)
    finally:
        V.A.VOICE_CDR_CACHE_ROWS_MAX = saved
        cache.clear()


def test_oversized_walk_not_cached():
    print('[3] oversized single walk is never cached')
    cache = V.A._voice_cdr_cache
    cache.clear()
    big = [{'i': i} for i in range(V.A.VOICE_CDR_CACHE_SKIP_ROWS + 1)]
    V.A._voice_cache_set(('mx', 'cfg1', 'big', 'e', 'x'), time.time(), big, len(big), False)
    V.check('oversized walk NOT inserted', len(cache) == 0,
            'len=%d' % len(cache))


def test_ttl_expiry():
    print('[4] TTL expiry released on next set')
    cache = V.A._voice_cdr_cache
    cache.clear()
    old = time.time() - V.A.VOICE_CDR_CACHE_TTL - 5
    V.A._voice_cache_set(('mx', 'c1', 's', 'e', 'stale'), old, [{'a': 1}], 1, False)
    # Force the 10s GC to run on the NEXT set (after stale is already present).
    V.A._last_cache_gc = 0
    V.A._voice_cache_set(('mx', 'c1', 's', 'e', 'fresh'), time.time(), [{'b': 1}], 1, False)
    keys = {k[4] for k in cache}
    V.check('stale entry evicted, fresh kept', 'fresh' in keys and 'stale' not in keys,
            'keys=%r' % keys)


def test_country_invalidation():
    print('[5] country-scoped invalidation (CDR callback)')
    cache = V.A._voice_cdr_cache
    cache.clear()
    V.A._voice_cache_set(('mx', 'cfg1', 's', 'e', 'x'), time.time(), [{'a': 1}], 1, False)
    V.A._voice_cache_set(('co', 'cfg2', 's', 'e', 'x'), time.time(), [{'b': 1}], 1, False)
    V.A._voice_invalidate_cdr_cache('mx')
    keys = [k[0] for k in cache.keys()]
    V.check('mx entries dropped, co kept', 'mx' not in keys and 'co' in keys,
            'keys=%r' % keys)


def test_thread_safety():
    print('[6] parallel writers stay consistent (lock held)')
    cache = V.A._voice_cdr_cache
    cache.clear()
    errors = []

    def worker(wid):
        try:
            for j in range(120):
                V.A._voice_cache_set(('mx', 'cfg%d' % wid, 's', 'e', 'ext'), time.time(),
                                     [{'i': j}], 1, False)
        except Exception as exc:  # pragma: no cover
            errors.append(repr(exc))

    threads = [threading.Thread(target=worker, args=(w,)) for w in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    V.check('no exceptions under parallel writes', not errors, 'errors=%r' % errors)
    V.check('cache remains bounded after race', len(cache) <= V.A.VOICE_CDR_CACHE_MAX,
            'len=%d' % len(cache))


def main():
    V.setup_db()
    try:
        test_entry_cap()
        test_row_cap_evicts_largest()
        test_oversized_walk_not_cached()
        test_ttl_expiry()
        test_country_invalidation()
        test_thread_safety()
    finally:
        V.teardown_db()
    print('\n=> %d passed, %d failed' % (len(V.PASSED), len(V.FAILED)))
    if V.FAILED:
        print('FAILED: %s' % ', '.join(V.FAILED))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())