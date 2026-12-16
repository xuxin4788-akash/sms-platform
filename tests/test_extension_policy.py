"""Account lifecycle and extension ownership, with a real PostgreSQL race."""
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import test_access_policy as base


class ExtensionPolicy(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET session_token='test' WHERE role='admin'")
            root = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']

            def add(name, role, team=None, number=None):
                return db.execute("""INSERT INTO users(username,password_hash,role,team_creator_id,
                    extnumber,country,session_token) VALUES (?,?,?,?,?,'mx','test')""",
                    (name, a.hash_password('test1234'), role, team, number)).lastrowid

            team = add('team', 'team_admin')
            other = add('other', 'team_admin')
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES(?,?,?)", (team,team,'{"voice_countries":["mx"]}'))
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES(?,?,?)", (other,other,'{"voice_countries":["mx"]}'))
            first = add('first', 'team_member', team, '7001')
            second = add('second', 'team_member', other)
            promote = add('promote', 'team_member', team)
            db.execute("INSERT INTO extensions(country,extnumber,assigned_to) VALUES ('mx','7001',?),('co','7001',?)",
                       (first, second))
            db.commit()
            pg = db.db_type == 'postgres'

        def client(uid):
            c = a.app.test_client()
            with c.session_transaction() as sess:
                sess.update(user_id=uid, session_token='test')
            return c

        manager = client(team)
        admin = client(root)
        users = '/api/users'
        path = users + '/' + str(first)
        self.assertEqual(manager.put(path, json=dict(release_extension=True, expected_extension='old')).status_code, 409)
        self.assertEqual(manager.put(path, json=dict(release_extension=True, expected_extension='7001')).status_code, 200)
        with a.app.app_context():
            db = a.get_db()
            owners = {r['country']: r['assigned_to'] for r in db.execute(
                "SELECT country,assigned_to FROM extensions WHERE extnumber='7001'").fetchall()}
            self.assertEqual(owners, {'mx': None, 'co': second})
            self.assertFalse(a._voice_binding_valid(db, dict(id=first,extnumber='7001'), 'co', {}))
            self.assertFalse(a._voice_binding_valid(db, dict(id=first,extnumber='7001'), 'ar', {}))
            self.assertTrue(a._voice_binding_valid(db, dict(id=first,extnumber='uncatalogued'), 'ar', {}))

        promoted = users + '/' + str(promote)
        self.assertEqual(admin.put(promoted, json=dict(role='team_admin',country='mx')).status_code, 200)
        self.assertNotIn(promote, [r['id'] for r in manager.get(users).json['users']])
        self.assertEqual(manager.put(promoted, json=dict(full_name='changed')).status_code, 403)
        self.assertEqual(client(promote).get(users).status_code, 401)
        promoted_client = a.app.test_client()
        promoted_client.post('/api/auth/login', json=dict(username='promote', password='test1234'))
        self.assertEqual(promoted_client.get(users).json['users'], [])

        # Force a stale choice. A failed claim must roll back the account edit and creation.
        with patch.object(a, 'allocate_extension', return_value='absent'):
            self.assertEqual(manager.put(path, json=dict(assign_extension=True,full_name='bad')).status_code, 409)
            self.assertEqual(manager.post(users, json=dict(username='bad',country='mx',assign_extension=True)).status_code, 409)
        with a.app.app_context():
            db = a.get_db()
            row = db.execute('SELECT full_name,extnumber FROM users WHERE id=?', (first,)).fetchone()
            self.assertFalse(row['extnumber'])
            self.assertNotEqual(row['full_name'], 'bad')
            self.assertIsNone(db.execute("SELECT id FROM users WHERE username='bad'").fetchone())
            db.execute("INSERT INTO extensions(country,extnumber) VALUES ('mx','7002'),('mx','7004')")
            db.commit()

        claim = a._extensions_mark_assigned
        with patch.object(a, '_extensions_mark_assigned') as mock:
            # Delegate the second call to the real implementation.
            mock.side_effect = lambda *args, **kw: mock.call_count > 1 and claim(*args, **kw)
            result = manager.post(users + '/bulk', json=dict(country='mx',assign_extensions=True,
                                  users=[dict(username='lost'),dict(username='won')]))
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(result.json['error_count'], 1)
        self.assertEqual([r['username'] for r in result.json['created']], ['won'])
        self.assertEqual(manager.get(users+'?search=lost').json['users'], [])

        if pg:
            with a.app.app_context():
                db = a.get_db()
                db.execute("INSERT INTO extensions(country,extnumber) VALUES ('mx','7003')")
                db.commit()
            gate = threading.Barrier(2, timeout=10)
            def pick(**kwargs):
                gate.wait()
                return '7003'
            def assign(pair):
                leader, uid = pair
                return client(leader).put(users+'/'+str(uid), json=dict(assign_extension=True)).status_code
            with patch.object(a, 'allocate_extension', side_effect=pick), ThreadPoolExecutor(2) as pool:
                statuses = list(pool.map(assign, [(team,first), (other,second)]))
            self.assertEqual(sorted(statuses), [200,409])
            with a.app.app_context():
                db = a.get_db()
                rows = db.execute("SELECT id FROM users WHERE extnumber='7003'").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]['id'], db.execute(
                    "SELECT assigned_to FROM extensions WHERE extnumber='7003'").fetchone()['assigned_to'])
