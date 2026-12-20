"""Test delegation and read-only isolation on both database engines."""
import os
import unittest
import uuid
from unittest.mock import patch

import voice_test_util as V


class PolicyTest(unittest.TestCase):
    def setUp(self):
        # Disposable keys for isolated provider save paths, never use deployment secrets.
        self.enterContext(patch.dict(os.environ, PROVIDER_SECRET_KEY=os.urandom(32).hex()))

    def test_sqlite(self):
        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        self.check_policy(a)

    @unittest.skipUnless(os.getenv('TEST_POSTGRES_URL'), 'requires dedicated test PostgreSQL')
    def test_postgres(self):
        import psycopg2
        a = V.A
        url = os.environ['TEST_POSTGRES_URL']
        schema = 'policy_' + uuid.uuid4().hex
        conn = psycopg2.connect(url)
        conn.autocommit = True
        old_url, old_pool = a.app.config['DATABASE_URL'], a._pg_pool
        with conn.cursor() as cur:
            cur.execute('CREATE SCHEMA ' + schema)
        try:
            a._pg_pool = None
            a.app.config['DATABASE_URL'] = url + ('&' if '?' in url else '?') + 'options=-csearch_path%3D' + schema
            a.init_db()
            self.check_policy(a)
        finally:
            if a._pg_pool is not None and a._pg_pool is not old_pool:
                a._pg_pool.closeall()
            a.app.config['DATABASE_URL'], a._pg_pool = old_url, old_pool
            with conn.cursor() as cur:
                cur.execute('DROP SCHEMA ' + schema + ' CASCADE')
            conn.close()

    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            def add(name, role, team=None):
                db.execute("""INSERT INTO users(username,password_hash,role,country,team_creator_id)
                              VALUES (?,?,?,'mx',?)""", (name, a.hash_password('sample123'), role, team))
                return db.execute('SELECT id FROM users WHERE username=?', (name,)).fetchone()['id']
            team = add('leader', 'team_admin')
            other = add('other', 'team_admin')
            member = add('member', 'team_member', team)
            peer = add('peer', 'team_member', team)
            outside = add('outside', 'team_member', other)
            admin = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            db.execute("UPDATE users SET session_token='test' WHERE id=?", (admin,))
            for mid in (member, outside):
                db.execute('''INSERT INTO email_records(created_by,recipient_email,subject,body,status,created_at)
                    VALUES (?,'test@example.com','subject',?,'sent','2026-12-14 04:00:00')''',
                    (mid,'body-'+str(mid)))
                for stamp in ['2026-12-14 03:59:59','2026-12-14 04:00:00','2026-12-15 04:00:00']:
                    db.execute("""INSERT INTO sms_records(created_by,phone,content,status,created_at)
                                  VALUES (?,'secret','secret','sent',?)""", (mid, stamp))
            db.commit()

        def login(name):
            c = a.app.test_client()
            res = c.post('/api/auth/login', json=dict(username=name, password='sample123'))
            self.assertEqual(res.status_code, 200, res.json)
            return c

        root = a.app.test_client()
        with root.session_transaction() as sess:
            sess.update(user_id=admin, session_token='test')
        manager = login('leader')
        path = '/api/access/' + str(team)
        delegation = dict(team=team, rights=[['delegate_voice','co'],['delegate_sms','mx']],previous=[])
        self.assertEqual(manager.put(path, json=delegation).status_code, 403)
        self.assertEqual(root.put(path, json=delegation).status_code, 200)
        self.assertEqual(len(manager.get(path).json['rights']), 2)
        self.assertEqual(root.put(path, json=delegation).status_code, 409)
        create = dict(username='observer',password='sample123',role='data_agent')
        self.assertEqual(manager.post('/api/users', json=dict(create,assign_extension=True)).status_code, 400)
        res = manager.post('/api/users', json=create)
        self.assertEqual(res.status_code, 201, res.json)
        c = login('observer')
        user = c.get('/api/auth/me').json['user']
        self.assertEqual(user['permissions'], ['agent-report'])
        path = '/api/access/' + str(user['id'])
        report = '/api/agent/report'
        self.assertEqual(c.get(report).json['options'], [])
        self.assertEqual(login('other').get(path).status_code, 403)
        for uri in ['/api/voice/cdr', '/api/voice/extension-stats', '/api/voice/extension-summary']:
            self.assertEqual(a.app.test_client().get(uri).status_code, 401)
            self.assertEqual(c.get(uri).status_code, 403)
        for uri in ['/api/users','/api/contacts','/api/voice/cdr-recording',path]:
            self.assertEqual(c.get(uri).status_code, 403, uri)
        for uri in ['/api/voice/call','/api/sms/send','/api/email/send']:
            self.assertEqual(c.post(uri, json={}).status_code, 403)
        self.assertEqual(c.post('/api/users',json=create).status_code, 403)
        def grant(rights, previous=None):
            return manager.put(path, json=dict(team=team,rights=rights,previous=previous or []))
        config = manager.get(path).json
        self.assertCountEqual(config['bundle'], ['read_sms','read_sms_detail','read_mail',
                                                 'read_mail_detail','read_audio','read_voice','read_export'])
        self.assertNotIn('read_contacts',config['actions'])
        self.assertEqual(grant([['read_contacts',str(member)]]).status_code,400)
        self.assertEqual(c.get(report+'?kind=read_contacts&member=all').status_code,400)
        sms = [['read_sms',str(member)]]
        self.assertEqual(grant([['read_export', str(member)]]).status_code, 400)
        self.assertEqual(grant(sms + [['read_export', str(peer)]]).status_code, 400)
        self.assertEqual(grant(sms+[['read_sms',str(outside)]]).status_code, 400)
        self.assertEqual(grant(sms).status_code, 200)
        self.assertEqual(len(manager.get(path).json['history']), 1)
        def query(kind='read_sms', mid=member):
            return c.get(report, query_string=dict(kind=kind,member=mid,day='2026-12-14'))
        summary = query(mid='all')
        self.assertEqual(summary.json, dict(total=1, rows=[dict(id=member, username='member', registros=1)]))
        self.assertEqual(query('read_mail','all').status_code, 403)
        for flag in ('export', 'record'):
            self.assertEqual(c.get(report + '?kind=read_sms&member=all&' + flag + '=1').status_code, 403)
        both = sms + [['read_sms',str(peer)]]
        both.sort()
        self.assertEqual(grant(both,sms).status_code, 200)
        self.assertEqual(query(mid='all').json['rows'][1], dict(id=peer, username='peer', registros=0))
        self.assertEqual(grant(sms,both).status_code, 200)
        self.assertEqual(query(mid=outside).status_code, 403)
        self.assertEqual(query('read_mail').status_code, 403)
        self.assertEqual(query().json['total'], 1)
        self.assertNotIn(b'secret', query().data)
        self.assertEqual(query().json['rows'][0]['fecha'], '2026-12-14 00:00:00')
        mail = [['read_mail',str(member)]]
        full = sorted(sms + mail + [[k,str(member)] for k in ('read_sms_detail','read_mail_detail','read_export')])
        self.assertEqual(grant([['read_mail_detail',str(member)]]+sms,sms).status_code,400)
        self.assertEqual(grant(full,sms).status_code,200)
        self.assertEqual(query().json['rows'][0]['mensaje'],'secret')
        row = query('read_mail').json['rows'][0]
        self.assertEqual((row['destinatario'],row['asunto'],row['mensaje']),
                         ('test@example.com','subject','body-'+str(member)))
        for key in ('read_mail','read_sms'):
            for forbidden in (outside,peer):
                self.assertEqual(query(key,forbidden).status_code,403)
            csv = c.get(report,query_string=dict(kind=key,member=member,day='2026-12-14',export=1))
            self.assertEqual(csv.status_code,200)
            for private in (b'secret', b'example.com', b'body-', b'subject'):
                self.assertNotIn(private,csv.data)
        limited = sorted(sms+mail)
        self.assertEqual(grant(limited,full).status_code,200)
        self.assertNotIn('mensaje', query().json['rows'][0])
        self.assertNotIn('destinatario',query('read_mail').json['rows'][0])
        self.assertEqual(grant([],limited).status_code,200)
        self.assertEqual(query('read_mail').status_code,403)
        self.assertEqual(query().status_code, 403)
        rights = [[k,str(member)] for k in sorted(a.access_policy.REPORTS)]
        self.assertEqual(grant(rights).status_code, 200)
        for kind, _ in rights:
            self.assertEqual(query(kind,'all').status_code, 200)
            self.assertEqual(query(kind).status_code, 200)
        self.assertIn('no-store', query().headers['Cache-Control'])
        for flag in (0, 1):
            response = manager.put('/api/users/'+str(member), json={'is_active': flag})
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(query().status_code, 403)
            self.assertEqual(query(mid='all').status_code, 403)
        self.assertEqual(grant(sms).status_code, 200)
        self.assertEqual(root.put('/api/users/'+str(member), json={'team_creator_id':other}).status_code, 200)
        self.assertEqual(query().status_code, 403)
        self.assertEqual(manager.get(path).json['rights'], [])
        self.assertEqual(manager.delete('/api/users/'+str(user['id'])).status_code, 200)
        self.assertEqual(c.get(report).status_code, 401)


if __name__ == '__main__':
    unittest.main()
