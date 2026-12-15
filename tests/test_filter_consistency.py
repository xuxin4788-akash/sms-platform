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
            for name in ('left', 'right'):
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
            db.commit()

            def run():
                return subprocess.run([sys.executable, '-B', '-'], input=open_audit(), capture_output=True,
                                      env=dict(os.environ, DATABASE_URL=a.app.config['DATABASE_URL']))

            result = run()
            self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
            self.assertEqual(result.stdout.count(b'sample rows 26 pages + CSV OK'), 10)
            db.execute("UPDATE email_config SET is_active=TRUE")
            db.commit()
            result = run()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b'mail pause', result.stderr)


def open_audit():
    from pathlib import Path
    return Path('scripts/audit_filter_consistency.py').read_bytes()
