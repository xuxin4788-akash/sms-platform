import unittest
from concurrent.futures import ThreadPoolExecutor
import test_access_policy as base


class Staff(base.PolicyTest):
    def check_policy(self, a):
        from datetime import datetime
        from unittest.mock import patch
        self.enterContext(patch('staff.handover.clock',return_value=datetime(2026,12,23,13,30)))
        clients = {}
        with a.app.app_context():
            db = a.get_db()
            def add(name, role, team=None):
                db.execute("INSERT INTO users(username,password_hash,role,team_creator_id) VALUES (?,?,?,?)",
                           (name,a.hash_password('sample123'),role,team))
                clients[name] = a.app.test_client()
                return db.execute("SELECT id FROM users WHERE username=?",(name,)).fetchone()['id']
            team = add('manager','team_admin')
            add('other','team_admin')
            lead = add('leader','data_agent',team)
            peer = add('peer','data_agent',team)
            analyst = add('analyst','data_agent',team)
            accounts = [add('work'+str(n),'team_member',team) for n in range(4)]
            for who, ids in [(lead,accounts[:3]),(peer,accounts[3:])]:
                a.access_policy.replace(db,team,who,team,[a.access_policy.LEAD]+[
                    [key,str(mid)] for mid in ids for key in a.access_policy.MEMBER_BUNDLE])
            db.commit()
        for name,c in clients.items():
            self.assertEqual(c.post('/api/auth/login',json=dict(username=name,password='sample123')).status_code,200)
        def read(name='leader'):
            response = clients[name].get('/api/staff')
            self.assertEqual(response.status_code,200,response.data)
            return response.json
        def write(action, actor='leader', **body):
            return clients[actor].post('/api/staff',json=dict(action=action,team=team,**body)).status_code
        for name in ('work0','analyst','other'):
            self.assertEqual(clients[name].get('/api/staff?team='+str(team)).status_code,403)
        create = dict(number='Ab001',full_name='Ana',lead_id=lead)
        self.assertEqual(write('create',**create),403)
        self.assertEqual(write('create','manager',**create),200)
        self.assertEqual(write('create','manager',**dict(create,number='ab001')),409)
        self.assertEqual(write('create','manager',**dict(create,number='002')),200)
        self.assertEqual(read('peer')['profiles'],[])
        p2,p = read()['profiles']
        self.assertEqual(p['number'],'AB001')
        first = dict(profile=p['id'],account=accounts[0])
        self.assertEqual(write('bind','peer',**first),403)
        self.assertEqual(write('bind',profile=p['id'],account=accounts[3]),403)
        def bind(mid):
            return write('bind',profile=p['id'],account=mid)
        self.assertEqual(bind(accounts[0]),200)
        self.assertEqual(bind(accounts[1]),409)
        def reserve(mid):
            return write('request_bind',profile=p['id'],account=mid)
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(reserve,accounts[1:3])),[200,409])
        def approve_second():
            rid = read()['profiles'][-1]['pending_bind']['id']
            self.assertEqual(write('approve_bind','manager',request_id=rid),200)
        approve_second()
        self.assertEqual(write('bind',profile=p2['id'],account=accounts[0]),409)
        binding = read()['profiles'][1]['bindings'][0]
        details = dict(first,binding=binding['id'])
        self.assertEqual(write('release','peer',**details),403)
        self.assertEqual(write('request',**details),200)
        self.assertEqual(write('request',**details),409)
        pending = read('manager')['profiles'][1]['bindings'][0]['pending']
        decision = dict(details,pending=pending)
        for name in ('leader','peer','analyst','other'):
            self.assertEqual(write('approve',name,**decision),403)
        self.assertEqual(write('reject','manager',**decision),200)
        self.assertEqual(write('request',**details),200)
        self.assertEqual(write('approve','manager',**decision),409)
        decision['pending'] = read('manager')['profiles'][1]['bindings'][0]['pending']
        self.assertEqual(write('approve','manager',**decision),400)
        self.assertEqual(write('approve','manager',**decision,ruling='none'),200)
        self.assertEqual(write('bind',profile=p2['id'],account=accounts[0]),200)
        self.assertEqual(write('approve','manager',**decision),409)
        self.assertEqual(clients['work0'].get('/api/auth/me').status_code,401)
        self.assertEqual(clients['manager'].put('/api/users/'+str(accounts[0]),json={'is_active':False}).status_code,200)
        self.assertEqual(read()['profiles'][0]['bindings'],[])
        edit = dict(profile=p2['id'],revision=1,full_name='Ana B',enabled=False,lead_id=lead)
        self.assertEqual(write('edit','manager',**edit),200)
        self.assertEqual(write('edit','manager',**edit),409)
        self.assertEqual(len(read()['profiles']),1)
        last = read()['profiles'][0]['bindings'][0]
        remaining = dict(profile=p['id'],account=last['account_id'],binding=last['id'])
        self.assertEqual(write('release','manager',**remaining),400)
        self.assertEqual(write('release','manager',**remaining,ruling='full'),200)
        self.assertEqual(write('release','manager',**remaining),409)
        # Removing an account in the manager's roster is itself an approved change.
        def roster(who, members, is_lead):
            url = '/api/access/'+str(who)
            manager = clients['manager']
            previous = manager.get(url).json['rights']
            rights = [[key,str(mid)] for mid in members for key in a.access_policy.MEMBER_BUNDLE]
            res = manager.put(url,json=dict(team=team,previous=previous,rights=rights,group_lead=is_lead))
            self.assertEqual(res.status_code,200,res.data)

        x,y = accounts[1:3]
        self.assertEqual(bind(x),200)
        self.assertEqual(reserve(y),200)
        approve_second()
        roster(analyst,[x,y],False)
        roster(analyst,[y],False)
        links = {b['account_id']:b for b in read()['profiles'][0]['bindings']}
        self.assertEqual(set(links),{x,y})
        req = dict(profile=p['id'],account=x,binding=links[x]['id'])
        self.assertEqual(write('request',**req),200)
        pending = next(b['pending'] for b in read()['profiles'][0]['bindings'] if b['account_id']==x)
        roster(lead,[y],True)
        self.assertEqual(read()['profiles'][0]['bindings'],[links[y]])
        self.assertEqual(bind(x),403)
        self.assertEqual(write('approve','manager',pending=pending,**req),409)
        with a.app.app_context():
            row = a.get_db().execute("""SELECT q.decision,b.end_reason,b.ended_by FROM staff_requests q
                JOIN staff_bindings b ON b.id=q.binding_id WHERE q.id=?""",(pending,)).fetchone()
            self.assertEqual((row['decision'],row['end_reason'],row['ended_by']),('closed','lead_removed',team))
        roster(peer,[x,accounts[3]],True)
        self.assertEqual(write('create','manager',number='003',full_name='Eva',lead_id=peer),200)
        other_profile = read('peer')['profiles'][0]['id']
        self.assertEqual(write('bind','peer',profile=other_profile,account=x),200)
        roster(lead,[],False)
        self.assertEqual(clients['leader'].get('/api/staff').status_code,403)
        self.assertEqual(read('peer')['profiles'][0]['bindings'][0]['account_id'],x)
        self.assertEqual(clients['manager'].put('/api/users/'+str(peer),json={'is_active':False}).status_code,200)
        self.assertTrue(all(not r['bindings'] and r['lead_id'] is None for r in read('manager')['profiles']))
        with a.app.app_context():
            db = a.get_db()
            db.execute('''INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,'{"manage":false}')''',(team,team))
            db.commit()
        for name in ('manager','leader'):
            self.assertEqual(clients[name].get('/api/staff').status_code,403)
        with a.app.app_context():
            rows = a.get_db().execute('SELECT * FROM staff_bindings WHERE account_id=? ORDER BY started_at',
                                     (accounts[0],)).fetchall()
            self.assertEqual([r['end_reason'] for r in rows],['approved_unbind','account_change'])
            self.assertLessEqual(rows[0]['ended_at'],rows[1]['started_at'])


class MobileValidation(unittest.TestCase):
    def test_country_formats(self):
        from staff.risk import normalize_phone, InvalidMobile
        for raw, prefix in [('0424-1234567','424'),('4241234567','424'),('4221234567','422'),
                            ('+58 (0)412 123.4567','412'),('0058 4141234567','414'),
                            ('０４１６１２３４５６７','416'),('+584261234567','426')]:
            self.assertEqual(normalize_phone('ve',raw),'+58'+prefix+'1234567')
        for raw in ('4240000000','+584149999999','4111234567','0424/1234567','424123456',
                    '42412345678','0424+1234567','4241a34567','4241234567\t'):
            with self.assertRaises(InvalidMobile):
                normalize_phone('ve',raw)
        self.assertEqual(normalize_phone('bo','554444444'),'554444444')


class IdentityAndEmployeeNumbers(unittest.TestCase):
    def test_identity(self):
        from staff.risk import normalize_identity, StaffError
        for raw in ('12.345.678','12,345,678','１２，３４５．６７８','12\t345\u3000678'):
            self.assertEqual(normalize_identity(raw),'12345678')
        self.assertEqual(normalize_identity('V-12.345.678'),'V12345678')
        self.assertEqual(normalize_identity('v 00－01'),'v0001')
        for raw in (None,12345,'-1.2,3','12/345','a'*49,' '*61+'1234'):
            with self.assertRaises(StaffError) as err:
                normalize_identity(raw)
            self.assertEqual(err.exception.status,400)
            self.assertIn('Documento inválido',err.exception.message)

    def test_employee_numbers(self):
        from staff.importer import employee_number
        from staff.risk import StaffError
        for value in ('2','002','JH002','JH-2','JH-0002'):
            self.assertEqual(employee_number('JH',value),'JH-002')
        self.assertEqual(employee_number('J','J31'),'J-031')
        self.assertEqual(employee_number('JH','31'),'JH-031')
        for value in ('0','JH-000','JH--1','BAD-2','1000000000'):
            with self.assertRaises(StaffError):
                employee_number('JH',value)


class Handovers(base.PolicyTest):
    def check_policy(self, a):
        from datetime import datetime, timezone
        from unittest.mock import patch
        from io import BytesIO
        from openpyxl import load_workbook
        from werkzeug.security import check_password_hash
        from staff import handover
        morning = datetime(2026,12,24,13,29,59)
        cutoff = datetime(2026,12,24,13,30)
        clock = self.enterContext(patch('staff.handover.clock',return_value=morning))
        with a.app.app_context():
            db=a.get_db()
            def user(name,role,team=None):
                return db.execute("""INSERT INTO users(username,role,team_creator_id,password_hash,session_token)
                    VALUES (?,?,?,'x','fixture') RETURNING id""",(name,role,team)).fetchone()['id']
            from test_payroll_policy import install
            install(db)
            team=user('boss','team_admin')
            lead=user('lead','data_agent',team)
            peer=user('peer','data_agent',team)
            accounts=[user('work'+str(n),'team_member',team) for n in range(6)]
            a.access_policy.replace(db,team,lead,team,[a.access_policy.LEAD]+[
                [key,str(mid)] for mid in accounts for key in a.access_policy.MEMBER_BUNDLE])
            a.access_policy.replace(db,team,peer,team,[a.access_policy.LEAD])
            db.commit()

        def client(uid):
            c=a.app.test_client()
            with c.session_transaction() as s:
                s.update(user_id=uid,session_token='fixture')
            return c

        owner,leader=client(team),client(lead)
        url='/api/staff'
        batch=url+'/bindings/batch-unbind'
        log=url+'/handover-log'
        for i in range(3):
            self.assertEqual(owner.post(url,json=dict(action='create',number='A'+str(i),team=team,
                full_name='=2+2',lead_id=lead)).status_code,200)

        def bind(*indices):
            for i in indices:
                p=leader.get(url).json['profiles'][i//2]
                action='request_bind' if p['bindings'] else 'bind'
                res=leader.post(url,json=dict(team=team,action=action,profile=p['id'],account=accounts[i]))
                self.assertEqual(res.status_code,200,res.data)
                if action=='request_bind':
                    rid=owner.get(url).json['profiles'][i//2]['pending_bind']['id']
                    res=owner.post(url,json=dict(team=team,action='approve_bind',request_id=rid))
                    self.assertEqual(res.status_code,200,res.data)

        def items():
            return [dict(profile=p['id'],account=b['account_id'],binding=b['id'],
                         **({'pending':b['pending']} if b['pending'] else {}))
                    for p in leader.get(url).json['profiles'] for b in p['bindings']]

        def submit(actor,rows,action='release',status=200,**options):
            res=actor.post(batch,json=dict(team=team,action=action,items=rows,**options))
            self.assertEqual(res.status_code,status,res.data)
            if status==200:
                self.assertEqual(res.headers['Cache-Control'],'private, no-store')
                return res.json

        def verify(result,count):
            self.assertEqual(len(result['rotated_passwords']),count)
            with a.app.app_context():
                db=a.get_db()
                for receipt in result['rotated_passwords']:
                    plain=receipt['password']
                    self.assertRegex(plain,r'^[A-HJ-NP-Za-km-z2-9]{12}$')
                    row=db.execute('SELECT session_token,password_hash FROM users WHERE id=?',
                                   (receipt['account_id'],)).fetchone()
                    self.assertIsNone(row['session_token'])
                    self.assertTrue(check_password_hash(row['password_hash'],plain))
                    self.assertNotIn(plain,str([dict(r) for r in db.execute('SELECT * FROM staff_handover_log').fetchall()]))

        bind(0,1,2)
        first,*rest=items()
        submit(leader,rest*101,status=400)
        submit(leader,[rest[0],dict(rest[1],binding='0'*32)],status=409)
        submit(client(peer),rest,status=403)
        self.assertEqual(len(items()),3)
        single=leader.post(url,json=dict(action='request',team=team,**first))
        self.assertEqual(single.headers['Cache-Control'],'private, no-store')
        verify(single.json,1)
        verify(submit(leader,rest),2)
        bind(0,1,2,3,5)
        clock.return_value=cutoff
        result=submit(leader,items()[:2])
        self.assertTrue(result['requested'])
        verify(result,0)
        pending=items()[:2]
        self.assertTrue(all(i['pending'] for i in pending))
        submit(leader,pending,'approve',403)
        submit(owner,pending,'approve',400)
        submit(owner,pending,'approve',400,ruling='invalid')
        submit(owner,pending,'approve',400,ruling='none',note='x\ny')
        verify(submit(owner,pending,'approve',ruling='half',note=' test '),2)
        with a.app.app_context():
            db=a.get_db()
            row=db.execute("SELECT * FROM staff_handover_log WHERE event_type='approved_unbind'").fetchone()
            self.assertEqual(row['note'],'[half] test')
            rulings=db.execute("SELECT profile_id,ruling,ruled_by FROM payroll_unbind_rulings WHERE team_id=?",(team,)).fetchall()
            self.assertEqual({(r['profile_id'],r['ruling'],r['ruled_by']) for r in rulings},
                             {(r['profile'],'half',team) for r in pending})
        self.assertEqual(client(peer).get(log).json['rows'],[])
        self.assertEqual(leader.get(log+'?lead_id='+str(peer)).status_code,403)
        self.assertEqual(leader.get(log+'/export').status_code,403)
        filters='?event_type=approved_unbind&q=work0&date_from=2026-12-24&date_to=2026-12-24'
        self.assertEqual(len(owner.get(log+filters).json['rows']),1)
        with patch('mimetypes.guess_type', return_value=(None, None)):
            res=owner.get(log+'/export'+filters)
        self.assertEqual(res.mimetype, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        self.assertIn('filename=relevos.xlsx', res.headers['Content-Disposition'])
        self.assertEqual(res.headers['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(res.headers['Cache-Control'],'private, no-store')
        ws=load_workbook(BytesIO(res.data)).active
        self.assertEqual(ws.max_row,2)
        self.assertEqual(ws['D2'].value,'=2+2')
        self.assertEqual(ws['D2'].data_type,'s')
        bind(4)  # exactly 09:30 is excluded
        with a.app.app_context():
            db=a.get_db()
            other=user('another_team','team_admin')
            admin=user('global_admin','admin')
            db.commit()
        alerts=url+'/bindings/no-checkin-alerts'
        self.assertEqual(owner.get(alerts).json['count'],0)  # disabled
        self.assertEqual(leader.get(alerts).status_code,403)
        self.assertEqual(client(accounts[3]).get(alerts).status_code,403)
        self.assertEqual(client(other).get(alerts+'?team_id='+str(team)).status_code,403)
        with a.app.app_context():
            db=a.get_db()
            db.execute("""INSERT INTO business_access(uid,team_id,settings)
                VALUES (?,?,'{"work_watch":true,"export":false}')""",(team,team))
            ms=int(cutoff.replace(tzinfo=timezone.utc).timestamp()*1000)
            db.execute("INSERT INTO work_watch VALUES (?,?,'break',?,?,'lunch')",(accounts[0],team,ms-60000,ms-60000))
            prior = dict(id='prior', team_id=team, account_id=accounts[0],
                         started_at=morning.replace(minute=28), ended_at=morning.replace(second=0))
            before = dict(prior, id='before', ended_at=morning.replace(minute=28, microsecond=999000))
            current = dict(prior, id='current', started_at=morning, ended_at=None)
            self.assertEqual(handover.binding_first_marks(db, [prior, before, current], cutoff),
                             {'prior': ms-60000, 'before': None, 'current': None})
            db.execute("INSERT INTO work_activity_mark VALUES (?,?,?,?,'start','')",(accounts[2],team,ms,ms))
            db.execute("INSERT INTO work_watch VALUES (?,?,'working',?,?,'')",(accounts[3],team,ms+120000,ms+120000))
            db.commit()
        self.assertFalse(hasattr(handover,'sweep'))
        import inspect,worker
        self.assertNotIn('handover',inspect.getsource(worker.serve))
        clock.return_value=morning
        self.assertFalse(owner.get(alerts).json['active'])
        self.assertEqual(owner.get(alerts).json['count'],0)
        clock.return_value=cutoff
        response=owner.get(alerts)
        self.assertEqual(response.headers['Cache-Control'],'private, no-store')
        current=response.json
        self.assertTrue(current['active'])
        self.assertEqual(current['count'],2)
        self.assertEqual(current['items'][0]['account_id'],accounts[3])
        self.assertIsNone(current['items'][0]['late_checkin_ve'])
        self.assertEqual(owner.get(url).json['no_checkin_alerts'],current)
        self.assertEqual(client(admin).get(alerts).json,current)
        self.assertEqual(client(other).get(alerts).json['items'],[])
        self.assertNotIn('no_checkin_alerts',leader.get(url).json)
        self.assertEqual(len(items()),4)
        waiting=next(i for i in items() if i['account']==accounts[5])
        self.assertTrue(submit(leader,[waiting])['requested'])
        pending=next(i for i in items() if i['account']==accounts[5])
        self.assertTrue(pending['pending'])
        clock.return_value=datetime(2026,12,24,13,35)
        late=owner.get(alerts).json['items'][0]
        self.assertEqual(late['late_checkin_ve'],'09:32:00')
        item=next(i for i in items() if i['account']==accounts[3])
        submit(leader,[item],'confirm_absence',403)
        selected=[dict(pending,late_checkin_ve=None),dict(item,late_checkin_ve=None)]
        submit(owner,selected,'confirm_absence',409)
        self.assertEqual(len(items()),4)
        self.assertIn(pending,items())
        selected[1]['late_checkin_ve']=late['late_checkin_ve']
        verify(submit(owner,[pending],'approve'),1)
        verify(submit(owner,selected[1:],'confirm_absence'),1)
        self.assertEqual(owner.get(alerts).json['count'],0)
        with a.app.app_context():
            from payroll.calc import daily
            db=a.get_db()
            b=db.execute('SELECT * FROM staff_bindings WHERE id=?',(item['binding'],)).fetchone()
            self.assertEqual(b['end_reason'],'no_checkin_unbind')
            day=daily('2026-12-24','ve',[(morning,clock.return_value,b)],{}, {},None,[],
                      (datetime(2026,12,24,4),datetime(2026,12,25,4)))
            self.assertEqual((day['base_micros'],day['unbind_ruling']),(0,'none'))
            rows=db.execute("SELECT * FROM staff_handover_log WHERE event_type='no_checkin_unbind'").fetchall()
            self.assertTrue(all(not r['note'] for r in rows))
            self.assertFalse(db.execute("SELECT 1 FROM payroll_unbind_rulings WHERE profile_id=?",(pending['profile'],)).fetchone())
            self.assertCountEqual([(r['account_id'],r['checked_in'],r['password_rotated'],r['actor_id']) for r in rows],
                                  [(accounts[3],1,1,team),(accounts[5],0,1,team)])
            self.assertEqual(db.execute("SELECT decision FROM staff_requests WHERE id=?",
                                        (pending['pending'],)).fetchone()['decision'],'approve')
            self.assertIsNone(db.execute('SELECT session_token FROM users WHERE id=?',(accounts[3],)).fetchone()['session_token'])
        self.assertEqual([i['account'] for i in items()],[accounts[2],accounts[4]])
        self.assertEqual(owner.get(log+'/export').status_code,403)
        self.assertEqual(leader.get(url).json['profiles'][1]['bindings'][0]['checkin_time_ve'],'09:30:00')

        # Mixed approval on the following day: only the checked-in account gets a ruling.
        clock.return_value = datetime(2026,12,25,13,30)
        with a.app.app_context():
            db=a.get_db()
            stamp=ms+86400000
            db.execute("INSERT INTO work_activity_mark VALUES (?,?,?,?,'start','')",
                       (accounts[4],team,stamp,stamp))
            db.commit()
        self.assertTrue(submit(leader,items())['requested'])
        mixed=items()
        submit(owner,mixed,'approve',400)
        verify(submit(owner,mixed,'approve',ruling='half',note='mixed'),2)
        with a.app.app_context():
            db=a.get_db()
            rows=db.execute("SELECT profile_id,ruling FROM payroll_unbind_rulings WHERE work_date_ve='2026-12-25'").fetchall()
            self.assertEqual([(r['profile_id'],r['ruling']) for r in rows],[(mixed[1]['profile'],'half')])
            logs=db.execute("SELECT account_id,note FROM staff_handover_log WHERE event_type='no_checkin_unbind'").fetchall()
            self.assertTrue(any(r['account_id']==accounts[2] for r in logs))
            self.assertTrue(all(not r['note'] for r in logs))


class SecondAccount(base.PolicyTest):
    def check_policy(self, a):
        from datetime import datetime, timedelta
        from unittest.mock import patch
        from test_payroll_policy import seed
        from test_schedule_policy import client
        from staff import handover, risk

        ids = seed(a)
        team, lead = ids['boss'], ids['lead']
        staff = '/api/staff'
        alerts = staff+'/bindings/no-checkin-alerts'
        pid, other = 'a'*32, 'b'*32
        clock = self.enterContext(patch('staff.handover.clock',return_value=datetime(2027,1,1,12)))
        clients = {name:client(a,ids[name]) for name in ('lead','boss','admin','other')}
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE staff_bindings SET ended_at='2026-12-31' WHERE id='three'")
            for name in ('one','two','three'):
                for cap in a.access_policy.MEMBER_BUNDLE:
                    db.execute('INSERT INTO access_grants VALUES (?,?,?,?)',(lead,team,cap,str(ids[name])))
            for key in (pid,other):
                db.execute("""INSERT INTO staff_profiles(id,number,full_name,team_id,lead_id,enabled,created_by,created_at)
                    VALUES (?,?,'QA',?,?,1,?,'2026-12-01')""",(key,key[:4],team,lead,team))
                db.execute("INSERT INTO staff_duty_schedules VALUES (?,?,'2027-01-01','duty',?,CURRENT_TIMESTAMP)",
                           (team,key,lead))
            db.commit()

        def post(action, who='lead', status=200, **params):
            r = clients[who].post(staff,json=dict(action=action,team=team,**params))
            self.assertEqual(r.status_code,status,r.data)
            return r.json

        def profile(key=pid):
            return next(p for p in clients['lead'].get(staff).json['profiles'] if p['id']==key)

        def request(key=pid, name='two'):
            result = post('request_bind',profile=key,account=ids[name])
            self.assertTrue(result['bind_requested'])
            self.assertEqual(result['expires_in_ms'],600000)
            q = profile(key)['pending_bind']
            self.assertEqual(q['username'],name)
            self.assertNotIn(ids[name],[r['id'] for r in clients['lead'].get(staff).json['accounts']])
            return q['id']

        def decision(rid, expected, actor=None):
            with a.app.app_context():
                row = a.get_db().execute('SELECT * FROM staff_bind_requests WHERE id=?',(rid,)).fetchone()
                self.assertEqual((row['decision'],row['decided_by']),(expected,actor))
                self.assertEqual(row['decided_at'] is None,expected is None)

        def end(key):
            with a.app.app_context():
                db = a.get_db()
                db.execute("UPDATE staff_bindings SET ended_at=? WHERE profile_id=? AND ended_at IS NULL",
                           (clock.return_value,key))
                db.commit()

        post('request_bind',status=409,profile=pid,account=ids['two'])
        post('bind',profile=pid,account=ids['one'])
        post('bind',status=409,profile=pid,account=ids['two'])
        rid = request()
        post('bind',status=409,profile=other,account=ids['two'])
        post('request_bind',status=409,profile=pid,account=ids['three'])
        post('bind',profile=other,account=ids['three'])
        post('request_bind',status=409,profile=other,account=ids['two'])
        for who in ('lead','other'):
            post('approve_bind',who,403,request_id=rid)
            post('reject_bind',who,403,request_id=rid)
        post('cancel_bind','boss',403,request_id=rid)
        get = clients['boss'].get
        original = get(alerts).json
        self.assertNotIn('pending_bind_requests',original)
        extra = alerts+'?with_dual=1'
        result = get(extra).json
        dual = result.pop('pending_bind_requests')
        self.assertEqual(result,original)
        self.assertEqual(dual['count'],1)
        self.assertEqual(set(dual['items'][0]),set(
            'id team_id team_name profile_id employee_number full_name account_id username requester expires_in_ms'.split()))
        self.assertEqual(clients['other'].get(extra).json['pending_bind_requests']['count'],0)
        self.assertEqual(clients['other'].get(extra+'&team='+str(team)).status_code,403)
        post('cancel_bind',request_id=rid)
        decision(rid,'canceled',lead)
        rid = request()
        post('reject_bind','boss',request_id=rid)
        decision(rid,'reject',team)

        for action in ('approve_bind','cancel_bind','get','watch'):
            rid = request()
            clock.return_value += timedelta(minutes=10,seconds=int(action=='cancel_bind'))
            self.assertEqual(get(extra).json['pending_bind_requests']['count'],0)
            decision(rid,None)  # polling never writes
            if action=='get':
                self.assertIsNone(profile()['pending_bind'])
            elif action=='watch':
                with a.app.app_context():
                    db = a.get_db()
                    if db.db_type=='postgres':
                        with a.app.app_context():
                            locker = a.get_db()
                            locker.execute('SELECT id FROM staff_bind_requests WHERE id=? FOR UPDATE',(rid,)).fetchone()
                            db.execute("SET LOCAL lock_timeout='1s'")
                            self.assertEqual(handover.expire_bind_requests(db,request_id=rid),0)
                            locker.rollback()
                    handover.scan_expired_requests(db)
            else:
                post(action,'lead' if action=='cancel_bind' else 'boss',409,request_id=rid)
            decision(rid,'expired')

        for check, failure in [('risk.check_profile',dict(side_effect=risk.BlockedApplicant())),
                               ('schedule.effective_status',dict(return_value='off'))]:
            rid = request()
            with patch('staff.'+check,**failure):
                post('approve_bind','boss',409,request_id=rid)
            decision(rid,'canceled',team)
        rid = request(other)
        end(other)
        post('approve_bind','boss',409,request_id=rid)
        decision(rid,'canceled',team)
        for enabled, owner in [(False,lead),(True,None)]:
            post('bind',profile=other,account=ids['three'])
            rid = request(other)
            rev = profile(other)['revision']
            end(other)
            post('edit','boss',profile=other,revision=rev,full_name='B',enabled=enabled,lead_id=owner)
            decision(rid,'canceled',team)
            if not enabled:
                post('edit','boss',profile=other,revision=rev+1,full_name='B',enabled=True,lead_id=lead)

        rid = request()
        post('approve_bind','admin',request_id=rid)
        decision(rid,'approve',ids['admin'])
        post('approve_bind','boss',409,request_id=rid)
        self.assertEqual(len(profile()['bindings']),2)
        post('bind',status=409,profile=pid,account=ids['three'])
        with a.app.app_context():
            db = a.get_db()
            b = db.execute("SELECT * FROM staff_bindings WHERE profile_id=? AND slot=2",(pid,)).fetchone()
            self.assertEqual((b['bound_by'],b['account_id']),(ids['admin'],ids['two']))
            log = db.execute("""SELECT * FROM staff_handover_log WHERE to_profile_id=? AND account_id=?
                                AND event_type='same_day_assign'""",(pid,ids['two'])).fetchone()
            self.assertEqual((log['checked_in'],log['actor_id']),(0,ids['admin']))
        clock.return_value += timedelta(seconds=1)
        matrix = get(staff+'/schedule?week=2026-12-28').json
        person = next(p for p in matrix['people'] if p['id']==pid)
        self.assertEqual(person['days'][4]['accounts'],['one','two'])
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE staff_bindings SET ended_at=? WHERE profile_id=? AND slot=2",(clock.return_value,pid))
            db.commit()
        rid = request()
        res = clients['boss'].post(staff+'/roster/'+pid+'/resign',json=dict(reason='left',revision=profile()['revision']))
        self.assertEqual(res.status_code,200,res.data)
        decision(rid,'canceled',team)
