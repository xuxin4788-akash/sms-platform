"""Activity options, results and exports must agree on the team."""
from unittest.mock import patch
import csv
import io
import test_access_policy as base


class ActivityScope(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET session_token='root' WHERE role='admin'")
            root = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']

            def add(name, team=None):
                db.execute("""INSERT INTO users(username,role,team_creator_id,password_hash,session_token)
                              VALUES (?,?,?,'test','test')""",
                           (name, 'team_member' if team else 'team_admin', team))
                uid = db.execute('SELECT id FROM users WHERE username=?', (name,)).fetchone()['id']
                db.execute("""INSERT INTO sms_records(created_by,phone,content,status)
                              VALUES (?,'000','sample','sent')""", (uid,))
                return uid

            ak, ag = add('AK-MX'), add('AG-MX')
            worker, other = add('AG-name-in-AK', ak), add('AK-name-in-AG', ag)
            db.commit()

        def client(uid, token):
            c = a.app.test_client()
            with c.session_transaction() as session:
                session.update(user_id=uid, session_token=token)
            return c

        admin, manager = client(root, 'root'), client(ak, 'test')

        def options(c, team):
            data = c.get('/api/records/filters', query_string={'team': team}).get_json()
            return {u['id'] for u in data['accounts']}

        self.assertEqual(options(admin, ak), {ak, worker})
        self.assertEqual(options(admin, ag), {ag, other})
        self.assertEqual(options(manager, ag), set())
        self.assertEqual(options(manager, ak), {ak, worker})
        for c, team, account, expected in [
                (admin, ak, '', {'AK-MX', 'AG-name-in-AK'}),
                (manager, ak, worker, {'AG-name-in-AK'}),
                (admin, ak, other, set()), (manager, ag, '', set())]:
            params = dict(team=team, account=account)
            result = c.get('/api/activity', query_string=params)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json['total'], len(expected))
            self.assertEqual({r['account'] for r in result.json['rows']}, expected)
            export = c.get('/api/activity', query_string=dict(params, export=1))
            self.assertEqual(export.status_code, 200)
            rows = list(csv.DictReader(io.StringIO(export.data.decode('utf-8-sig'))))
            self.assertEqual({r['Cuenta'] for r in rows}, expected)
            self.assertTrue(all(r['Equipo'] == 'AK-MX' for r in rows))

        # Identical timestamps exercise stable page boundaries and CSV ordering.
        with a.app.app_context():
            db = a.get_db()
            for uid in (worker, ak, other):
                stamps = (['2021-12-15 03:59:59'] + ['2021-12-15 04:00:00'] * 4 +
                          ['2021-12-16 03:59:59.500', '2021-12-16 04:00:00'])
                for i, stamp in enumerate(stamps):
                    values = (uid, str(uid * 100 + i), stamp)
                    db.execute("""INSERT INTO sms_records(created_by,phone,created_at,content,status)
                                  VALUES (?,?,?,'message','sent')""", values)
                    db.execute("""INSERT INTO email_records(created_by,recipient_email,created_at,subject,body,status)
                                  VALUES (?,?,?,'subject','body','sent')""", values)
            db.commit()

        # Same destination and same extension on different teams, plus a local dial
        # attempt, must give one row per covered, attributed archive key.
        with a.app.app_context():
            db = a.get_db()
            db.execute("INSERT INTO voice_configs(name,country) VALUES('test','mx') ON CONFLICT(country) DO NOTHING")
            db.execute("""UPDATE voice_configs SET provider='infin8linx',api_domain='test.invalid',
                        voice_appid='demo',voice_accesskey='demo',is_active=1 WHERE country='mx'""")
            src = a.infinity_archive.source(a._real_infin8linx_rows()[0])
            for source in (src, 'retired'):
                db.execute("INSERT INTO infinity_progress VALUES(?,'mx','2021-12-15 04:00:00','2021-12-16 04:00:00')",
                           (source,))
            db.execute("""INSERT INTO voice_records(phone,script,status,country,price,created_by,created_at)
                          VALUES('555','','completed','mx',0,?,'2021-12-15 04:00:00')""", (worker,))
            for key, owner, leader, source, stamp, state in [
                    ('one',worker,ak,src,'2021-12-15 04:00:00','matched'),
                    ('two',other,ag,src,'2021-12-15 04:00:01','matched'),
                    ('old',worker,ak,'retired','2021-12-15 04:00:00','matched'),
                    ('unknown',worker,ak,src,'2021-12-15 04:00:00','unknown'),
                    ('other-team',worker,ag,src,'2021-12-15 04:00:00','matched'),
                    ('end',worker,ak,src,'2021-12-16 04:00:00','matched')]:
                db.execute("""INSERT INTO infinity_cdr VALUES(?,?,'mx',?,'700',1,31,
                           '{"destnumber":"555"}',?,?,'snapshot',?,?)""",
                           (source,key,stamp,state,owner,leader,'AK-MX' if leader==ak else 'AG-MX'))
            db.commit()
        for c in (admin,manager):
            q = dict(team=ak,kind='phone',search='555')
            res = c.get('/api/activity',query_string=q).json
            self.assertEqual(res['total'],1)
            row = res['rows'][0]
            self.assertEqual((row['account'],row['team_name'],row['duration_sec'],row['answered']),
                             ('snapshot','AK-MX',31,1))
            self.assertNotIn('raw_json',row)
            self.assertEqual(c.get('/api/activity',query_string=dict(q,account=other)).json['total'],0)
            export = c.get('/api/activity',query_string=dict(q,export=1))
            rows = list(csv.DictReader(io.StringIO(export.data.decode('utf-8-sig'))))
            self.assertEqual([r['Fecha y hora'] for r in rows],['2021-12-15 00:00:00'])
            mixed = c.get('/api/activity',query_string=dict(team=ak,date_from='2021-12-15',date_to='2021-12-15',per_page=200)).json
            self.assertEqual([r['id'] for r in mixed['rows'] if r['kind']=='phone'],[row['id']])
        self.assertEqual(manager.get('/api/activity?kind=phone').json['total'],1)

        member = client(worker, 'test')
        for channel, field, label in [('sms', 'phone', 'Telefono'), ('email', 'recipient_email', 'Correo')]:
            path = '/api/' + channel + '/records'
            for c, filters, expected in [
                    (admin, dict(team=ak), 10),
                    (admin, dict(team=ak, sender=worker), 5),
                    (admin, dict(team=ak, sender=other), 0),
                    (admin, dict(team=worker), 0),
                    (admin, dict(team='invalid'), 0),
                    (admin, dict(sender='invalid'), 0),
                    (admin, dict(sender=worker, account=other), 0),
                    (admin, dict(search='AG-name-in-AK'), 5),
                    (manager, dict(team=ak, account=worker), 5),
                    (manager, dict(team=ak, sender=worker, scope='own'), 0),
                    (manager, dict(team=ag), 0),
                    (manager, dict(sender=other), 0),
                    (manager, dict(team=ak, status='failed'), 0),
                    (manager, dict(scope='own'), 5)]:
                with self.subTest(channel=channel, filters=filters):
                    query = dict(scope='team', date_from='2021-12-15', date_to='2021-12-15', per_page=3)
                    query.update(filters)
                    pages = (expected + 2) // 3
                    rows = []
                    for page in range(1, pages + 2):
                        result = c.get(path, query_string=dict(query, page=page)).json
                        self.assertEqual((result['total'], result['total_pages']), (expected, pages))
                        self.assertEqual(len(result['records']), max(0, min(3, expected - (page-1)*3)))
                        rows.extend(result['records'])
                    self.assertEqual(len({r[field] for r in rows}), expected)
                    self.assertTrue(all(1 <= int(r[field]) % 100 <= 5 for r in rows))
                    self.assertTrue(all(r['created_by'] in (ak, worker) for r in rows))
                    if expected == 5:
                        owner = ak if query['scope'] == 'own' else worker
                        self.assertEqual({r['created_by'] for r in rows}, {owner})
                    response = c.get(path + '/export', query_string=dict(query, page=2))
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers['X-Total-Rows'], str(expected))
                    exported = list(csv.DictReader(io.StringIO(response.data.decode('utf-8-sig'))))
                    self.assertEqual([r[label] for r in exported], [r[field] for r in rows])
            self.assertEqual(member.get(path, query_string=dict(scope='team', sender=other)).json['total'], 0)
            with patch.object(a.business_policy, 'load', return_value={'export': False}):
                self.assertFalse(manager.get(path).json['can_export'])
                self.assertEqual(manager.get(path + '/export').status_code, 403)
                self.assertEqual(manager.get('/api/activity?export=1').status_code, 403)
        self.assertEqual(member.get('/api/email/records/export').status_code, 403)

        with patch.object(a, 'SMS_EXPORT_MAX_ROWS', 2):
            for channel in ('sms', 'email'):
                response = manager.get(f'/api/{channel}/records/export', query_string=dict(team=ak, sender=worker))
                self.assertEqual(response.headers['X-Export-Truncated'], '1')
                self.assertEqual(response.headers['X-Exported-Rows'], '2')
                exported = list(csv.DictReader(io.StringIO(response.data.decode('utf-8-sig'))))
                self.assertEqual([row['Usuario'] for row in exported], ['AG-name-in-AK'] * 2)

        # Data Agent must use its assigned-member reports, never raw team APIs.
        with a.app.app_context():
            db = a.get_db()
            db.execute("""INSERT INTO users(username,role,team_creator_id,password_hash,session_token)
                          VALUES ('observer','data_agent',?,'test','test')""", (ak,))
            agent = db.execute("SELECT id FROM users WHERE username='observer'").fetchone()['id']
            db.commit()
        observer = client(agent, 'test')
        for path in ('records/filters', 'sms/records', 'sms/records/export', 'email/records',
                     'email/records/export', 'activity', 'activity?export=1'):
            self.assertEqual(observer.get('/api/' + path).status_code, 403)
