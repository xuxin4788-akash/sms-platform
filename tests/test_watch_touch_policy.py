"""Force real SQL errors, including an aborted PostgreSQL subtransaction."""
import json
from unittest.mock import patch

import test_access_policy as base
import work_watch


class WatchIsolation(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            def add(name, role, team=None):
                return db.execute("""INSERT INTO users(username,role,team_creator_id,password_hash,country,session_token)
                    VALUES(?,?,?,'x','mx','test') RETURNING id""", (name,role,team)).fetchone()['id']
            team = add('team','team_admin')
            uid = add('employee','team_member',team)
            db.execute("UPDATE users SET extnumber='701' WHERE id=?", (uid,))
            db.execute("INSERT INTO extensions(country,extnumber,assigned_to) VALUES('mx','701',?)", (uid,))
            db.execute("INSERT INTO voice_configs(name,country) VALUES('test','mx') ON CONFLICT(country) DO NOTHING")
            db.execute("""UPDATE voice_configs SET provider='infin8linx',api_domain='test.invalid',
                          voice_appid='test',voice_accesskey='demo',is_active=1 WHERE country='mx'""")
            db.execute('DELETE FROM sms_api_configs')
            channel = db.execute("""INSERT INTO sms_api_configs(country,name,domain,spid,api_pwd,is_active,sms_format)
                VALUES ('mx','Mexico','test.invalid','demo','demo',TRUE,'00') RETURNING id""").fetchone()['id']
            for who, policy in [(team, dict(work_watch=True,voice_countries=['mx'],sms_countries=['mx'],sms_cap_mx=100)),
                                (uid, dict(channel_id=channel,sms_country='mx'))]:
                db.execute('INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)',
                           (who,team,json.dumps(policy)))
            db.commit()
        client = a.app.test_client()
        with client.session_transaction() as sess:
            sess.update(user_id=uid,session_token='test')
        start = 1800000000000
        with patch.object(work_watch,'now_ms',return_value=start) as clock:
            self.assertEqual(client.post('/api/work/shift',json={'phase':'working'}).status_code,200)
            clock.return_value += 5000
            for op, table in [('UPDATE','work_watch'),('INSERT','work_activity_mark')]:
                with a.app.app_context():
                    db = a.get_db()
                    if db.db_type == 'postgres':
                        db.execute("""CREATE OR REPLACE FUNCTION fail_watch() RETURNS trigger LANGUAGE plpgsql AS
                            $$ BEGIN RAISE EXCEPTION 'watch failure'; END $$""")
                        db.execute(f'CREATE TRIGGER fail_watch BEFORE {op} ON {table} FOR EACH ROW EXECUTE FUNCTION fail_watch()')
                    else:
                        db.execute(f"""CREATE TRIGGER fail_watch BEFORE {op} ON {table}
                            BEGIN SELECT RAISE(ABORT,'watch failure'); END""")
                    db.commit()
                with self.assertLogs('watch.core',level='WARNING'):
                    result = client.post('/api/contacts',json={'name':table,'phone':'+52551111222'+str(len(table)%10)})
                    self.assertEqual(result.status_code,201,result.data)
                with a.app.app_context():
                    cid = a.get_db().execute('SELECT id FROM contacts WHERE created_by=? AND name=?',(uid,table)).fetchone()['id']
                with self.assertLogs('watch.core',level='WARNING'):
                    result = client.put(f'/api/contacts/{cid}',json={'follow_up_note':'note'})
                    self.assertEqual(result.status_code,200,result.data)
                call = dict(status='completed',call_sid=table,duration=1,price=0,error_msg='')
                with patch.object(a,'voice_place_call',return_value=call), self.assertLogs('watch.core',level='WARNING'):
                    result = client.post('/api/voice/call',json={'phones':['+525511112222']})
                    self.assertEqual(result.status_code,200,result.data)
                with patch('requests.sessions.Session.request') as http, self.assertLogs('watch.core',level='WARNING'):
                    http.return_value.status_code = 200
                    http.return_value.json.return_value = {'code':0,'msgid':table}
                    response = client.post('/api/sms/send',json=dict(client_ref=table,
                        phones=['+525511112222'],content='Hola'))
                    self.assertEqual(response.status_code,200,response.data)
                    http.assert_called_once()
                with a.app.app_context():
                    db = a.get_db()
                    self.assertTrue(db.execute('SELECT id FROM contacts WHERE created_by=? AND name=? AND follow_up_note=?',(uid,table,'note')).fetchone())
                    self.assertTrue(db.execute('SELECT id FROM voice_records WHERE created_by=? AND call_sid=?',(uid,table)).fetchone())
                    self.assertEqual(db.execute('SELECT last_ms FROM work_watch WHERE uid=?',(uid,)).fetchone()['last_ms'],start)
                    self.assertFalse(db.execute('SELECT uid FROM work_activity_mark WHERE uid=? AND at_ms>?',(uid,start)).fetchone())
                    db.execute('DROP TRIGGER fail_watch'+(' ON '+table if db.db_type=='postgres' else ''))
                    db.commit()
            with a.app.test_request_context():
                from flask import g
                g.user = dict(id=uid,role='team_member',team_creator_id=team)
                g.watch_enabled, g.watch_start = True, start
                db = a.get_db()
                self.assertEqual(db.execute('SELECT COUNT(*) AS n FROM sms_records WHERE created_by=? AND submitted_at IS NOT NULL',(uid,)).fetchone()['n'],2)
                db.rollback()
                work_watch.touch(db,'dial')
                self.assertEqual(db.execute('SELECT last_ms FROM work_watch WHERE uid=?',(uid,)).fetchone()['last_ms'],clock.return_value)
                db.rollback()
                self.assertEqual(db.execute('SELECT last_ms FROM work_watch WHERE uid=?',(uid,)).fetchone()['last_ms'],start)
