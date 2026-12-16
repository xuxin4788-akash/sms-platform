"""No external network. Exercise the real report authorization and archive on both engines."""
from datetime import timedelta
from pathlib import Path
import tempfile
import threading
import time
from unittest.mock import patch

import infinity_archive as archive
import report_refresh as jobs
import test_access_policy as base


class RefreshPolicy(base.PolicyTest):
    def check_policy(self, a):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.object(jobs, 'LOCK', Path(tmp.name)/'refresh.lock'):
            self.shared_job(a)
            self.routes(a)

    def shared_job(self, a):
        entered, release = threading.Event(), threading.Event()
        def slow(api, failed):
            failed.append('co')
            entered.set()
            release.wait(4)
            return 1
        def ask(start=True, country='mx'):
            return jobs.request_update(a, start, country, time.time())[0]
        with patch.object(archive, 'sync', side_effect=slow) as run:
            self.assertEqual(ask(False), 'unavailable')
            self.assertEqual(ask(), 'running')
            self.assertTrue(entered.wait(2))
            try:
                self.assertEqual(ask(), 'running')
                self.assertEqual(jobs.scheduled(a), 0)
            finally:
                release.set()
            for _ in range(200):
                if ask(False) != 'running':
                    break
                time.sleep(.01)
            self.assertEqual(ask(), 'complete')
            self.assertEqual(ask(country='co'), 'partial')
            self.assertEqual(ask(country=None), 'partial')
            self.assertEqual(run.call_count, 1)
            with patch.object(jobs, 'COOLDOWN', 0):
                self.assertEqual(jobs.scheduled(a), 1)
            self.assertEqual(run.call_count, 2)

    def routes(self, a):
        today = (archive.utcnow()-timedelta(hours=4)).date()
        previous = (today-timedelta(days=1)).isoformat()
        lo, hi = a.ve_day_utc_bounds(previous,today.isoformat())
        with a.app.app_context():
            db = a.get_db()
            def add(name, role, team=None):
                return db.execute("""INSERT INTO users(username,password_hash,role,country,
                    team_creator_id,session_token) VALUES (?,'!',?,'mx',?,'test')""",
                    (name,role,team)).lastrowid
            admin = add('administrator','admin')
            team = add('team','team_admin')
            worker = add('worker','team_member',team)
            agent = add('observer','data_agent',team)
            db.execute("INSERT INTO access_grants VALUES (?,?,'read_voice',?)",(agent,team,str(worker)))
            db.execute("INSERT INTO voice_configs(name,country) VALUES('test','mx') ON CONFLICT(country) DO NOTHING")
            db.execute("""UPDATE voice_configs SET provider='infin8linx',api_domain='test.invalid',
                voice_appid='demo',voice_accesskey='demo',is_active=1 WHERE country='mx'""")
            src = archive.source(a.get_voice_config('mx'))
            db.execute("INSERT INTO infinity_progress VALUES (?,'mx',?,?)",(src,lo,hi))
            db.commit()
        def client(uid):
            c = a.app.test_client()
            with c.session_transaction() as sess:
                sess.update(user_id=uid,session_token='test')
            return c
        c, reader = client(admin), client(agent)
        header = {'X-Report-Refresh':'start'}
        overview = '/api/agent/report?kind=overview'
        voice = '/api/agent/voice/cdr?country=mx'
        with patch.object(jobs,'request_update',return_value=('running',None)) as update, \
                patch.object(a,'_infinity_walk_records',side_effect=AssertionError('unexpected provider read')):
            for route in ('cdr','extension-stats','extension-summary','overview'):
                path = overview if route=='overview' else '/api/admin/voice/'+route+'?country=mx'
                old = '&day='+previous if route=='overview' else f'&date_from={previous}&date_to={previous}'
                for url, headers in ((path,{}),(path+old,header),(path+'&export=1',header)):
                    response = c.get(url,headers=headers)
                    self.assertEqual(response.status_code,200)
                    update.assert_not_called()
                for mode in ('start','check'):
                    response = c.get(path,headers={'X-Report-Refresh':mode})
                    self.assertEqual(response.headers.get('X-Report-Sync'),'running',path)
                    update.assert_called_once()
                    self.assertEqual(update.call_args.args[1:3], (mode=='start',None if route=='overview' else 'mx'))
                    update.reset_mock()
            for actor,url in ((client(team),overview),(reader,voice+'&account_id=99999'),
                              (reader,voice+'&export=1'),(reader,overview+'&member=99999')):
                self.assertEqual(actor.get(url,headers=header).status_code,403)
                update.assert_not_called()
            self.assertEqual(reader.get(overview,headers=header).headers.get('X-Report-Sync'),'running')
            self.assertEqual(reader.get(voice,headers=header).headers.get('X-Report-Sync'),'running')
            update.side_effect = OSError('unavailable')
            with self.assertLogs(a.app.logger, level='ERROR'):
                result = c.get(overview,headers=header)
            self.assertEqual(result.headers.get('X-Report-Sync'),'unavailable')
            self.assertEqual([r['id'] for r in result.json['rows']],[worker])

        # Run a real worker with a stubbed GetBill transport, not a stubbed sync.
        # A new VE day with no coverage must still start the job.
        with a.app.app_context():
            db = a.get_db()
            db.execute('UPDATE infinity_progress SET first_start=?,through_utc=? WHERE source=?',(str(today)+' 04:00:00',str(today)+' 04:00:00',src))
            db.commit()
        now = a.datetime.combine(today, a.datetime.min.time())+timedelta(hours=12)
        with patch.object(jobs, 'LOCK', jobs.LOCK.with_name('actual.lock')), \
                patch.object(archive, 'utcnow', return_value=now), \
                patch.object(a,'_infinity_walk_records',return_value=([],'',{'total':0})) as get:
            result = c.get('/api/admin/voice/cdr?country=mx',headers=header)
            self.assertEqual(result.headers.get('X-Report-Sync'),'running')
            for _ in range(300):
                if jobs.request_update(a,False,'mx',time.time())[0] != 'running':
                    break
                time.sleep(.01)
            result = c.get('/api/admin/voice/cdr?country=mx',headers={'X-Report-Refresh':'check'})
            self.assertEqual(result.status_code,200,result.data)
            self.assertEqual(result.headers.get('X-Report-Sync'),'complete')
            self.assertIn('X-Report-Finished',result.headers)
            self.assertEqual(result.json['through_ve'],str(today)+' 07:58:00')
            self.assertEqual(get.call_count,1)
