"""Exercise the real endpoints and queue, replacing only SMTP transport."""
from unittest.mock import patch
import test_access_policy as base


class EmailPause(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET session_token='test' WHERE role='admin'")
            uid = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            for n in (1, 2):
                db.execute("INSERT INTO contacts(name,phone,email,created_by) VALUES(?,?,?,?)",
                           ('Test', str(n), f't{n}@example.com', uid))
            db.execute("UPDATE contacts SET app_name='Demo' WHERE created_by=?", (uid,))
            db.execute("""INSERT INTO email_app_senders(app_name,from_email,from_name)
                          VALUES ('Demo','test@example.com','Original')""")
            ids = [r['id'] for r in db.execute('SELECT id FROM contacts WHERE created_by=?', (uid,)).fetchall()]
            db.commit()
        client = a.app.test_client()
        with client.session_transaction() as sess:
            sess.update(user_id=uid, session_token='test')
        url = '/api/config/email'
        cfg = dict(host='smtp.invalid', username='test', password='secret', from_email='test@example.com')
        payload = dict(subject='test', body='test', contact_ids=ids)
        def save(**changes):
            result = client.post(url, json={**cfg, **changes})
            self.assertEqual(result.status_code, 200, result.json)

        save(is_active=True, unit_price=0.0001)
        cfg['password'] = ''
        res = client.post('/api/email/send', json=payload)
        self.assertEqual(res.status_code, 200, res.json)
        self.assertFalse(res.json['simulated'])
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE email_app_senders SET from_name='Changed'")
            db.commit()
        save(is_active=False)
        save()
        state = client.get(url).json
        self.assertIs(state['is_active'], False)
        self.assertFalse(state['configured'])
        self.assertTrue(client.get('/api/email/statistics').json['paused'])
        self.assertEqual(client.get(url + '/pricing').json['unit_price'], 0.0001)
        with patch('smtplib.SMTP') as smtp, patch.object(a, 'EMAIL_WORKERS', 1):
            self.assertEqual(client.post(url + '/test', json={}).status_code, 503)
            self.assertEqual(client.post('/api/email/send', json=payload).status_code, 503)
            with a.app.app_context():
                self.assertEqual(a._process_email_queue_once(), 0)
            smtp.assert_not_called()
            save(is_active=True)

            def pause_after_first(msg):
                self.assertIn('Original',str(msg['From']))
                save(is_active=False)
            smtp.return_value.send_message.side_effect = pause_after_first
            with a.app.app_context():
                self.assertEqual(a._process_email_queue_once(), 1)
                rows = a.get_db().execute("SELECT status,attempts FROM email_records ORDER BY id").fetchall()
                self.assertEqual([(r['status'], r['attempts']) for r in rows], [('sent', 1), ('pending', 0)])
            save(is_active=True)
            smtp.return_value.send_message.side_effect = None
            with a.app.app_context():
                self.assertEqual(a._process_email_queue_once(), 1)
                self.assertEqual(a._process_email_queue_once(), 0)
            self.assertEqual(smtp.return_value.send_message.call_count, 2)

        # With the worker and a simultaneous application request holding
        # separate connections, a delivery thread must still see revocation.
        with a.app.app_context():
            if a.get_db().db_type == 'postgres':
                from concurrent.futures import ThreadPoolExecutor
                transport = a._PersistentSmtp(a.get_email_config())
                with a.app.app_context(), ThreadPoolExecutor(1) as pool:
                    a.get_db()
                    self.assertTrue(pool.submit(transport._still_active).result(timeout=5))
                    save(is_active=False)
                    self.assertFalse(pool.submit(transport._still_active).result(timeout=5))
