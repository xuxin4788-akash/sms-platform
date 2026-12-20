"""Exercise the real GetBill request path, including pagination and VE boundaries."""
from datetime import datetime
import unittest
from unittest.mock import Mock, patch

import voice_test_util as V


class FixedTime(datetime):
    @classmethod
    def utcnow(cls):
        return cls(2026, 12, 15, 2)  # still Dec 14 in Venezuela


class CallMethods(unittest.TestCase):
    def test_hangup_uses_shared_transport(self):
        a = V.A
        cfg = dict(api_domain='voice.invalid', voice_scheme='https')
        with patch.object(a, 'infin8linx_get_token', return_value=('sample', '')), \
                patch.object(a.http_requests, 'post') as post:
            post.return_value.status_code = 200
            post.return_value.json.return_value = {'ret': 200, 'data': {'status': 0}}
            self.assertEqual(a.infin8linx_hangup(cfg, '1001'), (True, ''))
            post.assert_called_once_with('https://voice.invalid', timeout=15, data={
                'service': 'App.Sip_Call.HangupCall', 'token': 'sample', 'extnumber': '1001'})
            post.return_value.json.return_value = {'ret': 200, 'data': {'status': 1, 'desc': 'busy'}}
            self.assertEqual(a.infin8linx_hangup(cfg, '1001'), (False, 'busy'))

    def test_team_usage_dates(self):
        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            db.execute("""INSERT INTO users(username, password_hash, role, country)
                          VALUES ('leader', ?, 'team_admin', 'mx')""", (a.hash_password('sample123'),))
            for stamp in ('2026-12-14 03:59:59', '2026-12-14 04:00:00',
                          '2026-12-15 03:59:59', '2026-12-15 04:00:00'):
                db.execute("""INSERT INTO sms_records(phone,content,status,created_by,created_at)
                              SELECT '123','test','sent',id,? FROM users WHERE username='leader'""", (stamp,))
            db.commit()
        client = a.app.test_client()
        login = client.post('/api/auth/login', json={'username': 'leader', 'password': 'sample123'})
        self.assertEqual(login.status_code, 200)
        data = client.get('/api/admin/user-usage?date_from=2026-12-14&date_to=2026-12-14').json
        self.assertEqual(data['summary']['total_sent'], 2)
        self.assertEqual([(u['username'], u['sent']) for u in data['users']], [('leader', 2)])

    def test_summary_before_first_snapshot_and_visibility(self):
        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            for name, ext, cc in [('agent', ' 9001 ', 'mx'), ('foreign', '9001', 'co'),
                                  ('old', '9001', 'mx'), ('second', '9002', 'mx')]:
                db.execute("""INSERT INTO users(username,password_hash,role,country,extnumber,session_token)
                              VALUES (?,'!', 'team_member',?,?,'sample')""", (name, cc, ext))
            db.execute("UPDATE users SET deleted_at=CURRENT_TIMESTAMP WHERE username='old'")
            db.execute("UPDATE users SET session_token='sample' WHERE role='admin'")
            admin = db.execute("SELECT id FROM users WHERE role='admin' LIMIT 1").fetchone()['id']
            agent = db.execute("SELECT id FROM users WHERE username='agent'").fetchone()['id']
            db.execute("INSERT INTO extensions(extnumber,country,assigned_to) VALUES ('9002','mx',?)", (agent,))
            db.commit()
        client = a.app.test_client()
        url = '/api/admin/voice/extension-summary?country=mx'
        bills = [dict(extnumber=n, starttime=t) for n,t in [
            ('9001','2026-12-14 11:59:59'), ('9001','2026-12-14 12:00:00'),
            ('9002','2026-12-14 14:00:00'), ('9003','2026-12-15 11:59:59'),
            ('9001','2026-12-15 12:00:00')]]
        with patch.object(a, 'datetime', FixedTime), patch.object(a, '_voice_server_tz_hours', return_value=8), \
                patch.object(a, '_voice_cdr_require_infinity', return_value=({'country':'mx'},None,None)), \
                patch.object(a, '_infinity_walk_records', return_value=(bills,None,{})):
            self.assertEqual(client.get(url).status_code, 401)
            with client.session_transaction() as session:
                session.update(user_id=agent, session_token='sample')
            self.assertEqual(client.get(url).status_code, 403)
            with client.session_transaction() as session:
                session.update(user_id=admin, session_token='sample')
            result = client.get(url)
            self.assertEqual(result.status_code, 200, result.json)
            self.assertTrue(result.cache_control.no_store)
            self.assertEqual(result.json['date_from'], '2026-12-14')
            self.assertEqual([(r['extension'],r['account'],r['binding'],r['today_total'])
                              for r in result.json['rows']],
                             [('9001',None,'unknown',1),('9002',None,'unknown',1),
                              ('9003',None,'unknown',1)])
            public = client.get('/api/voice/extension-summary?country=mx&include_accounts=1')
            self.assertTrue(all('account' not in r and 'binding' not in r for r in public.json['rows']))

    def test_account_filters_pages_and_exports(self):
        import csv
        import io
        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET session_token='test' WHERE role='admin'")
            admin = db.execute("SELECT id FROM users WHERE role='admin' LIMIT 1").fetchone()['id']
            db.execute("""INSERT INTO users(username,full_name,password_hash,role,country)
                          VALUES ('AK-MX','AK-MX','!','team_admin','mx')""")
            team = db.execute("SELECT id FROM users WHERE username='AK-MX'").fetchone()['id']
            for login, ext, leader in [('one','001',team),('two','002',team),('three','003',None)]:
                db.execute("""INSERT INTO users(username,password_hash,role,country,extnumber,team_creator_id,session_token)
                              VALUES (?,'!','team_member','mx',?,?,'test')""", (login,ext,leader))
            uid = db.execute("SELECT id FROM users WHERE username='one'").fetchone()['id']
            db.execute("""INSERT INTO extensions(extnumber,country,assigned_to)
                          SELECT extnumber,country,id FROM users WHERE team_creator_id=?""",(team,))
            with patch.object(a.infinity_archive,'utcnow',return_value=datetime(2026,12,14,5)):
                db.commit()
        bills = [dict(extnumber=ext,starttime=f'2026-12-14 13:00:0{i}',billsec=10,
                      answertime='2026-12-14 13:00:10') for i,ext in enumerate(['001','002','001','003','004'])]
        with patch.object(a, 'datetime', FixedTime), patch.object(a, '_voice_server_tz_hours', return_value=8), \
                patch.object(a, '_voice_cdr_require_infinity', return_value=({'country':'mx'},None,None)), \
                patch.object(a, '_infinity_walk_records', return_value=(bills,None,{})):
            for report, key, count in [('cdr','records',2), ('extension-stats','rows',1), ('extension-summary','rows',1)]:
                client = a.app.test_client()
                url = '/api/admin/voice/' + report + '?country=mx'
                self.assertEqual(client.get(url).status_code, 401)
                with client.session_transaction() as session:
                    session.update(user_id=uid, session_token='test')
                self.assertEqual(client.get(url).status_code, 403)
                with client.session_transaction() as session:
                    session.update(user_id=admin, session_token='test')
                scoped = url + f'&team_id={team}&account_id={uid}&per_page=1'
                result = client.get(scoped)
                self.assertEqual(result.status_code, 200)
                self.assertTrue(result.cache_control.no_store)
                data = result.json
                self.assertEqual(data['total'], count)
                self.assertEqual(set(data['accounts'].values()), {'one','two'})
                self.assertEqual(len(data[key]), 1)
                row = data[key][0]
                self.assertEqual((row['team'],row['account']), ('AK-MX','one'))
                if report == 'cdr':
                    self.assertEqual(client.get(scoped+'&page=2').json[key][0]['extension'], '001')
                else:
                    self.assertEqual((row['total'],row['duracion_total_seg']), (2,20))
                self.assertEqual(client.get(url+f'&team_id=none&account_id={uid}').json['total'], 0)
                # 003 has a legacy user label but no catalog binding. Neither
                # 003 nor 004 can be attributed to a working account.
                unassigned = client.get(url+'&account_id=unassigned').json[key]
                self.assertCountEqual([r['extension'] for r in unassigned], ['003','004'])
                self.assertTrue(all(not r['account'] for r in unassigned))
                if report == 'extension-summary':
                    self.assertEqual(data['teams'][str(team)], 'AK-MX')
                    self.assertEqual(row['today_total'], 2)
                    team_only = client.get(url+f'&team_id={team}').json
                    self.assertEqual(team_only['total'], 2)
                    self.assertEqual({r['account'] for r in team_only['rows']}, {'one','two'})
                    self.assertEqual(client.get(url+f'&account_id={uid}').json['total'], 1)
                else:
                    export = client.get(scoped+'&export=1')
                    lines = list(csv.reader(io.StringIO(export.data.decode('utf-8-sig'))))
                    self.assertEqual(len(lines), count+1)
                    self.assertEqual(lines[1][2:4], ['AK-MX','one'])
                public = url.replace('/admin','')
                self.assertNotIn('accounts', client.get(public).json)
                self.assertNotIn('account', client.get(public).json[key][0])
                self.assertNotIn(b'AK-MX',client.get(public+'&export=1').data)

    def test_mixed_calls(self):
        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            db.execute("""UPDATE voice_configs SET provider='infin8linx', api_domain='example.invalid',
                          voice_appid='test', voice_accesskey='test', is_active=1 WHERE country='mx'""")
            admin = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            db.execute("UPDATE users SET session_token='report' WHERE id=?", (admin,))
            db.commit()

        def reply(method, start):
            bill = dict(starttime=start, callmethod=method, extnumber='9001',
                        answertime=start if method == 2 else '', billsec=12 if method == 2 else 0)
            response = Mock(status_code=200, content=b'test')
            response.json.return_value = {'ret': 200, 'data': {'status': 0, 'result': {
                'bills': [bill], 'totalitems': 2}}}
            return response

        client = a.app.test_client()
        with client.session_transaction() as session:
            session.update(user_id=admin, session_token='report')
        with patch.object(a, 'datetime', FixedTime), patch.object(a, '_voice_server_tz_hours', return_value=8), \
                patch.object(a, 'infin8linx_get_token', return_value=('test', '')), \
                patch.object(a.http_requests, 'post') as post:
            for path in ('cdr', 'extension-stats', 'extension-summary', 'cdr?metodo=2'):
                post.reset_mock()
                post.side_effect = [reply(3, '2026-12-14 12:00:00'), reply(2, '2026-12-15 01:00:00')]
                route, _, method = path.partition('?')
                res = client.get('/api/voice/' + route + '?country=mx&refresh=1&' + method)
                self.assertEqual(res.status_code, 200, res.json)
                self.assertEqual(post.call_count, 2)
                for page, call in enumerate(post.call_args_list, 1):
                    payload = call.kwargs['data']
                    self.assertEqual(payload['callmethod'], 0)
                    self.assertEqual(payload['currentpage'], page)
                    self.assertEqual(payload['starttime'], '2026-12-14 12:00:00')
                    self.assertEqual(payload['endtime'], '2026-12-15 11:59:59')
                if route == 'cdr':
                    self.assertEqual([r['metodo'] for r in res.json['records']], [2] if method else [2, 3])
                else:
                    rows = res.json['rows']
                    self.assertEqual(sum(r['total'] for r in rows), 2)
                    self.assertEqual(sum(r['contestadas'] for r in rows), 1)
                    self.assertEqual(sum(r['duracion_total_seg'] for r in rows), 12)


if __name__ == '__main__':
    unittest.main()
