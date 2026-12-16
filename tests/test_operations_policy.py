"""Settlement, monitoring and multi-account policy changes on both databases."""
import test_access_policy as base


class OperationsTest(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET session_token='test' WHERE role='admin'")
            admin = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']

            def add(name, team=None):
                return db.execute("""INSERT INTO users(username,password_hash,role,country,team_creator_id,session_token)
                    VALUES (?,'unused',?,'mx',?,'test')""",
                    (name, 'team_admin' if team is None else 'team_member', team)).lastrowid

            leader = add('one')
            first, second = add('first', leader), add('second', leader)
            outside = add('outside', add('two'))
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES(?,?,?)", (leader,leader,'{"voice_countries":["mx"]}'))
            archive = add('archive', leader)
            db.execute("UPDATE users SET deleted_at=CURRENT_TIMESTAMP,is_active=0 WHERE id=?", (archive,))
            db.execute("INSERT INTO email_config(is_active,unit_price) VALUES(FALSE,0)")
            for uid in (first, None):
                db.execute("INSERT INTO email_records(recipient_email,status,created_by) VALUES('a@example.com','sent',?)", (uid,))
            for status, uid in [('completed', first),('busy', second),('pending', second),('completed',None)]:
                db.execute("""INSERT INTO voice_records(phone,script,status,country,price,created_by)
                              VALUES ('000','test',?,'mx',0.25,?)""", (status,uid))
            for uid in (first, admin, archive, None):
                db.execute("""INSERT INTO sms_records(phone,content,status,billed_segments,created_by)
                              VALUES ('000','test','sent',10,?)""",(uid,))
            db.execute("""INSERT INTO sms_records(phone,content,status,billed_segments,api_msg)
                          VALUES ('000','test','sent',5,'envio simulado')""")
            db.execute("INSERT INTO voice_configs(name,country) VALUES ('Mexico','mx') ON CONFLICT(country) DO NOTHING")
            db.execute("""UPDATE voice_configs SET api_domain='test.invalid',voice_appid='test',
                       provider='infin8linx',voice_accesskey='test',is_active=1 WHERE country='mx'""")
            db.execute("INSERT INTO extensions(country,extnumber,assigned_to) VALUES ('mx','992211',?)",(first,))
            db.execute("UPDATE users SET extnumber='992211' WHERE id=?",(first,))
            db.commit()

        def login(uid):
            c = a.app.test_client()
            with c.session_transaction() as session:
                session.update(user_id=uid, session_token='test')
            return c

        root, manager, member = map(login, (admin,leader,first))
        ops = '/api/admin/operations'
        def staff():
            rows = root.get(ops+'?view=staff').json['rows']
            return {r['id']:dict(id=r['id'], version=r['version']) for r in rows}
        def batch(client, rows, field='sms', value=False):
            return client.put(ops+'/staff',json=dict(members=rows,field=field,value=value))
        initial = staff()
        self.assertNotIn(archive, initial)
        pair = [initial[first],initial[second]]
        for c in (manager,member):
            self.assertEqual(batch(c,pair).status_code,403)
        self.assertEqual(batch(root,pair+[initial[outside]]).status_code,409)
        self.assertEqual(batch(root,pair,'sms_country','co').status_code,400)
        self.assertEqual(batch(root,pair,'sms_limit',True).status_code,400)
        self.assertEqual(batch(root,pair[:1]*2).status_code,400)
        self.assertEqual(batch(root,pair,'sms_limit',17).status_code,400)
        self.assertEqual(staff(),initial)
        self.assertEqual(batch(root,pair,'mail_limit',17).json,dict(changed=2))
        self.assertEqual(batch(root,pair).status_code,409)
        new = staff()
        self.assertEqual(batch(root,[new[first],initial[second]]).status_code,409)
        self.assertEqual(new, staff())
        self.assertEqual(batch(root,[new[first],new[second]]).json,dict(changed=2))
        self.assertEqual(member.post('/api/sms/send',json={}).status_code,403)
        self.assertEqual(len(root.get(ops+'?view=audit').json['rows']),4)
        def current_pair():
            people = staff()
            return [people[first],people[second]]
        self.assertEqual(batch(root,current_pair(),'voice',False).json,dict(changed=2))
        disabled = current_pair()
        self.assertEqual(batch(root,disabled,'voice',True).status_code,409)
        self.assertEqual(current_pair(),disabled)
        self.assertEqual(batch(root,disabled[:1],'voice',True).json,dict(changed=1))
        self.assertEqual(batch(root,current_pair(),'mail_limit',35).json,dict(changed=2))
        self.assertEqual(batch(root,current_pair(),'mail_limit',35).json,dict(changed=0))
        channel = root.get(ops+'?view=channels').json
        self.assertTrue(channel['mail_paused'])
        self.assertEqual(sum(r['total'] for r in channel['rows'] if r['channel']=='SMS'),4)
        voice = next(r for r in channel['rows'] if r['channel']=='Infinity' and r['country']=='mx')
        self.assertEqual((voice['failed'],voice['unanswered'],voice['pending']), (0,1,1))
        self.assertTrue(voice['oldest'])
        path = '/api/admin/settlement'
        self.assertEqual(root.get(path+'?date_from=2026-02-30').status_code,400)
        result = root.get(path).json
        self.assertTrue(result['review']['balanced'])
        self.assertEqual(result['review']['unowned_mail_sent'],1)
        self.assertEqual(result['review']['unowned_calls'],1)
        self.assertEqual(result['summary']['voice_cost'],0.25)
        self.assertEqual(result['summary']['sms_segments'],40)
        self.assertEqual(result['outside_teams']['sms_segments'],10)
        self.assertEqual(result['pool']['sms_segments'],10)
        self.assertEqual(sum(t['sms_segments'] for t in result['teams']),20)
