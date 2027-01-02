"""Synthetic five-member assignment. Exercise Flask routes without external services."""
from datetime import datetime
from unittest.mock import patch
import json

import test_access_policy as base
import infinity_archive as archive


class FiveMemberScope(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()

            def add(name, role, team=None):
                return db.execute("""INSERT INTO users(username,password_hash,role,country,
                    team_creator_id,session_token) VALUES (?,'!',?,'mx',?,'test')""",
                    (name, role, team)).lastrowid

            team, other = add('groupA','team_admin'), add('groupB','team_admin')
            agent = add('reader','data_agent',team)
            staff = [add('member'+str(i),'team_member',team) for i in range(6)]
            foreign = add('outside','team_member',other)
            allowed = staff[:5]
            db.execute("""INSERT INTO contacts(created_by,name,phone,next_follow_up_at)
                          VALUES (?,'client','123','2030-01-01 00:00:00')""", (allowed[0],))
            caps = ('read_sms','read_sms_detail','read_mail','read_mail_detail',
                    'read_voice','read_audio','read_export')
            for uid in allowed:
                for cap in caps:
                    db.execute('INSERT INTO access_grants VALUES (?,?,?,?)',(agent,team,cap,str(uid)))
            db.execute("INSERT INTO voice_configs(name,country) VALUES('test','mx') ON CONFLICT(country) DO NOTHING")
            db.execute("""UPDATE voice_configs SET provider='infin8linx',api_domain='test.invalid',
                voice_appid='demo',voice_accesskey='demo',is_active=1 WHERE country='mx'""")
            cfg = a.get_voice_config('mx')
            owners = {}
            bills = []
            for i,(uid,n) in enumerate(zip(staff+[foreign], [99,34,64,3,0,374,1])):
                cc_team = other if uid == foreign else team
                owners['mx:'+str(i)] = [uid,'outside' if uid==foreign else 'member'+str(i),
                                         cc_team,'groupB' if uid==foreign else 'groupA']
                for j in range(n):
                    bills.append(dict(uuid=f'{i}-{j}',extnumber=str(i),starttime='2026-12-15 13:00:00',
                                      destnumber='allowed' if uid in allowed else 'excluded'))
                db.execute("""INSERT INTO sms_records(created_by,phone,content,status,created_at)
                    VALUES (?,'123','sample','sent','2026-12-15 05:00:00')""",(uid,))
                db.execute("""INSERT INTO email_records(created_by,recipient_email,subject,body,status,created_at)
                    VALUES (?,'test@example.invalid','test','sample','sent','2026-12-15 05:00:00')""",(uid,))
            bills[0].update(answertime='2026-12-15 13:00:01',billsec=33,recordfilename='sample')
            # Same employee ID under another historical team must not leak into current scope.
            owners['mx:old'] = [allowed[0],'member0',other,'groupB']
            for ext in ('old','unassigned'):
                bills.append(dict(uuid=ext,extnumber=ext,starttime='2026-12-15 13:00:00',destnumber='excluded'))
            db.commit()
            db.execute("INSERT INTO infinity_bindings VALUES (?,?)",('2026-12-15 04:00:00.000000',json.dumps(owners)))
            with patch.object(a,'_voice_server_tz_hours',return_value=8):
                archive.store(a,db,cfg,bills,datetime(2026,12,15,4),datetime(2026,12,15,6))

        c = a.app.test_client()
        with c.session_transaction() as sess:
            sess.update(user_id=agent,session_token='test')
        for path in ('/api/team/settlement','/api/admin/settlement','/api/admin/operations?view=archive'):
            self.assertEqual(c.get(path).status_code,403)
        for kind in ('read_sms','read_mail'):
            path = '/api/agent/report?day=2026-12-15&kind='+kind+'&member='
            result = c.get(path+'all').json
            self.assertEqual({r['id'] for r in result['rows']},set(allowed))
            self.assertEqual(result['total'],5)
            for uid in (staff[-1],foreign):
                for suffix in ('','&export=1'):
                    self.assertEqual(c.get(path+str(uid)+suffix).status_code,403)
        for report in ('cdr','extension-stats','extension-summary'):
            path = '/api/agent/voice/'+report+'?country=mx&date_from=2026-12-15&date_to=2026-12-15'
            result = c.get(path)
            self.assertEqual(result.status_code,200,result.data)
            self.assertEqual(set(result.json['accounts']),set(map(str,allowed)))
            self.assertNotIn(b'excluded',result.data)
            if report == 'cdr':
                self.assertEqual(result.json['total'],200)
                exported = c.get(path+'&export=1')
                self.assertEqual(exported.status_code,200)
                self.assertEqual(exported.data.count(b'allowed'),200)
                self.assertNotIn(b'excluded',exported.data)
            else:
                self.assertEqual(sum(r['total'] for r in result.json['rows']),200)
            for uid in (staff[-1],foreign):
                self.assertEqual(c.get(path+f'&account_id={uid}&export=1').status_code,403)
        overview = '/api/agent/report?kind=overview&day=2026-12-15'
        def signed_in(uid):
            client = a.app.test_client()
            with client.session_transaction() as sess:
                sess.update(user_id=uid, session_token='test')
            return client

        with a.app.app_context():
            db = a.get_db()
            root = add('root-reader','admin')
            db.commit()
        admin, leader = signed_in(root), signed_in(team)
        self.assertEqual(leader.get(overview).status_code,403)
        self.assertEqual(signed_in(staff[0]).get(overview).status_code,403)
        team_url = '/api/role-permissions/team_admin'
        self.assertEqual(admin.put(team_url,json={'menu':['agent-report']}).status_code,200)
        for viewer, ids, calls in [(admin,staff+[foreign],575),(leader,staff,574)]:
            result = viewer.get(overview)
            self.assertEqual(result.status_code,200,result.data)
            self.assertCountEqual([r['id'] for r in result.json['rows']],ids)
            self.assertEqual(sum(r['calls'] for r in result.json['rows']),calls)
            self.assertTrue(all(r['sms']==r['mail']==1 for r in result.json['rows']))
            self.assertNotIn('cost',result.get_data(as_text=True).lower())
            self.assertEqual(viewer.get('/api/agent/report?kind=read_mail&member='+str(staff[0])).status_code,403)
        if a.get_db_type() == 'postgres':
            from scripts.audit_overview_scope import helpers, reconcile
            from contextlib import redirect_stdout
            from io import StringIO
            ref = {r['id']:r for r in admin.get(overview).json['rows']}
            self.assertEqual(ref[staff[0]]['long_calls'],1)
            with a.app.app_context(), redirect_stdout(StringIO()):
                db = a.get_db()
                members = {r['id']:r for r in db.execute(
                    "SELECT id,team_creator_id FROM users WHERE role='team_member'").fetchall()}
                def verify():
                    reconcile(helpers(db.conn),'2026-12-15',members,
                              {team:staff,other:[foreign]},{team:'groupA',other:'groupB'},
                              ref,self.assertTrue)
                verify()
                for key in ('segments','mail_ok','answered','seconds','unique_calls'):
                    ref[staff[0]][key] += 1
                    with self.assertRaisesRegex(AssertionError,'overview vs business records'):
                        verify()
                    ref[staff[0]][key] -= 1
        self.assertEqual(leader.get(overview+'&export=1&member='+str(foreign)).status_code,403)
        self.assertEqual(leader.get(overview+'&member='+str(foreign)).status_code,403)
        self.assertEqual(leader.get(overview+'&export=1').status_code,200)
        self.assertEqual(admin.put(team_url,json={'menu':[]}).status_code,200)
        self.assertEqual(leader.get(overview).status_code,403)
        personal = '/api/permissions/'+str(team)
        self.assertEqual(admin.put(personal,json={'permissions':[]}).status_code,200)
        self.assertEqual(leader.get(overview).status_code,403)
        self.assertEqual(admin.put(personal,json={'permissions':['agent-report']}).status_code,200)
        self.assertEqual(leader.get(overview).status_code,200)
        agent_url = '/api/role-permissions/data_agent'
        self.assertEqual(admin.put(agent_url,json={'menu':[]}).status_code,200)
        self.assertEqual(c.get(overview).status_code,403)
        self.assertEqual(admin.put(agent_url,json={'menu':['agent-report']}).status_code,200)
        response = c.get(overview)
        self.assertEqual(response.status_code,200,response.data)
        self.assertTrue(response.cache_control.no_store)
        rows = response.json['rows']
        self.assertEqual(response.json['windows']['mx'],dict(start='2026-12-15 00:00:00',end='2026-12-15 01:59:59'))
        self.assertEqual([r['id'] for r in rows],allowed)
        self.assertEqual([r['calls'] for r in rows],[99,34,64,3,0])
        self.assertTrue(all(r['sms']==r['mail']==1 for r in rows))
        for field in ('price','cost','usd','fee','excluded','destnumber'):
            self.assertNotIn(field,response.get_data(as_text=True).lower())
        from openpyxl import load_workbook
        import io
        result = c.get(overview+'&export=1&member='+str(allowed[0]))
        sheet = load_workbook(io.BytesIO(result.data)).active
        self.assertEqual(sheet.max_row,2)
        self.assertEqual([r['promises'] for r in rows], [1,0,0,0,0])
        self.assertEqual(sheet.max_column, 35)
        self.assertEqual(sheet['F1'].value, 'Llamadas')
        self.assertEqual(sheet['Y1'].value, 'Promesas')
        self.assertEqual(sheet['Y2'].value, 1)
        self.assertEqual(sheet['AI1'].value, 'Inactividad acumulada')
        self.assertEqual(sheet['AI2'].number_format, '[h]:mm:ss')
        self.assertEqual(sheet['F2'].value,99)
        ordered = c.get(overview+f'&export=1&member={allowed[1]}&member={allowed[0]}&member={allowed[1]}')
        sheet = load_workbook(io.BytesIO(ordered.data)).active
        self.assertEqual([cell.value for cell in sheet['F'][1:]], [34, 99])
        for denied in (staff[-1],foreign):
            self.assertEqual(c.get(overview+f'&export=1&member={denied}').status_code,403)
        self.assertEqual(c.get(overview+'&end=2026-12-14').status_code,400)
        self.assertEqual(c.get(overview.replace('15','14')+'&end=2026-12-15').json['rows'],rows)
        with a.app.app_context():
            db = a.get_db()
            db.execute("DELETE FROM access_grants WHERE subject_id=? AND resource=? AND capability IN ('read_mail','read_export')",
                       (agent,str(allowed[1])))
            db.commit()
        self.assertEqual(c.get(overview+'&export=1').status_code,403)
        limited = c.get(overview).json['rows'][1]
        self.assertNotIn('mail',limited)
        self.assertFalse(limited['export'])
        self.assertEqual(limited['sms'],1)
        # Recheck membership on the next request, even if stale grants remain.
        with a.app.app_context():
            db = a.get_db()
            db.execute('UPDATE users SET team_creator_id=? WHERE id=?',(other,allowed[0]))
            db.commit()
        self.assertEqual(c.get(path+f'&account_id={allowed[0]}').status_code,403)
        self.assertEqual(sum(r['total'] for r in c.get(path).json['rows']),101)
        self.assertEqual(c.get(overview+f'&member={allowed[0]}&export=1').status_code,403)
        self.assertEqual(sum(r['calls'] for r in c.get(overview).json['rows']),101)

        self.assertEqual(leader.get(overview+'&member='+str(allowed[0])).status_code,403)
        transferred = admin.get(overview+'&member='+str(allowed[0])).json['rows'][0]
        self.assertEqual(transferred['team'],'groupB')
        self.assertEqual(transferred['calls'],1)  # Only mx:old belongs to groupB.
        self.assertEqual(transferred['extensions'],'old')
        with a.app.app_context():
            db = a.get_db()
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
                       (team,team,json.dumps({'export':False})))
            db.commit()
        self.assertEqual(leader.get(overview).status_code,200)
        self.assertEqual(leader.get(overview+'&export=1').status_code,403)
