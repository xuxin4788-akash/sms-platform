"""Disposable PostgreSQL regression for the contact audit."""
import os
from pathlib import Path
import subprocess
import sys
import unittest

import test_access_policy as base


class ContactAudit(base.PolicyTest):
    @unittest.skip('requires PostgreSQL snapshot')
    def test_sqlite(self):
        pass

    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            db.execute('DELETE FROM email_config')
            db.execute("INSERT INTO email_config(provider,is_active) VALUES('ses',false)")
            for name in ('blue','green'):
                db.execute("INSERT INTO users(username,password_hash,role) VALUES(?,'x','team_admin')",(name,))
                team = db.execute('SELECT id FROM users WHERE username=?',(name,)).fetchone()['id']
                db.execute("INSERT INTO contact_groups(name,created_by) VALUES('group',?)",(team,))
                gid = db.execute('SELECT id FROM contact_groups WHERE created_by=?',(team,)).fetchone()['id']
                for suffix in ('1','2'):
                    db.execute("""INSERT INTO users(username,password_hash,role,team_creator_id)
                                  VALUES(?,'x','team_member',?)""",(name+suffix,team))
                    uid = db.execute('SELECT id FROM users WHERE username=?',(name+suffix,)).fetchone()['id']
                    db.execute("""INSERT INTO contacts(name,phone,email,created_by,group_id)
                        SELECT 'test',n::text,'same@example.org',?,? FROM generate_series(1,501) n""",(uid,gid))
                    db.execute("""INSERT INTO email_replies(sender_email,subject,created_by,is_read)
                        SELECT 'same@example.org','test',?,n>26 FROM generate_series(1,51) n""",(uid,))
            db.commit()

            def run():
                return subprocess.run([sys.executable,'-B','-'],capture_output=True,
                    input=Path('scripts/audit_contact_scope.py').read_bytes(),
                    env=dict(os.environ,DATABASE_URL=a.app.config['DATABASE_URL']))
            result = run()
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)
            self.assertEqual(result.stdout.count(b'contacts 501 groups 1 replies 51 unread 26'),2)
            db.execute('UPDATE email_config SET is_active=true')
            db.commit()
            self.assertIn(b'STOP:',run().stderr)
