"""Use synthetic GetBill data with both databases. No provider calls."""
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import test_access_policy as base
import infinity_archive as archive


class ArchiveTest(base.PolicyTest):
    def check_policy(self, a):
        start = datetime(2026,12,14,4)
        with a.app.app_context(), patch.object(a,'_voice_server_tz_hours',return_value=8):
            db = a.get_db()
            db.execute("UPDATE users SET session_token='test' WHERE role='admin'")
            admin = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            def add(name,ext='',team=None):
                return db.execute("""INSERT INTO users(username,password_hash,role,country,
                    team_creator_id,extnumber,session_token) VALUES (?,'!',?,'mx',?,?,'test')""",
                    (name,'team_member' if team else 'team_admin',team,ext)).lastrowid
            team = add('alpha')
            worker = add('alice','700',team)
            bob = add('bob','',add('beta'))
            db.execute("INSERT INTO extensions(extnumber,country,assigned_to) VALUES('700','mx',?)",(worker,))
            db.execute("INSERT INTO voice_configs(name,country) VALUES('test','mx') ON CONFLICT(country) DO NOTHING")
            db.execute("""UPDATE voice_configs SET provider='infin8linx',api_domain='test.invalid',
                voice_appid='demo',voice_accesskey='demo',is_active=1 WHERE country='mx'""")
            with patch.object(archive,'utcnow',return_value=start+timedelta(seconds=1)):
                db.commit()
            db.execute("UPDATE users SET extnumber='' WHERE id=?",(worker,))
            db.execute("UPDATE users SET extnumber='700' WHERE id=?",(bob,))
            db.execute("UPDATE extensions SET assigned_to=? WHERE country='mx' AND extnumber='700'",(bob,))
            with patch.object(archive,'utcnow',return_value=start+timedelta(seconds=3)):
                db.commit()
            db.execute("UPDATE users SET extnumber='700' WHERE id=?",(worker,))
            with patch.object(archive,'utcnow',return_value=start+timedelta(seconds=4)):
                db.commit()
            cfg = a.get_voice_config('mx')
            def row(i):
                return dict(uuid=str(i+1),starttime=f'2026-12-14 12:00:0{i}',extnumber='700',
                            destnumber='private-number',billsec=10 if i==2 else 0,
                            answertime='2026-12-14 12:00:03' if i==2 else '')
            rows = [row(i) for i in (0,2,3,4)]
            rows[0].pop('uuid')
            rows[1]['recordfilename']='audio-private'
            now = start+timedelta(minutes=15)
            def run(bills,total=4):
                with patch.object(a,'_infinity_walk_records',return_value=(bills,'',dict(total=total))) as get:
                    archive.sync_one(a,db,cfg,now)
                    self.assertEqual(get.call_args.args[1:3],('2026-12-14 12:00:00','2026-12-14 12:12:59'))
            with self.assertRaises(archive.InvalidWindow):
                run(rows[:1])
            first = db.execute('SELECT first_start,through_utc FROM infinity_progress').fetchone()
            self.assertEqual(first['first_start'],first['through_utc'])
            with patch.object(archive,'utcnow',return_value=now):
                self.assertEqual(archive.route_progress(a,db)[0]['status'],'not_synced')
            run(rows)
            run(rows)
            got = db.execute("SELECT * FROM infinity_cdr ORDER BY started_at").fetchall()
            self.assertEqual([(r['binding'],r['account_name'],r['team_name']) for r in got],
                             [('unknown',None,None),('matched','alice','alpha'),
                              ('matched','bob','beta'),('conflict',None,None)])
            self.assertIn('private-number',got[0]['raw_json'])
            self.assertEqual(db.execute('SELECT COUNT(*) AS n FROM voice_records').fetchone()['n'],0)
            now += timedelta(minutes=10)
            for bad in ([row(5)], [row(5)]*4, rows[:3]+[dict(row(5),starttime='invalid')]):
                with self.assertRaises(archive.InvalidWindow):
                    run(bad)
            through = db.execute('SELECT through_utc FROM infinity_progress').fetchone()['through_utc']
            self.assertEqual(datetime.fromisoformat(str(through)),start+timedelta(minutes=13))
            # A partial response via the real pagination code must not move the cursor.
            with patch.object(a,'infin8linx_get_records',side_effect=[([row(5)],2,''),([],2,'')]):
                with self.assertRaises(archive.InvalidWindow):
                    archive.sync_one(a,db,cfg,now)
            self.assertEqual(db.execute('SELECT through_utc FROM infinity_progress').fetchone()['through_utc'],through)
            archive.store(a,db,dict(cfg,country='co'),[row(2)],start,now)
            # Synthetic fixture matching DATA_SPEC section 12.
            bills = []
            for ext,n,yes,secs in [('1001',30,23,135),('1002',29,23,75),('1005',17,13,40),
                                    ('1006',53,36,261),('1011',40,22,184)]:
                for j in range(n):
                    bills.append(dict(row(2),uuid=ext+'-'+str(j),extnumber=ext,
                                      answertime='2026-12-14 12:00:03' if j<yes else '',
                                      billsec=secs if j==0 else 0))
            archive.store(a,db,dict(cfg,country='ar'),bills,start,now)
        client = a.app.test_client()
        url = '/api/admin/operations?view=archive&date_from=2026-12-14&date_to=2026-12-14'
        for uid in (worker,team,admin):
            with client.session_transaction() as sess:
                sess.update(user_id=uid,session_token='test')
            result = client.get(url)
            if uid != admin:
                self.assertEqual(result.status_code,403)
        self.assertEqual(result.status_code,200)
        self.assertEqual(result.json['total'],174)
        # Other archived sources are not current integrations.
        self.assertEqual([r['country'] for r in result.json['progress']],['mx'])
        self.assertNotIn('test.invalid',result.get_data(as_text=True))
        with a.app.app_context():
            for delay,status in [(24,'recent'),(25,'delayed'),(-1,'invalid')]:
                with patch.object(archive,'utcnow',return_value=start+timedelta(minutes=13+delay)):
                    progress = archive.route_progress(a,a.get_db())
                    self.assertEqual(progress[0]['status'],status)
            with patch.object(a,'_real_infin8linx_rows',return_value=[dict(cfg,voice_appid='changed')]):
                self.assertEqual(archive.route_progress(a,a.get_db())[0]['status'],'not_synced')
        self.assertEqual(result.json['matched'],2)
        self.assertNotIn('private-number',result.get_data(as_text=True))
        self.assertTrue(result.cache_control.no_store)
        self.assertEqual(client.get(url+'&q=alpha').json['rows'][0]['start'],'2026-12-14 00:00:02')
        self.assertEqual(client.get(url+'&q=bob').json['total'],1)
        report = client.get(url+'&q=ar').json
        self.assertEqual((report['total'],report['answered'],report['seconds']),(169,117,695))
        self.assertTrue(report['more'])

        roles = client.get('/api/role-permissions').json
        builtins = {r['role']: r['permissions'] for r in roles['roles']}
        self.assertIn('dashboard',builtins['admin'])
        self.assertEqual(builtins['data_agent'],['agent-report'])
        self.assertTrue(next(p['automatic'] for p in roles['available_pages'] if p['id']=='email'))
        self.assertEqual(client.post('/api/role-permissions',json={'role':'data_agent','label':'fake'}).status_code,400)
        base_url = '/api/admin/settlement?date_from=2026-12-14&date_to=2026-12-14'
        settlement = client.get(base_url).json
        self.assertEqual(settlement['summary']['voice_cost'],0)
        self.assertEqual(sum(r['voice_total'] for r in settlement['accounts']),0)
        basis = settlement['infinity_basis']
        self.assertEqual([(b['country'],b['status']) for b in basis],[('mx','partial')])
        groups = basis[0]['groups']
        self.assertEqual({g['owner_name'] for g in groups if g['state']=='matched'},{'alpha','beta'})
        self.assertEqual(sum(g['calls'] for g in groups),4)
        staff = [(g['owner_name'],e['account_id'],e['extensions'],e['calls'],e['rated_seconds'],e['estimate_usd'])
                 for g in groups for e in g['staff']]
        self.assertCountEqual(staff, [('alpha',worker,['700'],1,60,'0.050000'),
                                      ('beta',bob,['700'],1,0,'0.000000')])
        self.assertEqual(settlement['infinity_preview']['pending']['calls'],2)
        combined = settlement['infinity_preview']['combined']
        self.assertEqual(combined['total']['infinity'],'0.050000')
        self.assertEqual(combined['rounding_delta'],'0.000000')
        self.assertEqual(client.get(base_url.replace('12-14','12-15')).json['infinity_basis'][0]['status'],'outside')
        self.assertNotIn('private-number',str(basis))
        team_client = a.app.test_client()
        with team_client.session_transaction() as sess:
            sess.update(user_id=team,session_token='test',role='team_admin')
        team_url = base_url.replace('/admin/', '/team/')
        self.assertEqual(team_client.get(team_url).status_code,403)
        policy = f'/api/users/{team}/policy'
        def grant(**patch):
            previous = client.get(policy).json['previous']
            self.assertEqual(client.put(policy,json=dict(previous=previous,changes=patch)).status_code,200)
        grant(settlement=True)
        self.assertTrue(team_client.get('/api/auth/me').json['user']['team_settlement'])
        scoped = team_client.get(team_url)
        self.assertEqual(scoped.status_code,200,scoped.data)
        self.assertTrue(scoped.cache_control.no_store)
        data = scoped.json
        self.assertEqual([t['team_id'] for t in data['teams']],[team])
        self.assertEqual({u['user_id'] for u in data['accounts']},{worker,team})
        self.assertEqual(data['infinity_preview']['total']['calls'],1)
        self.assertEqual(data['infinity_preview']['combined']['total']['infinity'],'0.050000')
        self.assertIsNone(data['infinity_preview']['pending'])
        for value in ('beta','bob','private-number','Plataforma','outside_teams','unowned_calls'):
            self.assertNotIn(value,scoped.get_data(as_text=True))
        for param in ('team_id=2','account_id=1','export=1','team=other'):
            self.assertEqual(team_client.get(team_url+'&'+param).status_code,400)
        self.assertEqual(team_client.get(base_url).status_code,403)
        export_url = '/api/team/settlement/export-check'
        self.assertTrue(data['can_export'])
        check = team_client.get(export_url)
        self.assertTrue(check.cache_control.no_store)
        self.assertEqual(check.json, {'team_id':team})
        self.assertEqual(team_client.get(export_url+'?team_id=999').status_code,400)
        self.assertEqual(team_client.get(team_url+'&date_from=2026-12-14').status_code,400)
        self.assertEqual(team_client.get('/api/admin/export-teams').status_code,403)
        if a.app.config.get('DATABASE_URL','').startswith('postgres'):
            import psycopg2
            with psycopg2.connect(a.app.config['DATABASE_URL']) as conn, conn.cursor() as cur:
                cur.execute(Path('scripts/audit_team_settlement.sql').read_text().split('ROLLBACK;')[0])
                audit = {row[0]: row for row in cur.fetchall()}
                self.assertEqual(audit[team][5:8], (True,True,False))
                self.assertEqual(audit[team][-1], 'ready')
                conn.rollback()
        grant(export=False)
        with patch.object(a,'_infinity_walk_records',side_effect=AssertionError('no fallback')):
            for route in ('cdr','extension-stats'):
                voice_url='/api/voice/'+route+'?country=mx&date_from=2026-12-14&date_to=2026-12-14'
                self.assertFalse(team_client.get(voice_url).json['can_export'])
                self.assertEqual(team_client.get(voice_url+'&export=1').status_code,403)
        self.assertFalse(team_client.get(team_url).json['can_export'])
        self.assertEqual(team_client.get(export_url).status_code,403)
        grant(export=True)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE business_access SET team_id=? WHERE uid=?", (worker,team))
            db.commit()
        self.assertFalse(team_client.get('/api/auth/me').json['user']['team_settlement'])
        for url_checked in (team_url,export_url):
            self.assertEqual(team_client.get(url_checked).status_code,403)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE business_access SET team_id=uid WHERE uid=?", (team,))
            db.commit()
        grant(cost=False)
        self.assertEqual(team_client.get(export_url).status_code,403)
        self.assertEqual(team_client.get(team_url).status_code,403)
        grant(cost=True)
        self.assertEqual(team_client.get(team_url).status_code,403)
        with a.app.app_context():
            db = a.get_db()
            agent = add('analyst','',team)
            db.execute("UPDATE users SET role='data_agent' WHERE id=?",(agent,))
            def allow(cap):
                db.execute("INSERT INTO access_grants VALUES (?,?,?,?)",(agent,team,cap,str(worker)))
            allow('read_voice')
            db.commit()
        viewer = a.app.test_client()
        with viewer.session_transaction() as sess:
            sess.update(user_id=agent,session_token='test')
        self.assertTrue(viewer.get('/api/auth/me').json['user']['agent_voice'])
        path = '/api/agent/voice/'
        qs = '?country=mx&date_from=2026-12-14&date_to=2026-12-14'
        with patch.object(a,'_infinity_walk_records',side_effect=AssertionError('no fallback')):
            self.assertEqual(viewer.get(path+'cdr'+qs.replace('12-14','12-13')).status_code,502)
            for report in ('cdr','extension-stats','extension-summary'):
                url = path+report+qs
                res = viewer.get(url)
                self.assertEqual(res.status_code,200,res.data)
                self.assertTrue(res.cache_control.no_store)
                records = res.json['records' if report=='cdr' else 'rows']
                self.assertEqual([r['account_id'] for r in records],[worker])
                self.assertEqual(res.json['accounts'],{str(worker):'alice'})
                self.assertNotIn(b'bob',res.data)
                self.assertNotIn(b'audio-private',res.data)
                if report=='cdr':
                    self.assertEqual(records[0]['grabacion'],'')
                else:
                    self.assertEqual(records[0]['total'],1)
                for param in ('account_id='+str(bob),'team_id=999','export=1'):
                    self.assertEqual(viewer.get(url+'&'+param).status_code,403)
        with patch.object(a,'infin8linx_get_record_url') as resolve:
            self.assertEqual(viewer.get(path+'cdr-recording?country=mx&stream=1&record='+got[1]['call_key']).status_code,404)
            resolve.assert_not_called()
        with a.app.app_context():
            db = a.get_db()
            allow('read_audio')
            allow('read_export')
            db.commit()
        key = viewer.get(path+'cdr'+qs).json['records'][0]['grabacion']
        self.assertEqual(len(key),64)
        with patch.object(a,'infin8linx_get_record_url',return_value=('safe',None)) as get:
            recording = path+'cdr-recording?country=mx&record='
            self.assertEqual(viewer.get(recording+'audio-private').status_code,404)
            self.assertEqual(viewer.get(recording+key).json['url'],'safe')
            self.assertEqual(get.call_args.args[1],'audio-private')
        from voice import recording as relay
        endpoint = '/api/voice/cdr-recording?country=mx&record=audio-private'
        scoped = recording + key + '&stream=1'
        with patch.object(a, 'infin8linx_get_record_url') as resolve:
            self.assertEqual(viewer.get(endpoint+'&stream=1').status_code, 403)
            self.assertEqual(viewer.get(scoped+'&account_id='+str(bob)).status_code, 403)
            self.assertEqual(viewer.get(scoped+'&team_id=999').status_code, 403)
            self.assertEqual(viewer.get(recording+got[2]['call_key']+'&stream=1').status_code, 404)
            resolve.assert_not_called()
            for host in ('127.0.0.1', '169.254.169.254', '10.2.3.4', '168.63.129.16', '[::1]', '[::ffff:127.0.0.1]'):
                resolve.return_value = ('http://'+host+'/secret', None)
                with patch.object(relay.urllib3, 'HTTPConnectionPool') as pool:
                    reply = client.get(endpoint+'&stream=1')
                    self.assertEqual(reply.status_code, 502)
                    self.assertNotIn(b'secret', reply.data)
                    pool.assert_not_called()
            resolve.return_value = ('https://cdn.invalid/file.wav?token=secret', None)
            with patch.object(relay.socket, 'getaddrinfo', return_value=[
                    (2,1,6,'',('8.8.8.8',443)), (2,1,6,'',('192.168.1.2',443))]), \
                    patch.object(relay.urllib3, 'HTTPSConnectionPool') as denied:
                self.assertEqual(viewer.get(scoped).status_code, 502)
                denied.assert_not_called()
            self.assertEqual(client.get(endpoint).json['url'], resolve.return_value[0])
            with patch.object(relay.socket, 'getaddrinfo', return_value=[(2,1,6,'',('8.8.8.8',443))]), \
                    patch.object(relay.urllib3, 'HTTPSConnectionPool') as pool:
                upstream = pool.return_value.urlopen.return_value
                upstream.headers = {'Content-Type':'application/octet-stream','Content-Length':'4',
                                    'Content-Range':'bytes 2-5/10'}
                upstream.status = 206
                for browser, uri in [(client, endpoint+'&stream=1'), (viewer, scoped)]:
                    upstream.stream.return_value = iter([b'ab', b'cd'])
                    reply = browser.get(uri+'&download=1', headers={'Range':'bytes=2-5'})
                    self.assertEqual(reply.status_code, 206, reply.data)
                    self.assertEqual(reply.data, b'abcd')
                    self.assertTrue(reply.cache_control.private and reply.cache_control.no_store)
                    self.assertEqual(reply.headers['X-Content-Type-Options'], 'nosniff')
                    self.assertEqual(reply.headers['Accept-Ranges'], 'bytes')
                    self.assertEqual(reply.headers['Content-Range'], 'bytes 2-5/10')
                    self.assertEqual(reply.content_length, 4)
                    self.assertEqual(reply.mimetype, 'audio/wav')
                    self.assertEqual(reply.headers['Content-Disposition'], 'attachment; filename="recording.wav"')
                    self.assertEqual(pool.call_args.args[0], '8.8.8.8')
                    sent = pool.return_value.urlopen.call_args.kwargs
                    self.assertEqual(sent['headers']['Range'], 'bytes=2-5')
                    self.assertFalse(sent['redirect'])
                    upstream.close.assert_called()
                for status, mime, size in [(302,'audio/mpeg',4),(200,'text/html',4),(200,'audio/wav',relay.LIMIT+1)]:
                    upstream.status = status
                    upstream.headers = {'Content-Type':mime,'Content-Length':str(size)}
                    upstream.stream.return_value = iter([b'abcd'])
                    self.assertEqual(viewer.get(scoped).status_code, 502)
                upstream.headers = {'Content-Type':'audio/mpeg','Content-Length':'4'}
                upstream.stream.return_value = iter([b'abcd'])
                self.assertEqual(viewer.get(scoped).data, b'abcd')
        csv = viewer.get(path+'cdr'+qs+'&export=1')
        self.assertEqual(csv.mimetype,'text/csv')
        self.assertIn(b'alice',csv.data)
        self.assertNotIn(b'bob',csv.data)
        with a.app.app_context():
            db = a.get_db()
            db.execute("DELETE FROM access_grants WHERE subject_id=?",(agent,))
            db.commit()
        self.assertEqual(viewer.get(path+'cdr'+qs).status_code,403)
        self.assertEqual(viewer.get(recording+key).status_code,403)
        if a.get_db_type() == 'postgres':
            with a.app.app_context():
                a.get_db().execute("INSERT INTO email_config(is_active,unit_price) VALUES(FALSE,0)")
                a.get_db().commit()
                self.assertEqual(archive.audit_day(a,'2026-12-14'),0)
                from scripts.audit_overview_scope import helpers, audit_voice_window
                api = helpers(a.get_db().conn)
                lo = datetime(2026,12,14,4)
                hi = lo + timedelta(days=1)
                self.assertEqual(audit_voice_window(api,lo,hi),0)
                with patch.dict(archive.PREVIEW_RATES, mx=('0.06',60)):
                    self.assertGreater(audit_voice_window(api,lo,hi),0)
                a.get_db().execute("UPDATE infinity_cdr SET team_id=NULL WHERE binding='matched'")
                self.assertGreater(audit_voice_window(api,lo,hi),0)
                a.get_db().rollback()
        # Same extension passes from Alice to Bob, then becomes disputed.
        # Public routes may aggregate the calls but must never expose either owner.
        with patch.object(a,'_infinity_walk_records',side_effect=AssertionError('unexpected live fetch')):
            for report in ('cdr','extension-stats','extension-summary'):
                url = '/api/admin/voice/'+report+'?country=mx&date_from=2026-12-14&date_to=2026-12-14'
                response = client.get(url)
                self.assertEqual(response.status_code,200,response.json)
                data = response.json
                self.assertEqual(data['report_source'],'archive')
                self.assertTrue(data['partial'])
                self.assertEqual(data['through_ve'],'2026-12-14 00:13:00')
                key = 'records' if report=='cdr' else 'rows'
                self.assertCountEqual([r['binding'] for r in data[key]],['unknown','matched','matched','conflict'])
                self.assertEqual(sum(r.get('total',1) for r in data[key]),4)
                totals = {}
                for r in data[key]:
                    pair = (r['binding'],r['team'])
                    totals[pair] = (r.get('total',1),r['contestadas'] if report!='cdr' else int(bool(r['respuesta'])),
                                    r['duracion_seg'] if report=='cdr' else r['duracion_total_seg'])
                self.assertEqual(totals,{(g['state'],g['owner_name']):(g['calls'],g['connected'],g['seconds']) for g in groups})
                selected = client.get(url+f'&account_id={worker}&team_id={team}').json[key]
                self.assertEqual([r['account'] for r in selected],['alice'])
                self.assertEqual(client.get(url+'&account_id=unknown').json['total'],1)
                self.assertEqual(client.get(url+'&account_id=conflict').json['total'],1)
                public = client.get(url.replace('/admin','')+'&account_id=unknown').json
                self.assertNotIn('accounts',public)
                self.assertNotIn('binding',public[key][0])
                self.assertEqual(sum(r.get('total',1) for r in public[key]),4)
                if report!='extension-summary':
                    export = client.get(url+f'&export=1&account_id={bob}')
                    self.assertIn(b'bob',export.data)
                    self.assertNotIn(b'alice',export.data)
                    self.assertEqual(export.headers['X-Archive-Until'],data['through_ve'])
                self.assertEqual(client.get(url.replace('2026-12-14','2026-12-15')).status_code,502)
        if db.db_type == 'postgres':
            self.check_audit(a.app.config['DATABASE_URL'])
            self.check_evidence(a.app.config["DATABASE_URL"])

    def check_audit(self, url):
        import psycopg2
        from contextlib import closing
        sql = (Path(__file__).resolve().parents[1] / 'scripts/audit_infinity.sql').read_text()
        with closing(psycopg2.connect(url)) as conn, conn.cursor() as cur:
            conn.autocommit = True
            results = []
            for statement in sql.split('\\set ON_ERROR_STOP on')[1].split(';'):
                if not statement.strip():
                    continue
                cur.execute(statement)
                if cur.description:
                    self.assertEqual(self.read_only(conn), 'on')
                    results.append(cur.fetchall())
            self.assertNotIn('private-number', str(results))
            self.assertNotIn('demo', str(results))
            self.assertIn(('mx','matched',2,2,0), results[-1])
            self.assertTrue(all(row[-1] == 0 for row in results[-1]))
            self.assertIn(('mx','700','multiple_accounts'),[(r[0],r[1],r[-1]) for r in results[-2]])
            self.assertIn(('co','700','missing_pool'),[(r[0],r[1],r[-1]) for r in results[-2]])

    def read_only(self, conn):
        with conn.cursor() as cur:
            cur.execute('SHOW transaction_read_only')
            return cur.fetchone()[0]

    def check_evidence(self, url):
        import psycopg2
        from contextlib import closing
        from json import dumps
        sql = (Path(__file__).resolve().parents[1] / 'scripts/audit_infinity_evidence.sql').read_text()
        with closing(psycopg2.connect(url)) as conn, conn.cursor() as cur:
            conn.autocommit = True
            # Only synthetic rows inside the disposable policy test schema.
            cur.execute("SELECT id FROM users WHERE username='alice'")
            uid = cur.fetchone()[0]
            cur.execute("UPDATE users SET created_at='2020-01-01' WHERE id=%s", (uid,))
            for n, reason in enumerate(['candidate','ambiguous','id_conflict','route_conflict',
                                        'time_review','no_local_call','no_identifier','ambiguous']):
                token = 'private-key-' + str(1 if n == 7 else n)
                raw = dict(customuuid=token, uuid='p'+str(n)) if n != 6 else dict(uuid='0')
                cur.execute("""INSERT INTO infinity_cdr VALUES
                    ('fixture',%s,'pe','2026-12-14 05:00:00','900',0,0,%s,'unassigned',
                     NULL,NULL,NULL,NULL)""", (reason+str(n), dumps(raw)))
                if n < 5:
                    cur.execute("""INSERT INTO voice_records
                        (phone,script,provider,country,extnumber,initiated_at,created_by,customuuid,provider_uuid)
                        VALUES ('private-number','','infin8linx',%s,'900',%s,%s,%s,%s)""",
                        ('mx' if n == 3 else 'pe', '2026-12-14 05:03:00' if n == 4
                         else '2026-12-14 05:00:30',uid,token,'wrong' if n == 2 else ''))
            for statement in sql.split('\\set ON_ERROR_STOP on')[1].split(';'):
                if statement.strip():
                    cur.execute(statement)
                    if cur.description:
                        self.assertEqual(self.read_only(conn),'on')
                        rows = cur.fetchall()
            self.assertEqual({r[3]:r[6] for r in rows if r[0]=='pe'},
                dict(candidate=1, ambiguous=2, id_conflict=1, route_conflict=1,
                     time_review=1, no_local_call=1, no_identifier=1))
            self.assertEqual([r[5] for r in rows if r[3]=='candidate'],[uid])
            self.assertTrue(all(r[-1]==182 for r in rows))
            self.assertNotIn('private-',str(rows))
            # A single dial attempt near two CDRs must not be credited twice.
            for i in (1,2,3):
                cur.execute("""INSERT INTO infinity_cdr VALUES
                    ('origin',%s,'pe','2026-12-14 05:00:00','901',0,0,%s,'unknown',
                     NULL,NULL,NULL,NULL)""", (str(i),dumps(dict(callmethod=2 if i<3 else '3',
                        destnumber='123456789' if i<3 else '123456780'))))
            for phone in ('+123456789','123456780'):
                cur.execute("""INSERT INTO voice_records
                     (phone,script,provider,country,extnumber,initiated_at,created_by)
                     VALUES (%s,'','infin8linx','pe','901','2026-12-14 05:00:30',%s)""",(phone,uid))
            sql = (Path(__file__).resolve().parents[1] / 'scripts/audit_infinity_origin.sql').read_text()
            results = []
            for statement in sql.split('\\set ON_ERROR_STOP on')[1].split(';'):
                if statement.strip():
                    cur.execute(statement)
                    if cur.description:
                        self.assertEqual(self.read_only(conn),'on')
                        results.append(cur.fetchall())
            self.assertIn(('pe','unknown','manual',2,0,0,185), results[-3])
            self.assertIn(('pe','unknown','api',1,0,0,185), results[-3])
            self.assertIn(('pe','unknown','ambiguous',2),results[-1])
            self.assertIn(('pe','unknown','review_only',1),results[-1])
            self.assertEqual(sum(r[-1] for r in results[-1]),185)
            self.assertNotIn('12345678',str(results))


class ReusedExtensionTest(base.PolicyTest):
    def check_policy(self, a):
        start = datetime(2026,12,14,4)
        with a.app.test_request_context('/'), patch.object(a,'_voice_server_tz_hours',return_value=8):
            db = a.get_db()
            for second, state in [(1,'{"mx:700":[10,"old",2,"A"]}'), (2,'{}'),
                                  (3,'{"mx:700":[20,"new",3,"B"]}')]:
                db.execute('INSERT INTO infinity_bindings(observed_at,bindings) VALUES(?,?)',
                           (archive.stamp(start+timedelta(seconds=second)),state))
            db.commit()
            # Arrive in reverse order after reassignment. The old call spans both changes.
            bills = [dict(uuid=str(i),starttime=f'2026-12-14 12:00:0{i}',extnumber='700',
                          billsec=45) for i in (3,2,1,0)]
            cfg = dict(country='mx',api_domain='demo.invalid',voice_appid='demo',
                       provider='infin8linx',voice_accesskey='demo',is_active=True)
            expected = [('matched',20,3),('unassigned',None,None),
                        ('matched',10,2),('unknown',None,None)]
            for mode in ('live','archive'):
                if mode == 'archive':
                    for _ in range(2):
                        archive.store(a,db,cfg,bills,start,start+timedelta(minutes=1))
                with patch.object(a,'_infinity_walk_records',return_value=(bills,None,{})):
                    rows,err,meta = a._voice_report_bills(cfg,'2026-12-14 00:00:00',
                                                         '2026-12-14 00:00:59','',True)
                    self.assertFalse(err)
                    self.assertEqual(meta['source'],mode)
                    self.assertEqual([(o[0],o[1],o[3]) for _,_,o in rows],expected)
