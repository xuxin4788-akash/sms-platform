"""Exercise actual request classification, receipt latency and multi-chunk guards."""
from unittest.mock import patch
import requests
import test_access_policy as base


class ChargePolicy(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET session_token='test' WHERE role='admin'")
            uid = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            db.execute("DELETE FROM sms_api_configs")
            db.execute("""INSERT INTO sms_api_configs(name,country,domain,spid,api_pwd,is_active,unit_price)
                          VALUES ('Mexico','mx','test.invalid','test','test',TRUE,0.004)""")
            route = db.execute("SELECT id FROM sms_api_configs").fetchone()['id']
            db.execute("""INSERT INTO sms_records(created_by,phone,content,status,api_code,billed_segments)
                        VALUES (?,'123','old','failed',104,2)""",(uid,))
            db.commit()
        client = a.app.test_client()
        with client.session_transaction() as session:
            session.update(user_id=uid, session_token='test')

        def post(ref, n=1):
            return client.post('/api/sms/send',json=dict(client_ref=ref,content='Hola',
                phones=[f'+5255{i:08d}' for i in range(n)]))

        def verify(used, parts):
            with a.app.app_context():
                db = a.get_db()
                self.assertEqual(a.count_today_sms(db,uid),used)
                for view in ('sms_attempts','sms_billed_attempts'):
                    row = db.execute(f"""SELECT SUM(billed_segments) AS parts,SUM(quota_used) AS used
                                      FROM {view} WHERE created_by=?""",(uid,)).fetchone()
                    self.assertEqual((row['parts'],row['used']),(parts,used))
            self.assertEqual(client.get('/api/admin/settlement').json['summary']['sms_segments'],parts)

        def expire():
            with a.app.app_context():
                db = a.get_db()
                db.execute("UPDATE sms_channel_guard SET blocked_until='2000-01-01'")
                db.commit()

        with patch('requests.sessions.Session.request') as http:
            verify(1,2)
            http.side_effect = requests.exceptions.ConnectTimeout()
            self.assertEqual(post('connect').status_code,200)
            self.assertEqual(post('guard').status_code,503)
            verify(1,2)
            expire()
            http.side_effect = requests.exceptions.ReadTimeout()
            self.assertEqual(post('timeout',2).status_code,200)
            self.assertTrue(post('timeout',2).json['idempotent'])
            self.assertEqual(http.call_count,2)
            verify(3,4)
            http.side_effect = None
            http.return_value.status_code = 200
            http.return_value.json.return_value = {'code':104}
            result = post('large',201)
            self.assertEqual(result.status_code,200)
            self.assertEqual(len(result.json['records']),201)
            self.assertEqual(http.call_count,3)
            verify(3,4)
            expire()
            http.return_value.json.return_value = {'code':107}
            self.assertEqual(post('deny').status_code,200)
            verify(4,5)
            http.return_value.json.return_value = {'code':0,'data':{'msgid':'late'}}
            self.assertEqual(post('deny').status_code,200)
            verify(5,6)
            with a.app.app_context():
                db = a.get_db()
                rid = db.execute("SELECT id FROM sms_records WHERE msgid='late'").fetchone()['id']
                for state,n in [(0,1),(2,1),(2,0),(1,0)]:
                    updates = a.apply_delivery_reports(db,[dict(msgid='late',state=state)],route,{'late':rid})
                    self.assertEqual(len(updates),n)
                db.commit()
            self.assertTrue(post('deny').json['idempotent'])
            verify(5,6)
            self.assertEqual(http.call_count,5)
            http.return_value.status_code = 503
            self.assertEqual(post('http').status_code,200)
            verify(5,6)
            expire()
            from urllib3.exceptions import ReadTimeoutError
            http.side_effect = requests.exceptions.ConnectionError(ReadTimeoutError(None,'','late'))
            self.assertEqual(post('late-body').status_code,200)
            verify(6,7)
            http.side_effect = None
            http.return_value.status_code = 200
            http.return_value.json.return_value = dict(code=0,data=[
                dict(das='00525500000000',state=106),
                dict(das='00525500000001',state=105),
                dict(das='00525500000002',state=0,msgid='ok')])
            self.assertEqual(post('mixed',3).status_code,200)
            verify(8,9)
            http.return_value.json.return_value = dict(code=106)
            self.assertEqual(post('config').status_code,200)
            verify(8,9)
            for code in (101,102,103,104,105,106,109,110,120):
                self.assertFalse(a.sms_audit.chargeable('failed',code,'request'))
            for code in (106,107,108,111,130):
                self.assertTrue(a.sms_audit.chargeable('failed',code,'item'))
