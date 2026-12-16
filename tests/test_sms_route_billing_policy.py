"""Price at reservation, check actual Flask paths with no provider traffic."""
from unittest.mock import patch

import test_access_policy as base


class RouteBilling(base.PolicyTest):
    def check_policy(self, a):
        with patch('requests.sessions.Session.request', side_effect=AssertionError('no network')):
            self.exercise(a)

    def exercise(self, a):
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET session_token='test' WHERE role='admin'")
            admin = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            def add(name, role, team=None):
                db.execute("""INSERT INTO users(username,password_hash,role,country,team_creator_id,session_token)
                            VALUES (?,'unused',?,'mx',?,'test')""", (name,role,team))
                return db.execute('SELECT id FROM users WHERE username=?',(name,)).fetchone()['id']
            team = add('manager','team_admin')
            uid = add('test-mx','team_member',team)
            db.execute("DELETE FROM sms_api_configs")
            db.execute("""INSERT INTO sms_api_configs(name,country,domain,spid,api_pwd,is_active,unit_price)
                          VALUES ('Peru','PE','test.invalid','test','test',TRUE,0.01)""")
            pe = db.execute('SELECT id FROM sms_api_configs').fetchone()['id']
            db.execute("DELETE FROM sms_billing_prices")
            db.execute("INSERT INTO sms_billing_prices(country,unit_price) VALUES ('MX',0.004)")
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES(?,?,?)",
                       (team,team,'{"sms_countries":["pe"],"sms_cap_pe":100,"settlement":true}'))
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES(?,?,?)",
                       (uid,team,'{"channel_id":%d}' % pe))
            db.execute("""INSERT INTO sms_records(created_by,phone,content,status,billed_segments,api_config_id)
                          VALUES (?,'+51912345678','old','sent',2,?)""",(uid,pe))
            db.commit()

        def login(who):
            client = a.app.test_client()
            with client.session_transaction() as s:
                s.update(user_id=who,session_token='test')
            return client
        root, member, leader = map(login,(admin,uid,team))
        path = '/api/sms/send'
        payload = dict(phones=['+51912345678'],content='Hola',client_ref='pe-retry')
        with patch.object(a,'sms_api_send_single') as send:
            preview = root.post(path,json=dict(payload,preview=True)).json
            self.assertEqual(preview['estimated_cost'],0.01)
            self.assertNotIn('estimated_cost',member.post(path,json=dict(payload,preview=True)).json)
            send.return_value = dict(code=104,msg='bad signature')
            self.assertEqual(member.post(path,json=payload).status_code,200)
            with a.app.app_context():
                db = a.get_db()
                self.assertEqual(a.count_today_sms(db,uid),1)
                self.assertTrue(a.sms_audit.blocked(db,pe))
                self.assertFalse(a.sms_audit.blocked(db,pe+1))
                self.assertEqual(member.post(path,json=payload).status_code,503)
                db.execute("UPDATE sms_channel_guard SET blocked_until='2000-01-01'")
                db.execute("INSERT INTO sms_billing_prices(country,unit_price) VALUES('PE',0.02)")
                db.commit()
            self.assertEqual(root.post(path,json=dict(payload,review=preview['review'])).status_code,409)
            send.return_value = dict(code=0,data={'msgid':'accepted'})
            self.assertEqual(member.post(path,json=payload).status_code,200)
            self.assertTrue(member.post(path,json=payload).json['idempotent'])
            self.assertEqual(send.call_count,2)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE sms_billing_prices SET unit_price=0.03 WHERE country='PE'")
            db.commit()
            rows = db.execute("""SELECT billing_country,billing_micros,billed_segments FROM sms_billed_attempts
                               WHERE created_by=? ORDER BY id,retry_index DESC""",(uid,)).fetchall()
            self.assertEqual([(r['billing_country'],r['billing_micros'],r['billed_segments']) for r in rows],
                             [(None,None,2),('pe',10000,0),('pe',20000,1)])
            self.assertEqual(a.sms_cost_for_scope('created_by=?',[uid],db),0.03)
            self.assertNotIn('billing_micros',dict(db.execute('SELECT * FROM sms_attempts LIMIT 1').fetchone()))
        stats = root.get('/api/admin/unified-stats?refresh=1&user_id='+str(uid)).json
        self.assertEqual(stats['my_account']['total_cost'],0.03)
        self.assertEqual(stats['my_account']['unit_price'],0.009333)
        self.assertEqual(stats['my_account']['failed_cost'],0.0)
        self.assertEqual(leader.get('/api/admin/unified-stats?refresh=1').json['my_team']['total_cost'],0.03)
        for client,url in [(leader,'/api/team/settlement'),(root,'/api/admin/settlement')]:
            self.assertEqual(client.get(url).json['summary']['sms_cost'],0.03)
        import io
        import openpyxl
        sheet = openpyxl.load_workbook(io.BytesIO(root.get('/api/admin/export-teams').data)).active
        line = next(r for r in sheet.values if r[1]=='manager')
        self.assertEqual((line[4],line[7],line[10],line[11],line[12]),(3,0.03,0.03,0.0,0.009333))
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE sms_api_configs SET country='',name='Mexico'")
            db.execute("UPDATE business_access SET settings=? WHERE uid=?",('{"sms_countries":["mx"]}',team))
            db.commit()
        with patch.object(a,'sms_api_send_single',return_value=dict(code=0,data={'msgid':'mx'})):
            self.assertEqual(member.post(path,json=dict(phones=['5512345678'],content='Hola')).status_code,200)
        with a.app.app_context():
            db = a.get_db()
            new = db.execute('SELECT billing_micros,billing_parts FROM sms_records ORDER BY id DESC LIMIT 1').fetchone()
            self.assertEqual((new['billing_micros'],new['billing_parts']),(4000,1))
