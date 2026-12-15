"""Preview only. Use disposable schemas and never contact the provider."""
from datetime import datetime, timedelta
from unittest.mock import patch
import test_access_policy as base
import infinity_archive as archive


class VoiceRateTest(base.PolicyTest):
    def check_policy(self, a):
        start = datetime(2026,12,15,4)
        end = start + timedelta(days=1)
        client = a.app.test_client()
        url = '/api/admin/settlement?date_from=2026-12-15&date_to=2026-12-15'
        with a.app.app_context(), patch.object(a, '_voice_server_tz_hours', return_value=8):
            db = a.get_db()
            db.execute("UPDATE users SET session_token='test' WHERE role='admin'")
            uid = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            db.commit()
            with client.session_transaction() as session:
                session.update(user_id=uid,session_token='test')
            before = client.get(url).json
            for cc in ('mx','ar','co','pe'):
                db.execute("""INSERT INTO voice_configs(name,country,provider,api_domain,
                    voice_appid,voice_accesskey,is_active) VALUES ('test',?,'infin8linx',
                    'test.invalid','demo','demo',TRUE) ON CONFLICT(country) DO UPDATE SET
                    provider=excluded.provider, api_domain=excluded.api_domain,
                    voice_appid=excluded.voice_appid, voice_accesskey=excluded.voice_accesskey,
                    is_active=TRUE""",(cc,))
                db.commit()
                cfg = a.get_voice_config(cc)
                rows = []
                for i,(seconds,answered,direction) in enumerate([
                    (1,True,2),(60,True,'2'),(61,True,'1'),(1,True,None),
                    (0,True,'2'),(120,False,'2')]):
                    rows.append(dict(uuid=str(i+1),extnumber='700',direction=direction,
                        starttime='2026-12-15 12:00:00',billsec=seconds,
                        answertime='2026-12-15 12:00:01' if answered else ''))
                archive.store(a,db,cfg,rows,start,end)
            saved = db.execute('SELECT * FROM infinity_cdr ORDER BY source,call_key').fetchall()
            after = client.get(url).json
            self.assertEqual([dict(r) for r in saved],[dict(r) for r in
                db.execute('SELECT * FROM infinity_cdr ORDER BY source,call_key').fetchall()])
            for key in ('summary','teams','accounts','countries','review'):
                self.assertEqual(before[key],after[key])
            charges = {r['country']:r for r in after['infinity_basis']}
            for cc,seconds,cost in [('ar',123,'0.369000'),('pe',123,'0.018450'),
                                    ('co',61,'0.010167'),('mx',300,'0.250000')]:
                route = charges[cc]
                self.assertEqual(route['status'],'covered')
                self.assertEqual((route['rated_seconds'],route['estimate_usd']),(seconds,cost))
                group, = route['groups']
                self.assertEqual(group['estimate_usd'],cost)
                self.assertEqual(group['zero_seconds'],1)
                self.assertEqual(group['connected_seconds'],123)
                self.assertEqual(group['direction_review'],int(cc=='co'))
                self.assertEqual(group['inbound_excluded'],int(cc=='co'))
