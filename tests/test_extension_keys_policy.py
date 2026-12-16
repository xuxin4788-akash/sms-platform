import io
from datetime import datetime, timedelta
import infinity_archive as archive
import os
from unittest.mock import patch
from openpyxl import Workbook
import test_access_policy as base
from test_agent_extensions_policy import seed


class Credentials(base.PolicyTest):
    @patch.dict(os.environ,EXTENSION_KEY='01'*32)
    def check_policy(self,a):
        team = seed(a)
        with a.app.app_context():
            db = a.get_db()
            admin = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            db.execute("UPDATE users SET session_token='test' WHERE id=?",(admin,))
            def add(name,parent,role='team_member'):
                return db.execute("""INSERT INTO users(username,password_hash,role,country,team_creator_id,session_token)
                    VALUES (?,'unchanged',?,'mx',?,'test')""",(name,role,parent)).lastrowid
            one,two = add('first',team),add('second',team)
            other = add('third',add('other',None,'team_admin'))
            db.commit()
        def client(uid):
            c = a.app.test_client()
            with c.session_transaction() as s:
                s.update(user_id=uid,session_token='test')
            return c
        root,boss,agent = map(client,[admin,team,one])
        def upload(data,cc='mx'):
            return root.post('/api/extensions',data={'country':cc,'file':(io.BytesIO(
                ('Extension,Password\n'+data).encode()),'numbers.csv')})
        path = '/api/users/refill-extensions'
        def fill(*ids):
            return boss.post(path,json=dict(ids=ids))
        def set_manager(settings):
            with a.app.app_context():
                db = a.get_db()
                db.execute("UPDATE business_access SET settings=? WHERE uid=?",(settings,team))
                db.commit()
        set_manager('{"voice":false,"manage":true}')
        self.assertEqual(fill(one).status_code,403)
        set_manager('{"voice":true,"manage":false,"create":true,"voice_countries":["mx","pe"]}')
        self.assertEqual(boss.post('/api/users/bulk-password',json=dict(ids=[one],preview=True)).status_code,403)
        self.assertEqual(boss.put('/api/users/'+str(one),json=dict(full_name='changed')).status_code,403)
        self.assertEqual(fill(one).status_code,403)
        self.assertFalse(boss.get('/api/users').json['actions']['voice'])
        entry = '/api/users/'+str(one)+'/policy'
        state = boss.get(entry).json
        self.assertFalse(state['extensions'])
        self.assertEqual(boss.put(entry,json=dict(previous=state['previous'],
            changes=dict(voice=True,extension=1,voice_country='mx'))).status_code,403)
        self.assertEqual(boss.post('/api/users',json=dict(username='blocked',country='mx',
            assign_extension=True)).status_code,403)
        self.assertEqual(boss.post('/api/users/bulk',json=dict(users=[dict(username='blocked')],
            assign_extensions='eligible')).status_code,403)
        from test_agent_extensions_policy import sheet
        self.assertEqual(boss.post('/api/users/bulk-import',data=dict(file=sheet('mx'),
            assign_extensions='eligible')).status_code,403)
        set_manager('{"voice":true,"manage":true,"voice_countries":["mx","pe"]}')
        self.assertEqual(fill(one,other).status_code,403)
        self.assertEqual(agent.post(path,json=dict(ids=[one])).status_code,403)
        with a.app.app_context():
            db = a.get_db()
            peruvian = add('peruvian',team)
            db.execute('INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)',
                       (peruvian,team,'{"agent_country":"pe","voice":true,"sms":false}'))
            db.commit()
            bound = datetime.fromisoformat(str(db.execute(
                'SELECT MAX(observed_at) AS t FROM infinity_bindings').fetchone()['t']))+timedelta(seconds=1)
        with patch.object(archive,'utcnow',return_value=bound):
            self.assertEqual(fill(one,two,peruvian).json,dict(assigned=2,skipped=0,shortage={'mx':1}))
        with a.app.app_context():
            before = bound - timedelta(microseconds=1)
            lookup = archive.binding_lookup(a.get_db(),before,bound+timedelta(seconds=1))
            self.assertIsNone(lookup('pe','8002',before)[1])
            self.assertEqual(lookup('pe','8002',bound)[1:4],(peruvian,'peruvian',team))
        self.assertEqual(upload('8002,099','pe').status_code,200)
        self.assertEqual(client(peruvian).get('/api/my-extension').json['password'],'099')
        self.assertEqual(root.post('/api/extensions',data=dict(country='mx',file=(
            io.BytesIO(b'7001,Secret123'),'unsafe.csv'))).status_code,400)
        self.assertEqual(upload('7001,Secret123','pe').status_code,409)
        self.assertEqual(upload('7001,Secret123\n7001,other').status_code,400)
        b = Workbook()
        b.active.append(['分机号','分机密码'])
        b.active.append(['7001','00123&Secret'])
        b.active.append(['7003','other'])
        f = io.BytesIO()
        b.save(f)
        f.seek(0)
        res = root.post('/api/extensions',data=dict(country='mx',file=(f,'pool.xlsx')))
        self.assertEqual(res.json['password_count'],2)
        self.assertNotIn(b'Secret',res.data)
        self.assertEqual(fill(one,two).json,dict(assigned=1,skipped=1,shortage={}))
        listing = root.get('/api/extensions?country=mx')
        self.assertTrue(next(r for r in listing.json['extensions'] if r['extnumber']=='7001')['has_password'])
        self.assertNotIn(b'Secret',listing.data)
        url = '/api/my-extension'
        self.assertEqual(boss.get(url).status_code,403)
        res = agent.get(url+'?id='+str(two),headers={'Origin':'https://outside.invalid'})
        self.assertNotIn('Access-Control-Allow-Origin',res.headers)
        self.assertIn('no-store',res.headers['Cache-Control'])
        self.assertEqual(res.json,dict(country='mx',number='7001',password='00123&Secret'))
        self.assertEqual(upload('7001,"fresh,Secret"').status_code,200)
        self.assertEqual(upload('7001,').status_code,200)
        self.assertEqual(agent.get(url).json['password'],'fresh,Secret')
        with a.app.app_context():
            db = a.get_db()
            for row in db.execute("SELECT ciphertext FROM extension_secrets").fetchall():
                self.assertNotIn('Secret',row['ciphertext'])
            self.assertEqual(db.execute('SELECT password_hash FROM users WHERE id=?',(one,)).fetchone()['password_hash'],'unchanged')
            db.execute('UPDATE extensions SET assigned_to=NULL WHERE assigned_to=?',(one,))
            db.commit()
        self.assertEqual(agent.get(url).status_code,403)
