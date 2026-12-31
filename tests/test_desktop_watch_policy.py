"""Real Flask requests on both engines. The payroll fixture includes a live and ended binding."""
import hashlib
import os
import unittest
from datetime import datetime
from unittest.mock import patch

import test_access_policy as base
from test_payroll_policy import seed
from desktop_watch import activity, schema
from staff import accounts
from staff.risk import StaffError

API = '/api/work/desktop-'
PASSWORD = 'Sample123!'


class PulseValidation(unittest.TestCase):
    def test_sites(self):
        for domain in activity.EXCLUDED:
            for prefix in ('','web.','a.b.'):
                self.assertIsNone(activity.site_key('https://'+prefix+domain.upper()+'.:443/path'))
        for url in ['ftp://x/path','https://%77a.me/path','http://[bad','http://x/%00','file:///abc']:
            self.assertIsNone(activity.site_key(url))
        for path in ('apply','capture','l'):
            self.assertEqual(activity.site_key('https://Example.org/'+path+'/secret/more?q=1#abc'),
                             ('example.org','/'+path+'/:id'))
        self.assertEqual(activity.site_key('http://example.org/%31/abcdef0123456789/123e4567-e89b-12d3-a456-426614174000'),
                         ('example.org','/:id/:id/:id'))

    def test_bounds(self):
        for value in (0, 30, 90):
            activity.parse(dict(delta_sec=value, active_sec=value))
        for value in (-1, 91, True, '30', 3.1, None):
            with self.assertRaises(ValueError):
                activity.parse(dict(delta_sec=value))


class Desktop(base.PolicyTest):
    def check_policy(self, a):
        self.enterContext(patch.dict(os.environ, STAFF_DOCUMENT_KEY=os.urandom(32).hex()))
        ids = seed(a)
        with a.app.app_context():
            db = a.get_db()
            if db.db_type == 'postgres':
                for _ in range(2):
                    schema.init(db, runtime=True)
                db.execute(schema.contract())
                for table in ('desktop_sessions','desktop_activity_daily','desktop_site_daily'):
                    self.assertFalse(db.execute("SELECT has_table_privilege('sms_runtime',?,'DELETE,TRUNCATE') bad",
                                                (table,)).fetchone()['bad'])
                import psycopg2
                for mutation in (
                    'GRANT DELETE ON desktop_sessions TO sms_runtime',
                    'REVOKE UPDATE ON desktop_activity_daily FROM sms_runtime',
                    'DROP INDEX desktop_team_seen',
                    'ALTER TABLE desktop_sessions DROP CONSTRAINT desktop_sessions_token_hash_key',
                    'ALTER TABLE desktop_sessions DROP CONSTRAINT desktop_sessions_profile_id_fkey',
                    'ALTER TABLE desktop_site_daily DROP COLUMN active_sec',
                ):
                    with self.subTest(mutation=mutation):
                        db.execute(mutation)
                        with self.assertRaises(psycopg2.errors.RaiseException):
                            db.execute(schema.contract())
                        db.rollback()
            db.execute("UPDATE users SET must_change_password=1 WHERE username='ve'")
            ids['peer'] = db.execute("""INSERT INTO users(username,role,password_hash,session_token,team_creator_id)
                    VALUES ('peer','data_agent','x','pay',?) RETURNING id""", (ids['boss'],)).fetchone()['id']
            db.execute("INSERT INTO access_grants VALUES (?,?,'group_lead','')", (ids['peer'],ids['boss']))
            db.commit()

        def web(name):
            c = a.app.test_client()
            with c.session_transaction() as s:
                s.update(user_id=ids[name], session_token='pay')
            return c

        client = a.app.test_client()
        root, boss, lead, member = map(web, ('admin','boss','lead','three'))

        def expect(response, code=200):
            self.assertEqual(response.status_code, code, response.request.path)
            return response.json

        def credentials(name='ve', password=PASSWORD, new=None, code=200):
            data = dict(username=name, device_id='dev', app_version='<1>')
            if new:
                data.update(current_password=password, new_password=new)
            else:
                data.update(password=password)
            response = client.post(API+('change-password' if new else 'login'), json=data)
            self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
            return expect(response, code)

        def header(result):
            return {'X-Desktop-Session':result['token']}

        def revoked(h):
            self.assertTrue(expect(client.get(API+'session', headers=h), 401)['revoked'])
            expect(client.post(API+'pulse', headers=h, json={'delta_sec':30}), 401)

        def atomic_post(actor, url, payload, h):
            # Inject a failure after the UPDATE. Neither the staff change nor
            # the revocation may survive. Retry the identical business request.
            original = accounts.revoke_desktop_sessions

            def fail(db, uid, reason):
                original(db, uid, reason)
                raise StaffError(409)

            with patch.object(accounts, 'revoke_desktop_sessions', side_effect=fail) as hook:
                expect(actor.post(url, json=payload), 409)
                hook.assert_called_once()
            with a.app.app_context():
                self.assertIsNotNone(a.get_db().execute(
                    'SELECT 1 FROM desktop_sessions WHERE token_hash=? AND revoked_at IS NULL',
                    (hashlib.sha256(h['X-Desktop-Session'].encode()).hexdigest(),)).fetchone())
            expect(actor.post(url, json=payload))
            with a.app.app_context():
                self.assertIsNone(a.get_db().execute(
                    'SELECT 1 FROM desktop_sessions WHERE token_hash=? AND revoked_at IS NULL',
                    (hashlib.sha256(h['X-Desktop-Session'].encode()).hexdigest(),)).fetchone())
            revoked(h)

        credentials(password='wrong', code=401)
        initial = credentials()
        self.assertTrue(initial['requires_password_change'])
        self.assertNotIn('token', initial)
        credentials(new='short', code=400)
        ve = header(credentials(new='NewPass123'))
        bo = header(credentials('bo'))
        self.assertEqual(expect(client.get(API+'session', headers=ve))['profile']['id'], 've')
        with a.app.app_context():
            row = dict(a.get_db().execute("SELECT * FROM desktop_sessions WHERE profile_id='ve'").fetchone())
            token = ve['X-Desktop-Session']
            self.assertNotIn(token, row.values())
            self.assertEqual(row['token_hash'], hashlib.sha256(token.encode()).hexdigest())

        pulse = dict(delta_sec=30, active_sec=20, idle_sec=8, unfocused_sec=2, max_idle_sec=601,
                     idle_5m_count=1, idle_10m_count=1, focused_state='focused',
                     sites=[dict(url='https://EXAMPLE.org/apply/secret?email=x#x',stay_sec=20,active_sec=15),
                            dict(url='https://web.whatsapp.com/private'),dict(url='https://wa.me/123'),
                            dict(url='https://whatsapp.net/'),dict(host='fake',path_group='/secret')])
        for bad in [dict(delta_sec=91),dict(active_sec=21),dict(idle_sec=-1),dict(unfocused_sec=True),
                    dict(sites=[dict(url='https://a.org',stay_sec=31)]),
                    dict(sites=[dict(url='https://a.org',stay_sec=30,active_sec=31)])]:
            expect(client.post(API+'pulse', headers=bo, json={**pulse, **bad}), 400)
        with patch('desktop_watch.activity.datetime') as clock:
            clock.utcnow.return_value = datetime(2026,1,6,3,59,30)
            for h in (bo,ve,bo):
                expect(client.post(API+'pulse', headers=h, json=pulse))
                pulse['max_idle_sec'] = 30
        stats = API+'stats?date=2026-01-05'
        detail = stats+'&profile_id=bo'
        info = expect(lead.get(detail))
        r, = info['rows']
        self.assertEqual([r[k] for k in ('active_sec','idle_sec','unfocused_sec','max_idle_sec',
                                         'idle_5m_count','idle_10m_count')], [40,16,4,601,2,2])
        self.assertEqual(info['sites'], [dict(host='example.org',path_group='/apply/:id',visit_count=2,
            stay_sec=40,active_sec=30,first_seen_ve='2026-01-05 23:59:30',last_seen_ve='2026-01-05 23:59:30')])
        self.assertEqual(len(expect(root.get(stats))['rows']),2)
        self.assertEqual(len(expect(boss.get(stats))['rows']),2)
        self.assertEqual(expect(root.get(stats+'&team_id='+str(ids['other'])))['rows'],[])
        for name in ('other','peer'):
            self.assertEqual(expect(web(name).get(stats))['rows'],[])
            expect(web(name).get(detail),404)
        expect(lead.get(stats+'&team_id=1'),403)
        expect(member.get(stats),403)
        expect(root.get(API+'stats?date=2026-02-30'),400)

        path = '/api/contacts'
        expect(member.get(path))
        policy = '/api/users/'+str(ids['boss'])+'/policy'
        previous = expect(root.get(policy))['previous']
        expect(root.put(policy, json=dict(previous=previous, changes=dict(desktop_required=True))))
        self.assertTrue(expect(member.get(path),403)['desktop_required'])
        expect(member.get(path, headers=ve),403)
        expect(web('one').get(path, headers=ve),403)
        expect(member.get(path, headers=bo))
        actor = web('admin')
        expect(actor.post('/api/auth/impersonate', json=dict(target_user_id=ids['three'])))
        expect(actor.get(path))
        old_bo = bo
        bo = header(credentials('bo', new='Different123!'))
        revoked(old_bo)
        expect(client.post(API+'logout', headers=bo))
        revoked(bo)
        expect(member.get(path, headers=bo),403)

        employee = a.app.test_client()
        expect(employee.post('/api/auth/login',json=dict(portal='employee',username='ve',password='NewPass123')))
        atomic_post(employee, '/api/staff-portal/password',
                    dict(current_password='NewPass123',new_password='Other123!'), ve)
        ve = header(credentials(password='Other123!'))
        roster = '/api/staff/roster/ve/'
        atomic_post(boss, roster+'reset-password', {}, ve)
        ve = header(credentials(password='123456',new='Reset123!'))
        atomic_post(boss, roster+'resign', dict(revision=2,reason='Retiro'), ve)
        credentials(password='Reset123!',code=403)
        with a.app.app_context():
            db = a.get_db()
            self.assertTrue(accounts.eligible(db,ids['ve']))
            self.assertIsNone(accounts.active_desktop_profile(db,ids['ve']))
            # Simulate an outstanding legacy token to exercise independent grace revocation.
            db.execute("UPDATE desktop_sessions SET revoked_at=NULL WHERE profile_id='ve'")
            db.commit()
        atomic_post(boss, roster+'revoke-access', {}, ve)
        with a.app.app_context():
            self.assertFalse(a.get_db().execute("""SELECT 1 FROM desktop_sessions WHERE profile_id='ve'
                AND (revoked_at IS NULL OR revoke_reason<>'portal_access_revoked')""").fetchone())
        bo = header(credentials('bo', password='Different123!'))
        atomic_post(lead, '/api/staff/lead-roster/bo/resign',
                    dict(revision=1,reason='Retiro',account_ids=[ids['three']]), bo)
