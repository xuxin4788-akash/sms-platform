"""Run on an isolated PG16 TEST_POSTGRES_URL with PYTHONPATH=.:tests.
BENCH_ROLE=team_member selects 100 seats. Use the same file in both checkouts. Compare response digests as well as timings.
"""
import hashlib
import json
import math
import os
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
            role = os.getenv('BENCH_ROLE','admin')
            self.assertIn(role, ('admin','team_member'))
            if role == 'team_member':
                db.execute("""INSERT INTO users(username,password_hash,role,country)
                    SELECT 'seat'||i,'unused','team_member','mx' FROM generate_series(1,100) i""")
                uid = db.execute("SELECT id FROM users WHERE username='seat1'").fetchone()['id']
            print('role', role, 'pool max', os.getenv('PG_POOL_MAX','4'), flush=True)
            # Fixed timestamps make full response comparisons reproducible.
            for table, columns, values, count in (
                ('contacts', 'name,phone,email', "n::text,k,e", 2000),
                ('sms_records', 'phone,content', "k,'x'", 60000),
                ('voice_records', 'phone,script', "k,'x'", 20000),
                ('email_records', 'recipient_email,subject,body', "e,'x','x'", 100000),
            ):
                owner = '?' if role == 'admin' or table == 'contacts' else '? + ((n-1)/30 + (n-1)/3000)%100'
                db.execute(f"""INSERT INTO {table}(created_by,created_at,{columns})
                    SELECT {owner},CURRENT_DATE,{values} FROM (
                      SELECT n,'+52-555-'||(1000000+n%3000)::text k,
                             n%3000||'@example.test' e FROM generate_series(1,{count}) n
                    ) src""", (uid,))
                db.execute('ANALYZE '+table)
            db.commit()

        def fetch(path):
            with a.app.test_request_context('/api/contacts'+path):
                session.update(user_id=uid, role=role)
                g.user = dict(id=uid, role=role)
                result = a.app.view_functions['list_contacts'].__wrapped__().get_json()
                self.assertEqual(len(result['contacts']),20)
                return hashlib.sha256(json.dumps(result,sort_keys=True).encode()).hexdigest()

        paths = ('?page=2',) if role == 'team_member' else ('?page=2', '?sort=newest', '?sms_min=1&calls_min=1')
        for path in paths:
            expected = fetch(path)
            print(path, expected, flush=True)
            concurrency = [1,20] if role == 'team_member' else [1,10,20]
            for n in (concurrency if path == '?page=2' else [1]):
                barrier = threading.Barrier(n,timeout=60)
                def request(_):
                    barrier.wait()
                    start = time.perf_counter()
                    self.assertEqual(fetch(path), expected)
                    return time.perf_counter()-start
                with ThreadPoolExecutor(n) as pool:
                    times = sorted(pool.map(request,range(n*(5 if n==1 else 2))))
                print(n, len(times), 'median/p95 ms',
                      round(statistics.median(times)*1000,2),
                      round(times[math.ceil(.95*len(times))-1]*1000,2), flush=True)


if __name__ == '__main__':
    unittest.main(defaultTest='Benchmark.test_postgres')
