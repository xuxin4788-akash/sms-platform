"""Scoped filters on SQLite and PostgreSQL, using disposable fixtures only."""
import io

import test_access_policy as base


class FilterMatrix(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET session_token='ok' WHERE role='admin'")
            root = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']

            def create(name, team=None):
                db.execute("""INSERT INTO users(username,role,team_creator_id,password_hash,session_token)
                              VALUES (?,?,?,'x','ok')""",
                           (name, 'team_member' if team else 'team_admin', team))
                return db.execute('SELECT id FROM users WHERE username=?', (name,)).fetchone()['id']

            left, right = create('left'), create('right')
            member, peer = create('worker-a', left), create('worker-b', right)
            db.execute("INSERT INTO contact_groups(name,created_by) VALUES('sample',?)", (left,))
            group = db.execute("SELECT id FROM contact_groups WHERE name='sample'").fetchone()['id']
            for n in range(502):
                db.execute("""INSERT INTO contacts(name,phone,email,created_by,group_id)
                              VALUES (?,?,?,?,?)""", ('name'+str(n), str(n), 'duplicate@example.org' if n<2 else '',
                                                       peer if not n else member, group))
            db.execute("""INSERT INTO email_replies(sender_email,subject,created_by)
                          VALUES ('duplicate@example.org','test',?)""", (member,))
            for owner, stamp in [(member, '2021-01-02 03:59:59'), (member, '2021-01-02 04:00:00'),
                                 (peer, '2021-01-02 03:00:00')]:
                db.execute("""INSERT INTO sms_records(phone,content,created_by,status,created_at)
                              VALUES ('123','sample',?,'sent',?)""", (owner, stamp))
            db.commit()

        def client(uid, role):
            c = a.app.test_client()
            with c.session_transaction() as session:
                session.update(user_id=uid, role=role, session_token='ok')
            return c

        manager, admin = client(left, 'team_admin'), client(root, 'admin')
        stats = '/api/sms/statistics'
        worker = client(member, 'team_member')
        self.assertEqual(manager.get(stats).json['total_promises'], 0)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE contacts SET next_follow_up_at='2030-01-01 10:00:00' WHERE name IN ('name0','name1')")
            if db.db_type != 'postgres':
                db.execute("UPDATE contacts SET next_follow_up_at=? WHERE name='name2'", (' \t　',))
            db.commit()
        self.assertTrue(manager.get(stats).json['cached'])
        for viewer, selected, contacts, promises in [
                (admin, None, 502, 2), (admin, peer, 1, 1), (manager, None, 501, 1),
                (manager, left, 0, 0), (manager, member, 501, 1), (worker, None, 501, 1)]:
            result = viewer.get(stats, query_string={'user_id': selected} if selected else {})
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual((result.json['total_contacts'], result.json['total_promises']), (contacts, promises))
        for viewer in (manager, worker):
            self.assertEqual(viewer.get(stats, query_string={'user_id': peer}).status_code, 403)
        for c, expected in [(manager, [member]), (admin, [peer, member])]:
            query = dict(role='team_member', search='worker')
            users = c.get('/api/users', query_string=query).json['users']
            self.assertEqual([u['id'] for u in users], expected)
            if a.OPENPYXL_AVAILABLE:
                import openpyxl
                response = c.get('/api/users/export', query_string=query)
                book = openpyxl.load_workbook(io.BytesIO(response.data))
                self.assertEqual([r[0] for r in list(book.active.values)[1:]], expected)
            start = dict(date_from='2021-01-01', date_to='2021-01-01')
            daily = c.get('/api/admin/team-daily-stats', query_string=start).json
            self.assertEqual([r['day'] for r in daily['daily_stats']], ['2021-01-01'])
            usage = c.get('/api/admin/user-usage', query_string=start).json
            self.assertEqual(usage['summary']['total_all'], daily['total'])
            self.assertEqual(daily['total'], len(expected))
            self.assertEqual(c.get('/api/admin/team-daily-stats?date_from=&date_to=').json['total'], len(expected)+1)

        self.assertEqual(manager.get('/api/groups').json['groups'][0]['contact_count'], 501)
        for mode, expected in [('sms', 501), ('email', 1)]:
            picker = manager.get('/api/contacts', query_string=dict(picker=mode, group_id=group)).json
            self.assertEqual(len(picker['contacts']), expected)
            self.assertNotIn('name0', [r['name'] for r in picker['contacts']])
        replies = manager.get('/api/email/replies?search=test&unread_only=1').json
        self.assertEqual(replies['total'], 1)
        self.assertEqual(replies['replies'][0]['contact_name'], 'name1')
        result = manager.get('/api/contacts?search=duplicate%40example.org').json
        self.assertEqual(result['total'], 1)
        self.assertEqual(result['contacts'][0]['name'], 'name1')
        self.assertEqual(manager.get('/api/contacts?group_id=bad').status_code, 400)
        self.assertEqual(manager.get('/api/admin/unified-stats?user_id='+str(peer)).status_code, 403)
        self.assertEqual(manager.get('/api/sms/statistics?user_id=bad').status_code, 400)
        for path in ['sms/records', 'email/records', 'activity', 'admin/team-daily-stats']:
            for suffix in ['date_from=bad', 'date_from=2021-01-02&date_to=2021-01-01']:
                self.assertEqual(manager.get('/api/'+path+'?'+suffix).status_code, 400)
        result = admin.get('/api/admin/work-quality?team='+str(left)).json
        self.assertTrue({left, right} <= {t['team_id'] for t in result['team_choices']})
        self.assertEqual({t['team_id'] for t in result['teams']}, {left})
        self.assertEqual(result['summary']['accounts'], len(result['accounts']))
