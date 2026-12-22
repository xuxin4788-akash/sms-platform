"""Integration with the real user, voice, SMS, quota and reporting endpoints."""
from itertools import count
import unittest
from unittest.mock import patch

import test_access_policy as base


class BusinessPermissions(base.PolicyTest):
    def check_policy(self, a):
        clock=patch.object(a.work_watch,"now_ms",side_effect=count(1800000000000))
        clock.start()
        self.addCleanup(clock.stop)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET session_token='root' WHERE role='admin'")
            root_id = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']

            def add(name, role, team=None):
                db.execute("""INSERT INTO users(username,password_hash,role,country,team_creator_id)
                              VALUES (?,?,?,'mx',?)""", (name, a.hash_password('sample123'), role, team))
                return db.execute("SELECT id FROM users WHERE username=?", (name,)).fetchone()['id']

            team = add('leader', 'team_admin')
            other = add('other', 'team_admin')
            db.execute("UPDATE users SET country='ar' WHERE id=?", (other,))
            db.execute("INSERT INTO sms_billing_prices(country,unit_price) VALUES ('MX',0.04),('CO',0.08) "
                       "ON CONFLICT(country) DO UPDATE SET unit_price=excluded.unit_price")
            user = add('member', 'team_member', team)
            peer = add('peer', 'team_member', team)
            unassigned = add('independent', 'team_member')
            outsider = add('outside', 'team_member', other)
            db.execute("INSERT INTO role_permissions(role,label,permissions) VALUES ('legacy','Legacy','[]')")
            legacy = add('legacy-user','legacy',team)
            analyst = add('observer', 'data_agent', team)
            db.execute("""UPDATE sms_api_configs SET country='',name='Mexico',domain='test.invalid',
                       spid='test',api_pwd='test',is_active=1 WHERE lower(country)='mx'""")
            db.execute("""INSERT INTO sms_api_configs(name,country,domain,spid,api_pwd,is_active)
                       VALUES ('Alternative','co','test.invalid','test','test',TRUE)""")
            channel = db.execute("SELECT id FROM sms_api_configs WHERE name='Alternative'").fetchone()['id']
            db.execute("INSERT INTO voice_configs(name,country) VALUES ('Argentina','ar') ON CONFLICT(country) DO NOTHING")
            db.execute("""UPDATE voice_configs SET api_domain='test.invalid',voice_appid='test',
                       provider='infin8linx',voice_accesskey='test',is_active=1 WHERE country='ar'""")
            db.execute("INSERT INTO extensions(country,extnumber) VALUES ('ar','990099')")
            ext = db.execute("SELECT id FROM extensions WHERE extnumber='990099'").fetchone()['id']
            db.execute("""INSERT INTO sms_records(created_by,phone,content,status,billed_segments,created_at)
                          VALUES (?,'+521234567890','original','sent',2,'2026-09-20 04:00:00')""", (user,))
            db.commit()
            before = a.get_sms_unit_price_for(user,db)

        def login(name):
            c = a.app.test_client()
            res = c.post('/api/auth/login',json=dict(username=name,password='sample123'))
            self.assertEqual(res.status_code,200,res.json)
            return c

        root = a.app.test_client()
        with root.session_transaction() as sess:
            sess.update(user_id=root_id,session_token='root')
        leader, member, observer = map(login, ('leader','member','observer'))

        def path(uid):
            return f'/api/users/{uid}/policy'

        def change(actor, uid, expected=200, **changes):
            prev = actor.get(path(uid)).json['previous']
            r = actor.put(path(uid), json=dict(previous=prev, changes=changes))
            self.assertEqual(r.status_code, expected, r.json)

        self.assertEqual(login('other').get(path(user)).status_code,403)
        self.assertEqual(member.get(path(user)).status_code,403)
        self.assertEqual(leader.put(path(team),json={}).status_code,403)
        change(leader,user,403,sms_country='co',channel_id=channel)
        change(root,team,400,cross=True)
        change(root,team,voice_countries=['ar','mx'],sms_countries=['mx','co'],sms_cap=2,mail_cap=5)
        change(leader,user,409,voice_country='ar',extension=ext,sms_country='mx',channel_id=channel)
        previous_routes = member.get('/api/auth/me').json['user']
        change(leader,user,voice_country='ar',extension=ext,sms_country='co',channel_id=channel,mail_limit=3)
        change(leader,peer,409,voice_country='ar',extension=ext)
        with a.app.app_context():
            db = a.get_db()
            self.assertEqual(a.get_team_sms_config(user)['id'],channel)
            self.assertIsNone(a.get_team_sms_config(peer))
            self.assertEqual(a.get_sms_unit_price_for(user,db),before)
            self.assertEqual(db.execute('SELECT country FROM users WHERE id=?',(user,)).fetchone()['country'],'mx')
            self.assertEqual(db.execute('SELECT billed_segments FROM sms_records WHERE created_by=?',(user,)).fetchone()['billed_segments'],2)
        quota = member.get('/api/my/send-quota').json
        self.assertEqual((quota['sms']['limit'],quota['email']['limit']),(2,3))
        external = login('outside')
        self.assertEqual(external.get('/api/auth/me').json['user']['team_country_code'], '')
        self.assertEqual(member.get('/api/auth/me').json['user']['team_country_code'], '+57')
        self.assertEqual(external.post('/api/contacts',json=dict(name='Arg',phone='1100000000')).json['phone'],
                         '+521100000000')
        self.assertEqual(member.post('/api/contacts',json=dict(name='Own',phone='3111111111')).json['phone'],
                         '+573111111111')
        with a.app.app_context():
            db = a.get_db()
            for number in ('+573111111111','+523111111111','+541100000000'):
                db.execute("INSERT INTO contacts(name,phone,created_by) VALUES ('Foreign',?,?)",(number,outsider))
            db.commit()
        change(root,team,work_watch=True)
        self.assertEqual(member.post('/api/work/shift',json={'phase':'working'}).status_code,200)
        def activity():
            with a.app.app_context():
                return a.get_db().execute('SELECT kind FROM work_watch WHERE uid=?',(user,)).fetchone()['kind']
        payload = dict(phones=['3111111111'],content='{nombre} {telefono}')
        for kind, path_name in [('sms','sms/send'), ('voice','voice/call')]:
            stale = dict(payload,expected_country=previous_routes[kind+'_country'])
            self.assertEqual(member.post('/api/'+path_name,json=stale).status_code,409)
        self.assertEqual(member.get('/api/my/send-quota').json['sms']['used'],0)
        self.assertEqual(activity(),'working')
        with patch.object(a,'sms_api_send_single',return_value=dict(code=0,data={'msgid':'fake'})) as submit:
            sent = member.post('/api/sms/send',json=payload)
            self.assertEqual(sent.status_code,200,sent.json)
            self.assertEqual(submit.call_args.args[2]['id'],channel)
            self.assertEqual(submit.call_args.args[0],'+573111111111')
            self.assertEqual(submit.call_args.args[1],'Own +573111111111')
        self.assertEqual(activity(),'sms')
        with patch.object(a,'voice_place_call',return_value=dict(status='completed',duration=1,price=0,
                          call_sid='fake',error_msg='',extnumber='990099')) as call:
            placed = member.post('/api/voice/call',json={'phones':['1100000000'],'script':'{telefono}|{nombre}'})
            self.assertEqual(placed.status_code,200,placed.json)
            self.assertEqual(call.call_args.args[0],'+541100000000')
            self.assertEqual(call.call_args.kwargs['config']['country'],'ar')
            self.assertEqual(call.call_args.kwargs['forced_ext'],'990099')
        with a.app.app_context():
            row = a.get_db().execute("SELECT script,country FROM voice_records WHERE created_by=?", (user,)).fetchone()
            self.assertEqual((row['script'], row['country']), ('+541100000000|', 'ar'))
        self.assertEqual(activity(),'dial')
        change(root,team,work_watch=False)
        # The first CO send predates enabling caps and must still count.
        for actor in (root,leader):
            self.assertEqual(actor.post('/api/config/daily-limit',json={'limit':1}).status_code,410)
            change(actor,user,400,sms_limit=1)
        cfg='/api/config/team-api-config'
        self.assertEqual(root.put(cfg,json=dict(team_admin_id=team,daily_sms_limit=1,daily_email_limit=1)).status_code,410)
        self.assertEqual(root.put(cfg,json=dict(team_admin_id=team,daily_email_limit=25)).status_code,200)
        self.assertEqual(leader.get('/api/config/daily-limit?type=email').json['daily_limit'],25)
        self.assertEqual(member.get('/api/my/send-quota').json['sms']['limit'],2)
        with a.app.app_context():
            db = a.get_db()
            db.execute('UPDATE team_config SET daily_sms_limit=1,global_daily_sms_limit=1 WHERE team_admin_id=?',(team,))
            db.execute('UPDATE users SET daily_limit=1 WHERE id=?',(user,))
            db.commit()
        prev = root.get(path(team)).json['previous']
        quota_patch = dict(previous=prev,changes=dict(sms_cap=0,sms_cap_co=500))
        for wrong in (None, True, ['co'], ['co','mx']):
            result = root.put(path(team),json=dict(quota_patch,confirm_unlimited=wrong))
            self.assertEqual(result.status_code,409)
            self.assertEqual(result.json['unlimited'],['mx'])
            self.assertEqual(root.get(path(team)).json['previous'],prev)
        self.assertEqual(root.put(path(team),json=dict(quota_patch,confirm_unlimited=['mx'])).status_code,200)
        self.assertEqual(root.put(path(team),json=dict(quota_patch,confirm_unlimited=['mx'])).status_code,409)
        change(root,team,409,sms_countries=['co','mx','pe'])
        change(root,team,sms_countries=['co','mx'])
        self.assertEqual(member.get('/api/my/send-quota').json['sms']['limit'],500)
        change(root,team,400,sms_cap_mx=-1)
        change(root,team,400,sms_cap_cl=2)
        change(leader,user,400,sms_cap_mx=99)
        change(root,team,sms_cap=0,sms_cap_co=2,sms_cap_mx=1)
        def quota_sms():
            return member.get('/api/my/send-quota').json['sms']
        self.assertEqual(quota_sms()['country_used'],1)
        with a.app.app_context():
            mx = a.get_db().execute("SELECT id FROM sms_api_configs WHERE name='Mexico'").fetchone()['id']
        change(leader,peer,channel_id=mx)
        with a.app.app_context():
            self.assertEqual(a.get_team_sms_config(peer)['id'],mx)
            db = a.get_db()
            db.execute("INSERT INTO sms_records(created_by,phone,content,status,api_config_id) "
                       "VALUES (?, '+521234567891', 'legacy', 'sent', ?)", (peer,mx))
            db.commit()
        self.assertEqual(login('peer').get('/api/my/send-quota').json['sms']['remaining'],0)
        attempt = dict(phones=['+573111111112'],content='sample',client_ref='quota_retry')
        with patch.object(a,'sms_api_send_single',return_value=dict(code=8,msg='refused')) as submit:
            batch = dict(phones=['3111111112','3111111113'],content='batch')
            self.assertEqual(member.post('/api/sms/send',json=batch).status_code,429)
            self.assertEqual(member.post('/api/sms/send',json=attempt).status_code,200)
            self.assertEqual(member.post('/api/sms/send',json=attempt).status_code,429)
            self.assertEqual(submit.call_count,1)
            change(leader,user,sms_country='mx',channel_id=mx)
            self.assertEqual(quota_sms()['remaining'],1)
            # A Colombian retry cannot consume the Mexican quota after reassignment.
            self.assertEqual(member.post('/api/sms/send',json=attempt).status_code,400)
            self.assertEqual(submit.call_count,1)
            self.assertEqual(quota_sms()['remaining'],1)
            submit.return_value = dict(code=0,data={'msgid':'mx_ok'})
            domestic = dict(attempt, phones=['+525511111112'], client_ref='mx_task')
            self.assertEqual(member.post('/api/sms/send',json=domestic).status_code,200)
            self.assertEqual(quota_sms()['country_used'],1)
            self.assertEqual(member.post('/api/sms/send',json=payload).status_code,429)
            self.assertEqual(submit.call_count,2)
        change(leader,user,sms_country='co',channel_id=channel)
        self.assertEqual(quota_sms()['country_used'],2)
        self.assertEqual(quota_sms()['total_used'],3)
        with a.app.app_context():
            db = a.get_db()
            self.assertEqual(before, 0.04)
            self.assertEqual(a.sms_segments_for_scope('created_by=?', [user], db=db), 5)
            # Two CO submissions at .08, one MX at .04 and two legacy segments at .04.
            self.assertEqual(a.sms_cost_for_scope('created_by=?', [user], db=db), 0.28)
            self.assertEqual(a.sms_cost_for_scope("created_by=? AND request_id IN ('quota_retry','mx_task')", [user], db=db), 0.12)
            self.assertEqual(db.execute("SELECT team_creator_id FROM users WHERE id=?", (user,)).fetchone()['team_creator_id'], team)
        if a.get_db_type() == 'postgres':
            import io
            from contextlib import redirect_stdout
            with a.app.app_context(), redirect_stdout(io.StringIO()) as output:
                with self.assertRaisesRegex(RuntimeError,'mail pause'):
                    a.audit_member_routes()
                a.get_db().execute('INSERT INTO email_config(is_active) VALUES(FALSE)')
                a.get_db().commit()
                self.assertEqual(a.audit_member_routes(),0,output.getvalue())
                self.assertIn(f'quota team/member {team} {user} co total used 3 country used 2 remaining 0',output.getvalue())
                self.assertIn(f'without team [{unassigned}] policy mismatches []',output.getvalue())
                self.assertIn('ar configured matched members 1',output.getvalue())
        ops = '/api/admin/operations'
        for view in ('audit','staff','channels'):
            for client in (member,leader,observer):
                self.assertEqual(client.get(ops,query_string={'view':view}).status_code,403)
        staff = root.get(ops+'?view=staff')
        self.assertIn('no-store',staff.headers['Cache-Control'])
        self.assertNotIn(b'api_pwd',staff.data)
        profile = next(r for r in staff.json['rows'] if r['id']==user)
        self.assertEqual((profile['team'],profile['sms_country'],profile['voice_country'],
                          profile['country_cap'],profile['channel']), ('leader','co','ar',2,'Alternative'))
        audit = root.get(ops+'?view=audit&q=member').json
        self.assertTrue(any(r['actor']=='leader' and r['subject']=='member' for r in audit['rows']))
        self.assertEqual(root.get(ops+'?view=audit&q=absent').json['rows'],[])
        self.assertEqual(root.get(ops+'?view=audit&date_from=2026-02-30').status_code,400)
        monitor = root.get(ops+'?view=channels').json['rows']
        self.assertTrue(any(r['channel']=='SMS' and r['country']=='co' and r['failed']==1 for r in monitor))
        settlement = root.get('/api/admin/settlement').json
        team_path = '/api/team/settlement'
        for actor in (leader, member, observer, root):
            self.assertEqual(actor.get(team_path).status_code,403)
            self.assertEqual(actor.get(team_path+'/export-check').status_code,403)
        change(root,team,settlement=True)
        scoped = leader.get(team_path).json
        self.assertEqual(scoped['scope'],'team')
        self.assertNotIn('pool',scoped)
        self.assertNotIn('review',scoped)
        self.assertFalse({other,outsider,unassigned} & {r['user_id'] for r in scoped['accounts']})
        expected = next(t for t in settlement['teams'] if t['team_id']==team)
        for field in ('sms_cost','voice_cost','mail_cost','legacy_cost','total_cost'):
            self.assertEqual(scoped['summary'][field],expected[field])
        self.assertEqual(login('other').get(team_path).status_code,403)
        change(root,team,settlement=False)
        self.assertEqual(leader.get(team_path).status_code,403)
        for field in ('sms_cost','voice_cost','mail_cost','legacy_cost','total_cost'):
            self.assertAlmostEqual(sum(r[field] for r in settlement['countries']),settlement['summary'][field])
        self.assertEqual(next(r for r in settlement['countries'] if r['country']=='MX')['sms_cost'],
                         settlement['summary']['sms_cost'])
        change(root,team,sms_cap=3,sms_cap_co=5)
        self.assertEqual(quota_sms()['remaining'],0)
        self.assertEqual(member.post('/api/sms/send',json=payload).status_code,429)
        change(root,team,sms_countries=['mx'],voice_countries=['mx'])
        self.assertEqual(member.post('/api/sms/send',json=payload).status_code,403)
        self.assertEqual(member.post('/api/voice/call',json=payload).status_code,403)
        change(leader,user,mail=False)
        self.assertIn('email',member.get('/api/auth/me').json['user']['blocked_pages'])
        self.assertEqual(member.post('/api/email/send',json={}).status_code,403)
        route = '/api/access/'+str(analyst)
        rights = [['read_voice',str(user)],['read_export',str(user)],['read_audio',str(user)]]
        self.assertEqual(leader.put(route,json=dict(team=team,previous=[],rights=rights)).status_code,200)
        report = '/api/agent/report'
        query = dict(kind='read_voice',member=user,export=1)
        self.assertEqual(observer.get(report,query_string=query).mimetype,'text/csv')
        self.assertEqual(observer.get(report,query_string=dict(query,member=peer)).status_code,403)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE voice_records SET record_file='sample' WHERE created_by=?", (user,))
            rid = db.execute('SELECT id FROM voice_records WHERE created_by=?',(user,)).fetchone()['id']
            db.commit()
        audio = dict(member=user, kind='read_voice', record=rid)
        with patch.object(a,'infin8linx_get_record_url',return_value=('https://test.invalid',None)):
            self.assertEqual(observer.get(report,query_string=audio).status_code,200)
            self.assertEqual(observer.get(report,query_string=dict(audio,member=peer)).status_code,403)
        change(leader,user,voice=False,extension=0)
        self.assertIsNone(leader.get(path(user)).json['previous']['config'].get('extension'))
        with a.app.app_context():
            self.assertIsNone(a.get_db().execute('SELECT assigned_to FROM extensions WHERE id=?',(ext,)).fetchone()['assigned_to'])
        # Provision from the member's own pool, ignoring submitted edits to the account country.
        with a.app.app_context():
            db = a.get_db()
            db.execute("INSERT INTO extensions(country,extnumber) VALUES ('mx','771177')")
            db.commit()
        edit = '/api/users/' + str(peer)
        self.assertEqual(leader.put(edit,json=dict(assign_extension=True,country='ar')).status_code,200)
        with a.app.app_context():
            db = a.get_db()
            self.assertEqual(db.execute('SELECT extnumber FROM users WHERE id=?',(peer,)).fetchone()['extnumber'],'771177')
        self.assertEqual(leader.post('/api/users',json=dict(username='wrong',role='legacy')).status_code,403)
        self.assertEqual(leader.post('/api/users',json=dict(username='no-pool',country='mx',assign_extension=True)).status_code,409)
        change(root,team,voice_countries=['ar'],sms_countries=['co'])
        self.assertTrue(leader.get('/api/users').json['actions']['auto_voice'])
        for client in (leader,login('legacy-user')):
            for url in ('/api/voice/call','/api/sms/send'):
                self.assertEqual(client.post(url,json={}).status_code,403)
        self.assertEqual(leader.post('/api/users/bulk',json=dict(users=[{'username':'blocked'}],assign_extensions=True)).status_code,403)
        change(root,team,voice_countries=['mx'],sms_countries=['mx'])
        reset = '/api/users/bulk-password'
        self.assertEqual(leader.post(reset,json=dict(ids=[peer,analyst],preview=True)).status_code,200)
        for denied in (unassigned, outsider):
            self.assertEqual(leader.post(reset,json=dict(ids=[peer,denied],preview=True)).status_code,403)
        token = leader.post(reset,json=dict(ids=[peer],preview=True)).json['confirmation']
        result = leader.post(reset,json=dict(ids=[peer],confirmation=token)).json
        self.assertEqual([r['id'] for r in result['updated']],[peer])
        self.assertEqual(result['error_count'],0)
        for name in ('independent','outside'):
            login(name)
        pending = leader.post(reset,json=dict(ids=[peer],preview=True)).json['confirmation']
        change(root,team,export=False)
        self.assertEqual(leader.post(reset,json=dict(ids=[peer],confirmation=pending)).status_code,403)
        self.assertEqual(leader.post(reset,json=dict(ids=[peer],preview=True)).status_code,403)
        self.assertEqual(leader.post('/api/users/bulk',json=dict(users=[dict(username='nodownload')])).status_code,403)
        supplied = leader.post('/api/users/bulk',json=dict(users=[dict(username='nodownload',password='123456')]))
        self.assertEqual(supplied.json['created_count'],1)
        self.assertNotIn('xlsx',supplied.json)
        self.assertNotIn('password',supplied.json['created'][0])
        change(root,team,manage=False,data=True,export=True)
        self.assertEqual(leader.put(edit,json={'password':'newpassword'}).status_code,403)
        self.assertEqual(leader.put(route,json=dict(team=team,previous=sorted(rights),rights=[])).status_code,200)
        self.assertEqual(observer.get(report,query_string=query).status_code,403)
        self.assertEqual(leader.put(route,json=dict(team=team,previous=[],rights=rights)).status_code,200)
        change(root,team,create=False,create_data=True)
        self.assertEqual(leader.post('/api/users/bulk',json={'role':'data_agent'}).status_code,403)
        change(root,team,create=False,create_data=False,manage=False,sms=False,voice=False,
               mail=False,data=False,export=False,cost=False)
        self.assertEqual(observer.get(report,query_string=query).status_code,403)
        self.assertEqual(leader.put(route,json={}).status_code,403)
        self.assertEqual(leader.post('/api/config/email/senders',json={}).status_code,403)
        self.assertEqual(leader.post('/api/config/email/senders/bulk',json={}).status_code,403)
        self.assertEqual(leader.post('/api/users/bulk-password',json={'ids':[peer]}).status_code,403)
        self.assertEqual(leader.get('/api/users/export').status_code,403)
        self.assertEqual(leader.post('/api/users',json={'role':'data_agent'}).status_code,403)
        self.assertEqual(leader.post('/api/users/bulk',json={}).status_code,403)
        self.assertEqual(leader.put('/api/users/'+str(peer),json={'is_active':0}).status_code,403)
        change(leader,user,403,mail=True)
        change(leader,user,403,sms=True)
        change(leader,user,403,voice=True)
        self.assertEqual(root.put('/api/permissions/'+str(user),json={'permissions':['contacts']}).status_code,200)
        self.assertEqual(member.get('/api/auth/me').json['user']['permissions'],['contacts'])


if __name__ == '__main__':
    unittest.main()
