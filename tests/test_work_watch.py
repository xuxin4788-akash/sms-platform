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
        def row():
            resp = supervisor.get(board)
            self.assertEqual(resp.status_code,200,resp.data)
            self.assertEqual([r['id'] for r in resp.json['rows']],[uid])
            return resp.json['rows'][0]
        def change(phase,code=200):
            self.assertEqual(employee.post(shift,json={'phase':phase}).status_code,code)
        self.assertEqual(client(observer).get(board).status_code,403)
        self.assertEqual(employee.get(board).status_code,403)
        self.assertEqual(supervisor.post(shift,json={'phase':'working'}).status_code,403)
        self.assertEqual(len(client(admin).get(board).json['rows']),3)
        self.assertEqual({r['id'] for r in client(team).get(board).json['rows']},{uid,peer})
        start = 1800000000000
        with patch.object(work_watch,'now_ms',return_value=start) as clock:
            self.assertEqual(row()['phase'],'off')
            change('working')
            clock.return_value += 179999
            change('working',409)
            self.assertFalse(row()['alert'])
            clock.return_value += 1
            self.assertTrue(row()['alert'])
            self.assertEqual(employee.post('/api/contacts',json={'name':'A','phone':'+525511112222'}).status_code,201)
            self.assertEqual(row()['kind'],'contact')
            with a.app.app_context():
                cid = a.get_db().execute('SELECT id FROM contacts WHERE created_by=?',(uid,)).fetchone()['id']
            clock.return_value += 180000
            note = '/api/contacts/'+str(cid)
            self.assertEqual(employee.put(note,json={'follow_up_note':'hello'}).status_code,200)
            self.assertEqual(row()['kind'],'note')
            clock.return_value += 180000
            self.assertEqual(employee.put(note,json={'follow_up_note':' hello '}).status_code,200)
            self.assertTrue(row()['alert'])
            change('break')
            clock.return_value += 600000
            self.assertFalse(row()['alert'])
            change('working')
            self.assertEqual(row()['idle'],0)
            clock.return_value += 240000
            self.assertTrue(row()['alert'])
            with a.app.app_context():
                db = a.get_db()
                cfg = dict(country='mx',api_domain='example.invalid',voice_appid='test')
                source = a.infinity_archive.source(cfg)
                db.execute("""INSERT INTO voice_configs(name,country,provider,api_domain,voice_appid,voice_accesskey,is_active)
                    VALUES('mex','mx','infin8linx','example.invalid','test','secret',TRUE)
                    ON CONFLICT(country) DO UPDATE SET provider='infin8linx',api_domain='example.invalid',
                    voice_appid='test',voice_accesskey='secret',is_active=1""")
                db.execute("INSERT INTO infinity_progress VALUES(?, 'mx','2027-01-15 00:00:00','2027-01-16 00:00:00')",(source,))
                db.execute("""INSERT INTO infinity_cdr(source,call_key,country,started_at,extension,answered,seconds,raw_json,binding,account_id,team_id)
                     VALUES(?,'one','mx','2027-01-15 08:20:00','51',1,60,'{"direction":2}','matched',?,?)""",
                     (source,uid,team))
                db.commit()
            self.assertEqual(row()['kind'],'infinity')
            self.assertEqual(row()['idle'],120)
            change('off')
            self.assertFalse(row()['alert'])
            with a.app.app_context():
                db = a.get_db()
                a.access_policy.replace(db,team,lead,team,[])
                db.commit()
            self.assertEqual(supervisor.get(board).status_code,403)
