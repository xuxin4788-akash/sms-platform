"""New team members may select a delegated country without changing the team."""
import json
from io import BytesIO
from pathlib import Path
from openpyxl import Workbook
import test_access_policy as base


class AgentCountry(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET session_token='test' WHERE role='admin'")
            admin = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            db.execute("""INSERT INTO users(username,password_hash,role,country,session_token)
                        VALUES ('leader','unused','team_admin','mx','test')""")
            team = db.execute("SELECT id FROM users WHERE username='leader'").fetchone()['id']
            policy = dict(cross=False,sms_countries=['mx','pe'], voice_countries=['mx'], sms_cap_pe=100, sms_cap_mx=500)
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
                       (team,team,json.dumps(policy)))
            db.execute("""INSERT INTO sms_api_configs(name,country,domain,spid,api_pwd,is_active)
                        VALUES ('Peru','PE','test.invalid','fake','pass',TRUE)""")
            if db.db_type == 'postgres':
                import psycopg2
                guard = (Path(__file__).resolve().parents[1]/'deploy/check-country-routes.sql').read_text()
                db.execute("INSERT INTO email_config(is_active) VALUES (FALSE)")
                db.commit()
                with db.conn.cursor() as cur:
                    cur.execute(guard)
                    self.assertTrue(any('sms pe limit=100 affected_staff=0' in n for n in db.conn.notices))
                    db.execute("UPDATE business_access SET settings=? WHERE uid=?",
                               (json.dumps(dict(policy,sms_cap_pe=0)),team))
                    db.commit()
                    with self.assertRaises(psycopg2.errors.RaiseException):
                        cur.execute(guard)
                    db.rollback()
                    db.execute("UPDATE business_access SET settings=? WHERE uid=?", (json.dumps(policy),team))
            db.commit()

        def client(uid):
            c = a.app.test_client()
            with c.session_transaction() as s:
                s.update(user_id=uid,session_token='test')
            return c

        leader, root = client(team), client(admin)
        url = '/api/users'
        choices = leader.get(url).json['agent_countries'][str(team)]
        self.assertEqual(set(choices['routes']),{'mx','pe'})
        self.assertEqual(choices['routes']['pe'],dict(sms=True,voice=False))
        for cc, status in [('xx',400),('ar',403),('co',403)]:
            self.assertEqual(leader.post(url,json=dict(username='bad',country=cc)).status_code,status)
        self.assertEqual(leader.post(url,json=dict(username='bad',country='pe',assign_extension=True)).status_code,403)
        def ok(result):
            self.assertIn(result.status_code,(200,201),result.json.get('error'))
        ok(leader.post(url,json=dict(username='direct',country='PE')))
        ok(root.post(url,json=dict(username='system',country='pe',team_creator_id=team)))
        ok(leader.post(url+'/bulk',json=dict(country='pe',users=[
            dict(username='batch'),dict(username='home',country='mx'),dict(username='bad',country='wrong')])))
        xlsx = Workbook()
        xlsx.active.append(['usuario','pais'])
        xlsx.active.append(['sheet','Perú'])
        xlsx.active.append(['chinese','秘鲁'])
        xlsx.active.append(['invalid','other'])
        file = BytesIO()
        xlsx.save(file)
        file.seek(0)
        ok(leader.post(url+'/bulk-import',data=dict(file=(file,'agents.xlsx'),country='mx')))
        rows = {u['username']:u for u in leader.get(url).json['users']}
        self.assertFalse({'bad','invalid'} & rows.keys())
        self.assertEqual(rows['home']['country'],'mx')
        ok(leader.put(url+'/'+str(rows['direct']['id']),json=dict(full_name='Updated',country='mx')))
        with a.app.app_context():
            db = a.get_db()
            for name in ('direct','system','batch','sheet','chinese'):
                user = dict(db.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone())
                self.assertEqual(user['country'],'pe')
                self.assertEqual(a.get_team_sms_config(user['id'])['name'],'Peru')
                self.assertEqual(a.member_sms_quota(db,user)['limit'],100)
                self.assertFalse(a.business_policy.member(db,user)['voice'])
            self.assertEqual(a.business_policy.load(db,team),policy)
            if db.db_type == 'postgres':
                db.commit()
                with db.conn.cursor() as cur, self.assertRaises(psycopg2.errors.RaiseException):
                    cur.execute(guard)
                db.rollback()
            db.execute("INSERT INTO extensions(country,extnumber) VALUES ('pe','770991')")
            db.execute("UPDATE business_access SET settings=? WHERE uid=?",
                       (json.dumps(dict(policy,voice_countries=['pe'])),team))
            db.commit()
        ok(leader.post(url,json=dict(username='with-phone',country='pe',assign_extension=True)))
        with a.app.app_context():
            db = a.get_db()
            owner = db.execute("SELECT id,assigned_to FROM extensions WHERE extnumber='770991'").fetchone()
            settings = a.business_policy.load(db,owner['assigned_to'])
            self.assertEqual((settings['extension'],settings['voice_country']),(owner['id'],'pe'))
            self.assertTrue(a.business_policy.member(db,dict(id=owner['assigned_to'],team_creator_id=team))['voice'])
            db.execute("UPDATE business_access SET settings=? WHERE uid=?",(json.dumps(dict(policy,sms_countries=['mx','co'])),team))
            db.commit()
        ok(leader.post(url,json=dict(username='colombia',country='co')))
        self.assertEqual(leader.post(url,json=dict(username='denied',country='pe')).status_code,403)


class ArgentinaTemplate(base.PolicyTest):
    def check_policy(self, a):
        from openpyxl import load_workbook
        from test_agent_extensions_policy import seed
        team = seed(a)
        c = a.app.test_client()
        with c.session_transaction() as sess:
            sess.update(user_id=team,session_token='test')
        book = load_workbook(BytesIO(c.get('/api/users/template').data))
        ws = book.active
        self.assertIn('AR Argentina',ws['D1'].comment.text)
        dropdown = ws.data_validations.dataValidation[0]
        self.assertEqual(str(dropdown.sqref),'D2:D501')
        self.assertIn('AR',dropdown.formula1.strip('"').split(','))
        ws.append(['agent-ar','','','AR'])
        def file():
            data = BytesIO()
            book.save(data)
            data.seek(0)
            return data,'agents.xlsx'
        self.assertEqual(c.post('/api/users/extension-preview',data={'file':file()}).json,
                         {'countries':['ar']})
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE business_access SET settings=? WHERE uid=?",
                       (json.dumps(dict(voice_countries=['mx','ar'],sms_countries=['mx'])),team))
            db.execute("INSERT INTO extensions(country,extnumber) VALUES ('ar','9001')")
            db.commit()
        result = c.post('/api/users/bulk-import',data=dict(file=file(),assign_extensions='eligible'))
        self.assertEqual(result.status_code,200)
        users = c.get('/api/users').json['users']
        self.assertEqual([(u['country'],u['extnumber']) for u in users],[('ar','9001')])
        with a.app.app_context():
            self.assertFalse(a.business_policy.member(a.get_db(),users[0])['sms'])
