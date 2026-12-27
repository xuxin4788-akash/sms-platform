import io
import os
from unittest.mock import patch
from uuid import uuid4

from PIL import Image
import test_access_policy as base


class StaffDocuments(base.PolicyTest):
    def check_policy(self,a):
        with a.app.app_context():
            db=a.get_db()
            ids={}
            for name,role in [('rootstaff','admin'),('boss','team_admin'),('lead','data_agent'),
                              ('observer','data_agent'),('worker','team_member')]:
                db.execute('INSERT INTO users(username,password_hash,role,team_creator_id) VALUES (?,?,?,?)',
                           (name,a.hash_password('sample123'),role,ids.get('boss')))
                ids[name]=db.execute('SELECT id FROM users WHERE username=?',(name,)).fetchone()['id']
            team=ids['boss']
            a.access_policy.replace(db,team,ids['lead'],team,[a.access_policy.LEAD])
            db.commit()
        clients={}
        for name in ids:
            c=clients[name]=a.app.test_client()
            self.assertEqual(c.post('/api/auth/login',json=dict(username=name,password='sample123')).status_code,200)
        root=clients['rootstaff']
        self.assertEqual(root.post('/api/staff',json=dict(action='create',team=team,number='0009',
            full_name='Demo',lead_id=ids['lead'])).status_code,200)
        pid=root.get('/api/staff?team='+str(team)).json['profiles'][0]['id']
        url='/api/staff/'+pid+'/documents'
        def send(action,who='rootstaff',**fields):
            statements = []
            execute = a.DBWrapper.execute
            def trace(db, sql, params=None):
                statements.append(sql.upper())
                return execute(db, sql, params)
            with patch.object(a.DBWrapper,'execute',trace):
                response = clients[who].post(url,headers={'X-Work-User':str(ids[who])},data=dict(action=action,**fields))
            if response.status_code == 200 and a.get_db_type() == 'postgres':
                locks = [sql for sql in statements if 'FOR UPDATE' in sql]
                if action == 'save':
                    for table in ('USERS','STAFF_PROFILES'):
                        self.assertTrue(any('FROM '+table in sql for sql in locks))
                else:
                    self.assertEqual(locks, [])
            return response
        with patch.dict(os.environ,STAFF_DOCUMENT_KEY=''):
            self.assertEqual(send('summary').status_code,503)
        with patch.dict(os.environ,STAFF_DOCUMENT_KEY='12'*32):
            self.assertEqual(send('summary','boss').status_code,200)
            self.assertEqual(send('view','boss',field='identity').status_code,404)
            for who in ('lead','observer','worker'):
                for action in ('summary','view','save'):
                    self.assertEqual(send(action,who,field='identity').status_code,403)
            self.assertEqual(root.post(url,data={'action':'summary'}).status_code,403)
            number='000TEST123456'
            self.assertEqual(send('save',identity='V-1/23',version='').status_code,400)
            self.assertEqual(send('summary').json['fields'],[])
            out=io.BytesIO()
            Image.new('RGB',(32,32),'blue').save(out,format='JPEG',comment=b'example-metadata')
            version=send('summary','boss').json
            photos=('portrait','front','back')
            for who in ('rootstaff','boss'):
                for key in photos:
                    for raw in (b'bad',out.getvalue()):
                        response=send('save',who,identity=number,version=version['version'],
                                      revision=version['revision'],**{key:(io.BytesIO(raw),'private.jpg')})
                        self.assertEqual(response.status_code,403,(who,key,len(raw)))
            self.assertEqual(send('summary','boss').json,version)
            with a.app.app_context():
                db=a.get_db()
                for table in ('staff_documents','staff_document_log'):
                    self.assertIsNone(db.execute('SELECT 1 FROM '+table+' WHERE profile_id=?',(pid,)).fetchone())
                self.assertIsNone(db.execute('SELECT identity_hash FROM staff_profiles WHERE id=?',(pid,)).fetchone()['identity_hash'])
            self.assertEqual(send('save',identity=number,version='').status_code,200)
            summary=send('summary')
            self.assertEqual(summary.json['masked'],'••••56')
            self.assertNotIn(number,summary.get_data(as_text=True))
            self.assertEqual(send('save',identity='XYZ123',version='').status_code,409)
            self.assertEqual(send('save',identity='ＸＹＺ－１，２．３',version=summary.json['version']).status_code,200)
            view=send('view',field='identity')
            self.assertEqual(view.json['value'],'XYZ123')
            self.assertIn('no-store',view.headers['Cache-Control'])
            # Historical encrypted photos remain readable after admin uploads were retired.
            from staff import crypto
            from staff.photos import normalize
            jpeg=normalize(io.BytesIO(out.getvalue()))
            with a.app.app_context():
                db=a.get_db()
                cipher=crypto.cipher()
                for key in photos:
                    db.execute('INSERT INTO staff_documents(profile_id,field,ciphertext,version) VALUES (?,?,?,?)',
                               (pid,key,crypto.encrypt(cipher,pid,key,jpeg),uuid4().hex))
                db.commit()
            for key in photos:
                image=send('view',field=key)
                self.assertEqual(image.mimetype,'image/jpeg')
                self.assertEqual(image.headers['Cache-Control'],'no-store, private')
                raw=image.data
                self.assertEqual(raw,jpeg)
                self.assertNotIn(b'example-metadata',raw)
                self.assertEqual(Image.open(io.BytesIO(raw)).format,'JPEG')
            with patch.dict(os.environ,STAFF_DOCUMENT_KEY='34'*32):
                self.assertEqual(send('view',field='identity').status_code,503)
                for key in photos:
                    self.assertEqual(send('view',field=key).status_code,503)
            for who in ('boss','lead','rootstaff'):
                self.assertNotIn('XYZ123',clients[who].get('/api/staff').get_data(as_text=True))
            with a.app.app_context():
                db=a.get_db()
                from staff import risk
                self.assertEqual(db.execute('SELECT identity_hash FROM staff_profiles WHERE identity_hash IS NOT NULL').fetchone()['identity_hash'],
                                 risk.fingerprint('identity','XYZ123'))
                rows=db.execute('SELECT ciphertext FROM staff_documents').fetchall()
                self.assertEqual(len(rows),4)
                self.assertTrue(all('XYZ123' not in r['ciphertext'] for r in rows))
                self.assertEqual(db.execute('SELECT COUNT(*) AS n FROM staff_document_log').fetchone()['n'],6)
