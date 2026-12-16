"""Exercise the release guard and binding transaction against isolated temporary tables."""
import contextlib
import io
import os
from pathlib import Path
import runpy
import unittest

import psycopg2

deploy = Path(__file__).resolve().parents[1] / 'deploy'
module = runpy.run_path(str(deploy / 'pin-reviewed-sms.py'))
parse, pin = module['parse'], module['pin']
guard = (deploy / 'check-bound-routes.sql').read_text()


class Manifest(unittest.TestCase):
    def test_duplicates_and_changed_members(self):
        group = '2:T:mx:1:10-11'
        with self.assertRaises(ValueError):
            parse([group,'2:T:pe:4:11'])
        digest = module['fingerprint']
        self.assertNotEqual(digest(parse([group])), digest(parse(['2:T:mx:1:10,12'])))


@unittest.skipUnless(os.getenv('TEST_POSTGRES_URL'), 'Needs isolated PostgreSQL')
class Binding(unittest.TestCase):
    def setUp(self):
        self.db = psycopg2.connect(os.environ['TEST_POSTGRES_URL'])
        self.addCleanup(self.db.close)
        self.cur = self.db.cursor()
        self.cur.execute("""
        SET LOCAL search_path=pg_temp;
        CREATE TEMP TABLE users(id int primary key, username text, role text, country text,
            team_creator_id int,is_active bool default true,deleted_at timestamp,extnumber text);
        CREATE TEMP TABLE email_config(is_active bool);
        INSERT INTO email_config VALUES(false);
        CREATE TEMP TABLE extensions(id int,assigned_to int,country text,extnumber text);
        CREATE TEMP TABLE sms_api_configs(id int,name text,country text,domain text default 'test.invalid',
            spid text default 'x',api_pwd text default 'x',is_active bool default true,
            sms_format text default '00',sms_prefix text default '');
        INSERT INTO sms_api_configs(id,name,country) VALUES(1,'Mexico',''),(4,'Peru','PE');
        CREATE TEMP TABLE business_access(uid int primary key,team_id int,settings text,voice_country text);
        CREATE TEMP TABLE access_history(actor_id int,subject_id int,team_id int,previous text,current_grants text);
        INSERT INTO users(id,username,role,country,team_creator_id)
            VALUES(2,'T','team_admin','mx',NULL),(10,'A','team_member','pe',2),(11,'B','team_member','mx',2);
        INSERT INTO business_access VALUES
            (2,2,'{"sms_countries":["mx","pe"],"sms_cap_mx":500,"sms_cap_pe":100,"sms_cap":550}',NULL),
            (11,2,'{"agent_country":"pe","voice":false,"mail_limit":8}','ar');
        """)
        self.people = parse(['2:T:mx:1:10','2:T:pe:4:11'])

    def run_pin(self, verify=False):
        with contextlib.redirect_stdout(io.StringIO()) as log:
            result = pin(self.db,self.people,guard,verify)
        return result,log.getvalue()

    def test_preserve_and_repeat(self):
        result,log = self.run_pin()
        self.assertEqual(result,(2,0))
        self.assertIn('team_default count 1 IDs 10',log)
        self.assertIn('agent_country count 1 IDs 11',log)
        self.assertEqual(self.run_pin()[0],(0,0))
        self.assertEqual(self.run_pin(True)[0],(0,0))
        self.cur.execute("SELECT uid,settings::jsonb,voice_country FROM business_access ORDER BY uid")
        self.assertEqual(self.cur.fetchall(),[
            (2,dict(sms_countries=['mx','pe'],sms_cap_mx=500,sms_cap_pe=100,sms_cap=550),None),
            (10,dict(channel_id=1,sms_country='mx'),None),
            (11,dict(agent_country='pe',voice=False,mail_limit=8,channel_id=4,sms_country='pe'),'ar')])
        self.cur.execute('SELECT count(*) FROM access_history WHERE actor_id=0')
        self.assertEqual(self.cur.fetchone(),(2,))

    def test_implicit_home_only(self):
        self.cur.execute("""DELETE FROM users WHERE id=11;
            UPDATE business_access SET settings='{"sms_cap_mx":100}' WHERE uid=2""")
        del self.people[11]
        self.assertEqual(self.run_pin()[0],(1,1))
        self.assertEqual(self.run_pin(True)[0],(0,0))

    def test_abort_on_drift(self):
        for sql in [
            "UPDATE email_config SET is_active=true",
            "UPDATE users SET team_creator_id=3 WHERE id=10",
            "UPDATE users SET is_active=false WHERE id=10",
            "UPDATE business_access SET settings='{\"sms\":false}' WHERE uid=11",
            "UPDATE business_access SET settings='{\"sms_country\":\"pe\",\"channel_id\":1}' WHERE uid=11",
            "UPDATE business_access SET settings='{\"sms_countries\":[]}' WHERE uid=2",
            "UPDATE business_access SET settings='{}' WHERE uid=2",
            "INSERT INTO sms_api_configs(id,country) VALUES(7,'mx')",
            "UPDATE sms_api_configs SET api_pwd='' WHERE id=4",
        ]:
            with self.subTest(sql=sql):
                self.cur.execute('SAVEPOINT before_change')
                self.cur.execute(sql)
                with self.assertRaises(ValueError):
                    self.run_pin()
                self.cur.execute('ROLLBACK TO before_change')

    def test_excluded_member_unchanged(self):
        self.cur.execute("""INSERT INTO users(id,role,team_creator_id) VALUES(12,'team_member',2);
            INSERT INTO business_access VALUES(12,2,'{"sms":false}',NULL)""")
        self.assertIn('personal SMS disabled count 1 IDs [12]',self.run_pin()[1])
        self.cur.execute("SELECT settings::jsonb FROM business_access WHERE uid=12")
        self.assertEqual(self.cur.fetchone(),({'sms':False},))

    def test_extra_employee_stops_before_writing(self):
        self.cur.execute("INSERT INTO users(id,role,team_creator_id) VALUES(12,'team_member',2)")
        self.cur.execute('SAVEPOINT before_pin')
        with self.assertRaisesRegex(ValueError,r'SMS IDs=\[12\]'):
            self.run_pin()
        self.cur.execute('SELECT count(*) FROM access_history')
        self.assertEqual(self.cur.fetchone(),(0,))
        self.cur.execute('ROLLBACK TO before_pin')
        self.cur.execute('SELECT count(*) FROM access_history')
        self.assertEqual(self.cur.fetchone(),(0,))
        self.cur.execute('SELECT count(*) FROM business_access WHERE uid=10')
        self.assertEqual(self.cur.fetchone(),(0,))
