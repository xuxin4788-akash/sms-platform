from unittest.mock import patch

import test_access_policy as base
import work_watch


class WorkWatchTest(base.PolicyTest):
    def check_policy(self,a):
        with a.app.app_context():
            db = a.get_db()
            def seed(name, role, team=None):
                return db.execute("""INSERT INTO users(username,role,team_creator_id,password_hash,session_token,permissions)
                    VALUES(?,?,?,'x','test','["agent-report"]') RETURNING id""",(name,role,team)).fetchone()['id']
            admin = seed('watchadmin','admin')
            team = seed('boss','team_admin')
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",(team,team,'{"work_watch":true}'))
            outside = seed('other','team_admin')
            lead = seed('watchlead','data_agent',team)
            observer = seed('reader','data_agent',team)
            uid = seed('worker','team_member',team)
            peer = seed('peer','team_member',team)
            seed('foreign','team_member',outside)
            bundle = [[key,str(uid)] for key in a.access_policy.MEMBER_BUNDLE]
            a.access_policy.replace(db,team,lead,team,bundle+[a.access_policy.LEAD])
            a.access_policy.replace(db,team,observer,team,bundle)
            db.commit()

        def client(i):
            c = a.app.test_client()
            with c.session_transaction() as session:
                session.update(user_id=i,session_token='test')
            return c
        board, shift = '/api/work/watch','/api/work/shift'
        employee, supervisor = client(uid), client(lead)
        reader = client(observer)
        def inbox():
            resp=reader.get(board)
            self.assertEqual(resp.status_code,200,resp.data)
            return resp.json
        def tick():
            with a.app.app_context():
                work_watch.scan(a.get_db(),a._real_infin8linx_rows,a._parse_cdr_datetime)
        def change(phase, code=200):
            self.assertEqual(employee.post(shift,json={'phase':phase}).status_code,code)
        def beat():
            self.assertEqual(employee.post('/api/work/pulse').status_code,200)
        report='/api/agent/report?kind=overview&day=2027-01-15'
        def stats():
            resp=reader.get(report)
            self.assertEqual(resp.status_code,200,resp.data)
            return resp.json['rows'][0]
        for i in (admin,team,lead,uid):
            self.assertEqual(client(i).get(board).status_code,403)
        self.assertEqual(reader.get(board+'?member='+str(peer)).status_code,403)
        self.assertEqual(supervisor.post(shift,json={'phase':'working'}).status_code,403)
        with patch.object(work_watch,'now_ms',return_value=work_watch.epoch('2027-01-15 16:00:00')) as clock:
            change('working')
            change('working',409)
            clock.return_value+=60000
            self.assertEqual(stats()['presence'],'stale')
            beat()
            for _ in range(2):
                clock.return_value+=120000
                beat()
            clock.return_value+=59999
            tick()
            self.assertEqual(inbox()['total'],0)
            clock.return_value+=1
            tick()
            tick()
            self.assertEqual(stats()['warnings'],0)
            self.assertEqual(inbox()['rows'][0]['kind'],'idle_notice')
            self.assertEqual(inbox()['unread'],1)
            eid=inbox()['rows'][0]['eid']
            self.assertEqual(reader.post(board,json={'eid':eid}).json['changed'],1)
            self.assertEqual(inbox()['unread'],0)
            self.assertEqual(stats()['warnings'],0)
            self.assertEqual(employee.post('/api/contacts',json={'name':'A','phone':'+525511112222'}).status_code,201)
            with a.app.app_context():
                db=a.get_db()
                cid=db.execute('SELECT id FROM contacts WHERE created_by=?',(uid,)).fetchone()['id']
                def kind():
                    return db.execute('SELECT kind FROM work_watch WHERE uid=?',(uid,)).fetchone()['kind']
                self.assertEqual(kind(),'contact')
            clock.return_value+=10000
            note='/api/contacts/'+str(cid)
            self.assertEqual(employee.put(note,json={'follow_up_note':'hello'}).status_code,200)
            clock.return_value+=110000
            tick()
            self.assertEqual(stats()['drops'],1)
            beat()
            self.assertEqual(stats()['offline'],180)
            clock.return_value+=60000
            self.assertEqual(employee.put(note,json={'follow_up_note':' hello '}).status_code,200)
            with a.app.app_context():
                db=a.get_db()
                r=db.execute('SELECT * FROM work_watch WHERE uid=?',(uid,)).fetchone()
                self.assertEqual(r['kind'],'note')
                self.assertEqual(r['last_ms'],clock.return_value-170000)
            change('lunch')
            clock.return_value+=600000
            tick()
            self.assertEqual(inbox()['total'],2)
            with a.app.app_context():
                db=a.get_db()
                db.execute("UPDATE users SET session_token='test' WHERE id=?",(uid,))
                db.commit()
            employee=client(uid)
            change('working')
            clock.return_value+=360000
            with a.app.app_context():
                db=a.get_db()
                cfg=dict(country='mx',api_domain='example.invalid',voice_appid='test')
                source=a.infinity_archive.source(cfg)
                db.execute("""INSERT INTO voice_configs(name,country,provider,api_domain,voice_appid,voice_accesskey,is_active)
                    VALUES('mex','mx','infin8linx','example.invalid','test','secret',TRUE)
                    ON CONFLICT(country) DO UPDATE SET provider='infin8linx',api_domain='example.invalid',
                    voice_appid='test',voice_accesskey='secret',is_active=1""")
                db.execute("INSERT INTO infinity_progress VALUES(?, 'mx','2027-01-15 00:00:00','2027-01-15 16:20:00')",(source,))
                db.commit()
            with patch.object(a.business_policy,'voice_bindings',return_value={uid:(1,'mx')}):
                tick()
                self.assertEqual(stats()['warnings'],0)
                with a.app.app_context():
                    db=a.get_db()
                    db.execute("UPDATE infinity_progress SET through_utc='2027-01-16 00:00:00' WHERE source=?",(source,))
                    db.execute("""INSERT INTO infinity_cdr(source,call_key,country,started_at,extension,answered,seconds,raw_json,binding,account_id,team_id)
                        VALUES(?,'one','mx','2027-01-15 16:22:00','51',1,60,'{"direction":2}','matched',?,?)""",(source,uid,team))
                    db.commit()
                tick()
                self.assertEqual(stats()['warnings'],0)
            beat()
            employee.post('/api/auth/logout',headers={'X-Work-Exit':'manual'})
            self.assertEqual(stats()['logouts'],1)
            clock.return_value+=200000
            tick()
            self.assertEqual(stats()['drops'],2)
            self.assertEqual(stats()['offline'],740)
            with a.app.app_context():
                db=a.get_db()
                a.access_policy.replace(db,team,observer,team,[])
                db.commit()
            self.assertEqual(inbox()['total'],0)
            self.assertEqual(reader.post(board,json={'eid':'all'}).status_code,403)


class MonitorLifecycle(base.PolicyTest):
    def check_policy(self,a):
        import io
        from openpyxl import load_workbook
        with a.app.app_context():
            db=a.get_db()
            def create(name,role,team=None):
                return db.execute("""INSERT INTO users(username,role,team_creator_id,password_hash)
                    VALUES(?,?,?,?) RETURNING id""",(name,role,team,a.hash_password('sample123'))).fetchone()['id']
            team=create('team','team_admin')
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",(team,team,'{"work_watch":true}'))
            worker=create('watcher','team_member',team)
            create('otherworker','team_member',create('otherteam','team_admin'))
            agents=[create(name,'data_agent',team) for name in ['first','second','partial']]
            for i,agent in enumerate(agents):
                caps=(*a.access_policy.MEMBER_BUNDLE,'read_export') if i<2 else ('read_sms',)
                a.access_policy.replace(db,team,agent,team,[[cap,str(worker)] for cap in caps])
            db.commit()

        def login(name):
            client=a.app.test_client()
            self.assertEqual(client.post('/api/auth/login',json=dict(username=name,password='sample123')).status_code,200)
            return client
        def tick():
            with a.app.app_context():
                work_watch.scan(a.get_db(),a._real_infin8linx_rows,a._parse_cdr_datetime)
        base_url='/api/work/watch'
        with patch.object(work_watch,'now_ms',return_value=work_watch.epoch('2027-01-15 16:00:00')) as clock:
            first,second,partial=map(login,['first','second','partial'])
            staff=login('watcher')
            self.assertEqual(staff.post('/api/work/shift',json={'phase':'working','uid':5}).status_code,400)
            self.assertEqual(staff.post('/api/work/shift',json={'phase':'working'}).status_code,200)
            clock.return_value+=5000
            active=login('watcher')
            self.assertEqual(staff.post('/api/work/pulse').status_code,401)
            staff.post('/api/auth/logout')
            self.assertEqual(first.get(base_url).json['total'],0)
            clock.return_value+=179999
            tick()
            self.assertEqual(first.get(base_url).json['total'],0)
            clock.return_value+=1
            tick()
            self.assertEqual(first.get(base_url).json['unread'],1)
            self.assertEqual(partial.get(base_url).json['total'],0)
            self.assertEqual(first.post(base_url,json={'eid':'all'}).json['changed'],1)
            self.assertEqual(second.get(base_url).json['unread'],1)
            self.assertEqual(active.post('/api/work/pulse').status_code,200)
            clock.return_value+=1000
            active.post('/api/auth/logout',headers={'X-Work-Exit':'manual'})
            clock.return_value+=10000
            active=login('watcher')
            self.assertEqual(active.post('/api/work/shift',json={'phase':'lunch'}).status_code,200)
            clock.return_value+=999000
            tick()
            self.assertEqual(first.get(base_url).json['total'],2)
            report='/api/agent/report?kind=overview&day=2027-01-15'
            limited=partial.get(report).json['rows'][0]
            for key in ('warnings','idle_notices','idle_warnings','idle_intervals','idle_seconds'):
                self.assertNotIn(key,limited)
            sheet=load_workbook(io.BytesIO(first.get(report+'&export=1').data)).active
            self.assertEqual(sheet.max_column,34)
            self.assertEqual([c.value for c in sheet[2][26:30]],[0,1,1,190])
            self.assertEqual(first.get(report.replace('01-15','01-16')).json['rows'][0]['offline'],0)
            with a.app.app_context():
                db=a.get_db()
                self.assertEqual(db.execute("SELECT count(*) AS n FROM work_event WHERE kind='replace'").fetchone()['n'],1)


class TieredInactivity(base.PolicyTest):
    def check_policy(self, a):
        start = 1800000000000
        with a.app.app_context():
            db = a.get_db()
            def add(name, role, team=None):
                return db.execute("""INSERT INTO users(username,role,team_creator_id,password_hash,session_token)
                    VALUES(?,?,?,'x','test') RETURNING id""",(name,role,team)).fetchone()['id']
            team = add('tiers','team_admin')
            worker = add('staff','team_member',team)
            agent = add('observer','data_agent',team)
            lead = add('leader','data_agent',team)
            grants = [[k,str(worker)] for k in a.access_policy.MEMBER_BUNDLE]
            a.access_policy.replace(db,team,agent,team,grants+[['read_export',str(worker)]])
            a.access_policy.replace(db,team,lead,team,grants+[a.access_policy.LEAD])
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
                       (team,team,'{"work_watch":true}'))
            db.execute("INSERT INTO work_watch VALUES(?,?,'working',?,?,'working')",(worker,team,start,start))
            db.execute("INSERT INTO work_presence(uid,team,beat) VALUES(?,?,?)",(worker,team,start))
            db.commit()

        def client(uid):
            c=a.app.test_client()
            with c.session_transaction() as s:
                s.update(user_id=uid,session_token='test')
            return c
        reader,supervisor=client(agent),client(lead)
        path='/api/work/watch'
        details=path+f'?member={worker}&day=2027-01-15&end=2027-01-15'
        report='/api/agent/report?kind=overview&day=2027-01-15'
        def check(types, count):
            self.assertEqual([r['kind'] for r in reader.get(path).json['rows']],types)
            self.assertEqual(reader.get(details).json['total'],count)
            self.assertEqual(reader.get(report).json['rows'][0]['warnings'],count)
            import io
            from openpyxl import load_workbook
            sheet=load_workbook(io.BytesIO(reader.get(report+'&export=1').data)).active
            self.assertEqual(sheet['AA2'].value,count)
            row=reader.get(report).json['rows'][0]
            for key,kind,col in [('idle_notices','idle_notice','AE2'),('idle_warnings','idle_warning','AF2')]:
                self.assertEqual(row[key],types.count(kind))
                self.assertEqual(sheet[col].value,row[key])
            self.assertEqual(supervisor.get(path).status_code,403)

        with patch.object(work_watch,'now_ms',return_value=start) as clock:
            def scan(age, coverage):
                clock.return_value=start+age
                with a.app.app_context(), patch.object(a.business_policy,'voice_bindings',return_value={worker:(1,'mx')}), \
                     patch.object(work_watch,'calls',return_value={'mx':(start,start+coverage)}):
                    db=a.get_db()
                    db.execute('UPDATE work_presence SET beat=? WHERE uid=?',(clock.return_value,worker))
                    work_watch.scan(db,None,None)
            self.assertTrue(reader.get('/api/auth/me').json['user']['work_inbox'])
            self.assertFalse(supervisor.get('/api/auth/me').json['user']['work_inbox'])
            scan(359999,180000)
            scan(360000,179999)
            check([],0)
            scan(360000,180000)
            scan(779999,600000)
            check(['idle_notice'],0)
            scan(780000,599999)
            check(['idle_notice'],0)
            scan(780000,600000)
            scan(900000,600000)
            scan(910000,180000)
            check(['idle_warning','idle_notice'],1)
            self.assertEqual(reader.post(details,json={'eid':'all'}).json['changed'],1)
            self.assertEqual(reader.get(path+'?unread=1').json['rows'][0]['kind'],'idle_notice')
            with patch.object(work_watch,'INBOX_ROLE','group_lead'), a.app.app_context():
                self.assertEqual(work_watch.audiences(a.get_db())[(team,worker)],{lead})
                self.assertEqual(reader.get(path).status_code,403)
                self.assertEqual(supervisor.get(path).json['total'],0)
            with a.app.app_context():
                db=a.get_db()
                work_watch.emit(db,worker,team,'idle',start-1000,start+359000)
                for kind in ('idle_notice','idle_warning'):
                    work_watch.emit(db,worker,team,kind,start-1000,start+900000)
                db.commit()
            check(['idle_warning','idle_notice','idle'],2)

            # New work cancels the outstanding escalation and starts a fresh window.
            with a.app.app_context():
                db=a.get_db()
                db.execute('UPDATE work_watch SET last_ms=? WHERE uid=?',(start+910000,worker))
                db.commit()
            scan(1270000,1270000)
            with a.app.app_context():
                db=a.get_db()
                db.execute('UPDATE work_watch SET last_ms=? WHERE uid=?',(start+1280000,worker))
                db.commit()
            scan(1690000,1690000)
            check(['idle_notice','idle_notice','idle_warning','idle_notice','idle'],2)


class ThreeMinuteSource(base.PolicyTest):
    def check_policy(self,a):
        from scripts.idle_intervals import intervals
        start=work_watch.epoch('2027-01-15 15:44:00')
        with a.app.app_context(), patch.object(work_watch,'now_ms',return_value=start) as clock:
            db=a.get_db()
            def add(name,role,team=None):
                return db.execute("""INSERT INTO users(username,role,password_hash,team_creator_id,session_token)
                    VALUES(?,?,'x',?,'test') RETURNING id""",(name,role,team)).fetchone()['id']
            team=add('watchteam','team_admin')
            uid=add('watchstaff','team_member',team)
            admin=add('statboss','admin')
            boss=a.app.test_client()
            with boss.session_transaction() as session:
                session.update(user_id=admin,session_token='test')
            def verify(n):
                import io
                from openpyxl import load_workbook
                url=f'/api/agent/report?kind=overview&day=2027-01-14&end=2027-01-15&member={uid}'
                row=boss.get(url).json['rows'][0]
                self.assertEqual((row['idle_intervals'],row['idle_seconds']),(n,n*180))
                sheet=load_workbook(io.BytesIO(boss.get(url+'&export=1').data)).active
                self.assertEqual(sheet['AG2'].value,n)
                self.assertEqual(sheet['AH2'].value.total_seconds(),n*180)
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
                       (team,team,'{"work_watch":true}'))
            db.commit()
            client=a.app.test_client()
            with client.session_transaction() as session:
                session.update(user_id=uid,session_token='test')
            def rows(age):
                clock.return_value=start+age
                return list(intervals(db,'2027-01-15',clock.return_value,lambda:[],a._parse_cdr_datetime))
            def phase(value):
                r=client.post('/api/work/shift',json={'phase':value})
                self.assertEqual(r.status_code,200,r.json)
            phase('working')
            self.assertEqual(rows(179999),[])
            self.assertEqual(rows(180000)[0][-1],'pending_delay')
            data=rows(720000)
            self.assertEqual([r[3]-start for r in data],[0,180000,360000,540000])
            self.assertEqual([r[-1] for r in data],['verified']*3+['pending_delay'])
            self.assertEqual(data,rows(720000))
            verify(3)
            self.assertEqual(client.post('/api/contacts',json={'name':'test','phone':'+525511112222'}).status_code,201)
            clock.return_value=work_watch.epoch('2027-01-15 15:59:00')  # 11:59 Caracas
            denied=client.post('/api/work/shift',json={'phase':'lunch'})
            self.assertEqual(denied.status_code,400)
            self.assertEqual(denied.json['error'],
                'El almuerzo solo está disponible a partir de las 12:00 (hora VE) / 午休仅在委内瑞拉时间 12:00 后开放')
            self.assertEqual(client.get('/api/work/shift').json['phase'],'working')
            self.assertEqual(len(rows(960000)),5)  # 12:00 Caracas
            phase('lunch')
            self.assertEqual(len(rows(1800000)),5)
            self.assertEqual(rows(1800000)[-1][-1],'verified')
            self.assertEqual(db.execute('SELECT count(*) AS n FROM work_inbox').fetchone()['n'],0)
            db.execute("""INSERT INTO infinity_cdr(source,call_key,country,started_at,extension,answered,seconds,raw_json,binding,account_id,team_id)
                VALUES('mock','call','mx','2027-01-15 15:48:00','51',1,120,'{"direction":2}','matched',?,?)""",(uid,team))
            self.assertEqual([r[3]-start for r in rows(1800000)],[0,360000,540000,720000])
            verify(4)
            other=add('newboss','team_admin')
            db.execute('UPDATE users SET team_creator_id=? WHERE id=?',(other,uid))
            verify(0)
            db.execute('UPDATE users SET team_creator_id=? WHERE id=?',(team,uid))
            verify(4)
            db.execute("UPDATE work_activity_mark SET phone_country='mx'")
            verify(0)
            self.assertTrue(all(r[-1]=='pending_cdr' for r in rows(1800000)))
            self.assertEqual(list(intervals(db,'2027-01-16',start+2*work_watch.DAY,lambda:[],a._parse_cdr_datetime)),[])

class PublicHome(base.PolicyTest):
    def check_policy(self,a):
        client=a.app.test_client()
        for host in ('pagoserve.com','www.pagoserve.com'):
            r=client.get('/?src=site',base_url='https://'+host)
            self.assertEqual((r.status_code,r.location),(302,'/home?src=site'))
        landing=client.get('/home').data
        self.assertIn(b'href="/login"',landing)
        self.assertIn(b'lang="es" data-public-home',landing)
        for path in ('/panel','/login'):
            response=client.get(path)
            self.assertIn(b'js/app.js',response.data)
            self.assertTrue(response.cache_control.no_store)
        self.assertEqual(client.get('/api/agent/report?kind=overview').status_code,401)
