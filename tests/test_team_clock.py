from unittest.mock import patch
import work_watch
import test_access_policy as base


class TeamClock(base.PolicyTest):
    def check_policy(self,a):
        freeze=patch.object(work_watch,'now_ms',return_value=1800000000000)
        time=freeze.start()
        self.addCleanup(freeze.stop)
        with a.app.app_context():
            db=a.get_db()
            def add(name,role,team=None):
                return db.execute("""INSERT INTO users(username,password_hash,role,team_creator_id,session_token)
                    VALUES (?,? ,?,?,'test') RETURNING id""",(name,a.hash_password('sample123'),role,team)).fetchone()['id']
            root=add('rootclock','admin')
            team=add('AK-MX','team_admin')
            other=add('AG-MX','team_admin')
            worker=add('clockmember','team_member',team)
            peer=add('clockpeer','team_member',other)
            db.commit()
        def client(uid):
            c=a.app.test_client()
            with c.session_transaction() as s:
                s.update(user_id=uid,session_token='test')
            return c
        admin,member,free=map(client,[root,worker,peer])
        path=f'/api/users/{team}/policy'
        userpath=f'/api/users/{worker}'
        shift='/api/work/shift'
        pulse='/api/work/pulse'
        def toggle(enabled,code=200):
            prev=admin.get(path).json['previous']
            result=admin.put(path,json=dict(previous=prev,changes=dict(work_watch=enabled)))
            self.assertEqual(result.status_code,code,result.json)
        def phase(value):
            self.assertEqual(member.post(shift,json=dict(phase=value)).status_code,200)
        def blocked():
            for url in ('/api/contacts','/api/sms/send','/api/voice/call','/api/email/send'):
                r=member.post(url,json={})
                self.assertEqual(r.status_code,403,url)
                self.assertTrue(r.json['shift_required'])
            self.assertEqual(member.get('/api/contacts').status_code,403)
        self.assertFalse(member.get('/api/auth/me').json['user']['work_watch'])
        self.assertEqual(client(team).put(path,json={}).status_code,403)
        for denied in (member,free,client(other)):
            self.assertEqual(denied.put(path,json={'changes':{'work_watch':True}}).status_code,403)
        self.assertEqual(admin.put(userpath+'/policy',json=dict(previous=admin.get(userpath+'/policy').json['previous'],
            changes=dict(work_watch=True))).status_code,400)
        toggle(1,400)
        toggle(True)
        self.assertTrue(member.get('/api/auth/me').json['user']['work_watch'])
        self.assertEqual(free.get('/api/contacts').status_code,200)
        self.assertEqual(free.post(shift,json=dict(phase='working')).status_code,403)
        self.assertEqual(free.post(pulse).status_code,403)
        blocked()
        phase('working')
        self.assertEqual(member.get('/api/contacts').status_code,200)
        self.assertEqual(member.post(shift,json=dict(phase='break')).status_code,409)
        self.assertEqual(member.post(shift,json=dict(phase='off')).status_code,409)
        toggle(False)
        self.assertEqual(member.get('/api/contacts').status_code,200)
        self.assertTrue(member.post(pulse).json['watch_disabled'])
        toggle(True)
        blocked()
        phase('working')
        for target in (None,team):
            r=admin.put(userpath,json={'team_creator_id':target})
            self.assertEqual(r.status_code,200,r.json)
        self.assertEqual(member.post(pulse).status_code,401)
        self.assertEqual(member.post('/api/auth/login',json=dict(username='clockmember',password='sample123')).status_code,200)
        blocked()
        phase('working')
        self.assertEqual(member.get('/api/contacts').status_code,200)

        with a.app.app_context():
            db=a.get_db()
            agent=add('myagent','data_agent',team)
            db.execute("""UPDATE users SET permissions='["agent-report"]' WHERE id=?""",(agent,))
            a.access_policy.replace(db,team,agent,team,[[k,str(worker)] for k in a.access_policy.MEMBER_BUNDLE])
            db.commit()
        watcher=client(agent)
        def inbox():
            return watcher.get('/api/work/watch').json
        def tick():
            with a.app.app_context():
                work_watch.scan(a.get_db(),a._real_infin8linx_rows,a._parse_cdr_datetime)
        with patch.object(work_watch,'now_ms') as clock:
            for index,delay in enumerate((4200000,4200001,4500000)):
                start=work_watch.epoch('2027-01-15 16:00:00')+index*2*work_watch.HOUR
                clock.return_value=start
                phase('lunch')
                self.assertEqual(member.get('/api/auth/me').status_code,401)
                clock.return_value=start+1200000
                tick()
                self.assertEqual(inbox()['total'],max(0,index-1))
                self.assertEqual(member.post('/api/auth/login',json=dict(username='clockmember',password='sample123')).status_code,200)
                profile=member.get('/api/auth/me').json['user']
                self.assertEqual((profile['work_phase'],profile['lunch_deadline']),('lunch',start+4200000))
                blocked()
                self.assertEqual(member.post(shift,json=dict(phase='off')).status_code,409)
                clock.return_value=start+delay
                if index!=2:
                    tick()
                    tick()
                    self.assertEqual(inbox()['total'],index)
                phase('working')
                tick()
                self.assertEqual(inbox()['total'],index)
                if index:
                    row=inbox()['rows'][0]
                    self.assertEqual((row['kind'],row['anchor'],row['recovered']),('lunch_late',start,start+delay))

        # 18:00 Caracas stops monitoring but does not end access before 02:00.
        close=work_watch.epoch('2027-01-15 22:00:00')
        expires=work_watch.epoch('2027-01-16 06:00:00')
        time.return_value=close-1
        self.assertEqual(member.post(pulse).json['phase'],'working')
        def stats():
            with a.app.app_context():
                people={worker:{}}
                work_watch.statistics(a.get_db(),people,'2027-01-15 04:00:00','2027-01-17 04:00:00')
                return people[worker]
        before=inbox()['total']
        time.return_value=close
        self.assertEqual(member.post(pulse).json['phase'],'closed')
        self.assertEqual(member.post(shift,json=dict(phase='lunch')).status_code,409)
        self.assertEqual(stats()['presence'],'off')
        for at in (close,expires-7200000,expires-1):
            time.return_value=at
            tick()
            self.assertEqual(member.get('/api/contacts').status_code,200)
            self.assertEqual(free.get('/api/auth/me').json['user']['logout_at'],expires)
            self.assertEqual(inbox()['total'],before)
        time.return_value=expires
        tick()
        self.assertEqual(inbox()['total'],before)
        for employee in (member,free):
            self.assertEqual(employee.get('/api/contacts').status_code,401)
        self.assertEqual(admin.get('/api/auth/me').status_code,200)
        self.assertEqual(watcher.get('/api/auth/me').status_code,200)
        self.assertEqual(member.post('/api/auth/login',json=dict(username='clockmember',password='sample123')).status_code,200)
        blocked()
        phase('working')
        time.return_value+=780000
        tick()
        self.assertEqual(stats()['warnings'],1)
        for new_team,expected in ((team,1),(other,0)):
            for target in (None,new_team):
                r=admin.put(userpath,json={'team_creator_id':target})
                self.assertEqual(r.status_code,200,r.json)
            self.assertEqual(stats()['warnings'],expected)
        with a.app.app_context():
            self.assertEqual(a.get_db().execute("SELECT count(*) AS n FROM work_event WHERE uid=? AND team=? AND kind='idle_warning'",(worker,team)).fetchone()['n'],1)
