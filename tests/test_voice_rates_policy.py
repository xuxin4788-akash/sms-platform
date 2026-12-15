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
            preview = after['infinity_preview']
            self.assertEqual(preview['total'],dict(preview['pending'],owner_id='total'))
            self.assertEqual(preview['total']['estimate_usd'],'0.647617')
            self.assertEqual(preview['total']['excluded'],2)
            self.assertEqual(preview['total']['rated_seconds'],607)
            self.assertEqual(preview['incomplete'],[])

    def test_team_totals(self):
        def group(owner, seconds):
            return dict(state='matched' if owner else 'unknown',owner_id=owner,
                owner_name='Same name', calls=1,connected=1,seconds=seconds,rated_seconds=seconds,
                inbound_excluded=0,direction_review=0)
        routes = [dict(country='co', status='partial', usd_per_minute='0.01',
                       groups=[group(1,1),group(2,1),group(None,1)]),
                  dict(country='mx',status='covered',usd_per_minute='0.05',groups=[group(1,60)]),
                  dict(country='pe',status='not_synced',usd_per_minute='0.009',groups=[])]
        preview = archive.preview_totals(routes)
        self.assertEqual(preview['total']['estimate_usd'],'0.050500')
        self.assertEqual(preview['pending']['estimate_usd'],'0.000167')
        self.assertEqual(preview['incomplete'],['co','pe'])
        self.assertEqual([r['estimate_usd'] for r in preview['teams']],['0.050167','0.000167'])
        self.assertIsNone(archive.preview_totals(routes[-1:])['total'])

    def test_combined_excludes_local_voice(self):
        preview = dict(total={'estimate_usd':'1.250000'},
                       teams=[{'owner_id':4,'estimate_usd':'1.000000'}],
                       pending={'estimate_usd':'0.250000'})
        result = archive.combined_preview(preview,
            dict(sms_cost=3,mail_cost=2,legacy_cost=1,voice_cost=100),
            [dict(team_id=4,team_username='a',sms_cost=2,mail_cost=1,legacy_cost=1)],
            dict(mail_cost=1),dict(sms_cost=1))
        self.assertEqual(result['total']['combined'],'7.250000')
        self.assertEqual(result['excluded_local_voice'],'100.00')
        self.assertEqual([r['combined'] for r in result['rows']],['5.000000','1.000000','1.250000'])
        self.assertEqual(result['rounding_delta'],'0.000000')
        self.assertIsNone(archive.combined_preview(dict(total=None),{},[],{},{}))
