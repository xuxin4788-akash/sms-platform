"""Contact paging semantics on SQLite and PostgreSQL, using the real route."""
from datetime import datetime, timedelta, timezone

import test_access_policy as base


class ContactPage(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()

            def user(name, team=None):
                role = 'team_member' if team else 'team_admin'
                db.execute("""INSERT INTO users(username,password_hash,role,country,team_creator_id,session_token)
                              VALUES (?,'unused',?,'mx',?,'test')""", (name,role,team))
                return db.execute('SELECT id FROM users WHERE username=?',(name,)).fetchone()['id']

            team = user('lead')
            member = user('worker',team)
            peer = user('peer',team)
            outsider = user('elsewhere')
            db.execute("INSERT INTO contact_groups(name,created_by) VALUES('shared',?)",(team,))
            gid = db.execute("SELECT id FROM contact_groups WHERE name='shared'").fetchone()['id']
            for name,phone,owner in [('A','+52 5512345678',member),('B','123',member),
                                     ('C','55-1234-5678',member),('D','456',member),
                                     ('E','123',peer),('F','123',outsider)]:
                db.execute("""INSERT INTO contacts(name,phone,email,created_by,group_id,created_at)
                              VALUES (?,?,' X@Example.test ',?,?,'2025-01-01')""",(name,phone,owner,gid))
            for owner,phone in [(member,'5512345678'),(member,'+52-5512345678'),(member,'123'),
                                (peer,'123'),(outsider,'123')]:
                db.execute("INSERT INTO sms_records(created_by,phone,content) VALUES (?,?,'x')",(owner,phone))
                db.execute("""INSERT INTO voice_records(created_by,phone,script,duration,status)
                              VALUES (?,?,'x',11,'completed')""",(owner,phone))
                db.execute("""INSERT INTO email_records(created_by,recipient_email,subject,body)
                              VALUES (?,'x@example.TEST','x','x')""",(owner,))
            db.execute("""INSERT INTO voice_records(created_by,phone,script,duration,status)
                          VALUES (?,'123','x',99,'failed')""",(member,))
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            for table in ('sms_records','voice_records','email_records'):
                for owner, days in [(member,179),(peer,181)]:
                    db.execute(f"UPDATE {table} SET created_at=? WHERE created_by=?",
                               ((now-timedelta(days=days)).isoformat(' '),owner))
            db.commit()

        def fetch(query='',uid=member):
            c = a.app.test_client()
            with c.session_transaction() as sess:
                sess.update(user_id=uid,role='team_member' if uid==member else 'team_admin',session_token='test')
            res = c.get('/api/contacts?'+query)
            self.assertEqual(res.status_code,200,res.data)
            for row in res.json['contacts']:
                self.assertNotIn('_filtered_total',row)
            return res.json

        def names(data):
            return ''.join(r['name'] for r in data['contacts'])

        full = fetch()
        self.assertEqual(names(full),'DBCA')
        self.assertEqual([(r['sms_count'],r['call_count'],r['talk_time'],r['email_count'])
                          for r in full['contacts']],[(0,0,0,3),(1,2,11,3),(2,2,22,3),(2,2,22,3)])
        for sort,expected in [('calls_asc','DBCA'),('calls_desc','CABD'),('sms_asc','DBCA'),
                              ('sms_desc','CABD'),('newest','DCBA'),('invalid','DBCA')]:
            pages = [fetch(f'sort={sort}&per_page=2&page={i}') for i in (1,2,3)]
            self.assertEqual(''.join(map(names,pages)),expected)
            self.assertTrue(all((p['total'],p['total_pages'])==(4,2) for p in pages))
        self.assertEqual(names(fetch(f'group_id={gid}',team)),'DEBCA')
        self.assertEqual(names(fetch('sms_min=2&calls_max=2')),'CA')
        self.assertEqual(names(fetch('contact_id='+str(full['contacts'][1]['id']))),'B')
        self.assertEqual(names(fetch('search=5678&calls_min=2&sort=newest')),'CA')
        self.assertEqual(names(fetch('search=elsewhere')),'')
        self.assertEqual(names(fetch('calls_max=0&sms_max=0')),'D')
        filtered = 'sort=newest&sms_max=1&calls_min=1&per_page=1'
        self.assertEqual(names(fetch(filtered)),'B')
        empty = fetch(filtered+'&page=2')
        self.assertEqual((empty['total'],empty['contacts']),(1,[]))
        self.assertEqual(fetch('calls_min=50')['total'],0)
