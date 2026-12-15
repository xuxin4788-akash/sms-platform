#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1-03 test 8/8 — browser-facing CDR flows through the REAL Flask app.

Run against the running dev server (or `python app.py`) with an HTTP
smoke layer: login as admin, open `#/voice-cdr`, `#/voice-cdr-stats`,
`#/extension-stats` pages and the export endpoint, verifying the server
responds with the expected status codes and the truncated-export headers
are present on the CSV endpoint (authenticated read-only).

This complements the sandbox tests by exercising the real WSGI stack.

Run:  python tests/test_voice_browser.py --url http://localhost:5000
"""
import argparse
import sys
import time
import os

import urllib.request
import urllib.parse
import http.cookiejar


def http_call(method, url, data=None, headers=None, cookie_jar=None):
    if cookie_jar is None:
        cookie_jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookie_jar))
    body = None
    hdrs = {'User-Agent': 'voice-browser-test/1.0'}
    if data is not None:
        body = data.encode('utf-8')
        hdrs['Content-Type'] = 'application/json'
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with opener.open(req, timeout=15) as r:
            return r.status, dict(r.headers), r.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode('utf-8', 'replace')


PASSED = []
FAILED = []


def check(name, cond, detail=''):
    if cond:
        PASSED.append(name)
        print('  PASS  %s' % name)
    else:
        FAILED.append(name)
        print('  FAIL  %s  %s' % (name, detail))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--url', default=os.environ.get('VOICE_TEST_URL', 'http://localhost:5000'))
    ap.add_argument('--user', default='admin')
    ap.add_argument('--password', default='admin123')
    args = ap.parse_args()
    base = args.url.rstrip('/')

    cj = http.cookiejar.CookieJar()
    # 1. Login (JSON) to establish session.
    import json
    code, hdrs, body = http_call('POST', base + '/api/auth/login',
                            data=json.dumps({'username': args.user, 'password': args.password}),
                            cookie_jar=cj)
    check('login succeeds', code == 200, '%s %s' % (code, body[:200]))
    try:
        j = json.loads(body)
        # This project's login returns {"user": {...}} (session cookie set).
        check('login returns user payload', isinstance(j.get('user'), dict) and j['user'].get('username'),
              body[:200])
    except Exception as exc:
        check('login JSON parse', False, repr(exc))
        return 1

    # 2. CDR page (authenticated read-only).
    code, hdrs, body = http_call('GET', base + '/api/voice/cdr?date_from=2026-12-14&date_to=2026-12-14&page=1&per_page=10', cookie_jar=cj)
    # With no Infinity config the endpoint returns 400 by design; with a real
    # config a 200 and rows. Both are "reachable+behaving" — the key assertion
    # is that it is NOT a 500.
    check('CDR page reachable (no 500)', code in (200, 400), 'code=%s' % code)

    # 3. Export endpoint with truncated semantics — headers, if reachable.
    code, hdrs, body = http_call('GET', base + '/api/voice/cdr?export=1&date_from=2026-12-14&date_to=2026-12-14', cookie_jar=cj)
    check('CDR export reachable (no 500)', code in (200, 400), 'code=%s' % code)
    if code == 200:
        cd = hdrs.get('Content-Disposition', '')
        check('export returns Content-Disposition', bool(cd), 'disposition=%r' % cd)
        # Truncation headers are present whenever the provider advertises total>0.
        x_keys = [k for k in hdrs if k.lower().startswith('x-')]
        check('truncation headers present on export', any(
            'x-export-truncated' in k.lower() for k in x_keys), 'headers=%r' % x_keys)

    # 4. Stats pages (authenticated read-only).
    code, hdrs, body = http_call('GET', base + '/api/voice/extension-stats?date_from=2026-12-14&date_to=2026-12-14', cookie_jar=cj)
    check('extension-stats reachable (no 500)', code in (200, 400), 'code=%s' % code)
    code, hdrs, body = http_call('GET', base + '/api/voice/extension-summary?date_from=2026-12-14&date_to=2026-12-14', cookie_jar=cj)
    check('extension-summary reachable (no 500)', code in (200, 400), 'code=%s' % code)

    # 5. SPA shell page (login-gated).
    code, hdrs, body = http_call('GET', base + '/panel', cookie_jar=cj)
    check('SPA /panel serves 200', code == 200, 'code=%s' % code)
    code, hdrs, body = http_call('GET', base + '/home')
    check('landing /home serves 200', code == 200, 'code=%s' % code)

    # 6. Auth-gated voice endpoints (same session cookie jar in one process).
    for name, url in [
        ('voice records (own scope)', base + '/api/voice/records?scope=own&page=1&per_page=5'),
        ('voice statistics', base + '/api/voice/statistics'),
        ('my send quota', base + '/api/my/send-quota'),
    ]:
        code, hdrs, body = http_call('GET', url, cookie_jar=cj)
        check('%s authorized (not 401)' % name, code != 401, 'code=%s body=%s' % (code, body[:120]))

    print('\n=> %d passed, %d failed' % (len(PASSED), len(FAILED)))
    if FAILED:
        print('FAILED: %s' % ', '.join(FAILED))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())