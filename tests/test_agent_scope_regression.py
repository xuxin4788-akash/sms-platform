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
        # Recheck membership on the next request, even if stale grants remain.
        with a.app.app_context():
            db = a.get_db()
            db.execute('UPDATE users SET team_creator_id=? WHERE id=?',(other,allowed[0]))
            db.commit()
        self.assertEqual(c.get(path+f'&account_id={allowed[0]}').status_code,403)
        self.assertEqual(sum(r['total'] for r in c.get(path).json['rows']),101)
