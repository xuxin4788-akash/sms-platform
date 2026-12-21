"""Run on an isolated PG16 TEST_POSTGRES_URL with PYTHONPATH=.:tests.
Use the same file in both checkouts. Compare response digests as well as timings.
"""
import hashlib
import json
import math
import statistics
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from flask import g, session
import test_access_policy as base


class Benchmark(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            uid = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            # Fixed timestamps make full response comparisons reproducible.
            for table, columns, values, count in (
                ('contacts', 'name,phone,email', "n::text,k,e", 2000),
                ('sms_records', 'phone,content', "k,'x'", 60000),
                ('voice_records', 'phone,script', "k,'x'", 20000),
                ('email_records', 'recipient_email,subject,body', "e,'x','x'", 100000),
            ):
                db.execute(f"""INSERT INTO {table}(created_by,created_at,{columns})
                    SELECT ?,CURRENT_DATE,{values} FROM (
                      SELECT n,'+52-555-'||(1000000+n%3000)::text k,
                             n%3000||'@example.test' e FROM generate_series(1,{count}) n
                    ) src""", (uid,))
                db.execute('ANALYZE '+table)
            db.commit()

        def fetch(path):
            with a.app.test_request_context('/api/contacts'+path):
                session.update(user_id=uid, role='admin')
                g.user = dict(id=uid, role='admin')
                result = a.app.view_functions['list_contacts'].__wrapped__().get_json()
                self.assertEqual(len(result['contacts']),20)
                return hashlib.sha256(json.dumps(result,sort_keys=True).encode()).hexdigest()

        for path in ('?page=2', '?sort=newest', '?sms_min=1&calls_min=1'):
            expected = fetch(path)
            print(path, expected, flush=True)
            for n in ([1,10,20] if path == '?page=2' else [1]):
                barrier = threading.Barrier(n,timeout=60)
                def request(_):
                    barrier.wait()
                    start = time.perf_counter()
                    self.assertEqual(fetch(path), expected)
                    return time.perf_counter()-start
                with ThreadPoolExecutor(n) as pool:
                    times = sorted(pool.map(request,range(n*(5 if n==1 else 2))))
                print(n, len(times), 'median/p95 ms',
                      round(statistics.median(times)*1000),
                      round(times[math.ceil(.95*len(times))-1]*1000), flush=True)


if __name__ == '__main__':
    unittest.main(defaultTest='Benchmark.test_postgres')
