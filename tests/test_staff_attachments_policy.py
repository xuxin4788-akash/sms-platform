"""Only synthetic applicants, ephemeral databases and memory objects."""
import io
import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch, MagicMock as Mock

from PIL import Image
import test_access_policy as base
from staff import attachments, retention, storage
from staff.risk import StaffError
from staff_test_storage import Memory, candidate, image, multipart

S = '/api/staff/'


class Limits(unittest.TestCase):
    def test_format_and_size(self):
        for field,data in [('front',b'%PDF-1.4'),('portrait',b'bad'),('resume',b'MZ'),
                           ('resume',b'PK\x03\x04'),('resume',b'%PDF-bad'),('resume',image()+b'x'*2097152),
                           ('front',image()+b'x'*4194304),('portrait',image((4001,4000)))]:
            with self.subTest(field=field),self.assertRaises(StaffError):
                attachments.normalize(field,io.BytesIO(data))
        for fmt in ('WEBP','PNG','JPEG'):
            raw = io.BytesIO()
            Image.new('RGB',(2400,1200)).save(raw,fmt,exif=b'Exif\0\0')
            mime,data = attachments.normalize('resume',io.BytesIO(raw.getvalue()))
            self.assertEqual(mime,'image/jpeg')
            self.assertEqual(Image.open(io.BytesIO(data)).size,(1600,800))
            self.assertNotIn(b'Exif',data)

    def test_capture_reencoding(self):
        from flask import Flask
        server=Flask(__name__)
        for fmt in ('WEBP','PNG','JPEG'):
            raw=io.BytesIO()
            Image.new('RGB',(90,90)).save(raw,fmt,exif=b'Exif\0\0')
            raw.seek(0)
            with server.test_request_context('/',method='POST',data={'photo':(raw,'file.jpg')}):
                if fmt=='WEBP':
                    with self.assertRaises(StaffError):
                        attachments.payout_photo()
                else:
                    mime,data=attachments.payout_photo()
                    self.assertEqual(mime,'image/jpeg')
                    self.assertNotIn(b'Exif',data)

    def test_transport(self):
        with patch.dict(os.environ,STAFF_OSS_BUCKET=''), self.assertRaises(StaffError):
            storage.backend()
        with patch('boto3.client') as client,patch.dict(os.environ,STAFF_OSS_BUCKET='fixture',
                STAFF_OSS_ACCESS_KEY_ID='fake',STAFF_OSS_ACCESS_KEY_SECRET='fake'):
            store=storage.backend()
            cfg=client.call_args.kwargs['config']
            self.assertEqual(cfg.signature_version,'s3')
            self.assertEqual(cfg.s3['addressing_style'],'virtual')
            self.assertEqual(cfg.request_checksum_calculation,'when_required')
            self.assertEqual(cfg.response_checksum_validation,'when_required')
            store.put('test',b'cipher')
            store.delete('test')
            client.return_value.delete_object.assert_called_once()

    @patch.dict(os.environ, {"AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull}, clear=True)
    def test_signed_wire_requests(self):
        # Inspect the final signed request without opening a socket.
        from urllib.parse import urlsplit
        # Keep the offline OSS client's empty configuration out of subsequent SES tests.
        with patch('boto3.DEFAULT_SESSION', None):
            store = storage.OSS('fixture', storage.ENDPOINT, storage.REGION, 'fake', 'fake')
        with patch.object(store.client._endpoint.http_session, 'send', side_effect=RuntimeError) as send:
            for method, operation, args in [('PUT',store.put,(b'cipher',)),('GET',store.get,()),('DELETE',store.delete,())]:
                with self.subTest(method=method), self.assertRaises(RuntimeError):
                    operation('staff/v1/fixture', *args)
                request = send.call_args.args[0]
                self.assertEqual(request.method,method)
                self.assertEqual(urlsplit(request.url).hostname,'fixture.'+storage.ENDPOINT)
                self.assertTrue(request.headers['Authorization'].startswith(b'AWS '))
                self.assertNotIn(b'aws-chunked',request.headers.get('Content-Encoding',b''))
                if method=='PUT':
                    self.assertEqual(request.headers['Content-Length'],'6')

    def test_schedule(self):
        stop=Mock()
        with patch('staff.storage.configured',return_value=False):
            self.assertIsNone(retention.daily(None,stop,None))
        with patch('staff.storage.configured',return_value=True),patch('staff.storage.backend'), \
                patch('staff.retention.sweep') as sweep,patch('staff.retention.datetime') as clock:
            clock.utcnow.return_value=datetime(2026,1,2,3,59)
            day=retention.daily(Mock(),stop,None)
            self.assertEqual(day.day,1)
            retention.daily(Mock(),stop,day)
            self.assertEqual(sweep.call_count,1)
            clock.utcnow.return_value=datetime(2026,1,2,4)
            retention.daily(Mock(),stop,day)
            self.assertEqual(sweep.call_count,2)


class AttachmentPolicy(base.PolicyTest):
    def check_policy(self,a):
        self.enterContext(patch.dict(os.environ,STAFF_DOCUMENT_KEY=os.urandom(32).hex(),STAFF_OSS_BUCKET=''))
        store=Memory()
        ids={}
        clients={}
        with a.app.app_context():
            db=a.get_db()
            for name,role in [('rootstaff','admin'),('hr','hr_recruiter'),('outside','hr_recruiter'),
                              ('trainer','trainer'),('boss','team_admin'),('lead','data_agent'),
                              ('lead2','data_agent'),('agent','data_agent'),('cross','team_admin')]:
                db.execute("""INSERT INTO users(username,password_hash,role,team_creator_id,session_token)
                            VALUES (?,'x',?,?,'fixture')""",(name,role,ids.get('boss') if role=='data_agent' else None))
                uid=ids[name]=db.execute('SELECT id FROM users WHERE username=?',(name,)).fetchone()['id']
                client=clients[name]=a.app.test_client()
                with client.session_transaction() as sess:
                    sess.update(user_id=uid,session_token='fixture')
            team=ids['boss']
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
                       (team,team,'{"staff_onboarding":true}'))
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
                       (ids['cross'],ids['cross'],'{"staff_onboarding":true}'))
            db.execute("UPDATE users SET team_creator_id=? WHERE role IN ('hr_recruiter','trainer')",(team,))
            for name in ('lead','lead2'):
                a.access_policy.replace(db,ids['boss'],ids[name],ids['boss'],[a.access_policy.LEAD])
            db.commit()
        admin=clients['rootstaff']
        url=S+'apply/'+clients['hr'].post(S+'links',json={'source':'Facebook'}).json['token']
        def post(**overrides):
            return admin.post(url,data={**multipart(candidate()),**overrides})
        self.assertEqual(post().status_code,503)
        self.assertEqual(admin.post(url,json=candidate()).status_code,400)
        with patch('staff.storage.backend',return_value=store):
            for field in attachments.FIELDS:
                body=multipart(candidate())
                del body[field]
                self.assertEqual(admin.post(url,data=body).status_code,400)
            self.assertEqual(post(back=(io.BytesIO(image()),'extra.jpg')).status_code,400)
            self.assertEqual(post(resume=(io.BytesIO(b'MZ'),'cv.pdf')).status_code,400)
            with patch.object(store,'put',side_effect=TimeoutError):
                self.assertEqual(post().status_code,503)
            with patch('staff.application.save_identity',side_effect=StaffError(409)):
                self.assertEqual(post().status_code,400)
            self.assertFalse(store.objects)
            self.assertEqual(clients['hr'].get(S+'links').json['links'][0]['used_count'],0)
            denied=admin.post(S+'blacklist',json={'reason':'stop','identity':candidate()['identity']}).json
            with patch('staff.attachments.normalize') as normalize:
                manual=clients['hr'].post(S+'candidates',data=multipart(candidate()))
                self.assertEqual(manual.status_code,400)
                normalize.assert_not_called()
            public=post()
            self.assertEqual(public.status_code,201)
            self.assertNotIn(b'blacklist',public.data)
            self.assertEqual(admin.get(S+'candidates').json['candidates'][0]['blacklist_alert']['fields'],['identity'])
            admin.post(S+'blacklist',json=dict(lift=denied['id'],lift_reason='test'))
            self.assertEqual(len(store.objects),3)
            self.assertFalse(any(b'%PDF' in b or b'JFIF' in b for b in store.objects.values()))
        pid=admin.get(S+'candidates').json['candidates'][0]['id']
        legacy=S+pid+'/documents'
        headers={'X-Work-User':str(ids['rootstaff'])}
        summary=admin.post(legacy,headers=headers,data={'action':'summary'}).json
        self.assertTrue(summary['managed_photos'])
        for k in ('back','front','portrait'):
            self.assertEqual(admin.post(legacy,headers=headers,data={
                'action':'save','version':summary['version'],k:(io.BytesIO(image()),'photo.jpg')
            }).status_code,409)
        def view(who,field,expected=200):
            res=clients[who].get(S+pid+'/attachments/'+field)
            self.assertEqual(res.status_code,expected,(who,field,res.status_code))
            self.assertEqual(res.headers['Cache-Control'],'no-store, private')
            self.assertEqual(res.headers['X-Content-Type-Options'],'nosniff')
            return res
        view('rootstaff','front',503)
        self.assertEqual(view('rootstaff','identity').json['value'],candidate()['identity'])
        self.enterContext(patch('staff.storage.backend',return_value=store))
        for field in attachments.FIELDS:
            res=view('hr',field)
            self.assertEqual(res.mimetype,'application/pdf' if field=='resume' else 'image/jpeg')
            self.assertEqual(res.headers['Content-Disposition'],f'inline; filename="{field}.'+('pdf"' if field=='resume' else 'jpg"'))
            self.assertNotIn(b'sensitive_metadata',res.data)
            view('outside',field,403)
            view('trainer',field,403)
        front=next(k for k in store.objects if '/front/' in k)
        saved=store.objects[front]
        store.objects[front]=saved[:-1]+bytes([saved[-1]^1])
        view('rootstaff','front',503)
        store.objects[front]=saved
        with a.app.app_context():
            db=a.get_db()
            row=dict(db.execute("SELECT * FROM staff_attachments WHERE field='front'").fetchone())
            with self.assertRaises(StaffError):
                storage.read(dict(row,profile_id='0'*32))
            with patch('staff.storage.aad',return_value=b'other'),self.assertRaises(StaffError):
                storage.read(row)
        def step(actor,revision,action,**kw):
            res=clients[actor].post(S+'candidates/'+pid+'/review',json=dict(action=action,revision=revision,**kw))
            self.assertEqual(res.status_code,200)
        def own_team():
            detail=clients['boss'].get(S+'candidates/'+pid)
            self.assertEqual(detail.status_code,200)
            if detail.json['stage'] in ('training_review','in_training','rejected'):
                self.assertTrue(detail.json['preview_only'])
                self.assertFalse(detail.json['can_review'])
                self.assertNotIn('blacklist_alert',detail.json)
                self.assertNotIn('events',detail.json)
            self.assertEqual(set(detail.json['preview_fields']),{'portrait','front','back','identity','resume'})
            for field in ('identity','front','portrait','resume'):
                view('boss',field)
                view('cross',field,403)
        own_team()
        view('hr','identity')
        step('hr',1,'hr_approve')
        self.assertEqual(clients['hr'].post(S+'candidates/'+pid+'/review',
            json=dict(action='training_confirm',revision=2)).status_code,403)
        for field in ('identity','front'):
            view('hr',field,403)
            view('trainer',field)
        own_team()
        step('trainer',2,'training_confirm')
        view('trainer','portrait')
        for field in ('identity','front'):
            view('trainer',field)
            view('hr',field,403)
        own_team()
        step('trainer',3,'training_pass',team_id=ids['boss'],lead_id=ids['lead'])
        own_team()
        for who in ('trainer','lead','lead2','cross','agent'):
            view(who,'resume',403)
        # Close onboarding during the object read without changing the reviewer's token.
        read = storage.read
        def close_during_read(row):
            data = read(row)
            db = a.get_db()
            db.execute("UPDATE business_access SET settings='{}' WHERE uid=?",(team,))
            db.commit()
            return data
        for who in ('boss',):
            with patch('staff.storage.read',side_effect=close_during_read) as fetch:
                view(who,'resume',403)
                fetch.assert_called_once()
            with a.app.app_context():
                db = a.get_db()
                db.execute('UPDATE business_access SET settings=? WHERE uid=?',('{"staff_onboarding":true}',team))
                db.commit()
        step('boss',4,'reject',reason='test')
        own_team()
        view('lead','portrait',403)
        view('hr','resume')
        view('rootstaff','front')
        with a.app.app_context():
            db=a.get_db()
            now=datetime(2026,6,1,4)
            db.execute("UPDATE staff_profiles SET rejected_at=? WHERE id=?",(now,pid))
            db.commit()
            def snapshot():
                return tuple(db.execute('SELECT phone_hash,identity_hash,stage FROM staff_profiles WHERE id=?',(pid,)).fetchone()[k] for k in ('phone_hash','identity_hash','stage'))
            before=snapshot()
            self.assertEqual(retention.sweep(db,store,now+timedelta(days=60,microseconds=-1)),0)
            store.delete(front)
            self.assertEqual(retention.sweep(db,store,now+timedelta(days=60)),3)
            self.assertEqual(retention.sweep(db,store,now+timedelta(days=61)),0)
            self.assertFalse(store.objects)
            self.assertEqual(snapshot(),before)
            for table,condition,n in [('staff_attachments','deleted_at IS NOT NULL',3),
                    ('staff_review_log',"action='attachment_cleanup'",3),('staff_review_log',"action='reject'",1),
                    ('staff_blacklist','1=1',1),('staff_document_log',"operation='view' AND field='identity'",9)]:
                self.assertEqual(db.execute(f'SELECT count(*) AS n FROM {table} WHERE {condition}').fetchone()['n'],n)
            self.assertTrue(db.execute("SELECT 1 FROM staff_document_log WHERE operation='denied'").fetchone())


class CaptureRetention(base.PolicyTest):
    def check_policy(self,a):
        store = Memory()
        now = datetime(2026,6,10,4)
        cutoff = now-timedelta(days=7)
        pid = 'a'*32
        with a.app.app_context():
            db = a.get_db()
            uid = db.execute("SELECT id FROM users WHERE role='admin' LIMIT 1").fetchone()['id']
            db.execute("""INSERT INTO staff_profiles(id,number,full_name,team_id,enabled,created_by,created_at)
                VALUES (?,'RET-1','Test',?,1,?,?)""",(pid,uid,uid,cutoff))
            def token(name,expires,used=None,field='payout_photo'):
                key = storage.object_key(pid,field,f'{len(store.objects):032x}')
                store.put(key,b'encrypted')
                db.execute("""INSERT INTO staff_capture_tokens(id,token_hash,profile_id,team_id,created_by,
                    purpose,expires_at,used_at,object_key,mime,size_bytes,sha256,captured_at,created_at)
                    VALUES (?,?,?,?,?,'payout_photo',?,?,?,'image/jpeg',9,'digest',?,?)""",
                    (name,name,pid,uid,uid,expires,used,key,expires,expires))
                return key

            expired = token('expired',cutoff)
            older = token('replaced',cutoff-timedelta(days=1),cutoff)
            token('recent',cutoff+timedelta(microseconds=1))
            token('wrong-prefix',cutoff,field='portrait')
            for status in ('pending','approved','rejected','canceled'):
                key = token(status,cutoff,cutoff)
                db.execute("""INSERT INTO staff_profile_change_requests
                    (id,profile_id,team_id,requested_by,status,changes_json,previous_json,created_at,photo_object_key)
                    VALUES (?,?,?,?,?,'{}','{}',?,?)""",(status,pid,uid,uid,status,cutoff,key))
            db.commit()
            expected = set(store.objects)-{expired,older}
            with patch.object(store,'delete',side_effect=OSError),self.assertLogs(level='WARNING'):
                self.assertEqual(retention.sweep(db,store,now),0)
            with self.assertLogs(level='WARNING'):
                self.assertEqual(retention.sweep(db,store,now),2)
                self.assertEqual(retention.sweep(db,store,now),0)
            self.assertEqual(set(store.objects),expected)
            rows = {r['id']:r for r in db.execute('SELECT * FROM staff_capture_tokens').fetchall()}
            self.assertEqual(len(rows),8)
            for name,stamp in [('expired',now),('replaced',cutoff)]:
                self.assertEqual(datetime.fromisoformat(str(rows[name]['used_at'])),stamp)
                for field in ('object_key','mime','size_bytes','sha256'):
                    self.assertIsNone(rows[name][field])
            self.assertEqual({r['object_key'] for r in rows.values() if r['object_key']},expected)
