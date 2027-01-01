"""Real HTTP routes and transactions on disposable SQLite and PostgreSQL schemas."""
from concurrent.futures import ThreadPoolExecutor
import os
from staff_test_storage import Memory, multipart, registration, employee_photos, apply_photos, snap
import json
from staff import application, crypto, risk
from auth.passwords import verify_and_upgrade
import unittest
from unittest.mock import patch
import test_access_policy as base

S = '/api/staff'
C = S+'/candidates'
B = S+'/blacklist'
L = S+'/links'
H = S+'/recruiter-summary'
K = S+'/lead-codes'


class Onboarding(base.PolicyTest):
    def check_policy(self,a):
        self.enterContext(patch.dict(os.environ,STAFF_DOCUMENT_KEY=os.urandom(32).hex()))
        self.enterContext(patch("staff.storage.backend",return_value=Memory()))
        ids = {}
        with a.app.app_context():
            db = a.get_db()
            for name,role in [('boss','team_admin'),('other','team_admin'),('hr','hr_recruiter'),
                              ('hr2','hr_recruiter'),('teach','trainer'),('coach','trainer'),
                              ('one','data_agent'),('two','data_agent'),('member','team_member')]:
                team = ids.get('boss') if role in ('data_agent','team_member','hr_recruiter','trainer') else None
                db.execute("INSERT INTO users(username,role,password_hash,team_creator_id) VALUES (?,?,'x',?)",
                           (name,role,team))
                ids[name] = db.execute('SELECT id FROM users WHERE username=?',(name,)).fetchone()['id']
            ids['root'] = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            team = ids['boss']
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
                       (team,team,'{"staff_onboarding":true}'))
            db.execute("UPDATE users SET full_name='  Ana RH  ' WHERE username='hr'")
            for name in ('one','two'):
                rights = [a.access_policy.LEAD]
                if name=='one':
                    rights += [[k,str(ids['member'])] for k in a.access_policy.MEMBER_BUNDLE]
                a.access_policy.replace(db,team,ids[name],team,rights)
            db.execute("UPDATE users SET session_token='fixture'")
            db.commit()

        prepared = {}
        def call(who,url,payload=None,status=200,method=None):
            client = a.app.test_client()
            if who:
                with client.session_transaction() as sess:
                    sess.update(user_id=ids[who],session_token='fixture')
            if payload is not None and (url==C or '/apply/' in url):
                if url==C:
                    res = client.post(url,data=multipart(payload))
                else:
                    proof = prepared.get(url)
                    res = client.post(url,data=registration(client,url,payload,proof))
            else:
                res = client.open(url,method=method or ('POST' if payload is not None else 'GET'),json=payload)
            if status is None:
                return res.status_code
            self.assertEqual(res.status_code,status,(who,url.split('/apply/')[0],res.status_code))
            return res.json

        def race(fn):
            with ThreadPoolExecutor(2) as pool:
                return list(pool.map(fn,range(2)))

        def link(**opts):
            r = call('hr',L,dict(source='Recomendado',label='Ana',**opts),201)
            return r['id'],S+'/apply/'+r['token']

        def step(who,pid,rev,action,status=200,**kw):
            return call(who,C+'/'+pid+'/review',dict(action=action,revision=rev,**kw),status)

        def applicant(number='+584241112222',**opts):
            example = dict(contact_phone=number,first_names='Ana María',last_names='Pérez López',
                           identity='V12345678',email='test+hr@example.org',age=24,
                           residence_state='Distrito Capital',avail_9_to_6=1,has_stable_internet=0,
                           has_android=1,has_computer=0,power_backup=['Mini UPS','Powerbank'],
                           power_backup_other='Solar')
            return {**example,**opts}

        def add(phone='+584241112222',**opts):
            _, intake = link()
            call(None,intake,applicant(phone,**opts),201)
            return call('hr',C)['candidates'][0]['id']

        for who in ('hr','teach'):
            me = call(who,'/api/auth/me')['user']
            self.assertEqual(me['permissions'],['staff-onboarding'])
            self.assertEqual(me['sidebar'],me['permissions'])
            for url in ('/api/users','/api/contacts','/api/admin/settlement','/api/config/sms',
                        '/api/extensions','/api/role-permissions','/api/my/send-quota',S,B,K):
                call(who,url,status=403)
            for url in ('/api/sms/send','/api/email/send','/api/work/pulse',B):
                call(who,url,{},403)
            call('root','/api/role-permissions/'+me['role'],{'menu':['send']},403,'PUT')
            call('root','/api/permissions/'+str(ids[who]),{'permissions':['send']},403,'PUT')
            call('other','/api/users',dict(username='blocked',role=me['role']),403)
            call('other','/api/users/'+str(ids[who]),dict(is_active=False),403,'PUT')
            call('root','/api/users/'+str(ids[who]),dict(role='team_member'),403,'PUT')
            call('root','/api/users/'+str(ids['member']),dict(role=me['role']),403,'PUT')
            call('root','/api/users/'+str(ids[who]),dict(assign_extension=True),403,'PUT')
            call('root','/api/users',dict(username='new'+who,role=me['role'],assign_extension=True),403)
            call('root','/api/users',dict(username='new'+who,role=me['role'],team_creator_id=team),201)
            with a.app.app_context():
                row = a.get_db().execute("SELECT team_creator_id,extnumber FROM users WHERE username=?",('new'+who,)).fetchone()
                self.assertEqual(row['team_creator_id'],team)
                self.assertIsNone(row['extnumber'])
        call('teach',L,status=403)
        call('teach',H,status=403)
        call('hr',S+'/targets',status=403)
        for url,key in [(S+'/targets','teams'),(S+'/targets?team_id='+str(team),'leads')]:
            self.assertEqual(set(call('teach',url)[key][0]),{'id','username'})
        # Exercise the original admin-only encrypted document save against
        # a live block, including a v1 profile with no stored fingerprint.
        call('boss',S,dict(action='create',team=team,number='LEGACY',full_name='Old',lead_id=None))
        legacy = call('boss',S)['profiles'][0]['id']
        block = call('root',B,dict(identity='TEST-LEGACY',reason='check'),201)['id']
        admin_client = a.app.test_client()
        with admin_client.session_transaction() as sess:
            sess.update(user_id=ids['root'],session_token='fixture')
        def save():
            return admin_client.post(S+'/'+legacy+'/documents',headers={'X-Work-User':str(ids['root'])},
                data=dict(action='save',version='',identity='testlegacy')).status_code
        self.assertEqual(save(),409)
        call('root',B,dict(lift=block,lift_reason='ok'))
        self.assertEqual(save(),200)
        with a.app.app_context():
            db = a.get_db()
            db.execute('UPDATE staff_profiles SET identity_hash=NULL WHERE id=?',(legacy,))
            db.commit()
        call('root',B,dict(profile_id=legacy,reason='from archive'),201)
        call('root',C,applicant(identity='TESTLEGACY',recruiter_id=ids['hr']),403)
        for invalid in ({},dict(source='facebook'),dict(source='Facebook '),dict(source=['Facebook']),
                        dict(source='Recomendado'),dict(source='Recomendado',label='   '),
                        dict(source='Recomendado',label='x'*101),dict(source='Facebook',ttl_minutes=0),
                        dict(source='Facebook',ttl_minutes=2881)):
            call('hr',L,invalid,400)
        for source in ('Computrabajo','Facebook'):
            call('hr',L,dict(source=source,label='Leader'),400)
            call('hr',L,dict(source=source,label=''),201)
        call('hr',L,dict(source='Recomendado',label='  Ana  ',ttl_minutes=2880),201)
        with a.app.app_context():
            db = a.get_db()
            rows = db.execute('SELECT source,label,created_at,expires_at FROM staff_invite_links').fetchall()
            from datetime import datetime
            def minutes(row):
                return (datetime.fromisoformat(str(row['expires_at']))-
                        datetime.fromisoformat(str(row['created_at']))).total_seconds()/60
            self.assertCountEqual([(r['source'],r['label'],minutes(r)) for r in rows],
                                  [('Computrabajo','',1440),('Facebook','',1440),('Recomendado','Ana',2880)])
            db.execute("UPDATE staff_invite_links SET source='Legacy' WHERE source='Recomendado'")
            db.commit()
        self.assertIn(('Legacy','Ana'),[(r['source'],r['label']) for r in call('hr',L)['links']])
        self.assertEqual({r['recruiter_name'] for r in call('hr',L)['links']},{'Ana RH'})
        self.assertEqual(call('hr',S+'/invite-links'),call('hr',L))
        call('teach',S+'/invite-links',status=403)
        key,url = link()
        self.assertEqual(call(None,url),{'ok':True,'country':'ve'})
        self.assertNotIn('token',call('hr',L)['links'][0])
        self.assertEqual(call('hr2',L)['links'],[])
        call('hr2',L,dict(revoke=key),409)
        # Use distinct fixed windows so bad form checks cannot pass due to a 429.
        bad = []
        for field in set(applicant())-{'power_backup_other'}:
            missing = applicant()
            del missing[field]
            bad.append((field,missing))
        bad += [(k,applicant(**{k:v})) for k,v in [
            ('email','a..b@example.org'),('email','a@b'),('email','a@.test'),
            ('age',17),('age',81),('age',True),('age','30'),('first_names','  '),
            ('last_names','123'),('contact_phone','bad'),('identity','---'),('identity',''),
            ('residence_state','Unknown'),('power_backup','Mini UPS'),
            ('power_backup',['Otro']),('power_backup',['Mini UPS','Mini UPS']),
            ('power_backup',['Ninguno']),('power_backup',['Ninguno','Powerbank']),
            ('power_backup_other',35),('website','spam'),('created_at','2000-01-01'),
            ('full_name','spoof'),('phone','4142223333'),('identity_hash','injected'),
            *[(key,value) for key in application.QUESTIONS for value in (False,2,'0',None)]]]
        bad.append(('empty power',applicant(power_backup=[],power_backup_other='')))
        prepared[url] = apply_photos(a.app.test_client(),url)
        for i,(field,data) in enumerate(bad):
            with self.subTest(field=field,i=i), patch('staff.onboarding.minute',return_value=500+i//10):
                call(None,url,data,400)
        self.assertEqual(call('hr',L)['links'][0]['used_count'],0)
        self.assertEqual(call('hr',C)['candidates'],[])
        call('hr',C,dict(full_name='Old',phone='+584241112222'),403)
        phone_id = call('root',B,dict(phone='4241112222',reason='phone check'),201)['id']
        self.assertCountEqual(race(lambda i:call(None,url,applicant(identity='V-12.345.678'),None)),[201,400])
        invalid = call(None,url,applicant(),400)
        key,url = link()
        call('hr',L,dict(revoke=key))
        self.assertEqual(call(None,url,applicant(),400),invalid)
        key,url = link()
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE staff_invite_links SET expires_at='2000-01-01' WHERE id=?",(key,))
            db.commit()
        call(None,url,status=400)
        pid = call('hr',C)['candidates'][0]['id']
        hit = call('root',C+'/'+pid)
        self.assertEqual(hit['blacklist_alert'],dict(fields=['phone'],reason='phone check'))
        self.assertIn('blacklist_hit',str(hit['reviews']))
        self.assertNotIn('phone_hash',hit)
        self.assertNotIn('identity_hash',hit)
        self.assertNotIn('blacklist',str(call('hr',C+'/'+pid)))
        step('hr',pid,1,'hr_approve',409)
        call('root',B,dict(lift=phone_id,lift_reason='ok'))
        self.assertIsNone(call('root',C+'/'+pid)['blacklist_alert'])
        def check_channel(who):
            queue = next(r for r in call(who,C)['candidates'] if r['id']==pid)
            for item in (queue,call(who,C+'/'+pid)):
                self.assertEqual((item['source'],item['referral_label']),('Recomendado','Ana'))
                self.assertEqual((item['recruiter_id'],item['recruiter_name'],item['invite_label']),
                                 (ids['hr'],'Ana RH','Ana'))
                if who not in ('hr','root'):
                    self.assertFalse({'email','identity','contact_phone','invite_link_id'} & item.keys())
        check_channel('root')
        self.assertEqual(call('hr',C+'/archive')['items'][0]['email'],applicant()['email'])
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE staff_profiles SET source='' WHERE id=?",(pid,))
            db.commit()
        check_channel('hr')
        record = call('hr',C)['candidates'][0]
        self.assertEqual(record['full_name'],'Ana María Pérez López')
        self.assertEqual(record['qualification_flags'],['has_stable_internet','has_computer'])
        self.assertEqual(record['power_backup'],applicant()['power_backup'])
        self.assertNotIn('identity',record)
        self.assertNotIn('identity_hash',record)
        self.assertNotIn('phone_hash',record)
        with a.app.app_context():
            db = a.get_db()
            saved = dict(db.execute('SELECT * FROM staff_profiles WHERE id=?',(pid,)).fetchone())
            self.assertTrue(saved['created_at'])
            self.assertFalse(any(applicant()['identity'] in str(v) for v in saved.values()))
            self.assertEqual(saved['identity_hash'],risk.fingerprint('identity',applicant()['identity']))
            self.assertEqual(saved['phone_hash'],risk.fingerprint('phone',applicant()['contact_phone']))
            self.assertEqual(json.loads(saved['power_backup']),applicant()['power_backup'])
            doc = db.execute("SELECT ciphertext FROM staff_documents WHERE profile_id=? AND field='identity'",(pid,)).fetchone()
            self.assertTrue(crypto.decrypt(crypto.cipher(),pid,'identity',doc['ciphertext']).decode()==applicant()['identity'])
        call('hr2',C+'/'+pid,status=403)
        call('teach',C+'/'+pid,status=403)
        self.assertEqual(call('hr2',H)['recruiters'][0]['total'],0)
        step('hr2',pid,1,'hr_approve',403)
        step('root',pid,1,'final_confirm',409)
        step('hr',pid,1,'edit',400,power_backup=['Ninguno'])
        step('hr',pid,1,'edit',notes='ok',has_computer=1,power_backup=['Ninguno'],power_backup_other='',
             first_names='Ana')
        edited = call('hr',C+'/'+pid)
        self.assertEqual(edited['qualification_flags'],['has_stable_internet'])
        self.assertEqual(edited['full_name'],'Ana Pérez López')
        self.assertCountEqual(race(lambda i:step('hr',pid,2,'hr_approve',None)),[200,409])

        def trainer_documents(status):
            for field in ('front','identity'):
                call('teach',S+'/'+pid+'/attachments/'+field,status=status)

        trainer_documents(200)
        check_channel('teach')
        step('teach',pid,3,'return_to_hr',400)
        step('teach',pid,3,'return_to_hr',reason='missing')
        trainer_documents(403)
        step('hr',pid,4,'hr_approve',400,provisional_id=True,clear_provisional_id=True)
        step('hr',pid,4,'hr_approve',provisional_id=True)
        self.assertTrue(call('teach',C+'/'+pid)['provisional_id'])
        self.assertEqual(step('teach',pid,5,'training_confirm',clear_provisional_id=True)['issued_number'],'TR-0001')
        trainer_documents(200)
        self.assertFalse(call('teach',C+'/'+pid)['provisional_id'])
        step('teach',pid,6,'retrain')
        assign = dict(team_id=team,lead_id=ids['one'])
        step('teach',pid,7,'training_pass',403,team_id=ids['other'],lead_id=ids['one'])
        step('teach',pid,7,'training_pass',provisional_id=True,**assign)
        with a.app.app_context():
            row=a.get_db().execute('SELECT id_recheck_set_at,id_recheck_due_ve FROM staff_profiles WHERE id=?',(pid,)).fetchone()
            self.assertTrue(row['id_recheck_set_at'])
            self.assertIsNone(row['id_recheck_due_ve'])
        trainer_documents(403)
        call('one',C,status=403)
        check_channel('boss')
        bind = dict(action='bind',profile=pid,account=ids['member'],team=team)
        call('one',S,bind,403)
        self.assertTrue(call('teach',C+'?history=1')['history'])
        self.assertFalse(call('coach',C+'?history=1')['history'])
        step('two',pid,8,'lead_approve',403)
        step('other',pid,8,'lead_approve',403)
        step('one',pid,8,'reassign_lead',403,lead_id=ids['two'])
        self.assertIsNone(call('boss',C+'/'+pid)['lead_id'])
        step('boss',pid,8,'lead_approve',403,confirmed_at='2025-01-01')
        step('boss',pid,8,'return_to_training',400)
        step('boss',pid,8,'return_to_training',reason='again test@example.org')
        trainer_documents(200)
        waiting = call('teach',C)['candidates'][0]
        self.assertTrue(waiting['training_issued_at'])
        self.assertIsNone(waiting['confirmed_at'])
        self.assertEqual(waiting['latest_feedback']['note'],'again ***')
        event = call('teach',C+'/'+pid)['events'][-1]
        self.assertEqual((event['actor_name'],event['note'],event['to_stage']),('boss','again ***','in_training'))
        step('teach',pid,9,'training_pass')
        step('boss',pid,10,'lead_approve',409,lead_id=ids['one'])
        step('boss',pid,10,'lead_approve',403,lead_id=ids['other'])
        call('root',K,dict(lead_id=ids['one'],code='a'))
        step('boss',pid,10,'lead_approve',400,lead_id=ids['one'],reason='x'*501)
        self.assertEqual(step('boss',pid,10,'lead_approve',lead_id=ids['one'],reason='Bien')['issued_number'],'A-001')
        with a.app.app_context():
            import datetime as dt
            row=a.get_db().execute('SELECT confirmed_at,id_recheck_due_ve FROM staff_profiles WHERE id=?',(pid,)).fetchone()
            now=dt.datetime.fromisoformat(str(row['confirmed_at']))
            self.assertEqual(row['id_recheck_due_ve'],(now+dt.timedelta(days=30,hours=-4)).date().isoformat())
        trainer_documents(403)
        archive,flow = C+'/archive',S+'/retention-summary'
        for who in ('teach','one','member'):
            call(who,archive,status=403)
        for who in ('hr','one','member'):
            call(who,flow,status=403)
        for path in (archive,flow):
            self.assertFalse(call('root',path+'?team_id='+str(ids['other']))['items'])
            call('boss',path+'?team_id='+str(ids['other']),status=403)
            call('boss',path+'?date_from=2026-02-30',status=400)
            self.assertFalse(call('boss',path+'?date_to=2000-01-01')['items'])
        for who in ('boss','root'):
            item = call(who,archive+'?stage=confirmed&q=Recomendado')['items'][0]
            self.assertEqual(item['contact_phone'],applicant()['contact_phone'])
            self.assertEqual(item['email'],applicant()['email'])
            self.assertEqual(call(who,flow)['items'][0]['full_name'],'Ana Pérez López')
        self.assertFalse(call('hr2',archive+'?recruiter_id='+str(ids['hr']))['items'])
        masked = call('hr',archive+'?recruiter_id='+str(ids['hr2']))
        self.assertIn('***',masked['items'][0]['email'])
        for value in ('email','contact_phone','identity'):
            self.assertNotIn(applicant()[value],str(masked))
        query = flow+f"?lead_id={ids['one']}&trainer_id={ids['teach']}&recruiter_id={ids['hr']}&group_by=trainer"
        report = call('teach',query)
        self.assertEqual(report['breakdown'][0]['passed'],1)
        self.assertEqual(report['items'][0]['full_name'],'A***')
        self.assertIsNone(report['summary']['retention_7'])
        self.assertFalse(call('teach',flow+'?trainer_id='+str(ids['coach']))['items'])
        import io, openpyxl
        for who in ('teach','root','boss'):
            client = a.app.test_client()
            with client.session_transaction() as sess:
                sess.update(user_id=ids[who],session_token='fixture')
            response = client.get(query+'&export=1')
            self.assertEqual(response.headers['Cache-Control'],'private, no-store')
            self.assertIn('spreadsheetml.sheet',response.mimetype)
            sheet = openpyxl.load_workbook(io.BytesIO(response.data))
            content = str([list(ws.values) for ws in sheet])
            self.assertEqual('Ana Pérez López' in content,who!='teach')
            if who=='teach':
                self.assertIn('A***',content)
                for key in ('email','contact_phone','identity'):
                    self.assertNotIn(applicant()[key],content+str(report))
        from datetime import datetime, timedelta
        start = datetime.fromisoformat(str(report['items'][0]['confirmed_at']))
        with patch('staff.insights.datetime',wraps=datetime) as clock:
            for n in (7,15,30):
                clock.utcnow.return_value = start+timedelta(days=n,microseconds=-1)
                self.assertIsNone(call('teach',flow)['summary'][f'retention_{n}'])
                clock.utcnow.return_value = start+timedelta(days=n)
                self.assertEqual(call('teach',flow)['summary'][f'retention_{n}'],1)
            # Resigning at the exact 15-day boundary qualifies for 7 and 15, not 30.
            with a.app.app_context():
                db = a.get_db()
                db.execute("UPDATE staff_profiles SET resigned_at=?,resign_reason=? WHERE id=?",
                           (start+timedelta(days=15),'Ana Pérez López '+applicant()['email'],pid))
                db.commit()
            departed = call('teach',flow+'?status=resigned')
            self.assertEqual([departed['summary'][f'retention_{n}'] for n in (7,15,30)],[1,1,0])
            self.assertEqual(departed['summary']['active'],0)
            self.assertNotIn(applicant()['email'],str(departed))
            self.assertNotIn('Ana Pérez López',str(departed))
            with a.app.app_context():
                db = a.get_db()
                db.execute("UPDATE staff_profiles SET resigned_at=NULL,resign_reason='' WHERE id=?",(pid,))
                db.commit()
        hist = C+'?history=1'
        for who in ('hr','one','member'):
            call(who,hist,status=403)
        call('teach',hist+'&team_id='+str(ids['other']),status=403)
        call('boss',hist+'&team_id='+str(ids['other']),status=403)
        call('boss',hist+'&action=bad',status=400)
        call('boss',hist+'&date_from=2025-02-29',status=400)
        self.assertFalse(call('root',hist+'&team_id='+str(ids['other']))['history'])
        self.assertFalse(call('coach',hist)['history'])
        for who in ('teach','boss','root'):
            result = call(who,hist+'&action=approved&q=bien')['history']
            self.assertEqual(len(result),1)
            item = result[0]
            self.assertEqual((item['issued_number'],item['target_lead_name'],item['actor_name']),('A-001','one','boss'))
            self.assertEqual(item['recruiter_name'],'Ana RH')
            self.assertEqual(item['current_stage'],'confirmed')
            self.assertTrue(item['confirmed_at'])
            self.assertTrue(item['training_issued_at'])
            self.assertFalse({'email','contact_phone','identity','identity_hash','payout_account','blacklist_alert'} & item.keys())
            self.assertEqual(call(who,hist+'&action=returned&q=again')['history'][0]['profile_id'],pid)
        self.assertTrue(call('boss',hist+'&q=A-001')['history'])
        self.assertTrue(call('boss',hist+'&q=TR-0001')['history'])
        self.assertFalse(call('boss',hist+'&date_to=2001-01-01')['history'])
        with a.app.app_context():
            from staff.workflow import log, profile
            db=a.get_db()
            log(db,profile(db,pid),'confirmed','blacklist_hit',team,'private-hit')
            db.commit()
        self.assertFalse(call('teach',hist+'&q=private-hit')['history'])
        self.assertFalse(call('teach',hist+'&q=example.org')['history'])
        self.assertNotIn('test@example.org',str(call('teach',hist)))
        from datetime import datetime
        with a.app.app_context(), patch('staff.records.datetime') as clock:
            db=a.get_db()
            for hour in (3,4):
                clock.utcnow.return_value=datetime(2025,2,2,hour)
                log(db,profile(db,pid),'lead_review','lead_approve',team,'boundary'+str(hour))
            db.commit()
        day=hist+'&date_from=2025-02-01&date_to=2025-02-01&q=boundary'
        self.assertEqual([r['note'] for r in call('boss',day)['history']],['boundary3'])
        self.assertFalse(call('boss',hist+'&q=private-hit')['history'])
        block = call('root',B,dict(profile_id=pid,reason='review'),201)['id']
        call('one',S,bind,409)
        with a.app.app_context():
            row=a.get_db().execute("SELECT is_active,session_token FROM users WHERE username='A-001'").fetchone()
            self.assertFalse(row['is_active'])
            self.assertIsNone(row['session_token'])
        key,url = link()
        self.assertEqual(call(None,url,applicant(),201),dict(ok=True))
        call('root',C,applicant(recruiter_id=ids['hr']),403)
        call('root',B,dict(lift=block),400)
        call('root',B,dict(lift=block,lift_reason='cleared'))
        call('one',S,bind)
        self.assertEqual(call(None,url,applicant(),400),invalid)
        second = call('hr',C)['candidates'][0]['id']
        self.assertEqual(call('hr',C+'/'+second)['history'][0]['stage'],'confirmed')
        step('hr',second,1,'reject',400)
        step('hr',second,1,'reject',reason='stop')
        self.assertEqual(call('hr',H)['recruiters'][0]['conversion_rate'],0.5)
        third = add()
        self.assertEqual(len(call('hr',C+'/'+third)['history']),2)
        block = call('root',B,dict(identity='TEST-001',reason='review'),201)['id']
        step('hr',third,1,'edit',409,phone='4142223333',identity='test001')
        call('root',C,applicant('4142223333',identity='test001',recruiter_id=ids['hr']),403)
        call('root',B,dict(lift=block,lift_reason='clear'))
        step('hr',third,1,'edit',identity='test001')
        block = call('root',B,dict(identity='test001',reason='again'),201)['id']
        step('hr',third,2,'hr_approve',409)
        call('root',B,dict(lift=block,lift_reason='ok'))
        step('hr',third,2,'hr_approve')
        call('hr',C,applicant(),403)
        # Historical manually created applicant, still protected against self-approval.
        from staff import workflow
        from uuid import uuid4
        self_created = uuid4().hex
        with a.app.app_context():
            db=a.get_db()
            workflow.create(db,dict(applicant(),country='ve'),ids['hr'],ids['hr'],pid=self_created)
            db.commit()
        step('hr',self_created,1,'hr_approve',403)
        call('other',C+'/'+self_created,status=403)
        step('boss',self_created,1,'edit',403,full_name='Not permitted')
        # Competing training and confirmation requests, including a manual gap.
        other = add()
        step('hr',other,1,'hr_approve')
        pair = [third,other]
        results = race(lambda i:step(('teach','coach')[i],pair[i],3-i,'training_confirm',provisional_id=True))
        self.assertCountEqual([r['issued_number'] for r in results],['TR-0002','TR-0003'])
        for i,item in enumerate(pair):
            self.assertTrue(call('teach',C+'/'+item)['provisional_id'])
            step('teach',item,4-i,'training_pass',clear_provisional_id=True,**assign)
        call('root',K,dict(lead_id=ids['one'],code='BB'))
        call('boss',S,dict(action='create',team=team,number='BB-002',full_name='Manual',lead_id=None))
        results = race(lambda i:step('boss',pair[i],5-i,'lead_approve',lead_id=ids['one'],provisional_id=True))
        for item in pair:
            self.assertTrue(call('boss',S+'/roster/'+item)['id_recheck_due_ve'])
        self.assertCountEqual([r['issued_number'] for r in results],['BB-003','BB-004'])
        past = call('root',C+'/'+pid)
        self.assertEqual((past['number'],past['training_number']),('A-001','TR-0001'))
        self.assertEqual(call('one',S)['profiles'][0]['bindings'][0]['account_id'],ids['member'])
        extra = add()
        for rev,(who,action) in enumerate([('hr','hr_approve'),('teach','training_confirm'),
                ('teach','training_pass'),('boss','reject')],1):
            kwargs = assign if rev==3 else {'reason':'closed'} if rev==4 else {}
            step(who,extra,rev,action,**kwargs)
        self.assertEqual(call('root',C+'/'+extra)['stage'],'rejected')
        self.assertEqual(call('teach',hist+'&action=rejected&q=closed')['history'][0]['profile_id'],extra)
        self.assertEqual(call('root',H)['recruiters'][0]['counts']['confirmed'],3)
        # The cohort includes a rejected trainee and a previously retrained hire.
        summary = call('hr',H)['recruiters'][0]
        self.assertEqual((summary['total'],summary['trained'],summary['confirmed'],summary['rejected']),
                         (6,4,3,2))
        self.assertEqual((summary['training_rate'],summary['conversion_rate']),(4/6,3/6))
        for query in ('date_from=','date_from=2026-02-29','date_to=2026-1-01','date_to=invalid',
                      'date_from=2026-01-02&date_to=2026-01-01','date_to=9999-12-31'):
            call('hr',H+'?'+query,status=400)
        with a.app.app_context():
            db = a.get_db()
            for item,stamp in [(pid,'2024-02-29 03:59:59.999999'),(extra,'2024-02-29 04:00:00'),
                               (second,'2024-03-01 03:59:59.999999'),(third,'2024-03-01 04:00:00'),
                               (other,'2024-03-02 04:00:00'),(self_created,'2024-03-03 04:00:00')]:
                db.execute('UPDATE staff_profiles SET created_at=? WHERE id=?',(stamp,item))
            db.commit()
        day = H+'?date_from=2024-02-29&date_to=2024-02-29'
        cohort = call('hr',day)['recruiters'][0]
        self.assertEqual((cohort['total'],cohort['trained'],cohort['rejected'],cohort['confirmed']),
                         (2,1,2,0))
        self.assertEqual((cohort['training_rate'],cohort['conversion_rate']),(0.5,0))
        self.assertEqual(call('root',day)['recruiters'],[cohort])
        self.assertEqual(call('hr',H+'?date_from=2024-02-29')['recruiters'][0]['total'],5)
        self.assertEqual(call('hr',H+'?date_to=2024-02-29')['recruiters'][0]['total'],3)
        empty = call('hr2',day)['recruiters'][0]
        self.assertEqual(cohort['recruiter_name'],'Ana RH')
        self.assertEqual(empty['recruiter_name'],'hr2')
        self.assertEqual((empty['total'],empty['training_rate'],empty['conversion_rate']),(0,0,0))

        # Distinct invitations, same identity, different phones and no direct cross-owner access.
        _,first_url = link()
        other_url = S+'/apply/'+call('hr2',L,dict(source='Computrabajo'),201)['token']
        urls = [first_url,other_url]
        self.assertEqual(race(lambda i:call(None,urls[i],applicant('416888111'+str(i),
            identity='V98765432'),None)),[201,201])
        first,second = [call(who,C)['candidates'][0]['id'] for who in ('hr','hr2')]
        fields = {'stage','created_at','rejected_at','confirmed_at','reject_reason'}
        for who,item,peer in [('hr',first,second),('hr2',second,first)]:
            call(who,C+'/'+peer,status=403)
            history = call(who,C+'/'+item)['history']
            self.assertEqual([h['stage'] for h in history],['hr_review'])
            self.assertEqual(set(history[0]),fields)
        step('hr2',second,1,'reject',reason='duplicate application')
        step('hr',first,1,'hr_approve')
        history = call('hr',C+'/'+first)['history']
        self.assertEqual(history[0]['reject_reason'],'duplicate application')
        self.assertEqual(set(history[0]),fields)
        self.assertEqual(call('teach',C+'/'+first)['history'],history)
        call('teach',C+'/'+second,status=403)
        _,url = link()
        with patch('staff.onboarding.minute',return_value=321):
            for _ in range(20):
                call(None,url)
            call(None,url,status=429)
            for i in range(39):
                call(None,S+'/apply/bad'+str(i),status=400)
            call(None,S+'/apply/other',status=429)
        for who in ('hr','teach'):
            call('other','/api/users/'+str(ids[who]),status=403,method='DELETE')
            call('root','/api/users/'+str(ids[who]),dict(is_active=False),method='PUT')
            call(who,'/api/auth/me',status=401)
            call('root','/api/users/'+str(ids[who]),dict(is_active=True),method='PUT')
            call('root','/api/users/'+str(ids[who]),method='DELETE')


class Schema(unittest.TestCase):
    def test_form_options(self):
        self.assertEqual(len(set(application.STATES)),24)
        self.assertEqual(application.power(['Ninguno'],''),('["Ninguno"]',''))
        self.assertEqual(application.power([],'Solar'),('[]','Solar'))
        self.assertEqual(application.present(dict.fromkeys(application.QUESTIONS))['qualification_flags'],[])
        self.assertEqual(application.present(dict.fromkeys(application.QUESTIONS,0))['qualification_flags'],
                         list(application.QUESTIONS))
        for age in (18,80):
            for state in application.STATES:
                self.assertEqual(application.validate(dict(age=age,residence_state=state),{})['age'],age)

    def test_invitation_log_protection(self):
        from watch_logging import AccessLogger, Logger
        from pathlib import Path
        logger = object.__new__(AccessLogger)
        with patch.object(Logger,'access') as log:
            for key in ('PATH_INFO','HTTP_REFERER'):
                logger.access(None,None,{key:'/api/staff/apply/fixture'},0)
            log.assert_not_called()
        config = (Path(__file__).resolve().parents[1]/'nginx/templates/default.conf.template').read_text()
        self.assertIn('/api/staff/apply/ 0;',config)

    def test_sqlite_v1(self):
        import sqlite3
        from database.core import Database
        from staff import schema
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE users(id INTEGER PRIMARY KEY);
            INSERT INTO users VALUES (1);
            CREATE TABLE staff_profiles(id TEXT PRIMARY KEY,number TEXT NOT NULL UNIQUE,full_name TEXT NOT NULL,
                team_id INTEGER NOT NULL,lead_id INTEGER,enabled INTEGER,revision INTEGER,created_by INTEGER,created_at TIMESTAMP);
            INSERT INTO staff_profiles VALUES ('p','OLD','Test',1,NULL,1,7,1,CURRENT_TIMESTAMP);
            CREATE TABLE staff_documents(profile_id TEXT REFERENCES staff_profiles(id),field TEXT,ciphertext TEXT,version TEXT,
                PRIMARY KEY(profile_id,field));
            INSERT INTO staff_documents VALUES ('p','identity','fixture','v1');
        """)
        for _ in range(2):
            schema.init(Database(conn,'sqlite'))
        self.assertEqual(conn.execute('PRAGMA foreign_keys').fetchone()[0],1)
        self.assertEqual(conn.execute('SELECT stage,number,revision,ciphertext FROM staff_profiles JOIN staff_documents ON profile_id=id').fetchone(),
                         ('confirmed','OLD',7,'fixture'))
        # Simulate an earlier v2 installation with its own recruitment data.
        conn.executescript('''
            ALTER TABLE staff_profiles DROP COLUMN email;
            UPDATE staff_profiles SET source='Referral';
        ''')
        schema.init(Database(conn,'sqlite'))
        self.assertEqual(conn.execute('SELECT source,email,age,ciphertext FROM staff_profiles JOIN staff_documents ON profile_id=id').fetchone(),
                         ('Referral','',None,'fixture'))
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute('UPDATE staff_profiles SET recruiter_id=1')


class LeadCodes(base.PolicyTest):
    def check_policy(self,a):
        with a.app.app_context():
            db=a.get_db()
            root=db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            def user(name,role,team=None):
                return db.execute("""INSERT INTO users(username,role,password_hash,team_creator_id,permissions)
                    VALUES (?,?,'x',?,'["users"]') RETURNING id""",(name,role,team)).fetchone()['id']
            team=user('boss','team_admin')
            other=user('other','team_admin')
            lead=user('leader','data_agent',team)
            outside=user('outside','data_agent',other)
            for owner,uid in ((team,lead),(other,outside)):
                a.access_policy.replace(db,owner,uid,owner,[a.access_policy.LEAD])
            blocked=[lead]+[user(role,role,team) for role in ('hr_recruiter','trainer','team_member')]
            db.execute("UPDATE users SET session_token='fixture'")
            db.commit()

        def client(uid):
            c=a.app.test_client()
            with c.session_transaction() as s:
                s.update(user_id=uid,session_token='fixture')
            return c

        admin,boss=client(root),client(team)
        def toggle(value):
            path=f'/api/users/{team}/policy'
            previous=admin.get(path).json['previous']
            self.assertEqual(admin.put(path,json=dict(previous=previous,changes=dict(staff_onboarding=value))).status_code,200)

        ve=dict(lead_id=lead,country='ve',code='x',next_seq=10)
        def forbidden(c):
            self.assertEqual(c.get(K).status_code,403)
            self.assertEqual(c.post(K,json=ve).status_code,403)

        forbidden(boss)
        self.assertEqual(admin.post(K,json=dict(lead_id=outside,code='Z')).status_code,200)
        toggle(True)
        for uid in blocked:
            forbidden(client(uid))
        for row in (ve,dict(lead_id=lead,country='bo',code='b2')):
            self.assertEqual(boss.post(K,json=row).status_code,200)
        codes=boss.get(K+'?team_id='+str(other)).json['codes']
        self.assertEqual({(r['lead_id'],r['country'],r['code']) for r in codes},
                         {(lead,'ve','X'),(lead,'bo','B2')})
        self.assertEqual(len(admin.get(K).json['codes']),3)
        for uid in (outside,root,other):
            self.assertEqual(boss.post(K,json=dict(ve,lead_id=uid)).status_code,403)
        for code in ('Z','B2'):
            conflict=boss.post(K,json=dict(ve,code=code))
            self.assertEqual(conflict.status_code,409)
            self.assertEqual(conflict.json,dict(error='Código no disponible / 代号已被占用'))
        self.assertEqual(boss.post(K,json=dict(ve,next_seq=9)).status_code,409)
        from staff import workflow
        lock=workflow.actor_lock
        def revoke(db,*args):
            lock(db,*args)
            db.execute("UPDATE users SET permissions='[]' WHERE id=?",(team,))
        with patch.object(workflow,'actor_lock',revoke):
            self.assertEqual(boss.post(K,json=dict(ve,next_seq=12)).status_code,403)
        toggle(False)
        forbidden(boss)
        self.assertEqual(admin.post(K,json=dict(ve,next_seq=11)).status_code,200)
        self.assertEqual(len(admin.get(K).json['codes']),3)


class TenantIsolation(base.PolicyTest):
    def check_policy(self, a):
        from staff_test_storage import candidate
        import business_policy
        for value in (None, False, 1, 'true'):
            self.assertFalse(business_policy.allowed({'staff_onboarding':value},'staff_onboarding'))
        self.assertFalse(business_policy.allowed({},'staff_onboarding'))
        self.enterContext(patch.dict(os.environ,STAFF_DOCUMENT_KEY=os.urandom(32).hex()))
        self.enterContext(patch("staff.storage.backend",return_value=Memory()))
        with a.app.app_context():
            db = a.get_db()
            password = a.hash_password('sample123')
            for login,role in [('alpha','team_admin'),('beta','team_admin'),('legacy','hr_recruiter')]:
                db.execute('INSERT INTO users(username,password_hash,role) VALUES (?,?,?)',(login,password,role))
            db.execute("UPDATE users SET session_token='root' WHERE role='admin'")
            ids = {r['username']:r['id'] for r in db.execute('SELECT username,id FROM users').fetchall()}
            root = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            db.commit()
        admin = a.app.test_client()
        with admin.session_transaction() as s:
            s.update(user_id=root,session_token='root')
        public = a.app.test_client()

        def login(name,status=200):
            client = a.app.test_client()
            self.assertEqual(client.post('/api/auth/login',json=dict(username=name,password='sample123')).status_code,status)
            return client

        def policy(team,value):
            path = '/api/users/%s/policy'%ids[team]
            before = admin.get(path).json['previous']
            self.assertEqual(admin.put(path,json=dict(previous=before,changes=dict(staff_onboarding=value))).status_code,200)
            self.assertTrue(admin.get(path).json['history'])

        def create(client,name,role,status=201,**kw):
            response = client.post('/api/users',json=dict(username=name,role=role,password='sample123',**kw))
            self.assertEqual(response.status_code,status,response.json)
            if status==201:
                with a.app.app_context():
                    ids[name] = a.get_db().execute('SELECT id FROM users WHERE username=?',(name,)).fetchone()['id']

        alpha,beta = login('alpha'),login('beta')
        login('legacy',403)
        create(admin,'disabled','hr_recruiter',403,team_creator_id=ids['alpha'])
        create(admin,'empty','trainer',403)
        create(alpha,'disabled','trainer',403)
        self.assertEqual(alpha.get(C).status_code,403)
        self.assertEqual(alpha.put('/api/users/%s/policy'%ids['alpha'],json={}).status_code,403)
        for name in ('alpha','beta'):
            policy(name,True)
        legacy = '/api/users/%s'%ids['legacy']
        self.assertEqual(alpha.put(legacy,json=dict(team_creator_id=ids['alpha'])).status_code,403)
        self.assertEqual(admin.put(legacy,json=dict(team_creator_id=ids['alpha'])).status_code,200)
        self.assertEqual(admin.put(legacy,json=dict(team_creator_id=None)).status_code,400)
        create(alpha,'ta','trainer')
        create(alpha,'temporary','trainer')
        temporary = '/api/users/%s'%ids['temporary']
        self.assertEqual(alpha.put(temporary,json=dict(full_name='Edited',password='replaced',is_active=False)).status_code,200)
        self.assertEqual(alpha.delete(temporary).status_code,200)
        create(beta,'hb','hr_recruiter')
        create(admin,'tb','trainer',team_creator_id=ids['beta'])
        create(alpha,'spoof','trainer',403,team_creator_id=ids['beta'])
        hr,ta,hb,tb = map(login,('legacy','ta','hb','tb'))
        for data in (dict(password='changed'),dict(is_active=False),dict(full_name='Other')):
            self.assertEqual(beta.put(legacy,json=data).status_code,403)
        self.assertEqual(beta.delete(legacy).status_code,403)
        teams = admin.get('/api/admin/team-stats').json['teams']
        self.assertEqual(next(t['member_count'] for t in teams if t['username']=='alpha'),0)
        self.assertEqual([t['id'] for t in ta.get(S+'/targets').json['teams']],[ids['alpha']])
        self.assertEqual(ta.get(S+'/targets?team_id='+str(ids['beta'])).status_code,403)

        def link(client):
            return S+'/apply/'+client.post(L,json=dict(source='Facebook',max_uses=0)).json['token']
        def apply(url,status=201):
            response = public.post(url,data=registration(public,url,candidate()))
            self.assertEqual(response.status_code,status)
            return response.json
        def review(client,pid,rev,action,status=200,**kw):
            response = client.post(C+'/'+pid+'/review',json=dict(revision=rev,action=action,**kw))
            self.assertEqual(response.status_code,status,response.json)

        for manager,lead in ((alpha,'lead_a'),(beta,'lead_b')):
            create(manager,lead,'data_agent',group_lead=True)
        leads = ta.get(S+'/targets?team_id='+str(ids['alpha'])).json['leads']
        self.assertEqual([lead['id'] for lead in leads],[ids['lead_a']])
        url1,url2 = link(hr),link(hb)
        self.assertEqual(admin.put(legacy,json=dict(team_creator_id=ids['beta'])).status_code,409)
        apply(url1)
        pid = hr.get(C).json['candidates'][0]['id']
        review(hr,pid,1,'hr_approve')
        self.assertEqual(tb.get(C).json['candidates'],[])
        self.assertEqual(tb.get(C+'/'+pid).status_code,403)
        review(tb,pid,2,'training_confirm',403)
        for field in ('identity','front','portrait','resume'):
            path = S+'/'+pid+'/attachments/'+field
            self.assertEqual(tb.get(path).status_code,403)
            self.assertEqual(ta.get(path).status_code,200)
        review(ta,pid,2,'training_confirm')
        review(ta,pid,3,'training_pass',403,team_id=ids['beta'],lead_id=ids['lead_b'])
        review(ta,pid,3,'reject',reason='private reason')
        for field in ('identity','front','portrait','resume'):
            self.assertEqual(ta.get(S+'/'+pid+'/attachments/'+field).status_code,403)
        archive = C+'/archive?stage=rejected&q=private'
        flow = S+'/retention-summary?status=training_failed'
        self.assertEqual(alpha.get(archive).json['summary_by_source'][0]['rejection_rate'],1)
        self.assertFalse(beta.get(archive).json['items'])
        self.assertEqual(ta.get(flow).json['summary']['training_failed'],1)
        for viewer in (tb,beta):
            self.assertFalse(viewer.get(flow).json['items'])
        for viewer in (tb,beta):
            self.assertEqual(viewer.get(C+'?history=1&q=private').json['history'],[])
        self.assertEqual(alpha.get(C+'?history=1&action=rejected').json['history'][0]['profile_id'],pid)
        self.assertFalse(admin.get(C+'?history=1&team_id='+str(ids['beta'])).json['history'])
        self.assertEqual(admin.put('/api/users/%s'%ids['ta'],json=dict(team_creator_id=ids['beta'])).status_code,409)
        apply(url2)
        second = hb.get(C).json['candidates'][0]['id']
        owner = hb.get(C).json['candidates'][0]['recruiter_id']
        query = '?recruiter_id='+str(owner)
        self.assertEqual(hr.get(C+query).json['candidates'],[])
        self.assertEqual([p['id'] for p in admin.get(C+query).json['candidates']],[second])
        self.assertEqual([r['id'] for r in alpha.get(S+'/roster'+query).json['recruiters']],[ids['legacy']])
        review(hb,second,1,'hr_approve')
        for client in (hb,tb):
            self.assertEqual(client.get(C+'/'+second).json['history'],[])
        self.assertEqual(admin.get(C+'/'+second).json['history'][0]['reject_reason'],'private reason')
        self.assertEqual([r['recruiter_id'] for r in alpha.get(H).json['recruiters']],[ids['legacy']])
        admin.post(B,json=dict(identity=candidate()['identity'],reason='private blacklist'))
        for url,client in ((url1,hr),(url2,hb)):
            self.assertNotIn('private',str(apply(url)))
            manual = client.post(C,data=multipart(candidate()))
            self.assertEqual(manual.status_code,403)
            self.assertEqual(client.post(B,json={}).status_code,403)
            self.assertEqual(client.get(B).status_code,403)
        review(tb,second,2,'training_confirm',409)
        from staff import workflow
        lock = workflow.lock_users
        def close_at_lock(db,uid,team,*rest):
            self.assertEqual((uid,team),(ids['legacy'],ids['alpha']))
            lock(db,uid,team,*rest)
            db.execute("UPDATE business_access SET settings='{}' WHERE uid=?",(team,))
        with patch('staff.workflow.lock_users',side_effect=close_at_lock) as locked:
            self.assertEqual(hr.post(L,json={}).status_code,403)
            locked.assert_called_once()
        policy('alpha',False)
        for client,name in ((hr,'legacy'),(ta,'ta')):
            self.assertEqual(client.get('/api/auth/me').status_code,403)
            login(name,403)
            with a.app.app_context():
                self.assertIsNone(a.get_db().execute('SELECT session_token FROM users WHERE id=?',(ids[name],)).fetchone()['session_token'])
        self.assertEqual(public.get(url1.replace('/api/staff','')).status_code,400)
        self.assertEqual(public.get(url1).status_code,400)
        apply(url1,400)
        self.assertEqual(public.get(url2).status_code,200)
        self.assertEqual(tb.get(C).status_code,200)
        self.assertEqual(alpha.get(H).status_code,403)
        self.assertTrue(admin.get(C+'/'+pid).json['reviews'])

        for name in ('legacy','ta'):
            path = '/api/users/%s'%ids[name]
            change = dict(team_creator_id=ids['alpha'],full_name='Disabled',password='changed123',is_active=False)
            self.assertEqual(admin.put(path,json=change).status_code,200)
            self.assertEqual(admin.put(path,json=dict(team_creator_id=ids['beta'])).status_code,409)
            with a.app.app_context():
                row = a.get_db().execute('SELECT * FROM users WHERE id=?',(ids[name],)).fetchone()
                self.assertEqual((row['team_creator_id'],row['full_name'],row['is_active']),(ids['alpha'],'Disabled',0))
                self.assertTrue(verify_and_upgrade(row['password_hash'],change['password'])[0])
        create(beta,'unused','trainer')
        self.assertEqual(admin.put('/api/users/%s'%ids['unused'],json=dict(team_creator_id=ids['alpha'])).status_code,403)

        owner = '/api/users/%s'%ids['beta']
        self.assertEqual(admin.put(owner,json=dict(is_active=False)).status_code,200)
        with a.app.app_context():
            for name in ('hb','tb'):
                self.assertIsNone(a.get_db().execute('SELECT session_token FROM users WHERE id=?',(ids[name],)).fetchone()['session_token'])
        self.assertEqual(admin.put(owner,json=dict(is_active=True)).status_code,200)
        for client in (hb,tb):
            self.assertEqual(client.get('/api/auth/me').status_code,401)

class TrainingRoster(base.PolicyTest):
    def check_policy(self, a):
        from flask import g
        import business_policy
        from staff import attribution, workflow
        from staff.directory import leaders
        from datetime import datetime
        ids = {}
        team = None
        pid, rejected, formal = ('a'*32,'b'*32,'c'*32)
        with a.app.app_context():
            db = a.get_db()
            for name, role in [('boss','team_admin'),('hr','hr_recruiter'),('teacher','trainer'),
                               ('coach','trainer'),('lead','data_agent'),('agent','team_member'),
                               ('outside','team_member'),('other','team_admin'),('second_agent','team_member'),('spare','team_member'),('third','team_member'),('root_pool','admin')]:
                db.execute("INSERT INTO users(username,role,password_hash,team_creator_id,session_token) VALUES (?,?,'x',?,'fixture')",
                           (name,role,None if role=='team_admin' else team))
                ids[name] = db.execute('SELECT id FROM users WHERE username=?',(name,)).fetchone()['id']
                team = ids['boss']
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
                       (team,team,'{"staff_onboarding":true}'))
            db.execute("INSERT INTO voice_configs(name,country) VALUES('test','mx') ON CONFLICT(country) DO NOTHING")
            db.execute("""UPDATE voice_configs SET provider='infin8linx',api_domain='test.invalid',
                voice_appid='demo',voice_accesskey='demo',is_active=1 WHERE country='mx'""")
            import infinity_archive
            src = infinity_archive.source(a.get_voice_config("mx"))
            db.execute("INSERT INTO infinity_progress VALUES (?,'mx',?,?)",(src,datetime(2000,1,1),datetime(2100,1,1)))
            for i,key in enumerate((pid,rejected,formal)):
                confirmed = key == formal
                db.execute("""INSERT INTO staff_profiles(id,number,full_name,team_id,enabled,created_by,
                    created_at,stage,recruiter_id,training_number) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (key,'AA-1' if confirmed else None,'Persona',team if confirmed else None,int(confirmed),
                     ids['hr'],datetime.utcnow(),'confirmed' if confirmed else 'in_training',ids['hr'],'TR-000'+str(i)))
            db.execute("UPDATE users SET team_creator_id=? WHERE username='third'",(ids['other'],))
            db.commit()

        def call(who,path,body=None,status=200,method=None):
            client=a.app.test_client()
            with client.session_transaction() as s:
                s.update(user_id=ids[who],session_token='fixture')
            method = method or ('GET' if body is None else 'PUT' if path.startswith(('/api/access/','/api/users/','/api/training-accounts')) else 'POST')
            res=client.open(path,method=method,json=body)
            self.assertEqual(res.status_code,status,(path,who,res.status_code))
            if path in ('/api/training-accounts','/api/agent/members/passwords'):
                self.assertEqual(res.headers['Cache-Control'],'private, no-store')
            return res.json

        def grant(name,member='agent',status=200,promote=True):
            path='/api/access/'+str(ids[name])
            snapshot=call('boss',path)
            rights=[[k,str(ids[member])] for k in a.access_policy.MEMBER_BUNDLE] if member and name=='lead' else []
            call('boss',path,dict(previous=snapshot['rights'],team=team,rights=rights,group_lead=promote),status)

        path='/api/access/'+str(ids['teacher'])
        call('other',path,status=403)
        call('teacher',S,status=403)
        pool='/api/training-accounts'
        first,second=ids['agent'],ids['second_agent']
        def assign(accounts,status=200,previous=None):
            if previous is None:
                previous=call('boss',pool)['previous']
            return call('boss',pool,dict(team=team,previous=previous,account_ids=accounts),status)
        call('other',pool+'?team='+str(team),status=403)
        call('teacher',pool,status=403)
        assign([ids['third']],403)
        coach_path='/api/access/'+str(ids['coach'])
        initial=dict(team=team,previous=[],group_lead=True,account_ids=[second,first],pool_previous=[])
        for uri in (path,pool):
            call('teacher',uri,status=403)
            call('teacher',uri,initial,403)
        for missing in ('pool_previous','account_ids'):
            call('boss',path,{k:v for k,v in initial.items() if k!=missing},400)
        call('boss',path,dict(initial,account_ids=[ids['third']]),403)
        with a.app.app_context():
            db=a.get_db()
            db.execute("UPDATE users SET permissions='[]' WHERE id=?",(team,))
            db.commit()
        self.assertFalse(call('boss',path)['pool_enabled'])
        call('boss',path,initial,403)
        call('boss',pool,status=403)
        with a.app.app_context():
            db=a.get_db()
            db.execute("UPDATE users SET permissions=? WHERE id=?",(json.dumps(['users']),team))
            db.commit()
        with patch('training_pool.active_actor',return_value=None):
            call('boss',path,initial,409)
        call('root_pool',path,initial)
        self.assertTrue(call('boss',path)['group_lead'])
        call('teacher',S,dict(action='bind',profile=pid,account=first,team=team))
        shared=call('boss',pool)
        coach=call('boss',coach_path)
        self.assertTrue(coach['pool_enabled'])
        self.assertEqual(coach['pool_ids'],[first,second])
        self.assertEqual(coach['pool_bound_ids'],[first])
        for key,other in [('pool_ids','account_ids'),('pool_bound_ids','bound_ids'),
                          ('pool_members','members'),('other_leads','other_leads')]:
            self.assertEqual(coach[key],shared[other])
        call('boss',coach_path,initial,409)
        removal=dict(initial,group_lead=False,pool_previous=[second,first],account_ids=[second])
        # A failure after the pool write must roll back its audit and live binding too.
        with patch('access_policy.replace',side_effect=RuntimeError('abort edit')) as failed, patch.object(a.app.logger,'error'):
            try:
                call('boss',coach_path,removal,500)
            except RuntimeError as err:
                self.assertEqual(str(err),'abort edit')
            failed.assert_called_once()
        self.assertEqual(call('boss',pool),shared)
        call('boss',coach_path,removal)
        self.assertEqual(call('boss',pool)['account_ids'],[second])
        self.assertEqual(call('boss',coach_path)['history'],[])
        with a.app.app_context():
            row=a.get_db().execute('SELECT ended_at,end_reason FROM staff_bindings WHERE account_id=?',(first,)).fetchone()
            self.assertIsNotNone(row['ended_at'])
            self.assertEqual(row['end_reason'],'pool_removed')
        grant('lead','outside')
        conflict=dict(initial,account_ids=[ids['outside']],pool_previous=[second])
        self.assertEqual(call('boss',coach_path,conflict,409)['conflicts'],[ids['outside']])
        self.assertFalse(call('boss',coach_path)['group_lead'])
        self.assertEqual(call('boss',pool)['account_ids'],[second])
        grant('lead',None,promote=False)
        assign([first])
        assign([],409,[])
        # Old trainer grants must not leak a personal roster or block formal assignment.
        with a.app.app_context():
            db=a.get_db()
            legacy=[['group_lead','']]+[[k,str(ids['outside'])] for k in a.access_policy.MEMBER_BUNDLE]
            a.access_policy.replace(db,team,ids['teacher'],team,legacy)
            db.commit()
        self.assertEqual({r['id'] for r in call('teacher','/api/agent/report')['options']},{first})
        call('boss',path,dict(previous=legacy,rights=legacy[1:],team=team,group_lead=True),400)
        grant('teacher')
        self.assertEqual(call('boss',path)['rights'],[['group_lead','']])
        grant('coach')
        grant('lead',status=409)
        grant('lead','outside')
        self.assertEqual(assign([ids['outside']],409)['conflicts'],[ids['outside']])
        owner='/api/access/'+str(team)
        self.assertEqual(call('root_pool',owner)['rights'],[])
        call('root_pool',owner,dict(previous=[],team=team,rights=[['delegate_voice','mx']]))
        self.assertEqual(call('boss',pool)['account_ids'],[first])
        self.assertNotIn('training_account',str(call('root_pool',owner)))
        self.assertEqual([u['username'] for u in call('boss','/api/users?role=group-lead')['users']],['lead'])
        trainer = next(u for u in call('boss','/api/users?role=trainer')['users'] if u['id']==ids['teacher'])
        self.assertEqual(trainer['role_label'],'Capacitación')
        self.assertFalse(trainer['group_lead'])
        rows = call('teacher','/api/agent/report?kind=overview')['rows']
        self.assertEqual([(r['id'],r['lead_name'],r['can_reset']) for r in rows],[(ids['agent'],'Capacitación',True)])
        self.assertFalse(rows[0]['export'])
        call('boss',path,dict(team=team,previous=call('boss',path)['rights'],group_lead=True,read_export=True))
        self.assertTrue(call('teacher','/api/agent/report?kind=overview')['rows'][0]['export'])
        self.assertFalse(call('coach','/api/agent/report?kind=overview')['rows'][0]['export'])
        with a.app.app_context():
            db=a.get_db()
            db.execute("UPDATE business_access SET settings=? WHERE uid=?",
                       (json.dumps({'staff_onboarding':True,'export':False}),team))
            db.commit()
        call('teacher','/api/agent/report?kind=overview&export=1',status=403)
        call('teacher','/api/agent/voice/cdr?country=mx&export=1',status=403)
        for key in ('data','manage'):
            with a.app.app_context():
                db = a.get_db()
                db.execute('UPDATE business_access SET settings=? WHERE uid=?',
                           (json.dumps({'staff_onboarding': True, key: False}), team))
                db.commit()
            call('boss',path,status=403)
            snap=call('root_pool',path)
            self.assertFalse(snap['pool_enabled'])
            demote=dict(team=team,previous=snap['rights'],group_lead=False)
            call('root_pool',path,dict(demote,account_ids=[],pool_previous=[first]),403)
            call('boss',path,demote,403)
            if key=='manage':
                call('root_pool',path,demote)
                self.assertFalse(call('root_pool',path)['group_lead'])
            call('teacher','/api/agent/report',status=403)
            call('teacher',S,status=403)
            self.assertEqual(call('teacher','/api/auth/me')['user']['permissions'],['staff-onboarding'])
        with a.app.app_context():
            db = a.get_db()
            db.execute('UPDATE business_access SET settings=? WHERE uid=?',('{"staff_onboarding":true}',team))
            db.commit()
        grant('teacher')
        me=call('teacher','/api/auth/me')['user']
        self.assertEqual(me['role'],'trainer')
        self.assertTrue(all(me[k] for k in ('work_inbox','group_lead','agent_voice','staff_onboarding')))
        self.assertEqual(me['sidebar'],['staff-onboarding','agent-report','voice-cdr'])
        self.assertEqual({r['id'] for r in call('teacher','/api/agent/report')['options']},{ids['agent']})
        recording = '/api/agent/voice/cdr-recording?country=mx&record=test&stream=1'
        call('teacher',recording+'&account_id='+str(ids['outside']),status=403)
        call('teacher',recording+'&team_id=99999',status=403)
        call('teacher',recording.replace('/agent/','/'),status=403)
        with a.app.app_context():
            db=a.get_db()
            db.execute("""INSERT INTO infinity_cdr(source,call_key,country,started_at,extension,answered,seconds,
                raw_json,binding,account_id,account_name,team_id,team_name)
                VALUES (?,'training','mx',?,'900',1,15,?,'matched',?,'agent',?,'boss')""",
                (src,datetime.utcnow(),json.dumps({'recordfilename':'sample.wav'}),first,team))
            a.work_watch.emit(db,first,team,'idle',1000,2000)
            db.commit()
        for who in ('teacher','coach'):
            overview=call(who,'/api/agent/report?kind=overview')['rows']
            self.assertEqual([(r['id'],r['calls']) for r in overview],[(first,1)])
            self.assertEqual(call(who,'/api/work/watch?badge=1')['unread'],1)
            with patch('voice.routes.recording_response', return_value=({'ok':True},200)) as stream:
                call(who,recording.replace('record=test','record=training'))
                call(who,recording.replace('record=test','record=training')+'&download=1')
                self.assertEqual(stream.call_count,2)
            call(who,'/api/agent/voice/cdr?country=mx&account_id='+str(first))
            call(who,recording,status=404)
            call(who,'/api/users',status=403)
            with a.app.app_context():
                from watch.events import audiences
                self.assertIn(ids[who],audiences(a.get_db(),ids[who])[team,first])
                self.assertTrue(a.access_policy.voice_members(a.get_db(),ids[who])[str(first)]['audio'])
        for name,status in [('third',403),('outside',403),('agent',200)]:
            mid=ids[name]
            for uri in (f'/api/agent/report?kind=read_sms&member={mid}',f'/api/agent/voice/cdr?country=mx&account_id={mid}',
                        f'/api/work/watch?member={mid}'):
                call('teacher',uri,status=status)
                call('hr',uri,status=403)
            call('teacher',f'/api/agent/members/{mid}/password',dict(password='changed123'),status)
        with a.app.app_context():
            self.assertEqual([r['id'] for r in leaders(a.get_db(),team)],[ids['lead']])
        bind=dict(action='bind',profile=pid,account=ids['agent'],team=team)
        def binding():
            directory=call('teacher',S)
            self.assertEqual({p['id'] for p in directory['profiles']},{pid,rejected})
            return directory['profiles'][0]['bindings'][0]['id']

        with patch('work_watch.INBOX_ROLE', 'off'):
            self.assertFalse(call('teacher','/api/auth/me')['user']['work_inbox'])
            call('teacher','/api/work/watch',status=403)

        assign([first,second,ids['spare']])
        bulk='/api/agent/members/passwords'
        for bad_ids in ([],[second,second],list(range(1,502))):
            call('teacher',bulk,dict(user_ids=bad_ids,random=True),400)
        for bad in (ids['outside'],ids['third'],ids['hr'],team):
            call('coach',bulk,dict(user_ids=[second,bad],password='invalid123'),403)
        call('teacher',bulk,dict(user_ids=[second],password='       '),400)
        with a.app.app_context():
            self.assertEqual(a.get_db().execute('SELECT password_hash FROM users WHERE id=?',(second,)).fetchone()['password_hash'],'x')
        # Simulate a pool edit between password hashing and lock acquisition.
        from training_pool import hash_batch
        def remove_during_hash(values):
            assign([first,ids['spare']])
            return hash_batch(values)
        with patch('training_pool.hash_batch',side_effect=remove_during_hash):
            call('coach',bulk,dict(user_ids=[first,second],random=True),403)
        assign([first,second,ids['spare']])
        with patch('work_watch.stop',wraps=a.work_watch.stop) as stop:
            result=call('coach',bulk,dict(user_ids=[first,second],random=True))
            self.assertEqual(stop.call_count,2)
        self.assertEqual(len(result['results']),2)
        with a.app.app_context():
            db=a.get_db()
            self.assertFalse(db.execute('SELECT 1 FROM users WHERE id IN (?,?) AND session_token IS NOT NULL',(first,second)).fetchone())
            audits=db.execute("SELECT current_grants FROM access_history WHERE current_grants LIKE '%trainer_bulk_password_reset%'").fetchall()
            self.assertEqual(len(audits),2)
            for r in result['results']:
                self.assertNotIn(r['password'],str([dict(row) for row in audits]))
        call('teacher',bulk,dict(user_ids=[first,second],password='secure-new'))

        for key in ('staff_onboarding','data','manage'):
            call('teacher',S,bind)
            call('coach',S,dict(bind,account=ids['second_agent']))
            call('teacher',S,dict(bind,account=ids['spare']),409)
            for who in ('teacher','coach'):
                person = call(who,S)['profiles'][0]
                self.assertEqual(person['slot_count'],2)
                self.assertEqual({b['account_id'] for b in person['bindings']},{first,second})
            with a.app.app_context():
                db=a.get_db()
                g.user = {'id':team}
                old = business_policy.load(db,team)
                new = dict(old, **{key:False})
                for commit in (False, True):
                    business_policy.save(db,team,team,new,old)
                    self.assertIsNone(db.execute('SELECT 1 FROM staff_bindings WHERE ended_at IS NULL').fetchone())
                    if not commit:
                        db.rollback()
                        self.assertEqual(len(db.execute('SELECT id FROM staff_bindings WHERE ended_at IS NULL').fetchall()),2)
                db.commit()
            call('boss',pool,status=403)
            for uri in (S, '/api/agent/report','/api/work/watch',recording):
                call('teacher',uri,status=403)
            call('coach',bulk,dict(user_ids=[first],random=True),403)
            with a.app.app_context():
                db=a.get_db()
                g.user={'id':team}
                business_policy.save(db,team,team,old,new)
                db.commit()
            self.assertEqual(call('teacher',S)['profiles'][0]['slot_count'],0)
        call('teacher',S,dict(bind,profile=formal),403)
        call('teacher',S,dict(bind,account=ids['outside']),403)
        call('teacher',S,bind)
        release = dict(bind,action='release',binding=binding())
        call('teacher',S,dict(release,profile=formal),403)
        call('coach',S,release)
        call('teacher',S,bind)
        grant('teacher',None,promote=False)
        call('teacher',S,status=403)
        self.assertEqual(call('coach',S)['profiles'][0]['bindings'][0]['binder'],'teacher')
        with patch('account_grants.audit_pool',side_effect=RuntimeError('test rollback')) as failure, patch.object(a.app.logger,'error'):
            try:
                assign([second],500)
            except RuntimeError as err:
                self.assertEqual(str(err),'test rollback')
            failure.assert_called_once()
        self.assertEqual(call('coach',S)['profiles'][0]['slot_count'],1)
        assign([second])
        self.assertEqual(call('coach',S)['profiles'][0]['slot_count'],0)
        assign([first,second])
        call('coach',S,bind)
        call('boss','/api/users/'+str(ids['coach']),dict(is_active=0))
        grant('teacher')
        self.assertEqual(call('teacher',S)['profiles'][0]['slot_count'],1)
        review=C+'/'+pid+'/review'
        # Simulate a second slot being filled between the initial read and lock.
        actor_lock = workflow.actor_lock
        def add_second_slot(db, user, *targets):
            db.execute('''INSERT INTO staff_bindings(id,profile_id,account_id,slot,bound_by,started_at)
                          VALUES (?,?,?,2,?,?)''',
                       ('f'*32,pid,ids['second_agent'],ids['teacher'],datetime.utcnow()))
            actor_lock(db,user,*targets)
        with patch.object(workflow,'actor_lock',side_effect=add_second_slot):
            call('teacher',review,dict(revision=1,action='reject',reason='retry'),409)
        with patch.object(workflow,'actor_lock',wraps=workflow.actor_lock) as locked:
            call('teacher',review,dict(revision=1,action='training_pass',team_id=team,lead_id=ids['lead']))
            self.assertIn(ids['agent'],locked.call_args.args[2:])
        call('teacher',review,dict(revision=2,action='lead_approve'),403)
        call('teacher',S,dict(bind,profile=rejected))
        call('teacher',S,dict(bind,action='request',binding='d'*32),403)
        with patch.object(workflow,'actor_lock',wraps=workflow.actor_lock) as locked:
            call('teacher',C+'/'+rejected+'/review',dict(revision=1,action='reject',reason='test'))
            self.assertIn(ids['agent'],locked.call_args.args[2:])
        with a.app.app_context():
            db=a.get_db()
            self.assertCountEqual([r['end_reason'] for r in db.execute('SELECT end_reason FROM staff_bindings').fetchall()],
                ['policy_disabled']*6 + ['pool_removed','trainer_release','pool_removed','training_pass','training_reject'])
            db.execute("""UPDATE staff_profiles SET stage='confirmed',enabled=1,number='AA-2',
                       confirmed_at=? WHERE id=?""",(datetime.utcnow(),pid))
            self.assertFalse(attribution.case_bindings(db,team,datetime(2000,1,1),datetime(2100,1,1)))
            self.assertFalse(attribution.history(db,team)[1])

        assign([first,second,ids['spare']])
        call('root_pool','/api/users/'+str(ids['spare']),dict(team_creator_id=ids['other']))
        self.assertEqual(call('boss',pool)['account_ids'],[first,second])
        call('boss','/api/users/'+str(second),dict(is_active=0))
        self.assertEqual(call('boss',pool)['account_ids'],[first])

        call('boss','/api/users/'+str(first),method='DELETE')
        self.assertEqual(call('boss',pool)['account_ids'],[])


class EmployeePortal(base.PolicyTest):
    def check_policy(self,a):
        from datetime import datetime
        from staff import accounts
        from staff_test_storage import candidate
        self.enterContext(patch.dict(os.environ,STAFF_DOCUMENT_KEY=os.urandom(32).hex()))
        store=Memory()
        self.enterContext(patch('staff.storage.backend',return_value=store))
        ids={}
        with a.app.app_context():
            db=a.get_db()
            ids['root']=db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            for name,role in [('boss','team_admin'),('other','team_admin'),('hr','hr_recruiter'),
                              ('coach','trainer'),('lead','data_agent'),('work','team_member'),('peer','data_agent')]:
                ids[name]=db.execute("""INSERT INTO users(username,role,password_hash,team_creator_id)
                    VALUES (?,?,'x',?) RETURNING id""",(name,role,None if role=='team_admin' else ids['boss'])).fetchone()['id']
            team=ids['boss']
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",(team,team,'{"staff_onboarding":true}'))
            a.access_policy.replace(db,team,ids['lead'],team,[a.access_policy.LEAD]+
                                    [[k,str(ids['work'])] for k in a.access_policy.MEMBER_BUNDLE])
            a.access_policy.replace(db,team,ids['peer'],team,[a.access_policy.LEAD])
            db.execute("UPDATE users SET session_token='fixture'")
            db.commit()
        clients={name:a.app.test_client() for name in ids}
        for name,client in clients.items():
            with client.session_transaction() as sess:
                sess.update(user_id=ids[name],session_token='fixture')
        worker=clients['staff']=a.app.test_client()
        def call(name,url,data=None,status=200,method=None):
            response=clients[name].open(url,json=data,method=method or ('POST' if data is not None else 'GET'))
            self.assertEqual(response.status_code,status,(name,url,response.status_code,response.json))
            return response.json
        def hire(cc,seq,missing=False):
            token=call('hr',L,dict(country=cc,source='Facebook'),201)['token']
            url=S+'/apply/'+token
            self.assertEqual(call('hr',url)['country'],cc)
            data=dict(candidate(),identity='V900'+str(seq),contact_phone='422100000'+str(seq),
                      residence_state='La Paz' if cc=='bo' else 'Lara')
            client=a.app.test_client()
            if seq==1:
                ticket=client.post(url+'/capture-token',json={'purpose':'portrait'})
                self.assertEqual(ticket.status_code,200)
                self.assertEqual(ticket.json['ttl_seconds'],600)
                self.assertTrue(ticket.json['expires_at'])
            proof=apply_photos(client,url)
            for bad in ['V/1234','V-12','12345!']:
                invalid=registration(client,url,dict(data,identity=bad),proof)
                self.assertEqual(client.post(url,data=invalid).status_code,400)
            self.assertEqual(client.post(url,data=registration(client,url,data,proof)).status_code,201)
            pid=call('hr',C)['candidates'][0]['id']
            path=C+'/'+pid+'/review'
            for rev,(role,action) in enumerate([('hr','hr_approve'),('coach','training_confirm'),('coach','training_pass')],1):
                call(role,path,dict(action=action,revision=rev))
            call('hr',C+'/'+pid,status=403)
            approval=dict(action='lead_approve',revision=4,lead_id=ids['lead'])
            if seq==3:
                with a.app.app_context():
                    db=a.get_db()
                    db.execute("UPDATE staff_profiles SET stage='final_review',lead_id=? WHERE id=?",(ids['lead'],pid))
                    db.commit()
                self.assertIn('identity',call('boss',C+'/'+pid)['preview_fields'])
                call('boss',S+'/'+pid+'/attachments/identity')
                call('other',S+'/'+pid+'/attachments/identity',status=403)
                approval=dict(action='final_confirm',revision=4,provisional_id=True,note='test@example.org')
            if missing:
                call('boss',path,approval,409)
                call('root',K,dict(country=cc,lead_id=ids['lead'],code='BB'))
            call('other',path,approval,403)
            call('lead',path,approval,403)
            with patch('staff.workflow.next_number',side_effect=AssertionError('unexpected prefix scan')):
                return pid,call('boss',path,approval)['issued_number']
        for code in (' A','A-','abc','AA '):
            call('root',K,dict(lead_id=ids['lead'],code=code),400)
        call('root',K,dict(lead_id=ids['lead'],code='a'))
        pid,number=hire('ve',1)
        self.assertEqual(number,'A-001')
        call('root',K,dict(lead_id=ids['lead'],country='bo',code='A'),409)
        bo,second=hire('bo',2,True)
        self.assertEqual(second,'BB-001')
        call('root',K,dict(lead_id=ids['lead'],code='A',next_seq=25))
        call('root',K,dict(lead_id=ids['lead'],code='A',next_seq=2),409)
        last,number3=hire('ve',3)
        self.assertEqual(number3,'A-025')
        with a.app.app_context():
            row=a.get_db().execute('SELECT id_recheck_due_ve,id_recheck_note FROM staff_profiles WHERE id=?',(last,)).fetchone()
            self.assertTrue(row['id_recheck_due_ve'])
            self.assertEqual(row['id_recheck_note'],'***')
        R=S+'/roster'
        P='/api/staff-portal'
        path=R+'/'+pid
        manual = dict(team=team,number='LEG-025',full_name='Legacy',lead_id=None,identity='Ｖ－１．２３４，５６７')
        call('boss',S+'/profiles',dict(manual,phone='04240000000'),400)
        call('boss',S+'/profiles',dict(manual,phone='+58 (0)412 7654321'))
        with a.app.app_context():
            saved = a.get_db().execute("SELECT contact_phone,phone_hash FROM staff_profiles WHERE number='LEG-025'").fetchone()
            self.assertEqual(saved['contact_phone'],'+584127654321')
            self.assertEqual(saved['phone_hash'],risk.fingerprint('phone','584127654321'))
        legacy=call('boss',R+'?portal=missing&q=LEG-025')['profiles'][0]
        with a.app.app_context():
            row=a.get_db().execute("""SELECT d.ciphertext FROM staff_documents d JOIN staff_document_log l
                ON l.profile_id=d.profile_id AND l.field=d.field WHERE d.profile_id=? AND d.field='identity'
                AND l.operation='save' AND l.actor=?""",(legacy['id'],team)).fetchone()
            self.assertEqual(crypto.decrypt(crypto.cipher(),legacy['id'],'identity',row['ciphertext']),b'V1234567')
        self.assertIsNone(legacy['recruiter_name'])
        self.assertIsNone(call('boss',R+'/'+legacy['id'])['recruiter_id'])
        with a.app.app_context():
            db=a.get_db()
            db.execute("UPDATE users SET full_name='  =RH  ' WHERE id=?",(ids['hr'],))
            db.commit()
        by_hr = '?recruiter_id='+str(ids['hr'])
        roster = call('boss',R+by_hr+'&country=ve')
        self.assertEqual(roster['recruiters'],[dict(id=ids['hr'],name='=RH')])
        self.assertEqual(roster['filtered_total'],2)
        for item in [*roster['profiles'],call('boss',path)]:
            self.assertEqual((item['recruiter_id'],item['recruiter_name']),(ids['hr'],'=RH'))
        self.assertEqual(call('boss',R+'?recruiter_id='+str(ids['other']))['profiles'],[])
        call('boss',R+'?recruiter_id=bad',status=400)
        supplement=R+'/'+legacy['id']+'/portal'
        call('other',supplement,{},403)
        call('boss',supplement,{})
        call('boss',supplement,{},409)
        self.assertTrue(call('boss',R+'?portal=must_change&q=LEG-025')['profiles'])
        profile=call('boss',path)
        uid=profile['portal_user_id']
        for who in ('hr','coach','lead','other','work'):
            call(who,path,status=403)
            call(who,path+'/reset-password',{},403)
            call(who,S+'/change-requests?team_id='+str(team),status=403)
        call('root','/api/users/'+str(uid),status=403,method='DELETE')
        call('root','/api/users/bulk-delete',dict(ids=[ids['work'],uid]),403)
        call('root','/api/users/'+str(uid),dict(role='team_member'),403,'PUT')
        for who in ('root','boss','coach','work','hr'):
            call(who,S+'/lead-roster',status=403)
        self.assertFalse(call('peer',S+'/lead-roster')['profiles'])
        response=clients['lead'].get(S+'/lead-roster')
        self.assertEqual(response.headers['Cache-Control'],'private, no-store')
        for person in response.json['profiles']:
            self.assertEqual(set(person),{'id','number','full_name','contact_phone','country','enabled',
                'revision','accounts','confirmed_at','resigned_at','resign_reason','password_pending','identity_missing','must_change_password'})
            self.assertIsNone(person['resigned_at'])
            self.assertEqual(person['accounts'],[])
            self.assertRegex(person['confirmed_at'],r'^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$')
        login='/api/auth/login'
        trial=a.app.test_client()
        from auth.passwords import hash_password
        with a.app.app_context():
            db=a.get_db()
            db.execute("UPDATE users SET password_hash=? WHERE id=?",(hash_password('Testing123'),ids['boss']))
            db.commit()
        self.assertEqual(trial.post(login,json=dict(username='boss',password='Testing123',portal='employee')).status_code,403)
        with a.app.app_context():
            unchanged=a.get_db().execute("SELECT session_token,last_login_at FROM users WHERE id=?",(ids['boss'],)).fetchone()
            self.assertEqual(unchanged['session_token'],'fixture')
            self.assertFalse(unchanged['last_login_at'])
        for mode,pwd,status in [('bogus','123456',400),('panel','wrong',401),('panel','123456',403)]:
            self.assertEqual(trial.post(login,json=dict(portal=mode,username=number,password=pwd)).status_code,status)
        self.assertIn(b'data-portal="employee"',trial.get('/empleado').data)
        self.assertIn(b'data-portal="panel"',trial.get('/panel').data)
        self.assertTrue(call('lead',S+'/lead-roster?portal=must_change')['profiles'][0]['password_pending'])
        pw=P+'/password'
        def enter(name):
            call('staff',login,dict(portal='employee',username=name,password='123456'))
            self.assertEqual(call('staff',P+'/me',status=403)['code'],'password_change_required')
            call('staff',pw,dict(current_password='123456',new_password='Secret23!'))
        export=R+'/export'
        for name in ('hr','coach','work','lead','other'):
            call(name,export+'?team_id='+str(team),status=403)
        with a.app.app_context():
            db=a.get_db()
            self.assertEqual(db.execute('SELECT team_creator_id FROM users WHERE id=?',(uid,)).fetchone()['team_creator_id'],team)
            db.execute("UPDATE business_access SET settings=? WHERE uid=?",('{"export":false}',team))
            db.commit()
        for field in ('portrait','resume'):
            self.assertEqual(clients['boss'].get(S+'/'+pid+'/attachments/'+field).status_code,200)
        self.assertEqual(clients['boss'].get(S+'/'+pid+'/attachments/front').status_code,200)
        call('boss',S+'/'+pid+'/attachments/identity')
        for who in ('lead','other','work'):
            call(who,S+'/'+pid+'/attachments/front',status=403)
        call('boss',export,status=403)
        self.assertFalse(call('boss',R)['can_export'])
        with a.app.app_context():
            db=a.get_db()
            db.execute("UPDATE business_access SET settings=? WHERE uid=?",('{"staff_onboarding":true}',team))
            db.commit()
        stats=call('root','/api/admin/team-stats')['teams']
        self.assertEqual(next(t['member_count'] for t in stats if t['team_admin_id']==team),3)
        for who in ('root','boss'):
            call(who,f'/api/users/{uid}/policy',status=404)
            self.assertNotIn(uid,[r['id'] for r in call(who,'/api/records/filters')['accounts']])
            self.assertNotIn(number,str(call(who,'/api/users')))
        enter(second)
        call('staff',K,status=403)
        call('staff',K,dict(lead_id=ids['lead'],code='Q'),403)
        call('staff',P+'/change-requests',dict(changes=dict(identity='AB1234')),400)
        call('staff',P+'/change-requests',dict(changes=dict(front='bad')),400)
        info=call('staff',P+'/me')
        for field in ('recruiter_id','recruiter_name'):
            self.assertNotIn(field,str(info))
        self.assertEqual((info['team_name'],info['lead_name'],info['has_portrait']),('boss','lead',True))
        call('staff',P+'/payout',dict(confirmed=True,payout_account=''),400)
        call('staff',P+'/payout',dict(confirmed=True,payout_account='0009'),400)
        rid=call('staff',P+'/change-requests',dict(confirmed=True,changes=dict(payout_account='0009')),201)['id']
        self.assertFalse(call('staff',P+'/me')['payout_account'])
        call('boss',S+'/change-requests/'+rid+'/review',dict(action='approve'))
        with patch('staff.rate_limit.minute',return_value=999):
            call('staff',login,dict(portal='employee',username=number,password='123456'))
            for bad in ('12345678','abcabcabc','123456',' 123456a','abcdef1 '):
                call('staff',pw,dict(current_password='123456',new_password=bad),400)
            call('staff',pw,dict(current_password='123456',new_password='Goodpass1'),429)
        enter(number)
        for url in ('/api/contacts','/api/my/send-quota',R,S+'/lead-roster',S+'/'+bo+'/attachments/portrait',
                    S+'/'+pid+'/attachments/front'):
            call('staff',url,status=403)
        self.assertEqual(worker.get(S+'/'+pid+'/attachments/portrait').status_code,200)
        self.assertEqual(worker.get(P+'/me').headers['Cache-Control'],'private, no-store')
        from io import BytesIO
        from staff_test_storage import image
        from hashlib import sha256
        cap=P+'/payout-capture/'
        changes=P+'/change-requests'
        def issue():
            ticket=call('staff',cap+'token',{})
            self.assertEqual(ticket['ttl_seconds'],600)
            self.assertTrue(ticket['expires_at'])
            return ticket
        def upload(client,url,status=200,raw=None):
            response=client.post(url,data={'photo':(BytesIO(image() if raw is None else raw),'selfie.jpg')})
            self.assertEqual(response.status_code,status,response.json)
            self.assertEqual(response.headers['Cache-Control'],'no-store, private')
        def direct():
            cid=issue()['capture_id']
            upload(worker,cap+cid+'/photo')
            return cid
        mobile=a.app.test_client()
        bad=cap+'abc%00def'
        self.assertEqual(worker.get(bad).status_code,410)
        self.assertEqual(worker.post(bad+'/photo',data=snap()).status_code,410)
        for invalid in ('abc\x00def','非ASCII'):
            call('staff',changes,dict(portrait_capture_id=invalid),400)
            call('staff',changes,dict(confirmed=True,changes=dict(payout_account='0123'),capture_id=invalid),400)
        old=issue()
        ticket=issue()
        self.assertEqual(mobile.get(old['url']).status_code,410)
        cid=ticket['capture_id']
        with a.app.app_context():
            db=a.get_db()
            token=dict(db.execute('SELECT * FROM staff_capture_tokens WHERE id=?',(cid,)).fetchone())
            self.assertEqual(token['token_hash'],sha256(ticket['token'].encode()).hexdigest())
            self.assertNotIn(ticket['token'],str(token))
            self.assertEqual((datetime.fromisoformat(str(token['expires_at']))-datetime.fromisoformat(str(token['created_at']))).total_seconds(),600)
            db.execute('UPDATE staff_capture_tokens SET expires_at=? WHERE id=?',(datetime(2020,1,1),cid))
            db.commit()
        upload(mobile,S+ticket['url'],410)
        for bad in ('0123','1a',' 123','１２','123 ','1'*33):
            call('staff',P+'/payout',dict(confirmed=True,payout_account=bad),400)
        call('boss',path,dict(revision=call('boss',path)['revision'],payout_account='0001'),403,'PUT')
        first=dict(confirmed=True,changes=dict(payout_account='0123'))
        call('staff',changes,first,400)
        ticket=issue()
        cid=ticket['capture_id']
        call('staff',changes,dict(first,capture_id=cid),409)
        self.assertFalse(call('staff',cap+cid)['has_photo'])
        page=mobile.get(ticket['url'])
        self.assertEqual(page.status_code,200)
        self.assertEqual(page.headers['Referrer-Policy'],'no-referrer')
        url=S+ticket['url']
        upload(mobile,url,400,b'not an image')
        upload(mobile,url,400,image()+bytes(2*1024*1024))
        upload(mobile,url)
        upload(mobile,url,409)
        self.assertTrue(call('staff',cap+cid)['has_photo'])
        preview=worker.get(cap+cid+'/photo')
        self.assertEqual(preview.mimetype,'image/jpeg')
        self.assertNotIn(b'sensitive_metadata',preview.data)
        encrypted=[v for k,v in store.objects.items() if '/payout_photo/' in k]
        self.assertEqual(len(encrypted),1)
        self.assertNotIn(preview.data,encrypted[0])
        with a.app.app_context():
            db=a.get_db()
            other_uid=db.execute('SELECT portal_user_id FROM staff_profiles WHERE id=?',(bo,)).fetchone()['portal_user_id']
            db.execute("UPDATE users SET session_token='another' WHERE id=?",(other_uid,))
            db.commit()
        another=a.app.test_client()
        with another.session_transaction() as sess:
            sess.update(user_id=other_uid,session_token='another')
        self.assertEqual(another.get(cap+cid+'/photo').status_code,403)
        rid=call('staff',changes,dict(first,capture_id=cid),201)['id']
        self.assertFalse(call('staff',P+'/me')['payout_account'])
        call('staff',cap+cid,status=410)
        upload(mobile,url,410)
        photo=S+'/change-requests/'+rid+'/photo'
        for name in ('other','staff','coach','lead'):
            self.assertEqual(clients[name].get(photo).status_code,403)
        for name in ('boss','root'):
            view=clients[name].get(photo+'?variant=thumb')
            self.assertEqual(view.data,preview.data)
            self.assertEqual(view.headers['X-Content-Type-Options'],'nosniff')
            self.assertIn('no-store',view.headers['Cache-Control'])
        with a.app.app_context():
            self.assertTrue(a.get_db().execute("SELECT 1 FROM staff_document_log WHERE field='payout_photo' AND actor=? AND profile_id=?",(team,pid)).fetchone())
        item=call('boss',S+'/change-requests')['requests'][0]
        self.assertTrue(item['has_photo'] and item['photo_captured_at'])
        self.assertNotIn('object_key',str(item))
        call('boss',S+'/change-requests/'+rid+'/review',dict(action='approve'))
        self.assertEqual(call('staff',P+'/me')['payout_account'],'0123')
        call('staff',changes,dict(full_name='1234'),400)
        call('staff',changes,dict(payout_account='456'),400)
        call('staff',changes,dict(confirmed=1,changes=dict(payout_account='456')),400)
        call('staff',changes,dict(confirmed=True,payout_account='456',capture_id=cid),410)
        with patch('staff.rate_limit.minute',return_value=12345):
            for _ in range(20):
                self.assertEqual(mobile.get(ticket['url']).status_code,410)
            self.assertEqual(mobile.get(ticket['url']).status_code,429)
        order_url=path+'/correction'
        params=dict(revision=call('boss',path)['revision'],reason='Verificar',fields=['payout_account'])
        for who in ('other','lead','hr','coach','staff'):
            call(who,order_url,params,403)
        call('boss',order_url,dict(params,fields=['team_id']),400)
        cid=call('root',order_url,params,201)['id']
        fix=P+'/corrections/'+cid+'/submit'
        call('staff',fix,dict(confirmed=True,payout_account='456'),400)
        request_id=call('staff',fix,dict(confirmed=True,payout_account='456',capture_id=direct()),201)['id']
        call('boss',order_url+'/cancel',{},409)
        call('staff',changes+'/'+request_id+'/cancel',{})
        call('boss',order_url+'/cancel',{})
        self.assertIsNone(call('staff',P+'/me')['active_correction'])
        rid=call('staff',changes,dict(confirmed=True,payout_account='456',capture_id=direct()),201)['id']
        fresh=direct()
        call('staff',changes,dict(confirmed=True,payout_account='789',capture_id=fresh),409)
        call('staff',changes+'/'+rid+'/cancel',{})
        rid=call('staff',changes,dict(confirmed=True,capture_id=fresh,changes=dict(payout_account='001234',power_backup=['Powerbank'])),201)['id']
        review=S+'/change-requests/'+rid+'/review'
        call('other',review,dict(action='approve'),403)
        call('boss',review,dict(action='reject'),400)
        filtered=R+'?country=ve&pending=yes&status=active&portal=created&payout=filled&q=0123&lead_id='+str(ids['lead'])
        self.assertEqual(call('boss',filtered)['summary']['total'],1)
        queue=call('boss',S+'/change-requests?team_id='+str(team))['requests']
        self.assertEqual((queue[0]['previous']['power_backup'],queue[0]['changes']['power_backup']),(['Mini UPS'],['Powerbank']))
        page=call('boss',filtered)
        self.assertEqual(page['filtered_total'],1)
        counts=page['team_summary']
        self.assertEqual(counts['password_pending'],call('boss',R+'?portal=must_change')['filtered_total'])
        self.assertEqual(counts['identity_missing'],call('boss',R+'?identity=missing')['filtered_total'])
        self.assertEqual({k:v for k,v in counts.items() if k not in ('password_pending','identity_missing')},
                         dict(active=4,resigned=0,correction_open=0,duty_pending=0,pending=1,payout_empty=2,portal_missing=0))
        self.assertEqual(page['profiles'][0]['lead_name'],'lead')
        call('boss',review,dict(action='approve'))
        self.assertEqual(call('staff',P+'/me')['payout_account'],'001234')
        call('lead',S,dict(action='bind',profile=pid,account=ids['work'],team=team))
        row=call('boss',path)
        self.assertEqual(row['report_link_scope']['account_ids'],[ids['work']])
        call('boss',path,dict(revision=row['revision'],lead_id=None),409,'PUT')
        call('boss',path,dict(revision=row['revision'],notes='a'*501),400,'PUT')
        call('boss',path,dict(revision=row['revision'],notes='Memo',full_name='=2+3'),method='PUT')
        self.assertEqual(call('boss',path)['notes'],'Memo')
        rev=call('boss',path)['revision']
        dates=dict(revision=rev,training_issued_at='2025-01-02T19:30',confirmed_at='2025-01-03 21:04:05')
        for who in ('hr','lead','coach','work'):
            call(who,path,dates,403,'PUT')
        call('boss',path,dict(dates,confirmed_at='2025-01-01'),400,'PUT')
        call('root',path,dict(dates,confirmed_at='2025-02-30'),400,'PUT')
        call('boss',path,dates,method='PUT')
        call('boss',path,dates,409,'PUT')
        call('root',path,dict(revision=rev+1,training_issued_at='2025-01-04'),400,'PUT')
        for record in (call('boss',path),call('boss',R+'?q=001234')['profiles'][0]):
            self.assertEqual(record['training_issued_at'],'2025-01-02 19:30:00')
            self.assertEqual(record['confirmed_at'],'2025-01-03 21:04:05')
        with a.app.app_context():
            db=a.get_db()
            row=db.execute('SELECT training_issued_at,confirmed_at FROM staff_profiles WHERE id=?',(pid,)).fetchone()
            self.assertEqual(str(row['training_issued_at']),'2025-01-02 23:30:00')
            self.assertEqual(str(row['confirmed_at']),'2025-01-04 01:04:05')
            audits=db.execute("SELECT actor,note FROM staff_review_log WHERE action='edit_dates' AND profile_id=?",(pid,)).fetchall()
            self.assertEqual(len(audits),1)
            self.assertEqual(audits[0]['actor'],ids['boss'])
            self.assertIn('2025-01-03 21:04:05',audits[0]['note'])
        for who in ('boss','coach','root','hr','lead','work'):
            res=clients[who].get(C+'?history=1')
            self.assertEqual(res.headers['Cache-Control'],'private, no-store')

        from openpyxl import load_workbook
        from io import BytesIO
        for query,expected in [('?q=LEG-025',2), (by_hr+'&q=LEG-025',1)]:
            book=load_workbook(BytesIO(clients['boss'].get(export+query).data))
            self.assertEqual(book.active.max_row,expected)
            if expected==2:
                self.assertIn(book.active['I2'].value,(None,''))
            book.close()
        with patch('mimetypes.guess_type', return_value=(None, None)):
            res=clients['boss'].get(export+by_hr+'&country=ve&q=001234')
        self.assertEqual(res.mimetype, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        self.assertIn('filename=nomina.xlsx', res.headers['Content-Disposition'])
        self.assertEqual(res.headers['Cache-Control'],'private, no-store')
        self.assertEqual(res.headers['X-Content-Type-Options'],'nosniff')
        book=load_workbook(BytesIO(res.data))
        sheet=book.active
        self.assertEqual((sheet.max_row,sheet.max_column),(2,11))
        self.assertEqual((sheet['I2'].value,sheet['I2'].data_type),('=RH','s'))
        self.assertEqual((sheet['B2'].value,sheet['B2'].data_type,sheet['G2'].value),('=2+3','s','001234'))
        self.assertEqual(list(sheet.values)[0],('Número','Nombre','País','Líder','Estado','Acceso hasta','Binance ID','Teléfono','Reclutador','Inicio de capacitación (VE)','Fecha de contratación (VE)'))
        self.assertEqual((sheet['J2'].value,sheet['K2'].value),('2025-01-02 19:30:00','2025-01-03 21:04:05'))
        call('root',path,dict(revision=rev+1,training_issued_at='2025-01-01'),method='PUT')
        self.assertEqual(call('boss',path)['training_issued_at'],'2025-01-01 00:00:00')
        call('root',path,dict(revision=rev+2,training_issued_at='',confirmed_at=None),method='PUT')
        self.assertIsNone(call('boss',path)['confirmed_at'])
        book.close()
        call('boss',path,dict(revision=call('boss',path)['revision'],full_name='New Name'),method='PUT')
        call('boss',path+'/revoke-access',{},409)
        self.assertEqual(call('staff','/api/auth/me')['user']['full_name'],'New Name')
        param=dict(reason='Completar',fields=['resume'],revision=call('boss',path)['revision'])
        call('boss',order_url,dict(param,revision=param['revision']+1),409)
        call('boss',order_url,param,201)
        row=call('boss',path)
        self.assertTrue(row['active_correction'])
        call('boss',path+'/resign',dict(revision=row['revision'],reason='Retiro'))
        self.assertIsNone(call('boss',path)['active_correction'])
        call('staff',changes,dict(email='disabled@example.org'),403)
        call('boss',order_url,dict(param,revision=call('boss',path)['revision']),403)
        self.assertEqual(call('boss',path)['binding_history'][0]['end_reason'],'resigned')
        former=call('staff',P+'/me')
        self.assertFalse(former['can_edit'])
        self.assertEqual(former['missing_fields'],[])
        self.assertIsNone(former['rejected_completion'])
        self.assertFalse(former['read_only'])
        self.assertTrue(former['last_day'].endswith('-10'))
        with a.app.app_context():
            db=a.get_db()
            db.execute("UPDATE users SET team_creator_id=? WHERE id=?",(ids['other'],ids['work']))
            db.commit()
        self.assertFalse(call('boss',path)['binding_history'])
        with patch('staff.accounts.datetime',wraps=datetime) as clock:
            expiry={'portal_access_until':'2027-01-11 04:00:00'}
            clock.utcnow.return_value=datetime(2027,1,11,3,59,59)
            self.assertFalse(accounts.expired(expiry))
            clock.utcnow.return_value=datetime(2027,1,11,4)
            self.assertTrue(accounts.expired(expiry))
        self.assertEqual(accounts.deadline(datetime(2026,12,22)),datetime(2027,1,11,4))
        self.assertEqual(accounts.deadline(datetime(2026,2,1,3,59)),datetime(2026,2,11,4))
        call('boss',path+'/reset-password',{})
        enter(number)
        self.assertEqual(call('boss',R+'?status=resigned')['profiles'][0]['last_day'],call('staff',P+'/me')['last_day'])
        call('other',path+'/revoke-access',{},403)
        call('boss',path+'/revoke-access',{})
        call('boss',path+'/revoke-access',{},409)
        with a.app.app_context():
            db=a.get_db()
            self.assertFalse(db.execute('SELECT 1 FROM staff_blacklist').fetchone())
            self.assertTrue(db.execute("SELECT 1 FROM staff_review_log WHERE profile_id=? AND action='portal_access_revoked'",(pid,)).fetchone())
        call('staff',P+'/me',status=401)
        call('staff',login,dict(portal='employee',username=number,password='Secret23!'),403)
        call('boss',path+'/reset-password',{},409)
        call('staff',login,dict(portal='employee',username=second,password='Secret23!'))
        call('root',B,dict(profile_id=bo,reason='Risk'),201)
        call('staff',P+'/me',status=401)
        call('staff',login,dict(portal='employee',username=second,password='Secret23!'),403)
        call('boss',S,dict(action='create',team=team,number='A-080',full_name='Legacy',lead_id=ids['lead']))
        with a.app.app_context():
            db=a.get_db()
            db.execute("INSERT INTO users(username,role,password_hash) VALUES ('A-081','team_member','x')")
            db.commit()
        fresh,code=hire('ve',4)
        self.assertEqual(code,'A-082')
        enter(code)
        from datetime import timedelta
        from auth.passwords import hash_password
        from staff import reviews
        with a.app.app_context():
            db=a.get_db()
            db.execute("UPDATE users SET team_creator_id=?,password_hash=?,session_token='fixture' WHERE id=?",
                       (team,hash_password('OldSecret123'),ids['work']))
            db.commit()
        call('lead',S,dict(action='bind',profile=fresh,account=ids['work'],team=team))
        mine=S+'/lead-roster'
        url=mine+'/'+fresh+'/resign'
        def entry():
            return call('lead',mine+'?q=A-082')['profiles'][0]
        order=R+'/'+fresh+'/correction'
        cid=call('boss',order,dict(revision=entry()['revision'],fields=['email'],reason='Correo'),201)['id']
        rid=call('staff',P+'/corrections/'+cid+'/submit',dict(email='edit@example.org'),201)['id']
        person=entry()
        self.assertEqual(person['accounts'],[dict(account_id=ids['work'],username='work')])
        body=dict(reason='Fin',revision=person['revision'],account_ids=[ids['work']])
        for who in ('peer','coach','hr','work','root','boss','staff'):
            call(who,url,body,403)
        call('lead',R+'/'+fresh,status=403)
        call('lead',R+'/'+fresh+'/resign',body,403)
        for bad in (' ','x'*501):
            call('lead',url,dict(body,reason=bad),400)
        for change in (dict(revision=body['revision']+1),dict(account_ids=[]),dict(account_ids=None)):
            call('lead',url,dict(body,**change),409)
        with a.app.app_context():
            db=a.get_db()
            db.execute("UPDATE users SET team_creator_id=? WHERE id=?",(ids['other'],ids['peer']))
            db.execute("UPDATE access_grants SET team_id=? WHERE subject_id=?",(ids['other'],ids['peer']))
            db.commit()
        self.assertFalse(call('peer',mine)['profiles'])
        call('peer',url,body,403)
        with a.app.app_context():
            db=a.get_db()
            db.execute("DELETE FROM access_grants WHERE subject_id=? AND capability='group_lead'",(ids['lead'],))
            db.commit()
        call('lead',mine,status=403)
        call('lead',url,body,403)
        with a.app.app_context():
            db=a.get_db()
            db.execute("INSERT INTO access_grants VALUES (?,?,'group_lead','')",(ids['lead'],team))
            db.commit()
        with a.app.app_context():
            db=a.get_db()
            binding=db.execute("SELECT id FROM staff_bindings WHERE profile_id=?",(fresh,)).fetchone()['id']
            db.execute("INSERT INTO work_watch VALUES (?,?,'working',1,1,'')",(ids['work'],team))
            db.commit()
        now=datetime.utcnow().replace(hour=15,minute=30)
        with patch('staff.handover.clock',return_value=now), patch('staff.portal.datetime',wraps=datetime) as clock:
            clock.utcnow.return_value=now
            call('lead',S,dict(action='request',team=team,profile=fresh,account=ids['work'],binding=binding))
            response=clients['lead'].post(url,json=body)
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.headers['Cache-Control'],'private, no-store')
        self.assertEqual(response.json,{'ok':True})
        call('lead',url,dict(body,revision=entry()['revision'],account_ids=[]),409)
        self.assertEqual(entry()['accounts'],[])
        self.assertEqual(entry()['resigned_at'],reviews.local(now))
        self.assertEqual(entry()['resign_reason'],'Fin')
        self.assertEqual(call('boss',R+'?status=resigned&q=A-082')['profiles'][0]['id'],fresh)
        self.assertIn(fresh,[i['id'] for i in call('boss',S+'/retention-summary?status=resigned')['items']])
        former=call('staff',P+'/me')
        self.assertFalse(former['can_edit'])
        self.assertEqual(former['missing_fields'],[])
        self.assertIsNone(former['rejected_completion'])
        self.assertTrue(former['read_only'])
        call('staff',P+'/change-requests',dict(email='other@example.org'),403)
        with a.app.app_context():
            db=a.get_db()
            self.assertEqual(db.execute("SELECT status FROM staff_profile_change_requests WHERE id=?",(rid,)).fetchone()['status'],'canceled')
            self.assertEqual(db.execute("SELECT status FROM staff_profile_corrections WHERE id=?",(cid,)).fetchone()['status'],'canceled')
            row=db.execute("SELECT * FROM staff_profiles WHERE id=?",(fresh,)).fetchone()
            self.assertEqual((row['enabled'],row['resigned_by']),(0,ids['lead']))
            self.assertEqual(datetime.fromisoformat(str(row['portal_access_until'])),now+timedelta(days=7))
            self.assertFalse(db.execute("SELECT 1 FROM staff_blacklist WHERE source_profile_id=?",(fresh,)).fetchone())
            self.assertEqual(db.execute("SELECT phase FROM work_watch WHERE uid=?",(ids['work'],)).fetchone()['phase'],'off')
            self.assertEqual(db.execute("SELECT decision FROM staff_requests WHERE binding_id=?",(binding,)).fetchone()['decision'],'closed')
            work=db.execute("SELECT password_hash,session_token FROM users WHERE id=?",(ids['work'],)).fetchone()
            self.assertIsNone(work['session_token'])
            self.assertFalse(verify_and_upgrade(work['password_hash'],'OldSecret123')[0])
            self.assertTrue(db.execute("SELECT 1 FROM staff_bindings WHERE profile_id=? AND end_reason='resigned' AND ended_at IS NOT NULL",(fresh,)).fetchone())
            self.assertTrue(db.execute("SELECT 1 FROM staff_handover_log WHERE from_profile_id=? AND actor_id=? AND password_rotated=1 AND note='resigned'",(fresh,ids['lead'])).fetchone())
            self.assertTrue(db.execute("SELECT 1 FROM staff_review_log WHERE profile_id=? AND actor=? AND action='resign' AND note='Fin'",(fresh,ids['lead'])).fetchone())


class StaffV3Upgrade(base.PolicyTest):
    def check_policy(self,a):
        from staff import schema
        with a.app.app_context():
            db=a.get_db()
            db.execute("UPDATE users SET must_change_password=1 WHERE role='admin'")
            db.execute('DROP TABLE staff_lead_codes')
            db.execute("""CREATE TABLE staff_lead_codes(
                lead_id INTEGER PRIMARY KEY REFERENCES users(id),
                code TEXT NOT NULL UNIQUE CHECK(length(code) BETWEEN 2 AND 8 AND upper(code)=code),
                next_seq INTEGER NOT NULL,updated_by INTEGER REFERENCES users(id),updated_at TIMESTAMP NOT NULL)""")
            db.execute("""INSERT INTO staff_lead_codes SELECT id,'HIST',27,id,CURRENT_TIMESTAMP
                          FROM users WHERE role='admin' LIMIT 1""")
            db.commit()
            for _ in range(2):
                schema.init(db)
                db.commit()
            if db.db_type=='sqlite':
                a.init_db()
            row=db.execute("""SELECT staff_lead_codes.country,code,next_seq,must_change_password FROM staff_lead_codes
                              JOIN users u ON u.id=lead_id""").fetchone()
            self.assertEqual((row['country'],row['code'],row['next_seq'],row['must_change_password']),('ve','HIST',27,1))
            db.execute("""INSERT INTO staff_lead_codes(lead_id,country,code,next_seq,updated_by,updated_at)
                          SELECT lead_id,'bo','Q',1,updated_by,CURRENT_TIMESTAMP FROM staff_lead_codes""")
            db.commit()


class LegacyRoster(base.PolicyTest):
    def check_policy(self, a):
        from io import BytesIO
        from openpyxl import load_workbook

        self.enterContext(patch.dict(os.environ, STAFF_DOCUMENT_KEY=os.urandom(32).hex()))
        with a.app.app_context():
            db = a.get_db()

            def user(name, role, team=None):
                return db.execute(
                    """INSERT INTO users(username,role,team_creator_id,password_hash,permissions,session_token)
                    VALUES (?,?,?,'x','["users"]','fixture') RETURNING id""",
                    (name, role, team),
                ).fetchone()['id']

            team = user('boss', 'team_admin')
            other = user('other', 'team_admin')
            lead = user('chief', 'data_agent', team)
            outside = user('outside', 'data_agent', other)
            db.execute(
                """INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,'{"export":false,"staff_onboarding":true}')""",
                (team, team),
            )
            db.commit()

        def client(uid):
            c = a.app.test_client()
            with c.session_transaction() as s:
                s.update(user_id=uid, session_token='fixture')
            return c

        url = '/api/staff/roster/import'
        template = url + '-template'
        c = client(team)
        self.assertEqual(client(lead).get(template).status_code, 403)
        self.assertEqual(client(lead).post(url).status_code, 403)
        self.assertEqual(c.get(template + '?team_id=' + str(other)).status_code, 403)
        self.assertEqual(c.get('/api/staff/roster/export').status_code, 403)

        def download():
            r = c.get(template)
            self.assertEqual(r.status_code, 200, r.json)
            self.assertEqual(r.headers['Cache-Control'], 'private, no-store')
            self.assertEqual(r.headers['X-Content-Type-Options'], 'nosniff')
            return load_workbook(BytesIO(r.data))

        self.assertEqual(len(download().active.data_validations.dataValidation), 1)
        with a.app.app_context():
            db = a.get_db()
            for lid, tid in [(lead, team), (outside, other)]:
                db.execute("INSERT INTO access_grants VALUES (?,?,'group_lead','')", (lid, tid))
            for lid, cc, code in [(lead, 've', 'A'), (lead, 'bo', 'B'), (outside, 've', 'Z')]:
                db.execute(
                    """INSERT INTO staff_lead_codes(lead_id,country,code,updated_by,updated_at)
                    VALUES (?,?,?,?,CURRENT_TIMESTAMP)""",
                    (lid, cc, code, team),
                )
            db.execute(
                """INSERT INTO staff_blacklist(id,phone_hash,reason,created_by,created_at)
                VALUES ('bl',?,'test',?,CURRENT_TIMESTAMP)""",
                (risk.fingerprint('phone', '04123456789'), team),
            )
            db.commit()
        book = download()
        self.assertEqual(len(book.active.data_validations.dataValidation), 3)
        self.assertEqual(list(book['Catálogos'].values)[1][1:3], ('chief', 'A'))
        self.assertNotIn('outside', str(list(book['Catálogos'].values)))

        def upload(rows, status):
            wb = download()
            for row in rows:
                wb.active.append(row)
            buf = BytesIO()
            wb.save(buf)
            buf.seek(0)
            r = c.post(url, data={'file': (buf, 'a.xlsx')})
            self.assertEqual(r.status_code, status, r.json)
            return r.json

        auto = ['Ana', 'Venezuela', 'chief', 'A', '', '0424-1234567']
        manual = ['Luis', 've', 'CHIEF', '', 10, '4123456789', ' A，B-1 23 ', 'a@demo.com', '00 12 3']
        bo = ['Eva', 'Bolivia', 'ChIeF', 'b', 'b001', '553333333']
        bad = upload(
            [
                auto,
                [],
                auto[:2] + ['outside'] + auto[3:],
                auto[:3] + ['B'] + auto[4:],
                auto[:4] + ['B-002', 123.5],
                manual,
                manual,
                bo + ['xx', 'bad', 'a'],
                bo[:5] + [10**15],
            ],
            400,
        )
        self.assertEqual({e['row'] for e in bad['errors']}, {4, 5, 6, 8, 9, 10})
        messages = ' '.join(e['error'] for e in bad['errors'])
        for msg in ('Líder no encontrado: outside','El código para chief (VE) debe ser A',
                    '工号前缀应为 A-', '表内工号重复','身份证号需为','邮箱格式无效','Binance ID 须为'):
            self.assertIn(msg,messages)
        self.assertIn('序号',upload([auto[:4]+['1000000000',auto[5]]],400)['errors'][0]['error'])
        self.assertIn('证件重复',str(upload([auto+['12.345.678'],bo+['12,345,678']],400)))
        with patch('staff.importer.catalog', return_value=({'chief': lead}, {})):
            missing_code = upload([auto[:3]+['']+auto[4:]],400)
            self.assertIn('El líder no tiene código para este país',missing_code['errors'][0]['error'])
        duplicate = upload([manual,auto[:4]+['a-010',auto[5]]],400)
        self.assertIn('Número repetido: A-010',duplicate['errors'][0]['error'])
        upload([auto] * 501, 400)
        upload([auto[:5]+['04240000000']],400)
        with a.app.app_context():
            db = a.get_db()
            self.assertEqual(db.execute('SELECT count(*) n FROM staff_profiles').fetchone()['n'], 0)
        with patch('staff.importer.accounts.create_account', side_effect=[None, risk.StaffError(409)]):
            upload([auto, manual], 409)
        with a.app.app_context():
            db = a.get_db()
            self.assertEqual(
                db.execute("SELECT next_seq FROM staff_lead_codes WHERE code='A'").fetchone()['next_seq'], 1
            )
            self.assertEqual(db.execute('SELECT count(*) n FROM staff_profiles').fetchone()['n'], 0)
        with patch.dict(os.environ, STAFF_DOCUMENT_KEY=''):
            upload([manual], 503)
        result = upload([auto, manual, bo], 201)
        self.assertEqual([r['number'] for r in result['items']], ['A-011', 'A-010', 'B-001'])
        self.assertEqual(result['imported_count'], 3)
        self.assertEqual(result['items'][1]['lead_name'],'chief')
        alert_id = result['items'][1]['id']
        expected = dict(fields=['phone'],reason='test')
        self.assertEqual(result['blacklist_alerts'],[dict(row=3,id=alert_id,**expected)])
        roster = c.get('/api/staff/roster').json
        self.assertEqual(roster['summary']['blacklist_count'],1)
        self.assertEqual(c.get('/api/staff/roster/'+alert_id).json['blacklist_alert'], expected)
        by_number = {p['number']:p for p in roster['profiles']}
        self.assertEqual(by_number['A-011']['contact_phone'],'+584241234567')
        self.assertEqual(by_number['B-001']['contact_phone'],'553333333')
        self.assertEqual(by_number['A-010']['blacklist_alert'],expected)
        archive = c.get(C+'/archive').json
        self.assertEqual(archive['items'], [])
        self.assertEqual(archive['summary_by_source'], [])
        flow = S+'/retention-summary'
        report = c.get(flow).json
        self.assertEqual(report['items'], [])
        self.assertEqual(report['breakdown'], [])
        self.assertEqual(report['summary']['confirmed'], 0)
        self.assertEqual(report['summary']['active'], 0)
        self.assertEqual(c.get(flow+'?export=1').status_code, 403)
        with a.app.app_context():
            db = a.get_db()
            db.execute('UPDATE business_access SET settings=? WHERE uid=?',
                       ('{"export":true,"staff_onboarding":true}',team))
            db.commit()
        export = c.get(flow+'?export=1')
        self.assertEqual(export.status_code, 200)
        self.assertIn('rotacion.xlsx', export.headers['Content-Disposition'])
        self.assertEqual(load_workbook(BytesIO(export.data)).active.max_row, 1)
        with a.app.app_context():
            db = a.get_db()
            self.assertTrue(db.execute("SELECT 1 FROM staff_review_log WHERE action='blacklist_hit' AND profile_id=?",
                                       (result['items'][1]['id'],)).fetchone())
        upload([auto[:4] + ['A-500', auto[5]], manual], 409)
        with a.app.app_context():
            db = a.get_db()
            self.assertEqual(
                db.execute("SELECT next_seq FROM staff_lead_codes WHERE code='A'").fetchone()['next_seq'], 12
            )
            rows = db.execute(
                """SELECT p.id,p.payout_account,u.must_change_password,u.team_creator_id,u.password_hash
                FROM staff_profiles p JOIN users u ON u.id=p.portal_user_id WHERE u.role='staff_member'"""
            ).fetchall()
            self.assertEqual(len({r['password_hash'] for r in rows}), 3)
            self.assertTrue(all(r['must_change_password'] and r['team_creator_id'] == team for r in rows))
            pid = next(r['id'] for r in rows if r['payout_account'] == '00123')
            value = db.execute(
                "SELECT ciphertext FROM staff_documents WHERE profile_id=?", (pid,)
            ).fetchone()['ciphertext']
            self.assertEqual(crypto.decrypt(crypto.cipher(), pid, 'identity', value), b'AB123')
            self.assertEqual(
                db.execute("SELECT count(*) n FROM staff_review_log WHERE action='legacy_import'").fetchone()[
                    'n'
                ],
                3,
            )
        r = a.app.test_client().post('/api/auth/login', json=dict(portal='employee',username='A-010', password='123456'))
        self.assertEqual(r.status_code, 200)

        from staff_test_storage import image
        store = Memory()
        portal = '/api/staff-portal/'
        complete = portal+'complete-profile'

        def employee(number):
            member = a.app.test_client()
            self.assertEqual(member.post('/api/auth/login',json=dict(portal='employee',username=number,password='123456')).status_code,200)
            self.assertEqual(member.post(complete).status_code,403)
            self.assertEqual(member.post(portal+'password',json=dict(
                current_password='123456',new_password='NewPass123')).status_code,200)
            return member

        def missing(member):
            response = member.get(portal+'me')
            self.assertEqual(response.headers['Cache-Control'],'private, no-store')
            return set(response.json['missing_fields'])

        def photos():
            return {k:(BytesIO(image()),k+'.jpg') for k in ('front','portrait')}

        roster='/api/staff/roster'
        def outstanding(query):
            return c.get(roster+'?q=B-001&'+query).json['profiles']
        self.assertIs(outstanding('identity=missing')[0]['identity_missing'],True)
        self.assertIs(outstanding('portal=must_change')[0]['password_pending'],True)
        ve = employee('A-011')
        bo_user = employee('B-001')
        common = {'front','portrait','residence_state','power_backup'}
        self.assertEqual(missing(ve),common|{'identity','email'})
        self.assertEqual(missing(bo_user),common|{'identity','email'})
        self.assertEqual(c.post(complete).status_code,403)
        form = dict(email='eva@example.org',residence_state='Beni',power_backup='Mini UPS',identity='BO－９，９９９')
        self.assertEqual(bo_user.post(complete,content_type='multipart/form-data',data=dict(form,**photos(),payout_account='001')).status_code,400)
        self.assertEqual(bo_user.post(portal+'change-requests',data={'front':photos()['front']}).status_code,400)
        self.assertEqual(c.post(roster+'/'+result['items'][1]['id']+'/correction',json=dict(
            revision=c.get(roster+'/'+result['items'][1]['id']).json['revision'],fields=['payout_account'],reason='Pago')).status_code,400)
        with patch('staff.storage.backend',side_effect=risk.StaffError(503)):
            ticket=bo_user.post(portal+'payout-capture/token',json={'purpose':'front'}).json
            self.assertEqual(bo_user.post(portal+'payout-capture/'+ticket['capture_id']+'/photo',data=snap()).status_code,503)
        self.enterContext(patch('staff.storage.backend',return_value=store))
        with a.app.app_context():
            db = a.get_db()
            db.execute("""INSERT INTO staff_blacklist(id,identity_hash,full_name,reason,created_by,created_at)
                VALUES ('blocked',?,'Test','test',?,'2026-01-01')""",(risk.fingerprint('identity','BO9999'),team))
            db.commit()
        self.assertEqual(bo_user.post(portal+'payout-capture/token').status_code,403)
        proof=employee_photos(bo_user)
        self.assertEqual(bo_user.post(portal+'change-requests',json=proof).status_code,400)
        self.assertEqual(bo_user.post(complete,content_type='multipart/form-data',data=dict(form,**photos())).status_code,400)
        for identity,status in [('AB123',409),('A-B123',409),('A/B123',400)]:
            self.assertEqual(bo_user.post(complete,content_type='multipart/form-data',data=dict(form,**proof,identity=identity)).status_code,status)
        self.assertEqual(len(store.objects),2)
        swapped=dict(front_capture_id=proof['portrait_capture_id'],portrait_capture_id=proof['front_capture_id'])
        self.assertEqual(bo_user.post(complete,content_type='multipart/form-data',data=dict(form,**swapped)).status_code,409)
        response = bo_user.post(complete,content_type='multipart/form-data',data=dict(form,**proof))
        self.assertEqual(response.status_code,201,response.json)
        self.assertEqual(response.headers['Cache-Control'],'private, no-store')
        pid_bo=result['items'][2]['id']
        detail=roster+'/'+pid_bo
        change='/api/staff/change-requests/'
        rid=response.json['id']
        me=bo_user.get(portal+'me')
        self.assertNotIn(b'blacklist',me.data)
        self.assertNotIn(b'BO9999',me.data)
        internal={'reviewed_by_name','profile_enabled','profile_revision','profile_has_pending','active_correction'}
        self.assertFalse(internal.intersection(me.json['pending_request']))
        endpoint=change.rstrip('/')
        def requests(**params):
            response=c.get(endpoint,query_string=params)
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.headers['Cache-Control'],'private, no-store')
            return response.json
        self.assertEqual(requests()['status'],'pending')
        for path in (endpoint,roster):
            for q in ('a\x00b','a\nb','x'*501):
                self.assertEqual(c.get(path,query_string={'q':q}).status_code,400)
        pending=requests(q='b-001',page_size=1)['requests'][0]
        self.assertTrue(pending['profile_has_pending'])
        self.assertEqual(pending['existing_fields'],[])
        self.assertEqual(pending['attachment_fields'],['front','portrait'])
        for q in ('%','_','!'):
            self.assertEqual(requests(q=q)['total'],0)
        for arg in ('status=canceled','page=0','page=1000001','page_size=101','page_size=x'):
            self.assertEqual(c.get(endpoint+'?'+arg).status_code,400)
        self.assertEqual(c.get(endpoint+'?team_id='+str(other)).status_code,403)
        self.assertEqual(bo_user.get(endpoint).status_code,403)
        self.assertTrue(me.json['pending_request']['has_identity_change'])
        self.assertEqual(me.json['pending_request']['attachment_fields'],['front','portrait'])
        self.assertEqual(missing(bo_user),common|{'identity','email'})
        self.assertTrue(outstanding('pending=yes'))
        self.assertEqual(bo_user.post(complete,content_type='multipart/form-data',data=dict(form,**proof)).status_code,409)
        queue=c.get(detail)
        for secret in (b'BO9999',b'object_key',b'ciphertext',b'identity_hash',b'sha256'):
            self.assertNotIn(secret,queue.data)
        self.assertEqual(queue.json['requests'][0]['blacklist_alert']['fields'],['identity'])
        self.assertEqual(c.get(change+rid+'/identity').json['value'],'BO9999')
        self.assertEqual(c.get(change+rid+'/attachments/front').status_code,200)
        for outsider in (bo_user,client(other),client(lead)):
            for suffix in ('/identity','/attachments/front'):
                self.assertEqual(outsider.get(change+rid+suffix).status_code,403)
        for field in ('identity','front'):
            self.assertEqual(client(other).get('/api/staff/'+pid_bo+'/attachments/'+field).status_code,403)
        self.assertEqual(c.post(change+rid+'/review',json=dict(action='approve')).status_code,409)
        with a.app.app_context():
            db=a.get_db()
            self.assertTrue(db.execute("SELECT 1 FROM staff_review_log WHERE action='blacklist_hit' AND profile_id=?",(pid_bo,)).fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM staff_documents WHERE profile_id=?",(pid_bo,)).fetchone())
            db.execute("UPDATE staff_blacklist SET lifted_at=CURRENT_TIMESTAMP,lifted_by=?,lift_reason='QA' WHERE id='blocked'",(team,))
            db.commit()
        other=dict(form,residence_state='Lara')
        self.assertEqual(ve.post(complete,content_type='multipart/form-data',data=dict(other,**proof)).status_code,409)
        reject=dict(action='reject',request_correction=True,correction_fields=sorted(missing(bo_user)),note='Otra foto')
        self.assertEqual(c.post(change+rid+'/review',json=reject).status_code,200)
        self.assertTrue(outstanding('correction=open'))
        order=bo_user.get(portal+'me').json['active_correction']
        fix=portal+'corrections/'+order['id']+'/submit'
        self.assertEqual(bo_user.post(portal+'change-requests',json=dict(email='test@example.org')).status_code,409)
        self.assertEqual(bo_user.post(fix,json=dict(email='test@example.org')).status_code,400)
        def correct():
            response=bo_user.post(fix,content_type='multipart/form-data',data=dict(form,**employee_photos(bo_user)))
            self.assertEqual(response.status_code,201,response.json)
            return response.json['id']
        retry=correct()
        self.assertEqual(bo_user.post(portal+'change-requests/'+retry+'/cancel').status_code,200)
        self.assertEqual(bo_user.get(portal+'me').json['active_correction'],order)
        rid2=correct()
        self.assertEqual(c.post(change+rid2+'/review',json=reject).status_code,200)
        with a.app.app_context():
            db=a.get_db()
            self.assertEqual(db.execute("SELECT status FROM staff_profile_corrections WHERE id=?",(order['id'],)).fetchone()['status'],'superseded')
        order=bo_user.get(portal+'me').json['active_correction']
        fix=portal+'corrections/'+order['id']+'/submit'
        retry=correct()
        with patch('staff.storage.backend',side_effect=AssertionError):
            self.assertEqual(c.post(change+retry+'/review',json=dict(action='approve')).status_code,200)
        from staff.retention import sweep
        from datetime import datetime,timedelta
        with a.app.app_context():
            db=a.get_db()
            self.assertEqual(sweep(db,store,datetime.utcnow()+timedelta(days=59)),0)
            self.assertEqual(sweep(db,store,datetime.utcnow()+timedelta(days=61)),6)
            self.assertEqual(sweep(db,store,datetime.utcnow()+timedelta(days=62)),0)
        self.assertEqual(missing(bo_user),set())
        self.assertEqual(bo_user.post(portal+'payout-capture/token',json={'purpose':'front'}).status_code,403)
        self.assertFalse(outstanding('identity=missing'))
        self.assertFalse(outstanding('portal=must_change'))
        self.assertEqual(len(store.objects),2)
        self.assertTrue(all(not raw.startswith(b'\xff\xd8') for raw in store.objects.values()))
        self.assertEqual(bo_user.post(complete,content_type='multipart/form-data',data=dict(form,**proof,identity='OTHER')).status_code,409)
        with a.app.app_context():
            db = a.get_db()
            row = db.execute("""SELECT p.id,p.identity_hash,d.ciphertext FROM staff_profiles p JOIN staff_documents d
                ON d.profile_id=p.id WHERE p.number='B-001' AND d.field='identity'""").fetchone()
            self.assertEqual(row['identity_hash'],risk.fingerprint('identity','BO9999'))
            self.assertEqual(crypto.decrypt(crypto.cipher(),row['id'],'identity',row['ciphertext']),b'BO9999')
            self.assertTrue(db.execute("""SELECT 1 FROM staff_review_log
                WHERE profile_id=? AND action='profile_first_complete'""",(row['id'],)).fetchone())
            db.execute("UPDATE staff_profiles SET identity_hash=? WHERE number='A-011'",(risk.fingerprint('identity','VE4444'),))
            db.commit()
        def update():
            response=bo_user.post(portal+'change-requests',data=dict(
                payload=json.dumps(dict(full_name='Eva López',**employee_photos(bo_user,('portrait',)))),
                resume=(BytesIO(b'%PDF-1.4\n%%EOF'),'resume.pdf')))
            self.assertEqual(response.status_code,201,response.json)
            return change+response.json['id']+'/review'
        review=update()
        with a.app.app_context():
            db=a.get_db()
            self.assertEqual(sweep(db,store,datetime.utcnow()+timedelta(days=100)),0)
        with a.app.app_context():
            db=a.get_db()
            db.execute("UPDATE staff_attachments SET version='changed' WHERE profile_id=? AND field='portrait'",(pid_bo,))
            db.commit()
        self.assertEqual(c.post(review,json=dict(action='approve')).status_code,409)
        self.assertEqual(c.post(review,json=dict(action='reject',note='Actualizar')).status_code,200)
        self.assertEqual(c.post(update(),json=dict(action='approve')).status_code,200)
        with a.app.app_context():
            db=a.get_db()
            names=db.execute("SELECT p.full_name,u.full_name AS username FROM staff_profiles p JOIN users u ON u.id=p.portal_user_id WHERE p.id=?",(pid_bo,)).fetchone()
            self.assertEqual((names['full_name'],names['username']),('Eva López','Eva López'))
            self.assertEqual(db.execute("SELECT count(*) n FROM staff_attachments WHERE profile_id=? AND deleted_at IS NULL",(pid_bo,)).fetchone()['n'],3)
        archive=requests(status='approved',q='eVA',page_size=1)
        self.assertEqual((archive['total'],archive['page'],archive['page_size']),(2,1,1))
        item=archive['requests'][0]
        self.assertTrue(item['profile_enabled'])
        self.assertFalse(item['profile_has_pending'])
        self.assertTrue(item['reviewed_by_name'])
        self.assertNotEqual(item['id'],requests(status='approved',page=2,page_size=1)['requests'][0]['id'])
        rejected=requests(status='rejected',q='B-001')
        self.assertEqual(rejected['total'],3)
        for record in (item,rejected['requests'][0]):
            for suffix in ('/identity','/attachments/front'):
                self.assertEqual(c.get(change+record['id']+suffix).status_code,409)
        keys=['identity','front','portrait']
        order=c.post(detail+'/correction',json=dict(revision=item['profile_revision'],fields=keys,reason='Revisar'))
        self.assertEqual(order.status_code,201)
        active=requests(status='approved')['requests'][0]['active_correction']
        self.assertEqual(active['id'],order.json['id'])
        self.assertEqual(active['fields'],keys)
        def photo_versions():
            with a.app.app_context():
                rows=a.get_db().execute("""SELECT field,version FROM staff_attachments
                    WHERE profile_id=? AND field IN ('front','portrait') AND deleted_at IS NULL""",(pid_bo,)).fetchall()
                return {r['field']:r['version'] for r in rows}
        before=photo_versions()
        old=c.get(detail).json['revision']
        response=bo_user.post(portal+'corrections/'+active['id']+'/submit',content_type='multipart/form-data',data=dict(identity='BO7777',**employee_photos(bo_user)))
        self.assertEqual(response.status_code,201,response.json)
        self.assertTrue(requests(status='approved')['requests'][0]['profile_has_pending'])
        self.assertEqual(c.post(change+response.json['id']+'/review',json=dict(action='approve')).status_code,200)
        self.assertGreater(c.get(detail).json['revision'],old)
        after=photo_versions()
        for field in ('front','portrait'):
            self.assertNotEqual(before[field],after[field])
        for record in bo_user.get(portal+'me').json['requests']:
            self.assertFalse(internal.intersection(record))
        for field in keys:
            saved=c.get('/api/staff/'+pid_bo+'/attachments/'+field)
            self.assertEqual(saved.status_code,200)
            if field=='identity':
                self.assertEqual(saved.json['value'],'BO7777')
        fields = dict(form,residence_state='Lara',**employee_photos(ve))
        self.assertEqual(ve.post(complete,content_type='multipart/form-data',data=dict(fields,**photos(),payout_account='00123')).status_code,400)
        self.assertEqual(ve.post(complete,content_type='multipart/form-data',data=dict(fields)).status_code,409)
        fields['identity']='VE4444'
        def approve_completion(member):
            request_id=member.get(portal+'me').json['pending_request']['id']
            self.assertEqual(c.post(change+request_id+'/review',json=dict(action='approve')).status_code,200)
        self.assertEqual(ve.post(complete,content_type='multipart/form-data',data=dict(fields)).status_code,201)
        review=change+ve.get(portal+'me').json['pending_request']['id']+'/review'
        self.assertEqual(c.post(review,json=dict(action='approve',provisional_id=1)).status_code,400)
        self.assertEqual(c.post(review,json=dict(action='approve',provisional_id=True)).status_code,200)
        self.assertFalse(missing(ve))
        deadline=ve.get(portal+'me').json['id_recheck_due_ve']
        self.assertTrue(deadline)
        old=requests(status='approved')['requests'][0]
        self.assertEqual(old['provisional_until_ve'],deadline)
        self.assertTrue({'identity','front','portrait'}<=set(old['existing_fields']))
        proof=employee_photos(ve,['front'])
        early=ve.post(portal+'change-requests',json=proof)
        self.assertEqual(early.status_code,201,early.json)
        self.assertEqual(c.get(change+early.json['id']+'/attachments/front?variant=thumb').status_code,200)
        approve_completion(ve)
        self.assertIsNone(ve.get(portal+'me').json['id_recheck_due_ve'])
        self.assertEqual(ve.post(portal+'payout-capture/token',json={'purpose':'front'}).status_code,403)

        # Existing ciphertext must not be replaced, even when the fingerprint is missing.
        manual_user = employee('A-010')
        self.assertEqual(missing(manual_user),common)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE staff_profiles SET identity_hash=NULL,power_backup='other' WHERE id=?",(pid,))
            for field in ('front','portrait'):
                db.execute("""INSERT INTO staff_documents(profile_id,field,ciphertext,version)
                    VALUES (?,?,?,'old')""",(pid,field,crypto.encrypt(crypto.cipher(),pid,field,image())))
            db.commit()
        self.assertEqual(missing(manual_user),{'identity','power_backup_other','residence_state'})
        def supplement(**changes):
            data = dict(identity='AB123',power_backup_other='Solar',residence_state='Lara')
            data.update(changes)
            return manual_user.post(complete,data=data,content_type='multipart/form-data').status_code
        self.assertEqual(supplement(identity='DIFFERENT'),409)
        self.assertEqual(supplement(email='new@example.com'),400)
        self.assertEqual(supplement(power_backup_other=''),400)
        with patch('staff.storage.backend',side_effect=AssertionError):
            self.assertEqual(supplement(),201)
            with a.app.app_context():
                db=a.get_db()
                db.execute("UPDATE staff_blacklist SET lifted_at=CURRENT_TIMESTAMP,lifted_by=?,lift_reason='QA' WHERE id='bl'",(team,))
                db.commit()
            approve_completion(manual_user)
        self.assertFalse(missing(manual_user))
        with a.app.app_context():
            db = a.get_db()
            self.assertEqual(db.execute("""SELECT ciphertext FROM staff_documents WHERE profile_id=?
                AND field='identity'""",(pid,)).fetchone()['ciphertext'],value)


class StaffV9Upgrade(base.PolicyTest):
    def check_policy(self,a):
        from staff import schema
        with a.app.app_context():
            db=a.get_db()
            db.execute("DELETE FROM module_migrations WHERE module='staff' AND version>=9")
            db.execute("DROP INDEX staff_recheck_due")
            for table,cols in [('staff_profiles','id_recheck_due_ve id_recheck_note id_recheck_by id_recheck_set_at'),
                               ('staff_profile_corrections','due_date_ve'),
                               ('staff_profile_change_requests','provisional_until_ve')]:
                for col in cols.split():
                    db.execute(f'ALTER TABLE {table} DROP COLUMN {col}')
            for _ in range(2):
                schema.init(db)
                db.commit()
            self.assertEqual(db.execute("SELECT max(version) v FROM module_migrations WHERE module='staff'").fetchone()['v'],11)


class StaffV8Upgrade(base.PolicyTest):
    def check_policy(self,a):
        from staff import schema
        with a.app.app_context():
            db=a.get_db()
            db.execute("DELETE FROM module_migrations WHERE module='staff' AND version>=8")
            db.execute('DROP TABLE staff_apply_capture_tokens')
            db.execute('DROP TABLE staff_capture_tokens')
            ddl=next(q for q in schema.SCRIPT.read_text().split(';') if 'CREATE TABLE IF NOT EXISTS staff_capture_tokens' in q)
            db.execute(ddl.replace("purpose IN ('payout_photo','portrait','front')","purpose='payout_photo'"))
            db.execute("CREATE INDEX staff_capture_profile ON staff_capture_tokens(profile_id,created_at DESC)")
            db.execute("""INSERT INTO staff_profiles(id,number,full_name,team_id,enabled,created_by,created_at)
                SELECT 'old','OLD','Ana',id,1,id,CURRENT_TIMESTAMP FROM users WHERE role='admin' LIMIT 1""")
            db.execute("""INSERT INTO staff_capture_tokens(id,token_hash,profile_id,team_id,created_by,purpose,expires_at,created_at)
                SELECT 'v7','old-hash',id,team_id,team_id,'payout_photo',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP
                FROM staff_profiles WHERE id='old'""")
            db.commit()
            before=dict(db.execute('SELECT * FROM staff_capture_tokens').fetchone())
            for _ in range(2):
                schema.init(db)
                db.commit()
                self.assertEqual(dict(db.execute('SELECT * FROM staff_capture_tokens').fetchone()),before)
            for field in ('portrait','front'):
                db.execute("""INSERT INTO staff_capture_tokens(id,token_hash,profile_id,team_id,created_by,purpose,expires_at,created_at)
                    SELECT ?,?,id,team_id,team_id,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP
                    FROM staff_profiles WHERE id='old'""",(field,field,field))
            db.commit()
            self.assertEqual(db.execute("SELECT max(version) v FROM module_migrations WHERE module='staff'").fetchone()['v'],11)


class StaffV5Upgrade(base.PolicyTest):
    def check_policy(self,a):
        from staff import schema
        from test_payroll_policy import install
        with a.app.app_context():
            db=a.get_db()
            db.execute('DROP TABLE staff_handover_log')
            db.execute("DELETE FROM module_migrations WHERE module='staff' AND version=4")
            db.execute("""INSERT INTO staff_profiles(id,number,full_name,team_id,enabled,created_by,created_at)
                SELECT 'old','OLD','Ana',id,1,id,CURRENT_TIMESTAMP FROM users WHERE role='admin' LIMIT 1""")
            db.commit()
            for _ in range(2):
                schema.init(db)
                db.commit()
            db.execute('DROP TABLE staff_change_attachments')
            db.execute('DROP INDEX staff_change_identity_pending')
            for col in ('identity_hash','identity_ciphertext','correction_id','request_kind','previous_meta_json'):
                db.execute('ALTER TABLE staff_profile_change_requests DROP COLUMN '+col)
            db.execute('DROP TABLE staff_profile_corrections')
            db.execute("DELETE FROM module_migrations WHERE module='staff' AND version=6")
            db.execute("""INSERT INTO staff_profile_change_requests
                (id,profile_id,team_id,requested_by,status,changes_json,previous_json,created_at)
                SELECT 'v5','old',id,id,'pending','{}','{}',CURRENT_TIMESTAMP FROM users WHERE role='admin' LIMIT 1""")
            db.commit()
            for _ in range(2):
                schema.init(db)
                db.commit()
            old=db.execute("SELECT * FROM staff_profile_change_requests WHERE id='v5'").fetchone()
            self.assertEqual((old['request_kind'],old['previous_meta_json'],old['correction_id']),('self_change','{}',None))
            db.execute('DROP TABLE staff_capture_tokens')
            for col in ('object_key','mime','size_bytes','sha256','captured_at'):
                db.execute('ALTER TABLE staff_profile_change_requests DROP COLUMN photo_'+col)
            db.execute("DELETE FROM module_migrations WHERE module='staff' AND version=5")
            db.commit()
            for _ in range(2):
                schema.init(db)
                db.commit()
            self.assertEqual(db.execute("SELECT max(version) v FROM module_migrations WHERE module='staff'").fetchone()['v'],11)
            self.assertEqual(db.execute("SELECT number FROM staff_profiles WHERE id='old'").fetchone()['number'],'OLD')
            self.assertFalse(db.execute("SELECT 1 FROM staff_handover_log").fetchone())
            install(db)
            if db.db_type=='postgres':
                ns=db.execute('SELECT current_schema() AS ns').fetchone()['ns']
                grants=schema.SCRIPT.read_text().split('-- END PG INVARIANTS')[1].split('-- BEGIN STAFF CONTRACT')[0]
                db.execute(grants)
                db.execute('GRANT SELECT ON module_migrations TO sms_runtime')
                contract=schema.contract().replace('public.',ns+'.').replace("'public'",repr(ns))
                db.execute(contract)
                db.commit()
                for statement in ('GRANT UPDATE ON staff_handover_log TO sms_runtime',
                                  'GRANT DELETE ON staff_duty_schedules TO sms_runtime',
                                  'GRANT TRUNCATE ON staff_duty_change_requests TO sms_runtime',
                                  'DROP INDEX staff_duty_one_pending',
                                  'DROP INDEX staff_duty_team_day',
                                  'DROP INDEX staff_duty_req_team',
                                  'ALTER TABLE staff_duty_change_requests DROP CONSTRAINT staff_duty_change_requests_reason_check',
                                  'DROP INDEX staff_handover_team_day',
                                  'GRANT DELETE ON staff_capture_tokens TO sms_runtime',
                                  'GRANT REFERENCES (id) ON staff_apply_capture_tokens TO sms_runtime',
                                  'GRANT DELETE ON staff_apply_capture_tokens TO sms_runtime',
                                  'DROP INDEX staff_apply_capture_link',
                                  'DROP INDEX staff_capture_profile',
                                  'DROP INDEX staff_correction_one_active',
                                  'GRANT DELETE ON staff_change_attachments TO sms_runtime',
                                  'GRANT TRIGGER ON staff_profile_corrections TO sms_runtime',
                                  'ALTER TABLE staff_handover_log DROP CONSTRAINT staff_handover_log_actor_id_fkey'):
                    db.execute(statement)
                    with self.assertRaises(Exception):
                        db.execute(contract)
                    db.rollback()
