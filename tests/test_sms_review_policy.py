import unittest
from unittest.mock import patch
import test_access_policy as base
from sms_numbers import address, wire, settings


class Numbers(unittest.TestCase):
    def test_routes(self):
        for raw in ['+52 55 1234 5678','005215512345678','525512345678','0445512345678',
                    '0455512345678','015512345678','55-1234-5678']:
            self.assertEqual(address(raw,'mx'), '+525512345678')
        self.assertEqual(address('011 15 2345 6789','ar'), '+5491123456789')
        self.assertEqual(address('0057 311 123 4567','co'), '+573111234567')
        self.assertEqual(address('912345678','pe'), '+51912345678')
        for raw, country in [('+51123456789','mx'),('00573111234567','pe'),('55123e45678','mx'),
                             ('+541123456789','ar'),('123456789','pe'),('1234567890','co'),('++52','mx')]:
            with self.assertRaises(ValueError):
                address(raw,country)

    def test_wire(self):
        for mode, prefix in [('00','0052'),('digits','52'),('local',''),('custom','98752'),('e164','+52')]:
            cfg = dict(country='MX',sms_format=mode,sms_prefix='987' if mode=='custom' else '')
            self.assertEqual(wire('+525512345678',cfg),prefix+'5512345678')
        for prefix in ['','-1','0'*13,None]:
            with self.assertRaises(ValueError):
                settings(dict(sms_format='custom',sms_prefix=prefix))


class SmsReview(base.PolicyTest):
    def check_policy(self,a):
        with a.app.app_context():
            db=a.get_db()
            def add(name,role,team=None):
                db.execute("""INSERT INTO users(username,password_hash,role,team_creator_id,country,session_token)
                              VALUES (?,'unused',?,?,'mx','test')""",(name,role,team))
                return db.execute("SELECT id FROM users WHERE username=?",(name,)).fetchone()['id']
            uid=add('member','team_member',add('leader','team_admin'))
            other=add('outside','team_admin')
            db.execute("""UPDATE sms_api_configs SET domain='test.invalid',spid='test',api_pwd='test',
                          is_active=1 WHERE lower(country)='mx'""")
            team = db.execute('SELECT team_creator_id FROM users WHERE id=?',(uid,)).fetchone()['team_creator_id']
            mx = db.execute("SELECT id FROM sms_api_configs WHERE lower(country)='mx'").fetchone()['id']
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES(?,?,?)", (team,team,'{"sms_countries":["mx"]}'))
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES(?,?,?)",
                       (uid,team,'{"channel_id":%d}' % mx))
            for name,owner in [('One',uid),('Two',uid),('Other',other)]:
                db.execute("""INSERT INTO contacts(name,phone,created_by,payment_link)
                              VALUES (?,'55 1234 5678',?,'https://example.invalid/long-payment-link')""",(name,owner))
            ids=[r['id'] for r in db.execute('SELECT id FROM contacts ORDER BY id').fetchall()]
            db.commit()
        c=a.app.test_client()
        with c.session_transaction() as session:
            session.update(user_id=uid,session_token='test')
        def post(phones,**kwargs):
            return c.post('/api/sms/send',json=dict(phones=phones,content='Hola {nombre} {payment_link}',**kwargs))
        p=['+525512345678']
        with patch('requests.sessions.Session.request',side_effect=AssertionError('network forbidden')), \
             patch.object(a,'sms_api_send_single',return_value=dict(code=0,data={'msgid':'fake'})) as submit:
            incoming=p+['0445512345678','+51912345678','x']
            report=post(incoming,preview=True).json
            self.assertEqual([r['error'] for r in report['rows']],['choose','duplicate','country','format'])
            self.assertEqual([r['id'] for r in report['rows'][0]['options']],ids[:2])
            self.assertEqual(post(incoming).status_code,400)
            self.assertEqual(post(p,contact_ids=[ids[-1]]).status_code,400)
            self.assertEqual(post(p,expected_country='co').status_code,409)
            report=post(p,preview=True,contact_ids=[ids[0]]).json
            self.assertNotIn('estimated_cost',report)
            self.assertEqual(report['required'],1)
            self.assertTrue(report['ready'])
            self.assertIn('Hola One',report['rows'][0]['message'])
            self.assertEqual(post(p,contact_ids=[ids[1]],review=report['review']).status_code,409)
            submit.assert_not_called()
            with a.app.app_context():
                for table in ['sms_records','short_links']:
                    self.assertEqual(a.get_db().execute('SELECT count(*) AS n FROM '+table).fetchone()['n'],0)
            args=dict(contact_ids=[ids[0]],client_ref='review-test')
            sent=post(p,review=report['review'],**args)
            self.assertEqual(sent.status_code,200,sent.json)
            submit.assert_called_once()
            repeat=post(p,preview=True,**args)
            self.assertEqual(repeat.json['required'],0,repeat.json)
            self.assertEqual(repeat.json['segments'],0)

            fresh=['5512345679']
            task=dict(client_ref='retry-task')
            submit.return_value=dict(code=8,msg='refused')
            self.assertEqual(post(fresh,**task).status_code,200)
            approval=post(fresh,preview=True,**task).json
            self.assertEqual(approval['required'],1)
            submit.return_value=dict(code=0,data={'msgid':'accepted'})
            retried=post(fresh,review=approval['review'],**task)
            self.assertEqual(retried.status_code,200,retried.json)
            self.assertEqual(submit.call_count,3)
            with a.app.app_context():
                db=a.get_db()
                db.execute("UPDATE users SET session_token='root' WHERE role='admin'")
                root=db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
                channel=db.execute("SELECT id FROM sms_api_configs WHERE lower(country)='mx'").fetchone()['id']
                db.commit()
            url='/api/config/sms/'+str(channel)
            fmt=dict(sms_format='custom',sms_prefix='88')
            self.assertEqual(c.put(url,json=fmt).status_code,403)
            admin=a.app.test_client()
            with admin.session_transaction() as session:
                session.update(user_id=root,session_token='root')
            self.assertEqual(admin.put(url,json=fmt).status_code,200)
            self.assertEqual(admin.put(url,json=dict(sms_prefix='a')).status_code,400)
            with a.app.app_context():
                cfg=a.get_team_sms_config(uid)
                self.assertEqual(cfg['domain'],'test.invalid')
                self.assertEqual(wire(p[0],cfg),'88525512345678')
            self.assertEqual(post(p,review=report['review'],contact_ids=[ids[0]]).status_code,409)
            with patch.object(a.http_requests,'post') as provider:
                provider.return_value.json.return_value=dict(code=0,data=[
                    dict(das='88525512345671',state=0,msgid='a'),
                    dict(das='88525512345672',state=0,msgid='b')])
                batch=post(['5512345671','5512345672'])
                self.assertEqual([r['status'] for r in batch.json['records']],['sent','sent'])
                payload=provider.call_args.kwargs['data']['dasm']
                self.assertEqual([part.split(',')[0] for part in payload.split('/')],['88525512345671','88525512345672'])
            self.assertEqual(admin.put(url,json=dict(is_active=False)).status_code,200)
            self.assertFalse(post(fresh,preview=True).json['ready'])
            self.assertEqual(post(fresh).status_code,503)
