"""Activity parity and false inactivity regressions on disposable databases."""
import json
import test_access_policy as base


class WorkQuality(base.PolicyTest):
    def check_policy(self, a):
        day = (a.datetime.utcnow()-a.timedelta(hours=28)).date().isoformat()
        lo, hi = a.ve_day_utc_bounds(day, day)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET session_token='ok' WHERE role='admin'")
            root = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']

            def create(name, team=None):
                db.execute("""INSERT INTO users(username,role,team_creator_id,password_hash,session_token,country)
                              VALUES (?,?,?,'x','ok','mx')""",
                           (name, 'team_member' if team else 'team_admin', team))
                return db.execute('SELECT id FROM users WHERE username=?', (name,)).fetchone()['id']

            left, right = create('blue'), create('green')
            callers = [create('operator'+str(i),left) for i in range(9)]
            peer, sender = create('peer',right), create('sender',left)
            db.execute("UPDATE users SET is_active=0 WHERE id=?", (create('disabled',left),))
            db.execute("UPDATE users SET deleted_at=? WHERE id=?", (lo,create('archived',left)))
            db.execute("UPDATE users SET extnumber='800' WHERE id=?", (peer,))
            db.execute("INSERT INTO extensions(country,extnumber,assigned_to) VALUES('mx','800',?)",(peer,))
            for uid in (callers[0],peer,sender):
                db.execute("""INSERT INTO contacts(name,phone,email,created_by)
                    VALUES('shared','1234567890','x@example.org',?)""",(uid,))
            db.execute("INSERT INTO voice_configs(name,country) VALUES('test','mx') ON CONFLICT(country) DO NOTHING")
            db.execute("""UPDATE voice_configs SET provider='infin8linx',api_domain='test.invalid',
                        voice_appid='demo',voice_accesskey='demo',is_active=1 WHERE country='mx'""")
            src = a.infinity_archive.source(a._real_infin8linx_rows()[0])
            db.execute("INSERT INTO infinity_progress VALUES(?,'mx',?,?)",(src,lo,hi))
            for i,uid in enumerate(callers+[peer,peer,peer]):
                db.execute("""INSERT INTO infinity_cdr VALUES
                    (?,?,'mx',?,'700',0,0,?,?,?,'employee',?,'team')""",
                    (src,str(i),(hi if i==11 else lo)+'.000000',json.dumps({'destnumber':'521234567890'}),
                     'unknown' if i==10 else 'matched',uid,right if i>=10 else left))
            db.execute("""INSERT INTO voice_records(phone,script,status,country,price,created_by,created_at)
                VALUES('1234567890','','completed','mx',0,?,?)""",(peer,lo))
            db.execute("""INSERT INTO sms_records(phone,content,created_by,status,created_at,retry_history)
                VALUES('1234567890','test',?,'sent',?,?)""",
                (sender,lo,json.dumps([dict(api_code=3,submitted_at=lo)])))
            db.execute("""INSERT INTO email_records(recipient_email,status,created_by,created_at)
                VALUES('X@example.org','failed',?,?)""",(sender,lo))
            db.commit()

        client = a.app.test_client()
        path = '/api/admin/work-quality?date_from='+day+'&date_to='+day
        with client.session_transaction() as sess:
            sess.update(user_id=left,role='team_admin',session_token='ok')
        own=client.get(path+'&team='+str(right))
        self.assertEqual(own.status_code,200)
        self.assertEqual({r['user_id'] for r in own.json['accounts']},set(callers+[sender]))
        self.assertEqual([t['team_id'] for t in own.json['team_choices']],[left])
        self.assertNotIn('peer',own.text)
        with a.app.app_context():
            db=a.get_db()
            db.execute("UPDATE users SET permissions='[]' WHERE id=?",(left,))
            db.execute('INSERT INTO explicit_menu(uid) VALUES (?)',(left,))
            db.commit()
        self.assertEqual(client.get(path).status_code,403)
        self.assertNotIn('work-quality',client.get('/api/auth/me').json['user']['permissions'])
        with client.session_transaction() as sess:
            sess.update(user_id=peer,role='team_member',session_token='ok')
        self.assertEqual(client.get(path).status_code,403)
        with client.session_transaction() as sess:
            sess.update(user_id=root,role='admin',session_token='ok')
        result = client.get(path).get_json()
        rows = {r['user_id']:r for r in result['accounts']}
        self.assertEqual(set(rows),set(callers+[peer,sender]))
        for uid in callers:
            self.assertEqual(rows[uid]['voice_actions'],1)
            self.assertFalse(rows[uid]['inactive'])
        self.assertEqual(rows[callers[0]]['touched_recent'],1)
        self.assertEqual(rows[peer]['touched_recent'],0)
        self.assertTrue(rows[peer]['inactive'])
        self.assertEqual(rows[sender]['sms_actions'],2)
        self.assertEqual(rows[sender]['mail_actions'],1)
        self.assertEqual(result['summary']['actions_total'],12)
        self.assertEqual(result['summary']['inactive'],1)
        self.assertEqual(client.get(path+'&team='+str(left)).json['summary']['accounts'],10)
        with a.app.app_context():
            db = a.get_db()
            db.execute('UPDATE infinity_progress SET through_utc=?',(lo,))
            db.execute('INSERT INTO infinity_bindings(observed_at,bindings) VALUES(?,?)',
                       (lo,json.dumps({'mx:700':[callers[0],'operator0',left,'blue']})))
            db.commit()
        result = client.get(path).json
        pending = {r['user_id'] for r in result['accounts'] if r['risk']=='pending' and not r['inactive']}
        self.assertEqual(pending,{peer,callers[0]})
        self.assertEqual(result['summary']['pending'],2)
