import re
from pathlib import Path
import test_access_policy as base


class SidebarTest(base.PolicyTest):
    def check_policy(self, a):
        pages = re.findall(r'data-page="([^"]+)"', Path('templates/index.html').read_text())
        self.assertEqual(len(pages), 31)
        self.assertCountEqual(pages, a.ROLE_MENU_IDS)
        with a.app.app_context():
            db = a.get_db()
            for role in ('team_member', 'data_agent', 'team_admin'):
                db.execute("INSERT INTO users(username,password_hash,role) VALUES (?,'x',?)",(role,role))
            db.execute("UPDATE users SET session_token='demo'")
            ids = {u['role']:u['id'] for u in db.execute('SELECT id,role FROM users').fetchall()}
            db.commit()
        def login(role):
            client = a.app.test_client()
            with client.session_transaction() as sess:
                sess.update(user_id=ids[role],session_token='demo',role=role)
            return client
        admin = login('admin')
        with a.app.app_context():
            for role in ('admin','data_agent'):
                a._setting_set('sidebar.role.'+role, '["voice-cdr"]')
                self.assertEqual(a._role_menu(role), ['voice-cdr','agent-report'])
        url = '/api/role-permissions'
        self.assertEqual(admin.post(url,json=dict(role='custom',label='Test',menu=pages)).status_code,201)
        self.assertEqual(admin.put(url+'/team_member',json=dict(menu=['bad'])).status_code,400)
        for role in ids:
            client = login(role)
            for selected in ([],pages):
                result = admin.put(url+'/'+role,json=dict(menu=selected))
                self.assertEqual(result.status_code,200,result.data)
                self.assertEqual(client.get('/api/auth/me').json['user']['sidebar'],selected)
            if role != 'admin':
                self.assertEqual(client.put(url+'/admin',json=dict(menu=[])).status_code,403)
                self.assertEqual(client.get('/api/admin/settlement').status_code,403)
                perms = client.get('/api/auth/me').json['user']['permissions']
                self.assertFalse(set(perms) & a.ADMIN_ONLY_PAGES)
                if role == 'data_agent':
                    self.assertEqual(perms,['agent-report'])
        for role in admin.get(url).json['roles']:
            if role['role'] == 'group-lead':
                self.assertTrue(role['is_builtin'])
                self.assertCountEqual(role['menu'], ['voice-cdr','agent-report'])
            else:
                self.assertEqual(role['menu'],pages)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET permissions='[]' WHERE role='team_member'")
            db.commit()
        self.assertIsNone(login('team_member').get('/api/auth/me').json['user']['sidebar'])
        self.assertEqual(admin.delete(url+'/custom').status_code,200)
        with a.app.app_context():
            self.assertIsNone(a._role_menu('custom'))
