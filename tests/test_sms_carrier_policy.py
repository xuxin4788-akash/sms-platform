"""No external calls. Exercise the production Flask paths on isolated schemas."""
import unittest
from unittest.mock import patch
import test_access_policy as base
import sms_audit


class CarrierPolicy(base.PolicyTest):
    def check_policy(self,a):
        with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')):
            self.exercise(a)

    def exercise(self,a):
        with a.app.app_context():
            db=a.get_db()
            db.execute("UPDATE users SET session_token='test' WHERE role='admin'")
            admin=db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']

            def user(name,role,team=None):
                db.execute("""INSERT INTO users(username,password_hash,role,country,team_creator_id,session_token)
                           VALUES (?,'unused',?,'mx',?,'test')""",(name,role,team))
                return db.execute("SELECT id FROM users WHERE username=?",(name,)).fetchone()['id']

            team=user('leader','team_admin')
            uid=user('member','team_member',team)
            outsider=user('elsewhere','team_member',user('other','team_admin'))
            agent=user('agent','data_agent',team)
            db.execute("DELETE FROM sms_api_configs")
            db.commit()

        def client(uid):
            c=a.app.test_client()
            with c.session_transaction() as s:
                s.update(user_id=uid,session_token='test')
            return c

        root,member,leader,observer=map(client,[admin,uid,team,agent])
        sender='/api/sms/send'
        report='/api/config/sms/reconciliation'
        query='/api/sms/query-status'
        sms=dict(phones=['5512345678'],content='test')
        self.assertEqual(root.post(sender,json=sms).status_code,503)
        for c in [member,leader,observer]:
            self.assertEqual(c.get(report).status_code,403)
        with a.app.app_context():
            db=a.get_db()
            self.assertEqual(db.execute('SELECT count(*) AS n FROM sms_records').fetchone()['n'],0)
            # Default is CO. Team route must use MX instead.
            for cc in ['co','mx']:
                db.execute("""INSERT INTO sms_api_configs(name,country,domain,spid,api_pwd,is_active)
                              VALUES (?,?,'test.invalid',?,'pass',TRUE)""",(cc,cc,cc))
            co,mx=[r['id'] for r in db.execute('SELECT id FROM sms_api_configs ORDER BY id').fetchall()]
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES(?,?,?)", (team,team,'{"sms_countries":["mx"]}'))
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES(?,?,?)",
                       (uid,team,'{"channel_id":%d}' % mx))
            db.execute("""INSERT INTO sms_billing_prices(country,unit_price) VALUES ('MX',0.004)
                          ON CONFLICT(country) DO UPDATE SET unit_price=excluded.unit_price""")
            db.execute("""INSERT INTO sms_records(phone,created_by,content,status,api_code,api_config_id,request_id,billed_segments)
                          VALUES ('+525512345678',?,'test','failed',105,?,'legacy',1)""",(uid,mx))
            db.commit()
        with patch.object(a,'sms_api_check_charset',return_value=dict(code=0,data={'parts':3})) as check:
            reply=member.post('/api/sms/check-charset',json={'content':'días'})
            self.assertEqual(reply.json['carrier_parts'],3)
            self.assertEqual(check.call_args.args[1]['id'],mx)
            self.assertEqual(check.call_args.args[0],'dias')
        with patch.object(a.http_requests,'get') as http:
            from email.utils import formatdate
            http.return_value.headers={'Date':formatdate(a.time.time()+30,usegmt=True)}
            http.return_value.json.return_value=dict(code=0,data={'charset':'GSM7','single':160})
            tested=root.post('/api/config/sms/test',json={'config_id':mx})
            self.assertGreater(tested.json['clock_delta'],10)
        with patch.object(a,'sms_api_send_single') as single, patch.object(a,'sms_api_send_batch') as batch:
            empty=dict(sms,content='{nombre}')
            self.assertEqual(member.post(sender,json=dict(empty,preview=True)).json['rows'][0]['error'],'empty')
            self.assertEqual(member.post(sender,json=empty).status_code,400)
            single.assert_not_called()
            single.return_value=dict(code=0,data=dict(msgid='legacy',parts=9))
            self.assertEqual(member.post(sender,json=dict(sms,client_ref='legacy')).status_code,200)
            self.assertEqual(root.get(report).json['rows'],[])
            retry=dict(sms,client_ref='new')
            single.return_value=dict(code=101,msg='error')
            self.assertIn('必填',str(member.post(sender,json=retry).json['errors']))
            with a.app.app_context():
                db=a.get_db()
                self.assertTrue(sms_audit.blocked(db,mx))
                db.execute("UPDATE sms_channel_guard SET blocked_until='2000-01-01'")
                db.commit()
            single.return_value=dict(code=0,data=dict(msgid='new',parts='2'))
            self.assertEqual(member.post(sender,json=retry).status_code,200)
            self.assertTrue(member.post(sender,json=retry).json['idempotent'])
            batch.return_value=dict(code=0,data=[
                dict(das='00525512345671',state=0,msgid='a',parts=True),
                dict(das='00525512345672',state=0,msgid='b',parts=1),
                dict(das='00525512345673',state=106,parts=4)])
            sent=member.post(sender,json=dict(content='test',phones=['5512345671','5512345672','5512345673']))
            self.assertIn('模板错误',str(sent.json['errors']))
            self.assertEqual(single.call_count,3)
        result=root.get(report)
        self.assertEqual(result.status_code,200,result.json)
        self.assertNotIn('spid',result.get_data(as_text=True))
        row,=result.json['rows']
        for key,val in dict(channel_id=mx,attempts=5,rejected=2,missing=1,comparable=2,
                            platform=2,carrier=3,mismatches=1,delta_micros=4000).items():
            self.assertEqual(row[key],val,row)
        self.assertEqual(root.get(report+'?from=bad').status_code,400)
        self.assertEqual(root.get(report+'?from=2000-01-01&to=2000-01-01').json['rows'],[])
        with a.app.app_context():
            db=a.get_db()
            self.assertEqual(a.sms_segments_for_scope("request_id=?",['new'],db),1)
            self.assertEqual(db.execute("SELECT billed_segments FROM sms_records WHERE request_id='new'").fetchone()['billed_segments'],1)
            for i in range(101):
                db.execute("""INSERT INTO sms_records(created_by,phone,content,status,msgid,api_config_id)
                            VALUES (?,'123','test','sent',?,?)""",(uid,'probe'+str(i),mx))
            for who,channel,mid in [(outsider,co,'probe0'),(outsider,mx,'extra'),(uid,None,'orphan')]:
                db.execute("""INSERT INTO sms_records(created_by,phone,content,status,msgid,api_config_id)
                            VALUES (?,'123','test','sent',?,?)""",(who,mid,channel))
            ids=[r['id'] for r in db.execute("SELECT id FROM sms_records WHERE phone='123' ORDER BY id").fetchall()]
            db.commit()
        def simulate(mids,cfg):
            self.assertLessEqual(len(mids),100)
            return dict(code=0,data=[dict(msgid=m,state=1 if cfg['id']==mx else 2) for m in mids]+
                        [dict(msgid='extra',state=2)])
        with patch.object(a,'sms_api_query_status',side_effect=simulate) as poll:
            for c in [member,leader,observer]:
                self.assertEqual(c.post(query,json={'record_ids':[ids[0],ids[-3]]}).status_code,403)
            self.assertEqual(root.post(query,json={'record_ids':[ids[-1]]}).status_code,409)
            poll.assert_not_called()
            r=member.post(query,json={'record_ids':ids[:101]})
            self.assertEqual(r.json['delivered'],101,r.json)
            self.assertEqual(poll.call_count,2)
            with a.app.app_context():
                db=a.get_db()
                self.assertEqual(db.execute("SELECT COUNT(*) n FROM sms_records WHERE phone='123' AND status='sent'").fetchone()['n'],3)
                a.apply_delivery_reports(db,[dict(msgid='probe0',state=0)],mx,{'probe0':ids[0]})
                self.assertEqual(db.execute("SELECT status FROM sms_records WHERE id=?",(ids[0],)).fetchone()['status'],'delivered')
                db.rollback()
            self.assertEqual(root.post(query,json={'record_ids':[ids[-3]]}).json['failed'],1)
            self.assertEqual(poll.call_args.args[1]['id'],co)
        with a.app.app_context(), patch.object(a,'sms_api_query_status',
                side_effect=lambda mids,cfg: dict(code=0,data=[dict(msgid=m,state=1) for m in mids])) as poll:
            db=a.get_db()
            db.execute("UPDATE sms_records SET sent_at=datetime('now') WHERE phone='123'")
            db.commit()
            result=a._sms_dr_sync_impl()
            self.assertFalse(result['errors'],result)
            self.assertTrue(poll.called)
            self.assertEqual([r['status'] for r in db.execute(
                "SELECT status FROM sms_records WHERE id>=? AND phone='123' ORDER BY id",
                (ids[-3],)).fetchall()],['failed','delivered','sent'])
