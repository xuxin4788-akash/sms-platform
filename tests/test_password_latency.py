"""Opt-in end-to-end latency gate. Use a dedicated disposable PostgreSQL database."""
import os
from time import perf_counter
import unittest
from unittest.mock import patch

import test_access_policy as base


@unittest.skipUnless(os.getenv('CHECK_PASSWORD_LATENCY') == '1', 'requires isolated performance runner')
class BatchLatency(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            db.execute("""INSERT INTO users(username,password_hash,role,country,session_token)
                          VALUES ('leader','x','team_admin','mx','session')""")
            uid = db.execute("SELECT id FROM users WHERE username='leader'").fetchone()['id']
            db.commit()
        client = a.app.test_client()
        with client.session_transaction() as sess:
            sess.update(user_id=uid, session_token='session')

        original_lock = a._lock_batch
        timings = {}

        def issue(path, body):
            locks = []

            def record(*args):
                locks.append(perf_counter())
                return original_lock(*args)

            with patch.object(a, '_lock_batch', record):
                start = perf_counter()
                response = client.post('/api/users/' + path, json=body)
                end = perf_counter()
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json['xlsx'])
            self.assertEqual(len(locks), 1)
            # Includes the lock wait, commit, and response construction.
            timings[path] = end - start, end - locks[0]
            print('%s total %.3fs, lock request through response %.3fs' % (path, *timings[path]))
            return response.json

        created = issue('bulk', dict(users=[dict(username='t%03d' % i) for i in range(500)]))
        self.assertEqual(created['created_count'], 500)
        ids = [row['id'] for row in created['created']]
        ticket = client.post('/api/users/bulk-password', json=dict(ids=ids, preview=True)).json['confirmation']
        result = issue('bulk-password', dict(ids=ids, confirmation=ticket))
        self.assertEqual(result['updated_count'], 500)
        for path, (total, locked) in timings.items():
            with self.subTest(path=path):
                self.assertLess(locked, 1)
                self.assertLess(total, 15)
