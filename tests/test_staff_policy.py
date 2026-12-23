import unittest
from concurrent.futures import ThreadPoolExecutor
import test_access_policy as base


class Staff(base.PolicyTest):
    def check_policy(self, a):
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
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(bind,accounts[1:3])),[200,409])
        self.assertEqual(write('bind',profile=p2['id'],account=accounts[0]),409)
        binding = read()['profiles'][1]['bindings'][0]
        details = dict(first,binding=binding['id'])
        self.assertEqual(write('release',**details),403)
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
        self.assertEqual(write('approve','manager',**decision),200)
        self.assertEqual(write('bind',profile=p2['id'],account=accounts[0]),200)
        self.assertEqual(write('approve','manager',**decision),409)
        self.assertEqual(clients['work0'].get('/api/auth/me').status_code,200)
        self.assertEqual(clients['manager'].put('/api/users/'+str(accounts[0]),json={'is_active':False}).status_code,200)
        self.assertEqual(read()['profiles'][0]['bindings'],[])
        edit = dict(profile=p2['id'],revision=1,full_name='Ana B',enabled=False,lead_id=lead)
        self.assertEqual(write('edit','manager',**edit),200)
        self.assertEqual(write('edit','manager',**edit),409)
        self.assertEqual(len(read()['profiles']),1)
        last = read()['profiles'][0]['bindings'][0]
        remaining = dict(profile=p['id'],account=last['account_id'],binding=last['id'])
        self.assertEqual(write('release','manager',**remaining),200)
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
        self.assertEqual(bind(y),200)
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
            self.assertEqual([r['end_reason'] for r in rows],['approve','account_change'])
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
