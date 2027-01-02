"""Scoped password delegation under real SQLite and PostgreSQL sessions."""
import json
import test_access_policy as base


class GroupLeadTest(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            def add(name, role, team=None):
                db.execute("""INSERT INTO users(username,password_hash,role,team_creator_id)
                              VALUES (?,?,?,?)""", (name, a.hash_password('sample123'), role, team))
                return db.execute('SELECT id FROM users WHERE username=?', (name,)).fetchone()['id']
            add('lead_creator', 'admin')
            team = add('boss', 'team_admin')
            other = add('other', 'team_admin')
            lead = add('lead', 'data_agent', team)
            second = add('second', 'data_agent', team)
            member = add('member', 'team_member', team)
            peer = add('peer', 'team_member', team)
            outside = add('outside', 'team_member', other)
            db.execute("UPDATE users SET extnumber='6001' WHERE id=?", (member,))
            db.execute("INSERT INTO extensions(extnumber,country,assigned_to) VALUES ('6001','mx',?)", (member,))
            db.execute("""INSERT INTO business_access(uid,team_id,settings,voice_country)
                          VALUES (?,?,'{"channel_id":1,"sms":true,"voice":true}','mx')""",(member,team))
            db.execute("""INSERT INTO business_access(uid,team_id,settings)
                          VALUES (?,?,'{"sms_cap":600,"sms_cap_mx":500}')""",(team,team))
            db.commit()

        def login(name, password='sample123'):
            c = a.app.test_client()
            self.assertEqual(c.post('/api/auth/login', json=dict(username=name,password=password)).status_code,200)
            return c
        manager, agent, old = login('boss'), login('lead'), login('member')
        path = '/api/access/'+str(lead)
        report = '/api/agent/report?kind=overview&day=2026-12-14'
        admin = login('lead_creator')
        create = dict(username='newlead', password='sample123', role='data_agent', group_lead=True)
        def post(actor, **changes):
            return actor.post('/api/users', json={**create, **changes}).status_code
        self.assertEqual(post(admin), 400)
        self.assertEqual(post(manager, role='team_member'), 400)
        self.assertEqual(post(manager, group_lead='false'), 400)
        self.assertEqual(post(manager, assign_extension=True), 400)
        self.assertEqual(post(agent), 403)
        for key in ('manage', 'data', 'create_data'):
            with a.app.app_context():
                db = a.get_db()
                db.execute('UPDATE business_access SET settings=? WHERE uid=?', (json.dumps({key:False}), team))
                db.commit()
            self.assertEqual(post(manager), 403)
        with a.app.app_context():
            db = a.get_db()
            db.execute('UPDATE business_access SET settings=? WHERE uid=?', ('{"sms_cap":600,"sms_cap_mx":500}',team))
            db.commit()
        self.assertEqual(post(manager, team_creator_id=other), 201)
        self.assertEqual(post(admin, username='adminlead', team_creator_id=team), 201)
        for name in ('newlead','adminlead'):
            created = login(name)
            user = created.get('/api/auth/me').json['user']
            self.assertTrue(user['group_lead'])
            self.assertEqual(user['role'], 'data_agent')
            with a.app.app_context():
                self.assertEqual(a.access_policy.grants(a.get_db(), user['id']), [['group_lead','']])
            self.assertEqual(created.post(f'/api/agent/members/{member}/password',json={'password':'sample123'}).status_code,403)
            self.assertTrue(any(u['id']==user['id'] and u['team_creator_id']==team for u in manager.get('/api/users').json['users']))
        def save(enable, mid=member, partial=False):
            data = manager.get(path).json
            rights = [[k,str(mid)] for k in data['bundle']]
            return manager.put(path,json=dict(team=team,rights=rights[:1] if partial else rights,
                                              group_lead=enable,previous=data['rights'])).status_code
        def reset(mid, **fields):
            return agent.post(f'/api/agent/members/{mid}/password',json=fields or dict(password='newpass123')).status_code
        self.assertEqual(login('other').get(path).status_code,403)
        self.assertEqual(save(False),200)
        self.assertEqual(reset(member),403)
        self.assertIsNone(agent.get(report).json['rows'][0]['lead_name'])
        self.assertEqual(save(True, outside),400)
        self.assertEqual(save(True, partial=True),400)
        self.assertEqual(save(True),200)
        url = '/api/role-permissions/group-lead'
        observer = login('second')
        def me(c):
            return c.get('/api/auth/me').json['user']
        original = me(observer)
        self.assertTrue(me(agent)['group_lead'])
        self.assertTrue(me(agent)['agent_voice'])
        self.assertFalse(me(agent)['work_inbox'])
        self.assertEqual(manager.put(url,json=dict(menu=[])).status_code,403)
        self.assertEqual(admin.delete(url).status_code,403)
        self.assertEqual(admin.put(url,json=dict(permissions=['users'])).status_code,403)
        self.assertEqual(admin.put(url,json=dict(menu=['users','settlement'])).status_code,200)
        self.assertFalse(me(agent)['agent_voice'])
        self.assertEqual(me(agent)['permissions'],[])
        self.assertEqual(agent.get('/api/agent/voice/cdr').status_code,403)
        self.assertEqual(agent.get(report).status_code,403)
        self.assertEqual(agent.get(report+'&export=1').status_code,403)
        self.assertEqual(reset(member),403)
        self.assertEqual(agent.get('/api/users').status_code,403)
        self.assertEqual(me(observer),original)
        self.assertEqual(admin.put(url,json=dict(menu=['agent-report'])).status_code,200)
        self.assertFalse(me(agent)['agent_voice'])
        self.assertEqual(agent.get(report).status_code,200)
        self.assertEqual(admin.put(url,json=dict(menu=['voice-cdr','agent-report'])).status_code,200)
        self.assertTrue(me(agent)['agent_voice'])
        self.assertEqual(me(observer),original)
        self.assertTrue(next(u for u in manager.get('/api/users').json['users'] if u['id']==lead)['group_lead'])
        rows = agent.get(report).json['rows']
        self.assertEqual([r['id'] for r in rows],[member])
        self.assertTrue(rows[0]['can_reset'])
        self.assertEqual(rows[0]['lead_name'],'lead')
        from openpyxl import load_workbook
        from io import BytesIO
        for actor in (admin, manager):
            for query,expected in [('role=group-lead&search=LEAD', {'lead','newlead','adminlead'}),
                                   ('role=data_agent', {'second'})]:
                directory = actor.get('/api/users?'+query).json['users']
                self.assertEqual({u['username'] for u in directory},expected)
                export = actor.get('/api/users/export?'+query)
                self.assertEqual(export.status_code,200)
                records = list(load_workbook(BytesIO(export.data)).active.values)[1:]
                self.assertEqual([(r[0],r[1]) for r in records], [(u['id'],u['username']) for u in directory])
                if 'group-lead' in query:
                    self.assertTrue(all(r[3]=='Líder de grupo' for r in records))
        self.assertEqual(login('other').get('/api/users?role=group-lead').json['users'],[])
        sheet = load_workbook(BytesIO(agent.get(report+'&export=1').data)).active
        self.assertEqual(sheet['Z1'].value,'Líder asignado')
        self.assertEqual(sheet['Z2'].value,'lead')
        self.assertEqual(sheet.max_column,35)
        self.assertEqual(sheet['B1'].value,'Empleado vinculado')
        self.assertEqual(rows[0]['staff_number'],'')
        with a.app.app_context():
            db=a.get_db()
            db.execute("""INSERT INTO staff_profiles
                (id,number,training_number,full_name,team_id,enabled,created_by,created_at,recruiter_id)
                VALUES ('binding','=QA','TR-0001','Sensitive Name',?,1,?,CURRENT_TIMESTAMP,?)""",(team,team,lead))
            db.execute("""INSERT INTO staff_bindings(id,profile_id,account_id,slot,bound_by,started_at)
                VALUES ('binding','binding',?,1,?,CURRENT_TIMESTAMP)""",(member,team))
            db.commit()
            from unittest.mock import patch
            with patch('staff.attribution.current_numbers',side_effect=AssertionError):
                counts,_,_=a.access_policy.overview_data(db,lead,team,'2026-12-14','2026-12-15',lambda:[],False,counts_only=True)
                self.assertNotIn('staff_number',counts[member])
        row=agent.get(report).json['rows'][0]
        self.assertNotIn('Sensitive Name',str(row))
        self.assertNotIn('team_id',row)
        self.assertEqual(row['staff_number'],'=QA')
        cell=load_workbook(BytesIO(agent.get(report+'&export=1').data)).active['B2']
        self.assertEqual((cell.value,cell.data_type),('=QA','s'))
        for sql,args,expected in [
            ("UPDATE staff_profiles SET team_id=? WHERE id='binding'",(other,),''),
            ("UPDATE staff_profiles SET stage='in_training',enabled=0,team_id=NULL WHERE id='binding'",(),'TR-0001'),
            ("UPDATE staff_bindings SET ended_at=CURRENT_TIMESTAMP WHERE id='binding'",(),'')]:
            with a.app.app_context():
                db=a.get_db()
                db.execute(sql,args)
                db.commit()
            self.assertEqual(agent.get(report).json['rows'][0]['staff_number'],expected)
        self.assertFalse({'price','cost','fees'} & rows[0].keys())
        self.assertEqual(agent.get(report+'&export=1&member='+str(peer)).status_code,403)
        self.assertEqual(agent.put(path,json={}).status_code,403)
        self.assertEqual(agent.put('/api/users/'+str(member),json=dict(password='password')).status_code,403)
        for mid in (lead,team,other,peer,outside):
            self.assertEqual(reset(mid),403)
        self.assertEqual(reset(member,password='tiny'),400)
        self.assertEqual(reset(member,password='newpass123',role='admin'),400)
        def account_snapshot():
            with a.app.app_context():
                db = a.get_db()
                return [[dict(r) for r in db.execute(query).fetchall()] for query in (
                    "SELECT id,username,role,is_active,deleted_at,team_creator_id,extnumber FROM users ORDER BY id",
                    "SELECT * FROM business_access ORDER BY uid",
                    "SELECT * FROM extensions ORDER BY id",
                    "SELECT * FROM access_grants ORDER BY subject_id,capability,resource")]
        before = account_snapshot()
        user = f'/api/users/{member}'
        forbidden = [
            ('POST','/api/users',dict(username='unexpected',role='team_member')),
            ('POST','/api/users/bulk',dict(users=[dict(username='unexpected')])),
            ('POST','/api/users/bulk-import',{}),
            ('DELETE',user,{}),
            ('POST','/api/users/bulk-delete',dict(ids=[member])),
            ('POST','/api/users/bulk-password',dict(ids=[member])),
            ('PUT',user,dict(is_active=False)),
            ('PUT',user,dict(release_extension=True)),
            ('PUT',user,dict(assign_extension=True)),
            ('POST','/api/users/refill-extensions',dict(ids=[member])),
            ('PUT',user+'/policy',dict(changes=dict(extension=None,channel_id=None))),
            ('PUT','/api/admin/operations/staff',dict(ids=[member],changes=dict(channel_id=None))),
            ('PUT',f'/api/users/{team}/policy',dict(changes=dict(sms_cap=0,sms_cap_mx=0))),
            ('POST','/api/config/daily-limit',dict(type='sms',limit=0)),
            ('PUT','/api/config/team-api-config',dict(team_admin_id=team,daily_sms_limit=0)),
        ]
        for method, url, body in forbidden:
            with self.subTest(method=method,url=url,body=body):
                self.assertEqual(agent.open(url,method=method,json=body).status_code,403)
        for key in ('is_active','release_extension','assign_extension','channel_id','sms_cap','sms_cap_mx'):
            self.assertEqual(reset(member,password='newpass123',**{key:0}),400)
        self.assertEqual(reset(member),200)
        self.assertEqual(account_snapshot(),before)
        self.assertEqual(old.get('/api/auth/me').status_code,401)
        login('member','newpass123')
        with a.app.app_context():
            db = a.get_db()
            record = db.execute('SELECT current_grants FROM access_history WHERE actor_id=? AND subject_id=?',
                                (lead,member)).fetchone()['current_grants']
            self.assertIn('lead_password_reset',record)
            self.assertNotIn('newpass123',record)
            db.execute('UPDATE users SET is_active=0 WHERE id=?',(member,))
            db.commit()
        self.assertEqual(reset(member),403)
        with a.app.app_context():
            db = a.get_db()
            db.execute('UPDATE users SET is_active=1 WHERE id=?',(member,))
            db.execute("UPDATE business_access SET settings=? WHERE uid=?",('{"manage":false}',team))
            db.commit()
        self.assertEqual(reset(member),403)
        self.assertEqual(save(True, peer),403)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE business_access SET settings='{}' WHERE uid=?",(team,))
            db.commit()
        self.assertEqual(save(True,peer),200)
        self.assertEqual(reset(member),403)
        # An older client must not silently expand a leader's password scope.
        settings = manager.get(path).json
        self.assertEqual(manager.put(path,json=dict(team=team,previous=settings['rights'],
            rights=[[k,str(member)] for k in settings['bundle']])).status_code,409)
        with a.app.app_context():
            db = a.get_db()
            db.execute('UPDATE users SET team_creator_id=? WHERE id=?',(other,peer))
            db.commit()
        self.assertEqual(reset(peer),403)
        self.assertEqual(agent.get(report).json['rows'],[])
        with a.app.app_context():
            db = a.get_db()
            db.execute('UPDATE users SET team_creator_id=? WHERE id=?',(team,peer))
            db.commit()
        self.assertEqual(save(False,peer),200)
        self.assertEqual(reset(peer),403)
        self.assertEqual(manager.get(path).json['rights'], [])
        self.assertEqual(agent.get(report).json['rows'], [])
        self.assertEqual(agent.get(report + '&member=' + str(peer) + '&export=1').status_code,403)
        self.assertEqual(save(False,peer),200)
        self.assertNotIn('can_reset', agent.get(report).json['rows'][0])

        # Two ordinary observers may overlap. Promotion must recheck even a stale form.
        second_path = '/api/access/'+str(second)
        def payload(url, enable, *mids):
            data = manager.get(url).json
            return dict(team=team,previous=data['rights'],group_lead=enable,
                        rights=[[k,str(m)] for m in mids for k in data['bundle']])
        self.assertEqual(manager.put(second_path,json=payload(second_path,False,peer)).status_code,200)
        pending = payload(second_path,True,peer,member)
        self.assertEqual(save(True,peer),200)
        self.assertEqual(manager.get(second_path).json['other_leads'],{str(peer):'lead'})
        denied = manager.put(second_path,json=pending)
        self.assertEqual(denied.status_code,409)
        self.assertEqual(denied.json['conflicts'],[str(peer)])
        self.assertEqual(manager.get(second_path).json['rights'],pending['previous'])
        self.assertEqual(manager.put(second_path,json=payload(second_path,False,member,peer)).status_code,200)
        self.assertEqual(manager.put(path,json=payload(path,True)).status_code,200)
        self.assertEqual(agent.get(report).json['rows'],[])
        self.assertEqual(reset(peer),403)
        self.assertEqual(manager.put(second_path,json=payload(second_path,True,peer)).status_code,200)
        self.assertEqual(save(True,peer),409)
        self.assertEqual(save(False,peer),200)
        self.assertEqual(reset(peer),403)
        self.assertEqual(agent.get(report).json['rows'], [])
        self.assertEqual(save(False,peer),200)
        self.assertEqual(agent.get(report).json['rows'][0]['lead_name'],'second')
        self.assertTrue(login('second').get(report).json['rows'][0]['can_reset'])

        # Concurrent writes for different leads must serialize on their common team.
        if self._testMethodName == 'test_postgres':
            from concurrent.futures import ThreadPoolExecutor
            from threading import Barrier
            barrier = Barrier(2)
            with manager.session_transaction() as sess:
                auth = dict(sess)
            def claim(args):
                url, body = args
                client = a.app.test_client()
                with client.session_transaction() as sess:
                    sess.update(auth)
                barrier.wait(timeout=10)
                return client.put(url,json=body).status_code
            attempts = [(path,payload(path,True,member)),(second_path,payload(second_path,True,peer,member))]
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(sorted(pool.map(claim,attempts)),[200,409])

        # Release the whole roster on deactivation, single and bulk archival.
        # Keep an overlapping observer throughout, including after reactivation.
        def assign(url, leader, *ids):
            self.assertEqual(manager.put(url, json=payload(url, leader, *ids)).status_code, 200)

        assign(second_path, False, member, peer)
        self.assertEqual(manager.get(second_path).json['rights'], [])
        assign(second_path, False, member, peer)
        assign(path, True, member, peer)
        observer = login('second')
        observer_grants = manager.get(second_path).json['rights']

        def released(uid):
            with a.app.app_context():
                db = a.get_db()
                self.assertEqual(a.access_policy.grants(db, uid), [])
                self.assertEqual(a.access_policy.lead_members(db, uid, team), set())
            self.assertEqual(manager.get(second_path).json['rights'], observer_grants)
            rows = observer.get(report).json['rows']
            self.assertEqual({r['id'] for r in rows}, {member, peer})
            self.assertTrue(all(r['lead_name'] is None and not r.get('can_reset') for r in rows))
            self.assertEqual(manager.get(second_path).json['other_leads'], {})

        account = f'/api/users/{lead}'
        self.assertEqual(manager.put(account, json={'is_active':False}).status_code, 200)
        released(lead)
        fresh = next(u['id'] for u in manager.get('/api/users').json['users'] if u['username']=='newlead')
        fresh_path = f'/api/access/{fresh}'
        assign(fresh_path, True, member, peer)
        self.assertEqual(manager.put(account, json={'is_active':True}).status_code, 200)
        self.assertEqual(manager.get(path).json['rights'], [])
        self.assertEqual(manager.get(path).json['other_leads'], {str(mid):'newlead' for mid in (member,peer)})
        self.assertEqual(login('lead').get(report).json['rows'], [])
        self.assertEqual(manager.delete(f'/api/users/{fresh}').status_code, 200)
        released(fresh)
        assign(path, True, member, peer)
        result = manager.post('/api/users/bulk-delete', json={'ids':[lead]})
        self.assertEqual(result.json['deleted_count'], 1)
        released(lead)
        assign(second_path, True, member, peer)
        self.assertTrue(all(r['can_reset'] for r in observer.get(report).json['rows']))
