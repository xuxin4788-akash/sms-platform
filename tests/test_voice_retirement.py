"""Regression checks for Infinity-only installations and archived charges."""
import unittest

import voice_test_util as V


class RetirementTests(unittest.TestCase):
    def setUp(self):
        self.a = V.setup_db()
        self.addCleanup(V.teardown_db)
        ctx = self.a.app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.db = self.a.get_db()
        self.client = self.a.app.test_client()
        response = self.client.post('/api/auth/login', json={'username': 'admin', 'password': 'admin123'})
        self.assertEqual(response.status_code, 200)

    def test_fresh_install(self):
        for table in ('webphone_records', 'webphone_daily_stats', 'webphone_billing_prices',
                      'sip_trunks', 'sip_client_trunks', 'sip_settings'):
            self.assertFalse(self.a.table_columns(table), table)
        self.assertNotIn('webphone_ext', self.a.table_columns('users'))
        routes = {rule.rule for rule in self.a.app.url_map.iter_rules()}
        self.assertFalse(any('webphone' in rule or 'trunks' in rule for rule in routes))
        self.assertTrue({'/api/voice/call', '/api/voice/cdr', '/api/voice/cdr/status',
                         '/api/voice/recording', '/api/voice/cdr-recording'} <= routes)
        self.assertEqual(self.client.get('/static/phone/index.html').status_code, 404)
        self.db.execute("INSERT INTO extensions(extnumber,country) VALUES ('9001','mx')")
        self.db.commit()
        new = self.client.post('/api/users', json={'username': 'alpha', 'role': 'team_admin',
                                                   'country': 'mx', 'assign_extension': True})
        self.assertEqual(new.status_code, 201, new.json)
        row = self.db.execute("SELECT id,extnumber FROM users WHERE username='alpha'").fetchone()
        self.assertEqual(row['extnumber'], '9001')
        for active in (0, 1):
            res = self.client.put('/api/users/%s' % row['id'], json={'is_active': active})
            self.assertEqual(res.status_code, 200, res.json)
        bulk = self.client.post('/api/users/bulk', json={'users': [{'username': 'beta'}], 'country': 'mx'})
        self.assertEqual(bulk.json['created_count'], 1, bulk.json)
        for path in ('users', 'extensions', 'role-permissions', 'admin/work-quality',
                     'admin/settlement', 'email/records', 'contacts', 'voice/statistics'):
            self.assertEqual(self.client.get('/api/' + path).status_code, 200, path)

    def test_upgrade(self):
        self.db.execute("ALTER TABLE users ADD COLUMN webphone_ext TEXT")
        self.db.execute("UPDATE users SET webphone_ext='1001', extnumber='9001', country='mx'")
        self.db.execute("CREATE TABLE webphone_records(created_by, created_at, outcome, duration, cost, record_file)")
        self.db.execute("CREATE TABLE webphone_billing_prices(id, country, unit_price, is_active)")
        self.db.execute("INSERT INTO webphone_billing_prices VALUES(1,'MX',1.25,1)")
        self.db.execute("""INSERT INTO webphone_records
            SELECT id,'2026-12-15 03:59:59','answered',61,0,'old.wav' FROM users WHERE username='admin'""")
        self.db.commit()
        self.a.init_db()
        user = self.client.get('/api/auth/me').json['user']
        self.assertEqual(user['extnumber'], '9001')
        self.assertNotIn('webphone_ext', user)
        self.assertIn('email-config', user['permissions'])
        self.assertEqual(self.db.execute("SELECT webphone_ext FROM users").fetchone()[0], '1001')
        self.assertEqual(self.db.execute("SELECT record_file FROM webphone_records").fetchone()[0], 'old.wav')
        for day, cost in [('2026-12-14', 2.50), ('2026-12-15', 0)]:
            response = self.client.get('/api/admin/settlement', query_string={'date_from': day, 'date_to': day})
            self.assertEqual(response.json['summary']['legacy_cost'], cost)
            self.assertEqual(response.json['summary']['total_cost'], cost)


if __name__ == '__main__':
    unittest.main()
