"""Verify account archival through the real routes and reporting queries."""
import os
import unittest
import uuid

import voice_test_util as V


class ArchiveTest(unittest.TestCase):
    def test_sqlite_upgrade(self):
        import sqlite3
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript('''
            PRAGMA foreign_keys=ON;
            CREATE TABLE users(id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL, deleted_at TIMESTAMP);
            CREATE INDEX by_deleted ON users(deleted_at);
            CREATE TABLE history(owner INTEGER REFERENCES users(id));
            INSERT INTO users VALUES(17,'reused','2026-01-01');
            INSERT INTO history VALUES(17);
        ''')
        V.A._sqlite_login_index(db)
        V.A._sqlite_login_index(db)
        db.execute("INSERT INTO users(username) VALUES ('reused')")
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute("INSERT INTO users(username) VALUES ('reused')")
        self.assertEqual(db.execute("SELECT owner FROM history").fetchone(),(17,))
        self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(),[])
        self.assertEqual(db.execute('PRAGMA foreign_keys').fetchone(),(1,))
        self.assertIn('by_deleted',[r[1] for r in db.execute('PRAGMA index_list(users)')])

    def test_sqlite(self):
        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        self.check_archive(a)

    @unittest.skipUnless(os.getenv('TEST_POSTGRES_URL'), 'requires dedicated test PostgreSQL')
    def test_postgres(self):
        import psycopg2
        a = V.A
        url = os.environ['TEST_POSTGRES_URL']
        schema = 'archive_' + uuid.uuid4().hex
        conn = psycopg2.connect(url)
        conn.autocommit = True
        old_url, old_pool = a.app.config['DATABASE_URL'], a._pg_pool
        with conn.cursor() as cur:
            cur.execute('CREATE SCHEMA ' + schema)
        try:
            a._pg_pool = None
            a.app.config['DATABASE_URL'] = url + ('&' if '?' in url else '?') + 'options=-csearch_path%3D' + schema
            a.init_db()
            self.check_archive(a)
        finally:
            if a._pg_pool is not None and a._pg_pool is not old_pool:
                a._pg_pool.closeall()
            a.app.config['DATABASE_URL'], a._pg_pool = old_url, old_pool
            with conn.cursor() as cur:
                cur.execute('DROP SCHEMA ' + schema + ' CASCADE')
            conn.close()

    def check_archive(self, a):
        with a.app.app_context():
            db = a.get_db()
            pwd = a.hash_password('sample123')
            def add(name, role='team_member', team=None):
                db.execute("""INSERT INTO users(username,password_hash,role,country,team_creator_id)
                              VALUES (?,?,?,'mx',?)""", (name, pwd, role, team))
                return db.execute("SELECT id FROM users WHERE username=?", (name,)).fetchone()['id']
            admin = add('boss', 'admin')
            leader = add('leader', 'team_admin')
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES(?,?,?)",
                       (leader,leader,'{"voice_countries":["mx"],"sms_countries":[]}'))
            first = add('first', team=leader)
            second = add('second', team=leader)
            other = add('other')
            db.execute("""UPDATE users SET permissions='["contacts"]' WHERE id=?""", (first,))
            db.execute("""INSERT INTO business_access(uid,team_id,settings)
                          VALUES (?,?,'{"sms_country":"pe"}')""", (first,leader))
            db.execute("""INSERT INTO infinity_cdr(source,call_key,country,started_at,extension,
                          answered,seconds,raw_json,binding,account_id,account_name,team_id,team_name)
                          VALUES ('test','old','mx',CURRENT_TIMESTAMP,'99001',1,60,'{}',
                          'matched',?,'first',?,'leader')""",(first,leader))
            for uid in (first, second, None):
                db.execute("""INSERT INTO sms_records(phone,content,status,billed_segments,created_by)
                              VALUES ('123','sample','sent',2,?)""", (uid,))
            for uid in (first, second):
                db.execute("UPDATE users SET extnumber=? WHERE id=?", (str(uid), uid))
                db.execute("INSERT INTO extensions(extnumber,assigned_to) VALUES (?,?)", (str(uid), uid))
                db.execute("INSERT INTO email_records(recipient_email,status,created_by) VALUES ('a@example.org','sent',?)", (uid,))
                db.execute("""INSERT INTO voice_records(phone,script,status,price,created_by)
                              VALUES ('123','sample','completed',1,?)""", (uid,))
            a.set_sms_unit_price(0.25, db)
            db.commit()

        def login(name):
            c = a.app.test_client()
            self.assertEqual(c.post('/api/auth/login', json=dict(username=name, password='sample123')).status_code, 200)
            return c

        root, manager, staff = map(login, ('boss', 'leader', 'first'))
        def report():
            data = root.get('/api/admin/unified-stats').get_json()
            rows = {r['team_admin_username']: r for r in data['all_teams_list']}
            return rows['leader'], rows[''], root.get('/api/admin/settlement').get_json()

        team, pool, before = report()
        self.assertEqual((team['member_count'], team['total'], pool['total']), (3, 2, 1))
        self.assertGreater(team['total_cost'], 0)
        self.assertEqual(root.delete(f'/api/users/{leader}').status_code, 400)
        self.assertEqual(manager.delete(f'/api/users/{other}').status_code, 403)
        self.assertEqual(manager.delete(f'/api/users/{first}').status_code, 200)
        self.assertEqual(staff.get('/api/auth/me').status_code, 401)
        self.assertEqual(staff.post('/api/auth/login', json=dict(username='first', password='sample123')).status_code, 401)
        self.assertEqual(root.put(f'/api/users/{first}', json={'is_active': True}).status_code, 404)
        self.assertEqual(root.delete(f'/api/users/{first}').status_code, 404)
        result = manager.post('/api/users/bulk-delete', json={'ids': [second, second, other, leader]}).get_json()
        self.assertEqual((result['deleted_count'], result['error_count']), (1, 3))
        for client in (manager, root):
            self.assertFalse({first, second} & {u['id'] for u in client.get('/api/users').json['users']})
        with a.app.app_context():
            db = a.get_db()
            archived = db.execute("SELECT * FROM users WHERE deleted_at IS NOT NULL").fetchall()
            self.assertEqual({r['id'] for r in archived}, {first, second})
            for row in archived:
                self.assertEqual((row['team_creator_id'], row['deleted_by']), (leader, leader))
                self.assertTrue(row['deleted_at'])
                self.assertFalse(row['is_active'] or row['session_token'] or row['extnumber'])
            self.assertFalse(db.execute('SELECT id FROM extensions WHERE assigned_to IS NOT NULL').fetchall())
            self.assertFalse({first, second} & {r['id'] for r in a._users_for_export(dict(role='admin',id=admin))})
        # Startup migrations must also preserve archive state and attribution.
        with a.app.app_context():
            a.init_db()
        usage = manager.get('/api/admin/user-usage').get_json()
        self.assertEqual(usage['summary']['total_users'], 1)
        self.assertEqual(usage['team_summary'][0]['member_count'], 1)
        self.assertEqual(usage['team_summary'][0]['total'], 2)
        self.assertEqual({r['user_id'] for r in usage['users'] if r['archived']}, {first, second})
        self.assertEqual(root.get('/api/admin/team-stats').json['summary']['total_members'], 1)
        now, same_pool, after = report()
        self.assertEqual(now, dict(team, member_count=1))
        self.assertEqual(pool, same_pool)
        self.assertEqual(after['summary'], dict(before['summary'], member_count=before['summary']['member_count']-2))
        for uid in (first, second):
            account = next(r for r in after['accounts'] if r['user_id'] == uid)
            self.assertEqual((account['archived'], account['team_id'], account['mail_sent'],
                              account['voice_completed'], account['sms_segments']),
                             (True, leader, 1, 1, 2))
        # Reuse through each creation path. The archive remains untouched.
        from io import BytesIO
        from openpyxl import Workbook
        new = dict(username='first',password='newpass1',country='mx')
        self.assertEqual(manager.post('/api/users',json=new).status_code,201)
        self.assertEqual(manager.post('/api/users',json=new).status_code,409)
        self.assertEqual(staff.post('/api/auth/login',json=dict(username='first',password='sample123')).status_code,401)
        self.assertEqual(staff.post('/api/auth/login',json=new).status_code,200)
        fresh = staff.get('/api/auth/me').json['user']['id']
        self.assertNotEqual(first,fresh)
        self.assertEqual(manager.put('/api/users/'+str(fresh),json=dict(is_active=False)).status_code,200)
        self.assertEqual(manager.post('/api/users',json=new).status_code,409)
        self.assertEqual(manager.delete('/api/users/'+str(fresh)).status_code,200)
        with a.app.app_context():
            db = a.get_db()
            db.execute("INSERT INTO extensions(country,extnumber) VALUES ('mx','99001')")
            db.commit()
        batch = manager.post('/api/users/bulk',json=dict(users=[new,new],assign_extensions='eligible'))
        self.assertEqual(batch.status_code,409)  # shortage preflight, nothing allocated
        batch = manager.post('/api/users/bulk',json=dict(users=[new],assign_extensions='eligible')).json
        fresh_id = batch['created'][0]['id']
        self.assertNotIn(fresh_id,(first,fresh))
        book = Workbook()
        book.active.append(['usuario','pais'])
        book.active.append(['second','mx'])
        f = BytesIO()
        book.save(f)
        f.seek(0)
        imported = manager.post('/api/users/bulk-import',data={'file':(f,'users.xlsx')}).json
        second_id = imported['created'][0]['id']
        self.assertNotEqual(second_id,second)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET country='pe' WHERE id=?", (second_id,))
            db.commit()
            a.init_db()
            db = a.get_db()
            self.assertEqual(db.execute("SELECT country FROM users WHERE id=?", (second_id,)).fetchone()['country'],'pe')
            self.assertEqual(db.execute("SELECT assigned_to FROM extensions WHERE extnumber='99001'").fetchone()['assigned_to'],fresh_id)
            self.assertEqual(db.execute("SELECT COUNT(*) n FROM users WHERE username='first' AND deleted_at IS NULL").fetchone()['n'],1)
            self.assertEqual(db.execute("SELECT account_id FROM infinity_cdr WHERE call_key='old'").fetchone()['account_id'],first)
            self.assertNotEqual(db.execute("SELECT permissions FROM users WHERE id=?", (fresh_id,)).fetchone()['permissions'],'["contacts"]')
            self.assertNotIn('sms_country',a.business_policy.load(db,fresh_id))
            for table in ('sms_records','email_records','voice_records'):
                self.assertEqual(db.execute(f"SELECT COUNT(*) n FROM {table} WHERE created_by IN (?,?)",(fresh_id,second_id)).fetchone()['n'],0)
        _,_,reused = report()
        for uid in (first,second):
            account = lambda data: next(row for row in data['accounts'] if row['user_id']==uid)
            self.assertEqual(account(after),account(reused))
        for key,value in after['summary'].items():
            if key != 'member_count':
                self.assertEqual(reused['summary'][key],value,key)
        result = manager.post('/api/users/bulk-delete',json={'ids':[fresh_id,second_id]}).json
        self.assertEqual(result['deleted_count'],2)
        self.assertEqual(root.delete(f'/api/users/{leader}').status_code, 200)
        self.assertEqual(report()[0], dict(team, member_count=0))
        self.assertEqual(root.post('/api/users', json=dict(username='fresh', team_creator_id=leader)).status_code, 400)


if __name__ == '__main__':
    unittest.main()
