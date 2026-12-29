"""Exercise signed-cookie delegation in disposable SQLite and PostgreSQL databases."""
from datetime import datetime, timezone
import json
import os
from unittest.mock import patch

import test_access_policy as base
from test_payroll_policy import seed
from staff import risk

SWITCH = '/api/auth/impersonate'
EXIT = SWITCH + '/exit'
TARGETS = SWITCH + '/targets'
ME = '/api/auth/me'


class Switch(base.PolicyTest):
    def check_policy(self, a):
        self.enterContext(patch.dict(os.environ, STAFF_DOCUMENT_KEY=os.urandom(32).hex()))
        now = datetime(2026, 1, 6, 17, tzinfo=timezone.utc)
        self.enterContext(patch.object(a.work_watch, 'now_ms', return_value=int(now.timestamp()*1000)))
        ids = seed(a)
        team = ids['boss']
        with a.app.app_context():
            db = a.get_db()
            db.execute("""UPDATE business_access SET settings=
                '{"case_import":true,"work_watch":true,"staff_onboarding":true,"voice_countries":["mx"]}'
                WHERE uid=?""", (team,))
            for name, role, owner in (
                ('super', 'admin', None), ('hr', 'hr_recruiter', team), ('coach', 'trainer', team),
                ('custom', 'special', team), ('outside', 'hr_recruiter', ids['other']),
                ('closed', 'trainer', ids['other'])
            ):
                ids[name] = db.execute("""INSERT INTO users(username,role,team_creator_id,password_hash)
                    VALUES (?,?,?,'x') RETURNING id""", (name, role, owner)).fetchone()['id']
            db.execute("UPDATE users SET is_active=0 WHERE username='two'")
            db.execute("UPDATE users SET deleted_at=CURRENT_TIMESTAMP WHERE username='three'")
            db.execute("UPDATE users SET session_token=NULL WHERE username='boss'")
            db.execute("UPDATE users SET must_change_password=1 WHERE username='ve'")
            db.execute("UPDATE users SET extnumber='777',country='mx' WHERE username='one'")
            db.execute("INSERT INTO extensions(country,extnumber,assigned_to) VALUES ('mx','777',?)",(ids['one'],))
            db.execute("""UPDATE staff_profiles SET enabled=0,resigned_at='2020-01-01',
                       portal_access_until='2020-02-01' WHERE id='bo'""")
            db.commit()

        def client(uid):
            c = a.app.test_client()
            with c.session_transaction() as s:
                s.update(user_id=uid, session_token='pay')
            return c

        def update(sql, *args):
            with a.app.app_context():
                db = a.get_db()
                db.execute(sql, args)
                db.commit()

        def row(sql, *args):
            with a.app.app_context():
                return dict(a.get_db().execute(sql,args).fetchone())

        c = client(ids['admin'])
        real = client(ids['one'])

        def enter(name, status=200, **options):
            result = c.post(SWITCH, json=dict(target_user_id=ids[name], **options))
            self.assertEqual(result.status_code, status, (name,result.json))
            self.assertIn('no-store',result.headers['Cache-Control'])
            return result.json

        def leave(name):
            result = c.post(EXIT,headers={'X-Work-User':str(ids[name])})
            self.assertEqual(result.status_code,200,result.json)
            self.assertIsNone(c.get(ME).json['impersonation'])

        self.assertEqual(real.get(TARGETS).status_code,403)
        self.assertEqual(real.post(SWITCH,json={'target_user_id':team}).status_code,403)
        for path in (SWITCH,EXIT,TARGETS):
            for origin in ('https://evil.example', 'capacitor://localhost'):
                result=c.open(path,method='GET' if path==TARGETS else 'POST',headers={'Origin':origin})
                self.assertEqual(result.status_code,403)
                self.assertNotIn('Access-Control-Allow-Origin',result.headers)
                self.assertIn('no-store',result.headers['Cache-Control'])
        for key in ('admin','super','bo','two','three','outside','closed'):
            enter(key,403)
        for invalid in (dict(foo=True),dict(note='silent'),dict(log_mode='bad'),dict(note='x'*201),dict(bypass_guards=1)):
            enter('boss',400,**invalid)
        self.assertEqual([r['id'] for r in c.get(TARGETS+'?q=ve-001&role=staff_member&team_id='+str(team)).json['targets']], [ids['ve']])
        for key in ('hr','coach','custom','lead'):
            enter(key)
            self.assertEqual(c.get(ME).json['user']['id'],ids[key])
            self.assertEqual(c.post('/api/auth/password',json={}).status_code,403)
            if key=='lead':
                with patch('staff.handover.clock',return_value=datetime(2027,1,1,5)):
                    self.locked(a,{ids['admin'],team,ids[key]},lambda:c.put('/api/staff/schedule',
                        json={'items':[dict(profile_id='ve',work_date_ve='2027-01-04',status='duty')]}),200)
            leave(key)

        token = "SELECT session_token,last_login_at,last_login_ip FROM users WHERE username='one'"
        before = row(token)
        with self.assertLogs('sms.impersonation') as log:
            enter('one')
            user=c.get(ME).json['user']
            self.assertFalse(user['work_watch'])
            self.assertIsNone(user['logout_at'])
            self.assertEqual(user['impersonation']['real_work_phase'],'off')
            self.assertEqual(c.post('/api/work/shift',json={'phase':'working'}).status_code,403)
            self.assertEqual(c.post('/api/work/pulse').status_code,403)
            self.assertEqual(c.post('/api/contacts',json=dict(name='Sample',phone='+525512345679')).status_code,201)
            self.assertEqual(c.get('/api/my-extension').json['number'],'777')
            self.assertEqual(real.get(ME).status_code,200)
            leave('one')
        self.assertEqual(len(log.output),2)
        self.assertIn('IMPERSONATE_START',log.output[0])
        self.assertIn('manual_exit',log.output[1])
        self.assertEqual(row(token),before)
        self.assertEqual(row('SELECT count(*) n FROM work_watch')['n'],0)
        enter('one',bypass_guards=False)
        self.assertTrue(c.get('/api/contacts').json['shift_required'])
        for phase in ('working','lunch'):
            self.assertEqual(c.post('/api/work/shift',json=dict(phase=phase)).status_code,200)
        self.assertEqual(row(token),before)
        leave('one')
        captures = '/api/staff-portal/payout-capture/'
        update("UPDATE users SET must_change_password=0 WHERE username='ve'")
        enter('ve')
        previous = c.post(captures+'token').json
        self.upload_locks(a, c, ids, captures+previous['capture_id']+'/photo')
        previous = c.post(captures+'token').json
        self.upload_locks(a, a.app.test_client(), ids, '/api/staff/capture/'+previous['token'], public=True)
        portrait = c.post(captures+'token',json={'purpose':'portrait'}).json
        self.assertIsNone(row('SELECT used_at FROM staff_capture_tokens WHERE id=?',previous['capture_id'])['used_at'])
        update("UPDATE users SET must_change_password=1 WHERE username='ve'")
        leave('ve')
        for bypass in (True,False):
            self.assertEqual(enter('ve',bypass_guards=bypass)['redirect'],'/empleado#/my-profile')
            user=c.get(ME).json['user']
            self.assertTrue(user['impersonation']['real_must_change_password'])
            self.assertEqual(user['must_change_password'],int(not bypass))
            self.assertEqual(c.post('/api/staff-portal/password',json={}).status_code,403)
            self.assertEqual(c.get('/api/staff-portal/me').status_code,200 if bypass else 403)
            self.assertEqual(c.post(captures+'token').status_code,403)
            self.assertEqual(c.post(captures+'token',json={'purpose':'portrait'}).status_code,403)
            self.assertIsNone(row('SELECT used_at FROM staff_capture_tokens WHERE id=?',portrait['capture_id'])['used_at'])
            self.assertIsNone(row('SELECT used_at FROM staff_capture_tokens WHERE id=?',previous['capture_id'])['used_at'])
            leave('ve')

        with self.assertLogs('sms.impersonation') as log:
            c.environ_base['HTTP_X_REAL_IP']='192.0.2.7'
            enter('boss',log_mode='note',note='review\n team')
            self.assertEqual(c.get(ME).json['impersonation']['note'],'review team')
            self.assertEqual(c.get(TARGETS).status_code,403)
            enter('one',403)
            self.assertEqual(c.post(EXIT,headers={'X-Work-User':'0'}).status_code,409)
            codes='/api/staff/lead-codes'
            self.assertEqual(c.post(codes,json=dict(lead_id=ids['lead'],country='ve',code='X')).status_code,200)
            self.assertEqual([v['code'] for v in c.get(codes).json['codes']],['X'])
            self.assertEqual(c.put('/api/role-permissions/team_member',json=dict(menu=[])).status_code,403)
            self.manager_locks(a,c,ids,update)
            self.assertEqual(c.put('/api/permissions/'+str(team),json={}).status_code,403)
            self.assertEqual(c.post('/api/users',json=dict(username='newqa',password='Secret12345',role='data_agent')).status_code,201)
            self.assertEqual(c.post('/api/cases/clients',json=dict(code='Q',name='QA',country='MX',currency='MXN')).status_code,201)
            self.assertEqual(c.post('/api/payroll/rates',json=dict(stage_id='s',country='ve',daily_base_micros=5,effective_from='2026-01-05')).status_code,200)
            self.team(a,c,ids,row,update)
            leave('boss')
        self.assertEqual(json.loads(log.records[0].getMessage().split(' ',1)[1])['ip'],'192.0.2.7')
        self.assertTrue(log.records[-1].getMessage().startswith('IMPERSONATE_END '))
        self.assertIn('IMPERSONATE_WRITE',' '.join(log.output))
        self.assertNotIn('Secret12345',' '.join(log.output))
        self.assertIsNone(row("SELECT session_token FROM users WHERE username='boss'")['session_token'])

        enter('hr')
        update("UPDATE users SET is_active=0 WHERE username='hr'")
        ended=c.get(ME)
        self.assertEqual(ended.status_code,409)
        self.assertTrue(ended.json['impersonation_ended'])
        self.assertEqual(c.get(ME).json['user']['id'],ids['admin'])
        enter('one')
        update("UPDATE users SET session_token='rotated' WHERE id=?",ids['admin'])
        self.assertEqual(c.get(ME).status_code,401)
        with c.session_transaction() as s:
            self.assertFalse(s)
        update("UPDATE users SET session_token='pay' WHERE id=?",ids['admin'])
        c=client(ids['admin'])
        with self.assertLogs('sms.impersonation') as logout:
            enter('one',log_mode='note')
            self.assertEqual(c.post('/api/auth/logout').status_code,200)
        self.assertEqual([r.getMessage().split()[0] for r in logout.records],['IMPERSONATE_START','IMPERSONATE_END'])
        self.assertIsNone(row('SELECT session_token FROM users WHERE id=?',ids['admin'])['session_token'])
        self.assertEqual(row(token),before)
        self.assertEqual(real.get(ME).status_code,200)

    def team(self,a,c,ids,row,update):
        team=ids['boss']
        update("""INSERT INTO business_access(uid,team_id,settings) VALUES (?,?, '{"staff_onboarding":true}')""",
               ids['other'],ids['other'])
        links='/api/staff/links'
        def create(key):
            return c.post(links,json=dict(source='Facebook',recruiter_id=ids[key]))
        self.assertEqual(create('outside').status_code,403)
        self.assertEqual(create('coach').status_code,403)
        link=create('hr').json['id']
        self.assertEqual([l['id'] for l in c.get('/api/staff/invite-links').json['links']],[link])
        update('UPDATE staff_invite_links SET recruiter_id=? WHERE id=?',ids['outside'],link)
        self.assertFalse(c.get(links).json['links'])
        self.assertEqual(c.post(links,json={'revoke':link}).status_code,409)
        update('UPDATE staff_invite_links SET recruiter_id=? WHERE id=?',ids['hr'],link)
        self.assertEqual(c.post(links,json={'revoke':link}).status_code,200)

        pid='f'*32
        update("""INSERT INTO staff_profiles(id,number,full_name,team_id,enabled,created_by,created_at,country)
                  VALUES (?,'DOC','Person',?,1,?,CURRENT_TIMESTAMP,'ve')""",pid,team,team)
        path='/api/staff/'+pid+'/documents'
        def docs(action='summary',**fields):
            return c.post(path,data=dict(action=action,**fields),headers={'X-Work-User':str(team)})
        original=docs().json
        save=dict(version=original['version'],revision=original['revision'],identity='V11223344')
        self.assertEqual(docs('save',**dict(save,revision=999)).status_code,409)
        self.assertEqual(docs('save',**dict(save,version='old')).status_code,409)
        update("UPDATE staff_profiles SET identity_hash=? WHERE id='bo'",risk.fingerprint('identity',save['identity']))
        self.assertEqual(docs('save',**save).status_code,409)
        update("UPDATE staff_profiles SET identity_hash=NULL WHERE id='bo'")
        update("""INSERT INTO staff_blacklist(id,identity_hash,reason,created_by,created_at)
                  VALUES ('deny',?,'QA',?,CURRENT_TIMESTAMP)""",risk.fingerprint('identity',save['identity']),team)
        self.assertEqual(docs('save',**save).status_code,409)
        update("UPDATE staff_blacklist SET lifted_at=CURRENT_TIMESTAMP,lifted_by=?,lift_reason='QA' WHERE id='deny'",team)
        self.assertEqual(docs('save',**save).status_code,200)
        self.assertEqual(row("SELECT actor FROM staff_document_log WHERE profile_id=? AND operation='save'",pid)['actor'],team)
        update('UPDATE staff_profiles SET team_id=? WHERE id=?',ids['other'],pid)
        self.assertEqual(docs('save',**save).status_code,403)
        self.assertEqual(c.put('/api/staff/roster/'+pid,json=dict(revision=1,confirmed_at='2025-01-01')).status_code,403)
        update("UPDATE staff_profiles SET team_id=?,enabled=0,stage='hr_review' WHERE id=?",team,pid)
        self.assertEqual(docs().status_code,403)

    def locked(self, a, expected, operation, status, *, upload=False):
        # Trace actual PostgreSQL user locks, including verify_actor's rechecks.
        locks = []
        execute = a.DBWrapper.execute
        def trace(db, sql, params=None):
            if 'FROM users WHERE id = ANY(?) ORDER BY id FOR UPDATE' in sql:
                locks.append(params[0])
            return execute(db,sql,params)
        with patch.object(a.DBWrapper,'execute',trace):
            response = operation()
        self.assertEqual(response.status_code,status,response.json)
        if a.get_db_type()=='postgres':
            self.assertTrue(locks)
            self.assertEqual(locks[0],sorted(expected))
            for group in locks:
                # Upload rolls back before OSS I/O, so its next lock must also be complete.
                if upload:
                    self.assertEqual(group,sorted(expected))
                else:
                    self.assertTrue(set(group) <= set(locks[0]))

    def upload_locks(self,a,c,ids,url,public=False):
        from staff import capture
        expected = {ids['ve']} if public else {ids['ve'],ids['admin']}
        meta = ('test/'+url.split('/')[-2], 'image/jpeg', 3, 'a'*64, 'version')
        with patch.object(capture.attachments,'capture_photo',return_value=()), \
             patch.object(capture.storage,'seal',return_value=(meta,b'jpg')), \
             patch.object(capture.storage,'backend'):
            self.locked(a,expected,lambda:c.post(url),200,upload=True)

    def manager_locks(self,a,c,ids,update):
        from staff import importer, storage
        actors = {ids['admin'],ids['boss']}
        person = dict(lead_id=ids['lead'],lead_name='lead',country='ve',code='stale',row=1)
        with patch.object(importer,'parse',return_value=[person]),patch.object(importer,'hash_batch',return_value=[]):
            self.locked(a,actors|{ids['lead']},lambda:c.post('/api/staff/roster/import'),409)
        path = '/api/users/'+str(ids['one'])+'/policy'
        self.locked(a,actors|{ids['one']},lambda:c.put(path,json={}),409)
        from database.locks import lock_users
        def revoke(db,*uids):
            lock_users(db,*uids)
            db.execute("UPDATE users SET session_token=NULL WHERE id=?", (ids['admin'],))
        with patch('business_policy.lock_users',side_effect=revoke):
            self.assertEqual(c.put(path,json={}).status_code,403)
        update("UPDATE staff_bindings SET ended_at=NULL WHERE account_id=?",ids['one'])
        update('''INSERT INTO staff_profile_change_requests
            (id,profile_id,team_id,requested_by,status,changes_json,previous_json,created_at,photo_object_key)
            VALUES ('photo','ve',?,?,'approved','{}','{}',CURRENT_TIMESTAMP,'test/photo')''',ids['boss'],ids['ve'])
        with patch.object(storage,'read',return_value=(b'jpg','image/jpeg')):
            # Preview only revalidates the impersonation actors, with no profile writer locks.
            self.locked(a,actors,lambda:c.get('/api/staff/change-requests/photo/photo'),200)
