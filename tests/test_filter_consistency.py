"""Exercise the read-only audit against a disposable PostgreSQL schema."""
import os
import subprocess
import sys
import unittest

import test_access_policy as base


class SnapshotTest(base.PolicyTest):
    @unittest.skip('PostgreSQL snapshot only')
    def test_sqlite(self):
        pass

    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            db.execute('DELETE FROM email_config')
            db.execute("INSERT INTO email_config(provider,is_active) VALUES('ses',FALSE)")
            for name in ('AG-MX', 'right'):
                db.execute("INSERT INTO users(username,role,password_hash) VALUES(?,'team_admin','x')", (name,))
                team = db.execute('SELECT id FROM users WHERE username=?', (name,)).fetchone()['id']
                db.execute("""INSERT INTO users(username,role,password_hash,team_creator_id)
                              VALUES(?,'team_member','x',?)""", (name+'-member', team))
                uid = db.execute('SELECT id FROM users WHERE username=?', (name+'-member',)).fetchone()['id']
                for i in range(26):
                    db.execute("INSERT INTO sms_records(phone,content,created_by,status) VALUES(?,'sample',?,'sent')",
                               (str(i), uid))
                    db.execute("INSERT INTO email_records(recipient_email,status,created_by) VALUES(?,'sent',?)",
                               ('+test'+str(i)+'@example.org', uid))
                    db.execute("INSERT INTO voice_records(phone,script,status,country,price,created_by) VALUES(?,'','completed','mx',0,?)",
                               (str(i), uid))
            db.execute("INSERT INTO voice_configs(name,country) VALUES('demo','mx') ON CONFLICT(country) DO NOTHING")
            db.execute("UPDATE voice_configs SET provider='infin8linx',api_domain='test.invalid',voice_appid='demo',voice_accesskey='demo',is_active=1 WHERE country='mx'")
            src = a.infinity_archive.source(a._real_infin8linx_rows()[0])
            db.execute("INSERT INTO infinity_progress VALUES(?,'mx','2021-12-15 04:00','2021-12-16 04:00')",(src,))
            db.execute("""INSERT INTO infinity_cdr VALUES (?,'test','mx','2021-12-15 04:00','700',1,60,
                       '{}','matched',?,'worker',?,'right')""",(src,uid,team))
            db.execute("""INSERT INTO sms_records(phone,content,created_by,status,created_at)
                SELECT n::text,'message',u.id,'sent','2021-12-15 04:00' FROM generate_series(1,10811) n
                CROSS JOIN users u WHERE u.username='AG-MX-member'""")
            db.commit()

            def run(*args):
                return subprocess.run([sys.executable, '-B', '-', *args], input=open_audit(), capture_output=True,
                                      env=dict(os.environ, DATABASE_URL=a.app.config['DATABASE_URL']))

            result = run()
            self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
            self.assertEqual(result.stdout.count(b'sample rows 26 pages + CSV OK'), 8, result.stdout)
            result = run('--full-day','2021-12-15')
            self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
            self.assertEqual(result.stdout.count(b'10811 pages 55 complete CSV OK'), 2)
            self.assertIn(b'Infinity rows 1 answered 1 seconds 60',result.stdout)
            db.execute("UPDATE email_config SET is_active=TRUE")
            db.commit()
            result = run()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b'mail pause', result.stderr)


def open_audit():
    from pathlib import Path
    return Path('scripts/audit_filter_consistency.py').read_bytes()
