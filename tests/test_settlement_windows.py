"""Cross-month and daily boundaries using isolated PostgreSQL and SQLite fixtures."""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import test_access_policy as base


class SettlementWindows(base.PolicyTest):
    def check_policy(self,a):
        with a.app.app_context():
            db = a.get_db()
            db.execute('DELETE FROM email_config')
            db.execute("INSERT INTO email_config(provider,is_active) VALUES('ses',false)")
            for name in ('leader','other'):
                db.execute("INSERT INTO users(username,password_hash,role,country) VALUES(?,'x','team_admin','mx')",(name,))
            team = db.execute("SELECT id FROM users WHERE username='leader'").fetchone()['id']
            db.execute("INSERT INTO users(username,password_hash,role,team_creator_id) VALUES('u','x','team_member',?)",(team,))
            uid = db.execute("SELECT id FROM users WHERE username='u'").fetchone()['id']
            settings = dict(settlement=True,sms_cap=5,sms_cap_mx=2,sms_cap_pe=3,sms_cap_ar=4,sms_cap_co=1)
            db.execute('INSERT INTO business_access(uid,team_id,settings) VALUES(?,?,?)',(team,team,json.dumps(settings)))
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES(?,?,'{}')",(uid,team))
            db.execute("""INSERT INTO sms_billing_prices(country,unit_price) VALUES('MX',0.004)
                ON CONFLICT(country) DO UPDATE SET unit_price=excluded.unit_price""")
            now = a.datetime.utcnow()-a.timedelta(hours=4)
            boundary = now.replace(day=1,hour=4,minute=0,second=0,microsecond=0)
            before = boundary-a.timedelta(microseconds=1)
            db.execute("INSERT INTO voice_configs(name,country) VALUES('test','mx') ON CONFLICT(country) DO NOTHING")
            db.execute("""UPDATE voice_configs SET provider='infin8linx',api_domain='test.invalid',
                       voice_appid='demo',voice_accesskey='demo',is_active=1 WHERE country='mx'""")
            src = a.infinity_archive.source(a._real_infin8linx_rows()[0])
            db.execute("INSERT INTO infinity_progress VALUES(?,'mx',?,?)",
                       (src,str(before),str(boundary+a.timedelta(days=32))))
            for i,ts in enumerate((before,boundary)):
                db.execute("""INSERT INTO infinity_cdr VALUES
                    (?,?,'mx',?,'700',1,61,'{}','matched',?,'u',?,'leader')""",
                    (src,str(i),a.infinity_archive.stamp(ts),uid,team))
            db.execute('DELETE FROM sms_api_configs')
            for cc in ('mx','pe','ar','co'):
                db.execute("INSERT INTO sms_api_configs(name,country) VALUES (?,?)",(cc,cc))
            channels = {r['country']:r['id'] for r in db.execute('SELECT id,country FROM sms_api_configs').fetchall()}
            for i,cc in enumerate(('mx','mx','pe','ar','co')):
                db.execute("""INSERT INTO sms_records(phone,content,status,created_by,created_at,quota_country,billed_segments)
                              VALUES('123','text','sent',?,?,?,1)""",
                           (uid,str(before if i==0 else boundary),cc))
            db.commit()
            user = dict(id=uid,team_creator_id=team)
            with patch.object(a,'datetime',wraps=a.datetime) as clock:
                clock.utcnow.return_value=boundary
                for cc,cap in [('mx',2),('pe',3),('ar',4),('co',1)]:
                    db.execute('UPDATE business_access SET settings=? WHERE uid=?',(json.dumps({'sms_country':cc,'channel_id':channels[cc]}),uid))
                    q = a.member_sms_quota(db,user)
                    self.assertEqual((q['country_limit'],q['country_used'],q['total_used']),(cap,1,4))
                    self.assertEqual(q['limit']-q['used'],min(1,cap-1))
                clock.utcnow.return_value=before
                self.assertEqual(a.count_today_sms(db,uid),1)
            db.commit()
            if a.get_db_type()=='postgres':
                def audit():
                    return subprocess.run([sys.executable,'-B','-'],capture_output=True,
                        input=Path('scripts/audit_settlement_windows.py').read_bytes(),
                        env=dict(os.environ,DATABASE_URL=a.app.config['DATABASE_URL']))
                result = audit()
                self.assertEqual(result.returncode,0,result.stdout+result.stderr)
                self.assertIn(b'view/export 200 200 OK',result.stdout)
                self.assertIn(b'view/export 403 403 OK',result.stdout)
                self.assertIn(b'SMS/segments 5 5',result.stdout)
                self.assertIn(b'Settlement window checks OK',result.stdout)
                db.execute("UPDATE email_config SET is_active=true")
                db.commit()
                self.assertIn(b'Mismatch: read-only / mail pause',audit().stderr)
