"""Read-only comparison on a disposable PostgreSQL database."""
import os
from pathlib import Path
import subprocess
import sys
import unittest

import test_access_policy as base


class QualityAudit(base.PolicyTest):
    @unittest.skip('requires PostgreSQL')
    def test_sqlite(self):
        pass

    def check_policy(self,a):
        with a.app.app_context():
            db = a.get_db()
            db.execute('DELETE FROM email_config')
            db.execute("INSERT INTO email_config(provider,is_active) VALUES('ses',false)")
            db.execute("INSERT INTO users(username,password_hash,role) VALUES('blue','x','team_admin')")
            db.execute("""INSERT INTO users(username,password_hash,role,team_creator_id)
                SELECT 'alice','x','team_member',id FROM users WHERE username='blue'""")
            u = db.execute("SELECT id,team_creator_id FROM users WHERE username='alice'").fetchone()
            db.execute("INSERT INTO contacts(name,phone,created_by) VALUES('test','123',?)",(u['id'],))
            db.execute("INSERT INTO voice_configs(name,country) VALUES('test','mx') ON CONFLICT(country) DO NOTHING")
            db.execute("""UPDATE voice_configs SET provider='infin8linx',api_domain='test.invalid',
                        voice_appid='demo',voice_accesskey='demo',is_active=1 WHERE country='mx'""")
            src = a.infinity_archive.source(a._real_infin8linx_rows()[0])
            db.execute("INSERT INTO infinity_progress VALUES(?,'mx','2021-01-01 04:00','2021-01-02 04:00')",(src,))
            db.execute("""INSERT INTO infinity_cdr VALUES
                (?,'call','mx','2021-01-01 04:00','700',0,0,'{}','matched',?,'alice',?,'blue')""",
                (src,u['id'],u['team_creator_id']))
            db.commit()

            def run():
                return subprocess.run([sys.executable,'-B','-','--day','2021-01-01'],capture_output=True,
                    input=Path('scripts/audit_work_quality.py').read_bytes(),
                    env=dict(os.environ,DATABASE_URL=a.app.config['DATABASE_URL']))
            result = run()
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)
            self.assertIn(b"legacy idle corrected 1",result.stdout)
            db.execute("""INSERT INTO voice_records(phone,script,status,country,price,created_by,created_at)
                VALUES('123','','completed','mx',0,?,'2021-01-01 04:00')""",(u['id'],))
            db.execute("""INSERT INTO sms_records(phone,content,created_by,status,created_at)
                VALUES('123','test',?,'sent','2021-01-01 04:00')""",(u['id'],))
            db.execute("""INSERT INTO email_records(recipient_email,status,created_by,created_at)
                VALUES('test@example.org','sent',?,'2021-01-02 03:59:59')""",(u['id'],))
            db.commit()
            result = run()
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)
            self.assertIn(b'Activity totals aligned',result.stdout)
            self.assertIn(b'SMS (1, 1) phone (1, 1) mail (1, 1)',result.stdout)
            db.execute("UPDATE email_config SET is_active=true")
            db.commit()
            self.assertIn(b'Mismatch: read-only or SMTP',run().stderr)
