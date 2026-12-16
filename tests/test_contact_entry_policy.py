"""No production data or external services."""
import test_access_policy as base


class QuickEntry(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            def add(name, role, team=None):
                db.execute("""INSERT INTO users(username,password_hash,role,country,team_creator_id,session_token)
                              VALUES (?,'unused',?,'mx',?,'test')""", (name,role,team))
                return db.execute('SELECT id FROM users WHERE username=?',(name,)).fetchone()['id']
            leader = add('leader','team_admin')
            other = add('other','team_admin')
            member = add('member','team_member',leader)
            agent = add('agent','data_agent',leader)
            for app, owner in [('Local',leader), ('Public',None), ('Foreign',other)]:
                db.execute('INSERT INTO email_app_senders(app_name,team_creator_id) VALUES (?,?)',(app,owner))
            for name, owner in [('yes',leader),('no',other)]:
                db.execute('INSERT INTO contact_groups(name,created_by) VALUES (?,?)',(name,owner))
            groups={r['name']:r['id'] for r in db.execute('SELECT name,id FROM contact_groups').fetchall()}
            db.execute("""INSERT INTO contacts(name,phone,app_name,created_by)
                        VALUES ('hidden','+525512345678','Public',?)""",(other,))
            db.commit()
        def post(rows, confirm=False, owner=member, **kw):
            client = a.app.test_client()
            with client.session_transaction() as session:
                session.update(user_id=owner, session_token='test')
            return client.post('/api/contacts/quick',json=dict(rows=rows,confirm=confirm,**kw))
        def contacts():
            with a.app.app_context():
                return [dict(r) for r in a.get_db().execute(
                    'SELECT * FROM contacts WHERE created_by=? ORDER BY id',(member,)).fetchall()]
        row = dict(name='Ana',phone='55 1234 5678',app_name='public',amount='$1,250.40',discount_amount='10,25')
        self.assertEqual(post([row],True,agent).status_code,403)
        self.assertEqual(post([row],True,group_id=groups['no']).status_code,403)
        self.assertEqual(post([dict(row,created_by=other)],True).status_code,400)
        self.assertEqual(post([row]*201,True).status_code,400)
        for k,v in [('amount','1,234'),('phone','111'),('name',''),('email','invalid'),
                    ('payment_link','javascript:alert(1)'),('app_name','Foreign')]:
            res=post([row,dict(row,**{k:v})],True)
            self.assertIn(k,res.json['rows'][1]['errors'])
        result=post([row,dict(row,phone='+525512345678')]).json['rows']
        self.assertFalse(result[0]['errors'])
        self.assertEqual(result[0]['row']['phone'],'+525512345678')
        self.assertEqual(result[1]['errors'],['duplicate'])
        self.assertFalse(contacts())
        rows=[row,dict(row,app_name='local'),dict(row,phone='0051912345678')]
        self.assertEqual(post(rows,True,group_id=groups['yes']).status_code,201)
        self.assertEqual(post(rows,True).json['rows'][0]['errors'],['existing'])
        saved=contacts()
        self.assertEqual([r['app_name'] for r in saved],['Public','Local','Public'])
        self.assertEqual(saved[0]['group_id'],groups['yes'])
        self.assertEqual(float(saved[0]['amount']),1250.40)
        self.assertEqual(float(saved[0]['discount_amount']),10.25)
        self.assertEqual(saved[-1]['phone'],'+51912345678')
