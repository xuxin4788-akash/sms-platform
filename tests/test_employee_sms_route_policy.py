import json
from unittest.mock import patch

import test_access_policy as base


class EmployeeSmsRoute(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()

            def add(name, role, team=None):
                db.execute("""INSERT INTO users(username,password_hash,role,team_creator_id,country,session_token)
                              VALUES (?,'unused',?,?,'mx','test')""", (name, role, team))
                return db.execute('SELECT id FROM users WHERE username=?', (name,)).fetchone()['id']

            db.execute("UPDATE users SET session_token='root' WHERE role='admin'")
            root_id = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            team = add('leader', 'team_admin')
            uid = add('member', 'team_member', team)
            db.execute("DELETE FROM sms_api_configs")
            for country, name in [('PE', 'Peru'), ('', 'Mexico')]:
                db.execute("""INSERT INTO sms_api_configs(country,name,domain,spid,api_pwd,is_active,sms_format)
                              VALUES (?,?,'test.invalid','test','test',TRUE,'00')""", (country, name))
            ids = {r['name']: r['id'] for r in db.execute('SELECT id,name FROM sms_api_configs').fetchall()}
            parent = dict(sms_countries=['mx', 'pe'], sms_cap_mx=500, sms_cap_pe=100)
            own = dict(channel_id=ids['Peru'], sms_country='mx', agent_country='mx')
            for who, data in [(team, parent), (uid, own)]:
                db.execute('INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)',
                           (who, team, json.dumps(data)))
            db.commit()
            item = a.business_policy.staff_routes(a, db)[0]
            self.assertEqual((item['sms_country'], item['voice_country'], item['country_cap']), ('pe', 'mx', 100))
            self.assertEqual(a.sms_numbers.wire('+51912345678', a.get_team_sms_config(uid)), '0051912345678')

        client = a.app.test_client()
        with client.session_transaction() as session:
            session.update(user_id=uid, session_token='test')

        def preview(phone, cc='pe'):
            return client.post('/api/sms/send', json=dict(phones=[phone], content='Hola',
                                                         expected_country=cc, preview=True))

        with patch('requests.sessions.Session.request', side_effect=AssertionError('network forbidden')):
            profile = client.get('/api/auth/me').json['user']
            self.assertEqual((profile['country'], profile['sms_country'], profile['team_country_code']),
                             ('mx', 'pe', '+51'))
            for raw in ['912345678', '+51912345678', '0051912345678']:
                result = preview(raw).json
                self.assertTrue(result['ready'], result)
                self.assertEqual((result['rows'][0]['number'], result['remaining']), ('+51912345678', 100))
            self.assertEqual(preview('+525512345678').json['rows'][0]['error'], 'country')
            self.assertEqual(preview('912345678', 'mx').status_code, 409)

            root = a.app.test_client()
            with root.session_transaction() as session:
                session.update(user_id=root_id, session_token='root')
            path = f'/api/users/{uid}/policy'
            previous = root.get(path).json['previous']
            saved = root.put(path, json=dict(previous=previous, changes=dict(channel_id=ids['Peru'])))
            self.assertEqual(saved.status_code, 200, saved.json)
            self.assertEqual(root.get(path).json['previous']['config']['sms_country'], 'pe')

            with a.app.app_context():
                db = a.get_db()
                db.execute("UPDATE sms_api_configs SET is_active=0 WHERE country='PE'")
                self.assertIsNone(a.get_team_sms_config(uid))
                db.execute("UPDATE sms_api_configs SET is_active=1 WHERE country='PE'")
                db.execute("UPDATE business_access SET settings=? WHERE uid=?",
                           (json.dumps(dict(parent, sms_countries=['mx'])), team))
                self.assertIsNone(a.get_team_sms_config(uid))
                db.execute("DELETE FROM sms_api_configs WHERE country='PE'")
                self.assertIsNone(a.get_team_sms_config(uid))
                db.execute("UPDATE business_access SET settings=? WHERE uid=?",
                           (json.dumps(dict(channel_id=ids['Mexico'], sms_country='pe')), uid))
                db.commit()
            self.assertEqual(preview('+525512345678', 'mx').json['remaining'], 500)
            self.assertEqual(preview('+51912345678', 'mx').json['rows'][0]['error'], 'country')
