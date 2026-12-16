"""Exercise scoped editing and the opt-in production copy in a disposable schema."""
from io import BytesIO
from pathlib import Path
import test_access_policy as base


class SenderCopy(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            if db.db_type == 'postgres':
                # Emulate an existing installation before the runtime upgrade.
                ddl = (Path(__file__).resolve().parents[1]/'deploy/runtime-grants.sql').read_text()
                with db.conn.cursor() as cur:
                    cur.execute("ALTER TABLE email_app_senders ADD UNIQUE(app_name)")
                    cur.execute(ddl[ddl.index('CREATE UNIQUE INDEX IF NOT EXISTS email_sender_team_app'):])
            for uid, name in [(121,'AK-AGR'),(17,'AK-MX'),(40,'other')]:
                db.execute("""INSERT INTO users(id,username,password_hash,role,session_token)
                    VALUES (?,?,'test','team_admin','test')""",(uid,name))
            db.execute("INSERT INTO email_config(is_active) VALUES (FALSE)")
            db.execute("""INSERT INTO email_app_senders(team_creator_id,app_name,from_email,from_name,is_active)
                VALUES (121,'Demo','ar@example.com','AR',TRUE),
                (121,'Off','off@example.com','Off',FALSE),
                (121,'Keep','keep@example.com','AR',TRUE),
                (17,' KEEP ','mx@example.com','MX',TRUE),
                (NULL,'System','system@example.com','System',TRUE)""")
            db.commit()
            if db.db_type == 'postgres':
                sql = (Path(__file__).resolve().parents[1]/'deploy/copy-ak-senders.sql').read_text()
                with db.conn.cursor() as cur:
                    cur.execute("UPDATE email_config SET is_active=TRUE")
                    db.commit()
                    import psycopg2
                    with self.assertRaises(psycopg2.errors.RaiseException):
                        cur.execute(sql)
                    db.rollback()
                    cur.execute("UPDATE email_config SET is_active=FALSE")
                    db.commit()
                    cur.execute(sql)
                    cur.execute(sql)
            else:
                db.execute("""INSERT INTO email_app_senders(team_creator_id,app_name,from_email,from_name,is_active)
                    SELECT 17,app_name,from_email,from_name,is_active FROM email_app_senders
                    WHERE team_creator_id=121 AND app_name IN ('Demo','Off')""")
            db.commit()
            a.init_db()
            self.assertEqual(a._app_senders_map(17)['keep']['from_name'],'MX')
            self.assertNotIn('off',a._app_senders_map(17))
            self.assertFalse(a.get_email_config_row()['is_active'])

        def client(uid):
            c = a.app.test_client()
            with c.session_transaction() as session:
                session.update(user_id=uid,session_token='test')
            return c
        url = '/api/config/email/senders'
        def senders(c):
            result = c.get(url)
            self.assertEqual(result.status_code,200,result.json)
            return {r['app_name'].strip().lower():r for r in result.json['senders']}
        ar, mx, other = map(client,(121,17,40))
        self.assertEqual(set(senders(other)),{'system'})
        self.assertEqual(set(senders(mx)),{'demo','off','keep','system'})
        old = senders(ar)['demo']
        new = senders(mx)['demo']
        self.assertEqual(new['team_name'],'AK-MX')
        self.assertNotEqual(old['id'],new['id'])
        data = dict(app_name='Demo',from_email='ar@example.com',from_name='MX')
        self.assertEqual(mx.put(url+'/'+str(old['id']),json=data).status_code,403)
        self.assertEqual(mx.delete(url+'/'+str(old['id'])).status_code,403)
        self.assertEqual(mx.post(url,json=data).status_code,409)
        self.assertEqual(mx.put(url+'/'+str(new['id']),json=data).status_code,200)
        self.assertEqual(senders(ar)['demo'],old)
        self.assertEqual(senders(mx)['demo']['from_name'],'MX')
        csv = BytesIO(b'app,email,name\nDemo,mx@example.com,new\n')
        result = mx.post(url+'/bulk',data={'file':(csv,'senders.csv')})
        self.assertEqual(result.status_code,200,result.json)
        self.assertEqual(senders(ar)['demo'],old)
        self.assertEqual(senders(mx)['demo']['from_email'],'mx@example.com')
        self.assertEqual(mx.delete(url+'/'+str(new['id'])).status_code,200)
        self.assertNotIn('demo',senders(mx))
        self.assertEqual(senders(ar)['demo'],old)
