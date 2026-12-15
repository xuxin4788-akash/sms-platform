"""Exercise the report audit on an isolated PostgreSQL schema."""
import os
from pathlib import Path
import subprocess
import sys
import unittest

import test_access_policy as base


class VoiceAudit(base.PolicyTest):
    @unittest.skip('requires PostgreSQL')
    def test_sqlite(self):
        pass

    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            db.execute('DELETE FROM email_config')
            db.execute("INSERT INTO email_config(provider,is_active) VALUES('ses',false)")
            db.execute("INSERT INTO voice_configs(name,country) VALUES('test','mx') ON CONFLICT(country) DO NOTHING")
            db.execute("""UPDATE voice_configs SET provider='infin8linx',api_domain='test.invalid',
                        voice_appid='demo',voice_accesskey='demo',is_active=1 WHERE country='mx'""")
            src = a.infinity_archive.source(a._real_infin8linx_rows()[0])
            db.execute("INSERT INTO infinity_progress VALUES(?,'mx','2021-01-01 04:00','2021-01-02 05:00')",(src,))
            db.execute("""INSERT INTO infinity_cdr
                SELECT ?,n::text,'mx','2021-01-01 04:00'::timestamp+interval '1 second'*n,
                       '700',1,31,'{"extnumber":"700","billsec":31,"answertime":"2021-01-01 12:00:10"}',
                       'matched',1,'worker',2,'team' FROM generate_series(0,2020) n""",(src,))
            db.execute("""INSERT INTO infinity_cdr VALUES
                (?,'unknown','mx','2021-01-02 04:00','700',0,0,'{"extnumber":"700"}','unknown',NULL,NULL,NULL,NULL),
                (?,'end','mx','2021-01-02 05:00','700',0,0,'{}','unknown',NULL,NULL,NULL,NULL)""",(src,src))
            db.commit()

            def run():
                return subprocess.run([sys.executable,'-B','-'],capture_output=True,
                    input=Path('scripts/audit_voice_reports.py').read_bytes(),
                    env=dict(os.environ,DATABASE_URL=a.app.config['DATABASE_URL']))
            result = run()
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)
            self.assertIn(b'calls 2022 answered 2021 missed 1 seconds 62651 matched 2021',result.stdout)
            db.execute("UPDATE infinity_cdr SET seconds=32 WHERE call_key='1'")
            db.commit()
            self.assertIn(b'Mismatch: raw bill',run().stderr)
            db.execute('UPDATE email_config SET is_active=true')
            db.commit()
            self.assertIn(b'Mismatch: read-only or SMTP',run().stderr)
