"""Isolated tests for heartbeat write coalescing, signal timing and unread scopes."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_access_policy as base
import work_watch


class CoalescedPresence(base.PolicyTest):
    def check_policy(self,a):
        cache=tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        with a.app.app_context():
            db=a.get_db()
            def create(name,role,team=None):
                return db.execute("""INSERT INTO users(username,role,team_creator_id,password_hash,session_token)
                  VALUES(?,?,?,'x','test') RETURNING id""",(name,role,team)).fetchone()['id']
            team=create('testteam','team_admin')
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",(team,team,'{"work_watch":true}'))
            uid=create('testuser','team_member',team)
            agent=create('testreader','data_agent',team)
            a.access_policy.replace(db,team,agent,team,[[k,str(uid)] for k in a.access_policy.MEMBER_BUNDLE])
            db.commit()
        def client(mid):
            c=a.app.test_client()
            with c.session_transaction() as s:
                s.update(user_id=mid,session_token='test')
            return c
        employee,reader=client(uid),client(agent)
        def shift(phase):
            self.assertEqual(employee.post('/api/work/shift',json=dict(phase=phase)).status_code,200)
        def beat():
            self.assertEqual(employee.post('/api/work/pulse').status_code,200)
            with a.app.app_context():
                return a.get_db().execute('SELECT beat FROM work_presence WHERE uid=?',(uid,)).fetchone()['beat']
        def scan():
            with a.app.app_context():
                work_watch.scan(a.get_db(),a._real_infin8linx_rows,a._parse_cdr_datetime)
        def status():
            return reader.get('/api/agent/report?kind=overview&day=2027-01-15').json['rows'][0]
        start=work_watch.epoch('2027-01-15 16:00:00')
        badge='/api/work/watch?badge=1'
        with patch.dict(os.environ,WATCH_STATE_DIR=cache.name),patch.object(work_watch,'now_ms',return_value=start) as clock:
            shift('working')
            clock.return_value+=15000
            self.assertEqual(beat(),start)
            self.assertEqual(work_watch.latest(uid,team,start),clock.return_value)
            self.assertEqual(work_watch.latest(uid,team+1,start),start)
            clock.return_value+=15000
            self.assertEqual(beat(),clock.return_value)
            clock.return_value+=15000
            self.assertEqual(beat(),start+30000)
            clock.return_value+=59999
            self.assertEqual(status()['presence'],'online')
            clock.return_value+=1
            self.assertEqual(status()['presence'],'stale')
            clock.return_value+=119999
            scan()
            self.assertEqual(reader.get(badge).json,{'unread':0})
            clock.return_value+=1
            scan()
            scan()
            self.assertEqual(reader.get(badge).json,{'unread':1})
            self.assertEqual(status()['offline'],180)
            self.assertEqual(beat(),clock.return_value)
            self.assertEqual(status()['presence'],'online')
            self.assertEqual(status()['drops'],1)
            clock.return_value+=15000
            with patch.object(work_watch.os,'replace',side_effect=OSError('unavailable')):
                self.assertEqual(beat(),clock.return_value)
            shift('lunch')
            clock.return_value+=200000
            scan()
            self.assertEqual(status()['drops'],1)
            with a.app.app_context():
                db=a.get_db()
                for i in range(120):
                    work_watch.emit(db,uid,team,'idle',start+i,clock.return_value,{(team,uid):{agent}})
                db.commit()
            self.assertEqual(reader.get(badge).json,{'unread':100})
            self.assertEqual(reader.get('/api/work/watch').json['unread'],121)
            self.assertEqual(reader.post('/api/work/watch',json={'eid':'all'}).json['changed'],121)
            self.assertEqual(reader.get(badge).json,{'unread':0})


class ScannerAndLogs(unittest.TestCase):
    def test_singleton(self):
        import fcntl
        with tempfile.TemporaryDirectory() as root,patch.dict(os.environ,WATCH_STATE_DIR=root):
            with (Path(root)/'scanner.lock').open('a') as f:
                fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    work_watch.serve(None,None,None,None)

    def test_only_successful_heartbeat_filtered(self):
        from watch_logging import AccessLogger,Logger
        with patch.object(Logger,'access') as log:
            for method,path,code in [('POST','pulse',200),('POST','pulse',401),('POST','pulse',500),
                                     ('POST','shift',200),('GET','watch',200)]:
                AccessLogger.access(object.__new__(AccessLogger),SimpleNamespace(status=str(code)+' Test'),None,
                    {'REQUEST_METHOD':method,'PATH_INFO':'/api/work/'+path},0)
            self.assertEqual(log.call_count,4)

    def test_yield_is_bounded_and_rechecks_pressure(self):
        from contextlib import nullcontext
        from unittest.mock import Mock
        app = SimpleNamespace(app_context=nullcontext)
        db = Mock()
        # Both independent scans must release their transactions even on failure.
        db.execute.return_value.fetchone.side_effect = [
            RuntimeError('defer rechecks'), RuntimeError('defer expiry'),
        ] + [{'due': False}, {'stale': False}, {'expired': False}] * 5
        ticks = []
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ,WATCH_STATE_DIR=root), \
                patch.object(work_watch, 'busy', side_effect=[True,True,True,False]), \
                patch.object(work_watch, 'scan', side_effect=lambda *args: ticks.append(sleep.call_count)), \
                patch.object(Path,'touch') as touch, \
                patch.object(work_watch.time,'sleep',side_effect=[None]*5+[StopIteration]) as sleep:
            with self.assertRaises(StopIteration):
                checks = []
                work_watch.serve(app,lambda:db,None,None,
                                 enforce=lambda connection: checks.append((connection,sleep.call_count)))
            self.assertEqual(checks,[(db,i) for i in range(6)])
            self.assertEqual(db.rollback.call_count, 12)
            # The first expiry probe fails. All five subsequent ticks check both queues.
            tables = ['staff_profiles','staff_requests'] + [
                'staff_profiles','staff_requests','staff_bind_requests'
            ] * 5
            self.assertEqual(db.execute.return_value.fetchone.call_count, len(tables))
            db.commit.assert_not_called()
            reads = [c.args[0] for c in db.execute.call_args_list if c.args[0].startswith('SELECT')]
            self.assertEqual(len(reads), len(tables))
            for table, query in zip(tables, reads):
                self.assertIn(table, query)
            self.assertFalse(any(c.args[0].startswith('UPDATE') for c in db.execute.call_args_list))
            self.assertEqual(ticks,[0,3,5])
            self.assertEqual(touch.call_count,3)
