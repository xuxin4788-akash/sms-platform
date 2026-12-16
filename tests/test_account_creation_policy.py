"""Only synthetic users in disposable SQLite/PostgreSQL databases."""
from test_agent_extensions_policy import seed, sheet
import test_access_policy as base


class AccountCreation(base.PolicyTest):
    def check_policy(self, a):
        team = seed(a)
        client = a.app.test_client()
        with client.session_transaction() as sess:
            sess.update(user_id=team, session_token='test')
        url = '/api/users'
        def single(name):
            return client.post(url, json=dict(username=name, password='sample123'))

        self.assertEqual(single('LeAdEr').status_code, 409)
        self.assertEqual(single('XLS0').status_code, 201)
        excel = client.post(url+'/bulk-import', data={'file': sheet('mx')})
        self.assertEqual((excel.json['created_count'], excel.json['error_count']), (0, 1))
        result = client.post(url+'/bulk', json=dict(users=[
            dict(username=n) for n in ('xls0', 'ÁgEnt', ' áGeNt ')]))
        self.assertEqual((result.json['created_count'], result.json['error_count']), (1, 2))
        self.assertEqual(single('ÁGENT').status_code, 409)
        uid = result.json['created'][0]['id']
        self.assertEqual(client.delete(f'{url}/{uid}').status_code, 200)
        self.assertEqual(single('áGent').status_code, 201)
        with a.app.app_context():
            db = a.get_db()
            old = db.execute('SELECT username, deleted_at FROM users WHERE id=?', (uid,)).fetchone()
            self.assertIsNotNone(old['deleted_at'])
            new = db.execute("SELECT id FROM users WHERE username='áGent' AND deleted_at IS NULL").fetchone()
            self.assertNotEqual(new['id'], uid)
