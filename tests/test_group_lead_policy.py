"""Scoped password delegation under real SQLite and PostgreSQL sessions."""
import test_access_policy as base


class GroupLeadTest(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            def add(name, role, team=None):
                db.execute("""INSERT INTO users(username,password_hash,role,team_creator_id)
                              VALUES (?,?,?,?)""", (name, a.hash_password('sample123'), role, team))
                return db.execute('SELECT id FROM users WHERE username=?', (name,)).fetchone()['id']
            team = add('boss', 'team_admin')
            other = add('other', 'team_admin')
            lead = add('lead', 'data_agent', team)
            member = add('member', 'team_member', team)
            peer = add('peer', 'team_member', team)
            outside = add('outside', 'team_member', other)
            db.commit()

        def login(name, password='sample123'):
            c = a.app.test_client()
            self.assertEqual(c.post('/api/auth/login', json=dict(username=name,password=password)).status_code,200)
            return c
        manager, agent, old = login('boss'), login('lead'), login('member')
        path = '/api/access/'+str(lead)
        report = '/api/agent/report?kind=overview&day=2026-12-14'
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
        self.assertEqual(save(True, outside),400)
        self.assertEqual(save(True, partial=True),400)
        self.assertEqual(save(True),200)
        self.assertTrue(agent.get('/api/auth/me').json['user']['group_lead'])
        self.assertTrue(next(u for u in manager.get('/api/users').json['users'] if u['id']==lead)['group_lead'])
        rows = agent.get(report).json['rows']
        self.assertEqual([r['id'] for r in rows],[member])
        self.assertTrue(rows[0]['can_reset'])
        self.assertFalse({'price','cost','fees'} & rows[0].keys())
        self.assertEqual(agent.get(report+'&export=1&member='+str(peer)).status_code,403)
        self.assertEqual(agent.put(path,json={}).status_code,403)
        self.assertEqual(agent.put('/api/users/'+str(member),json=dict(password='password')).status_code,403)
        for mid in (lead,team,other,peer,outside):
            self.assertEqual(reset(mid),403)
        self.assertEqual(reset(member,password='tiny'),400)
        self.assertEqual(reset(member,password='newpass123',role='admin'),400)
        self.assertEqual(reset(member),200)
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
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",(team,team,'{"manage":false}'))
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
        self.assertNotIn('can_reset', agent.get(report).json['rows'][0])
