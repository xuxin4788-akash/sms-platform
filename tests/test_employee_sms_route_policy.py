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
            self.assertEqual((item['sms_country'], item['voice_country'], item['country_cap']), ('pe', '', 100))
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


class NoTeamFallback(base.PolicyTest):
    def check_policy(self, a):
        from datetime import datetime
        from pathlib import Path
        import infinity_archive
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET session_token='root' WHERE role='admin'")
            admin = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            db.execute("INSERT INTO users(username,password_hash,role,country,session_token) VALUES('leader','x','team_admin','mx','test')")
            team = db.execute("SELECT id FROM users WHERE username='leader'").fetchone()['id']
            db.execute("INSERT INTO users(username,password_hash,role,country,team_creator_id,session_token) VALUES('worker','x','team_member','mx',?,'test')",(team,))
            uid = db.execute("SELECT id FROM users WHERE username='worker'").fetchone()['id']
            parent = dict(sms_countries=['mx','pe'], voice_countries=['mx','ar'],
                          sms_cap_mx=500, sms_cap_pe=100, sms_cap=220)
            db.execute("INSERT INTO business_access(uid, team_id, settings) VALUES (?,?,?)",(team,team,json.dumps(parent)))
            db.execute("DELETE FROM sms_api_configs")
            for cc in ['mx','pe']:
                db.execute("""INSERT INTO sms_api_configs(country,name,domain,spid,api_pwd,is_active)
                    VALUES (?,?,'test.invalid','fake','fake',TRUE)""",(cc,cc))
            pe = db.execute("SELECT id FROM sms_api_configs WHERE country='pe'").fetchone()['id']
            db.execute("INSERT INTO email_config(is_active) VALUES(FALSE)")
            db.commit()
            if db.db_type == 'postgres':
                import psycopg2
                guard = (Path(__file__).resolve().parents[1]/'deploy/check-bound-routes.sql').read_text()
                with db.conn.cursor() as cur, self.assertRaisesRegex(psycopg2.errors.RaiseException,'Review 1 employees'):
                    cur.execute(guard)
                db.rollback()

        def client(who):
            c = a.app.test_client()
            with c.session_transaction() as sess:
                sess.update(user_id=who,session_token='root' if who == admin else 'test')
            return c

        worker, root, manager = map(client,[uid,admin,team])
        def policy(who, **changes):
            path = f'/api/users/{who}/policy'
            previous = root.get(path).json['previous']
            return root.put(path,json=dict(previous=previous,changes=changes))

        with patch('requests.sessions.Session.request', side_effect=AssertionError('network forbidden')), \
             patch.object(a,'sms_api_send_single') as send, patch.object(a,'voice_place_call') as call:
            for preview in (False,True):
                res = worker.post('/api/sms/send',json=dict(phones=['5512345678'],content='Hola',preview=preview))
                self.assertEqual(res.status_code,403)
            self.assertEqual(worker.get('/api/my/send-quota').json['sms']['remaining'],0)
            self.assertEqual(worker.post('/api/voice/call',json=dict(phones=['5512345678'])).status_code,403)
            send.assert_not_called()
            call.assert_not_called()
            self.assertEqual(policy(team,manager_channel_id=pe).status_code,200)
            self.assertEqual(manager.get('/api/auth/me').json['user']['sms_country'],'pe')
            self.assertEqual(worker.get('/api/auth/me').json['user']['sms_country'],'')
            self.assertEqual(policy(uid,channel_id=pe).status_code,200)
            with a.app.app_context():
                db = a.get_db()
                if db.db_type == 'postgres':
                    with db.conn.cursor() as cur:
                        cur.execute(guard)
                db.execute("UPDATE users SET extnumber='991' WHERE id=?",(uid,))
                db.execute("INSERT INTO extensions(extnumber,country,assigned_to) VALUES ('991','ar',?)",(uid,))
                db.commit()
                before = a.get_sms_unit_price_for(uid,db)
                self.assertEqual(infinity_archive.binding_lookup(db,datetime(2000,1,1),datetime(2099,1,1))('ar','991',datetime(2098,1,1))[1],uid)
            from io import BytesIO
            from openpyxl import load_workbook
            export = root.get('/api/users/export')
            book = load_workbook(BytesIO(export.data),read_only=True)
            self.assertEqual(next(row[7] for row in book.active.values if row[1]=='worker'), 'pe (PE)')
            book.close()
            for cc in ['pe','ar']:
                changed = root.put('/api/users/'+str(team),json=dict(country=cc))
                self.assertEqual(changed.status_code,200,changed.json)
                profile = worker.get('/api/auth/me').json['user']
                self.assertEqual((profile['country'],profile['sms_country'],profile['voice_country']),('mx','pe','ar'))
                self.assertEqual(worker.get('/api/my/send-quota').json['sms']['remaining'],100)
                with a.app.app_context():
                    self.assertEqual(a.get_sms_unit_price_for(uid,a.get_db()),before)
            with a.app.app_context():
                db = a.get_db()
                db.execute("UPDATE extensions SET assigned_to=NULL WHERE assigned_to=?",(uid,))
                db.commit()
            self.assertEqual(worker.get('/api/auth/me').json['user']['voice_country'],'')
            self.assertEqual(worker.post('/api/voice/call',json=dict(phones=['5512345678'])).status_code,403)
            self.assertEqual(worker.get('/api/my/send-quota').json['sms']['remaining'],100)
