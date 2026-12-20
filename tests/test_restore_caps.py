import os
import unittest
from unittest.mock import patch
from pathlib import Path
import test_access_policy as base


@unittest.skipUnless(os.getenv('TEST_POSTGRES_URL'), 'requires disposable PostgreSQL')
class RestoreCaps(unittest.TestCase):
    def test_atomic_and_repeatable(self):
        import psycopg2
        sql = (Path(__file__).resolve().parents[1]/'deploy/restore-team-caps.sql').read_text()
        db = psycopg2.connect(os.environ['TEST_POSTGRES_URL'])
        self.addCleanup(db.close)
        with db.cursor() as c:
            c.execute("""
                SET LOCAL search_path=pg_temp;
                CREATE TEMP TABLE users(id int,username text,country text,role text DEFAULT 'team_admin',
                    is_active boolean DEFAULT true, deleted_at timestamp);
                CREATE TEMP TABLE email_config(is_active boolean);
                CREATE TEMP TABLE business_access(uid int PRIMARY KEY,team_id int,settings text);
                CREATE TEMP TABLE access_history(actor_id int,subject_id int,team_id int,previous text,current_grants text);
                INSERT INTO users(id,username,country) VALUES (121,'AK-AGR','ar'),(165,'PACHUCA-MX','mx');
                INSERT INTO email_config VALUES(true);
                INSERT INTO business_access VALUES (2,2,'{"sms_cap_mx":500}'),
                    (17,17,'{"sms_cap_pe":100,"sms_cap_mx":200}'),(165,165,'{"mail_cap":6}');
            """)
            def blocked():
                c.execute('SAVEPOINT probe')
                with self.assertRaises(psycopg2.errors.RaiseException):
                    c.execute(sql)
                c.execute('ROLLBACK TO probe')
                c.execute('SELECT count(*) FROM business_access WHERE uid=121')
                self.assertEqual(c.fetchone()[0],0)
            blocked()
            c.execute('UPDATE email_config SET is_active=false')
            c.execute('UPDATE business_access SET settings=%s WHERE uid=165',('{"sms_cap_mx":50}',))
            blocked()
            c.execute('UPDATE business_access SET settings=%s WHERE uid=165',('{"mail_cap":6}',))
            c.execute(sql)
            c.execute(sql)
            c.execute('SELECT uid,settings::jsonb FROM business_access')
            self.assertEqual(dict(c.fetchall()), {121:dict(sms_cap_ar=30),165:dict(mail_cap=6,sms_cap_mx=100),
                2:dict(sms_cap_mx=500),17:dict(sms_cap_pe=100,sms_cap_mx=200)})
            c.execute('SELECT count(*) FROM access_history')
            self.assertEqual(c.fetchone()[0],2)


class RestoredQuota(base.PolicyTest):
    @unittest.skip('PostgreSQL release SQL only')
    def test_sqlite(self):
        pass

    def check_policy(self, a):
        import psycopg2
        sql = Path('deploy/restore-team-caps.sql').read_text()
        teams = [(121,'AK-AGR','ar',30),(165,'PACHUCA-MX','mx',100)]
        db = psycopg2.connect(a.app.config['DATABASE_URL'])
        self.addCleanup(db.close)
        with db, db.cursor() as cur:
            cur.execute("DELETE FROM email_config")
            cur.execute("INSERT INTO email_config(provider,is_active) VALUES('ses',false)")
            for team,name,cc,cap in teams:
                cur.execute("INSERT INTO users(id,username,country,role,password_hash) VALUES(%s,%s,%s,'team_admin','x')",
                            (team,name,cc))
                # Quotas follow the employee's bound channel, not the team's country.
                cur.execute("""INSERT INTO sms_api_configs(country,name,domain,spid,api_pwd,is_active)
                               VALUES (%s,%s,'test.invalid','test','test',true) RETURNING id""",(cc.upper(),name))
                channel = cur.fetchone()[0]
                cur.execute("""INSERT INTO business_access(uid,team_id,settings)
                               VALUES (%s,%s,json_build_object('sms_countries',json_build_array(%s))::text)""",
                            (team,team,cc))
                for uid,n in [(team+1000,cap-1),(team+2000,308),(team+3000,cap)]:
                    cur.execute("INSERT INTO users(id,username,role,team_creator_id,password_hash) VALUES(%s,%s,'team_member',%s,'x')",
                                (uid,str(uid),team))
                    cur.execute("""INSERT INTO business_access(uid,team_id,settings)
                                   VALUES (%s,%s,json_build_object('channel_id',%s)::text)""",(uid,team,channel))
                    cur.execute("""INSERT INTO sms_records(created_by,phone,content,status,quota_country)
                        SELECT %s,'123','test','sent',%s FROM generate_series(1,%s)""",(uid,cc,n))
            cur.execute(sql)
        with a.app.app_context():
            for team,name,cc,cap in teams:
                for uid,n in [(team+1000,cap-1),(team+2000,308),(team+3000,cap)]:
                    q = a.member_sms_quota(a.get_db(),dict(id=uid,team_creator_id=team))
                    self.assertEqual((q['country'],q['limit'],q['used']),(cc,cap,n))
        with db, db.cursor() as cur:
            cur.execute("UPDATE users SET session_token='quota' WHERE role='team_member'")
        with patch.object(a, 'sms_api_send_single') as provider:
            for team,name,cc,cap in teams:
                for uid,n in [(team+1000,cap-1),(team+2000,308),(team+3000,cap)]:
                    with self.subTest(team=name,used=n):
                        client = a.app.test_client()
                        with client.session_transaction() as session:
                            session.update(user_id=uid,session_token='quota')
                        pair = ['+5491112345678','+5491112345679'] if cc == 'ar' else ['5551112222','5551112223']
                        phones = pair if n < cap else pair[:1]
                        reply = client.post('/api/sms/send',json=dict(phones=phones,content='quota test'))
                        self.assertEqual(reply.status_code,429,reply.json)
                        q = client.get('/api/my/send-quota').json['sms']
                        self.assertEqual((q['used'],q['limit'],q['remaining']),(n,cap,max(0,cap-n)))
            provider.assert_not_called()
