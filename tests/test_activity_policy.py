"""Activity options, results and exports must agree on the team."""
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
