#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1-03 test 5/8 — export truncation integrity (review P1-01).

Exercises the REAL `_infinity_walk_records` (monkeypatch only the provider
HTTP call via `infin8linx_get_records`) and the REAL `_voice_cdr_csv` to verify
the truncation flag and file-name marker under ALL boundary cases the review
flagged, including the missing one: first page empty + provider total > 0.

Cases (provider_total, fetched) → truncated:
  49,999 / 49,999 → False
  50,000 / 50,000 → False
  50,001 / 50,000 → True
  100,000 / 50,000 → True
  2 / 0 (first page empty, total>0) → True   ← previously wrongly False

Run:  python tests/test_voice_export.py
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import voice_test_util as V  # noqa: E402


def _fake_provider(bills_page1, total):
    """Build a fake infin8linx_get_records that returns the full dataset on the
    first page (perpage=1000 walks collect them in one go; the loop then stops),
    except when page1 is empty — exercising the 'first page empty, total>0'
    branch. Kept iterable even when page1 was passed as an int by mistake."""
    _p1 = list(bills_page1 or [])

    def fake(config, starttime, endtime, page=1, perpage=50, **kw):
        return list(_p1), total, ''
    return fake


def test_walker_truncation_boundaries():
    print('[1] walker truncation boundaries (real _infinity_walk_records)')
    cfg = {'id': 1, 'country': 'mx', 'api_domain': 'fake.invalid',
           'provider': 'infin8linx', 'access_key': 'x', 'secret_key': 'y'}
    cases = [
        # (name, page1_rows, total, expected_truncated)
        ('49,999 complete', [{'i': i} for i in range(49999)], 49999, False),
        ('50,000 complete', [{'i': i} for i in range(50000)], 50000, False),
        ('50,001 capped', [{'i': i} for i in range(50000)], 50001, True),
        ('100,000 capped', [{'i': i} for i in range(50000)], 100000, True),
        ('first page empty, total=2 → truncated', [], 2, True),
    ]
    for name, rows, total, expect in cases:
        orig = V.A.infin8linx_get_records
        V.A.infin8linx_get_records = _fake_provider(rows, total)
        try:
            _bills, err, meta = V.A._infinity_walk_records(cfg, '2026-12-14 00:00:00',
                                                           '2026-12-14 23:59:59')
        finally:
            V.A.infin8linx_get_records = orig
        good = (err == '' and meta.get('truncated') == expect)
        V.check('%s → truncated=%s' % (name, expect), good,
                'err=%r meta=%r' % (err, meta))


def test_csv_filename_marker():
    print('[2] _voice_cdr_csv carries INCOMPLETO name + headers')
    headers = ['No', 'Destino']
    rows = [['1', '5215500000100'], ['2', '5215500000101']]
    resp = V.A._voice_cdr_csv('reporte.csv', headers, rows,
                              {'total': 170, 'fetched': 169, 'truncated': True})
    name = resp.headers.get('Content-Disposition', '')
    V.check('file name marked INCOMPLETO_169_170',
            'INCOMPLETO_169_170' in name and 'reporte' in name,
            'disposition=%r' % name)
    V.check('X-Export-Truncated=1', resp.headers.get('X-Export-Truncated') == '1')
    V.check('X-Provider-Total=170', resp.headers.get('X-Provider-Total') == '170')
    V.check('X-Exported-Rows=169', resp.headers.get('X-Exported-Rows') == '169')
    # Full report → no markers.
    resp2 = V.A._voice_cdr_csv('completo.csv', headers, rows,
                               {'total': 2, 'fetched': 2, 'truncated': False})
    V.check('complete export NOT marked truncated',
            resp2.headers.get('X-Export-Truncated') is None
            and 'INCOMPLETO' not in resp2.headers.get('Content-Disposition', ''),
            'disposition=%r' % resp2.headers.get('Content-Disposition', ''))


def main():
    V.setup_db()
    try:
        test_walker_truncation_boundaries()
        with V.A.app.app_context():
            test_csv_filename_marker()
    finally:
        V.teardown_db()
    print('\n=> %d passed, %d failed' % (len(V.PASSED), len(V.FAILED)))
    if V.FAILED:
        print('FAILED: %s' % ', '.join(V.FAILED))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())