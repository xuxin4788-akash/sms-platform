"""Offline checks only. No Docker, systemd, database or production checkout required."""
import contextlib
import io
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock, call, patch

DEPLOY = Path(__file__).resolve().parents[1] / 'deploy'
CASES = ('test_staff_onboarding_policy.TenantIsolation',
         'test_staff_attachments_policy.AttachmentPolicy',
         'test_watch_accuracy.WatchAccuracyTest')


class TenantCutover(unittest.TestCase):
    def setUp(self):
        self.m = runpy.run_path(str(DEPLOY/'release-tenant-2a64854.py'))['cli'].__globals__
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.m.update(ROOT=self.tmp, D=self.tmp)
        self.enterContext(patch('subprocess.check_output', return_value=(DEPLOY/'release-staff-1b.py').read_bytes()))
        self.m['load']()
        self.h = self.m['h']
        self.h.print = Mock()
        self.h.run = Mock(side_effect=AssertionError('unexpected external command'))

    def evidence_fixture(self):
        lines = ['# pass 20', '# fail 0', '# skipped 0']
        for mod in CASES:
            for db in ('postgres','sqlite'):
                lines.append(f'test_{db} ({mod}.test_{db}) ... ok')
        for i,why in enumerate(('PostgreSQL snapshot only','requires PostgreSQL','checkout test requires git')):
            lines.append(f'test_skip{i} (other.C.test_skip{i}) ... skipped {why!r}')
        lines += ['------','Ran 172 tests in 110.846s','','OK (skipped=3)','','']
        (self.tmp/'browser.log').write_text('Ran 13 tests in 82.969s\nOK\n\n ')
        (self.tmp/'src').mkdir()
        (self.tmp/'src/ses_feedback.py').write_bytes(b'fixture')
        self.m['SES'] = self.h.sha(b'fixture')
        self.h.git = Mock(return_value=b'')
        self.h.run = Mock(side_effect=[self.m['NEW'].encode(), self.m['OLD'].encode(), b''])
        self.enterContext(contextlib.chdir(self.tmp))
        Path('ses_feedback.py').write_bytes(b'fixture')
        return '\n'.join(lines)

    def test_warning_and_inline_evidence(self):
        logs = self.evidence_fixture().replace(' ... ok',' ... /test.py:17: DeprecationWarning: utcnow\n  code()\nok',3)
        (self.tmp/'tests.log').write_text(logs)
        self.m['evidence']()
        self.assertIn('--read-only',self.h.run.call_args.args)
        self.assertIn('--network',self.h.run.call_args.args)

    def test_reject_bad_blocks_and_unknown_skip(self):
        logs = self.evidence_fixture()
        for bad in ('FAIL','ERROR','skipped','------\nok','test_next (C.test_next) ... ok'):
            with self.subTest(bad=bad):
                (self.tmp/'tests.log').write_text(logs.replace(' ... ok',' ... warning\n'+bad+'\nok',1))
                self.assertRaises(RuntimeError,self.m['evidence'])
        (self.tmp/'tests.log').write_text(logs.replace('requires PostgreSQL','driver missing'))
        self.assertRaises(RuntimeError,self.m['evidence'])
        self.h.run.assert_not_called()

    def test_read_only_outside_window(self):
        m,h = self.m,self.h
        m['load'] = Mock()
        m['main'] = Mock(side_effect=AssertionError)
        m['config'] = Mock()
        m['evidence'] = Mock(side_effect=h.window)
        h.sql = h.system = h.lock = Mock(side_effect=AssertionError)
        with patch('os.geteuid',return_value=0), patch('os.chdir'), patch('time.time',return_value=123):
            m['cli'](['--check-evidence'])
        for key in ('load','config','evidence'):
            m[key].assert_called_once_with()
        m['main'].assert_not_called()
        self.assertEqual((h.START,h.END),(0,7323))

    def test_invalid_flags(self):
        with contextlib.redirect_stderr(io.StringIO()):
            for args in ([],['--release','--check-evidence'],['--release','--allow-any'],
                         *(['--check-evidence',flag] for flag in self.m['WAIVERS'])):
                self.assertRaises(SystemExit,self.m['parse_args'],args)

    def test_default_and_dynamic_window(self):
        m,h = self.m,self.h
        # Stop at the mocked main boundary, never start a release.
        m['load'] = Mock()
        m['main'] = Mock()
        with patch('os.geteuid',return_value=0), patch('os.chdir'), patch('os.umask'), \
             patch('time.time',return_value=123), patch('signal.signal'), patch('threading.Thread'):
            m['cli'](['--release'])
            h.print.assert_any_call('无豁免，全量门禁生效')
            self.assertRaises(RuntimeError,h.window)
            m['cli'](['--release','--allow-any-time'])
            self.assertEqual((h.START,h.END),(0,7323))
            self.assertEqual(m['waivers'],{'--allow-any-time'})
            h.window(1500)
            m['cli'](['--release',*m['WAIVERS']])
            self.assertEqual(m['waivers'],set(m['WAIVERS']))

    def gate(self, flags=(), counts=b'0|0|0|0', people=b'0', profiles=b'0'):
        self.m['waivers'] = frozenset(flags)
        h = self.h
        h.window = h.idle = h.clean = h.git = Mock()
        h.sql = Mock(side_effect=[b'0\n',people,profiles,b'2\n',counts])
        h.system = Mock(return_value=b'success')
        h.snapshot = Mock(return_value=b'safe')
        return self.m['gate']()

    def test_waivers_are_independent(self):
        active = ['--allow-active-staff']
        existing = ['--allow-existing-staff']
        self.gate()
        self.h.snapshot.assert_called_once_with()
        for flags in ([],existing,['--allow-any-time']):
            self.assertRaises(RuntimeError,self.gate,flags,b'1|0|0|0')
            self.assertRaises(RuntimeError,self.gate,flags,b'0|1|0|0')
        for flags in ([],active,['--allow-any-time']):
            self.assertRaises(RuntimeError,self.gate,flags,people=b'1')
            self.assertRaises(RuntimeError,self.gate,flags,profiles=b'1')
        self.gate(existing,people=b'1',profiles=b'2')
        self.h.snapshot.assert_called_once_with()
        self.gate(active,b'7|3|0|0')
        self.h.snapshot.assert_called_once_with(False)
        self.h.print.assert_any_call('已手动豁免员工在线拦截')
        self.gate(active+existing,b'7|3|0|0',b'1',b'2')
        self.h.snapshot.assert_called_once_with(False)

    def test_queue_cannot_be_waived(self):
        for counts in (b'0|0|1|0',b'7|3|0|1',b'0|0|0',b''):
            self.assertRaises(RuntimeError,self.gate,self.m['WAIVERS'],counts,b'1',b'1')
            self.h.snapshot.assert_not_called()

    def scenario(self, drift):
        m,h = self.m,self.h
        head = m['B']
        def git(op,*args):
            nonlocal head
            if op in ('merge','reset'):
                head = args[-1]
            if op=='rev-parse':
                return head.encode()
            return b''
        def run(*args,**kw):
            if drift=='logs' and 'stop' in args and h.rollback:
                self.assertTrue((self.tmp/'errors.json').is_file())
            if 'config' in args:
                return json.dumps({'services':dict(nginx={'image':'ng'},app={},db={})}).encode()
            if 'image' in args:
                return b'ng'
            if 'sha256sum' in args:
                return b'mx'
            return b''
        for key in ('verify','window','system','wait_for','permissions','start_web','observe','nginx','dbcheck','mark'):
            setattr(h,key,Mock())
        h.git = Mock(side_effect=git)
        h.inspect = Mock(return_value=[{'Image':'ng'}])
        h.run = Mock(side_effect=run)
        h.snapshot = Mock(return_value=b'changed')
        h.clock = Mock(side_effect=[10,18,100,115])
        if drift=='logs':
            def fail(*args):
                self.assertEqual(h.log_counts(h.APP,b'Traceback')[0],1)
                raise RuntimeError('logs')
            h.observe.side_effect = fail
        if drift=='guard':
            h.snapshot.side_effect=[RuntimeError('mail guard'),b'ok']
        for key in ('config','health','ready','pause','gate','guarded_snapshot'):
            m[key] = Mock(return_value=b'ok')
        if drift=='before':
            m['guarded_snapshot'].return_value=b'changed'
        with patch('signal.signal'),patch('time.time',return_value=123) as now:
            h.start_web.side_effect=lambda image:setattr(now,'return_value',456)
            args=(self.tmp,(),b'ok',b'mx',b'ok',m['WebTiming']())
            if drift=='after':
                m['switch'](*args)
                self.assertEqual(head,m['T'])
                self.assertIn('告警',str(h.print.call_args_list))
                h.snapshot.assert_called_once_with(False)
            else:
                self.assertRaises(RuntimeError,m['switch'],*args)
                self.assertEqual(head,m['B'])
                h.git.assert_has_calls([call('status','--short','--untracked-files=no'),
                                        call('reset','--keep',m['B']),call('rev-parse','HEAD')])
                h.start_web.assert_called_with(m['OLD'])
        self.assertEqual(args[-1].intervals,[8] if drift in ('before','after') else [8,15])
        self.assertEqual(m['gate'].call_args_list,[call(900),call(900),call(600)])
        if drift!='before':
            self.assertEqual(h.observe.call_args.args[-1],'123')

    def test_log_failure_saves_before_recreating_app(self):
        self.scenario('logs')

    def test_closed_drift_rolls_back(self):
        self.scenario('before')

    def test_open_drift_only_warns(self):
        self.scenario('after')

    def test_open_guard_still_rolls_back(self):
        self.scenario('guard')

    def test_count_is_pinned_to_staff_query(self):
        import hashlib
        sql = (DEPLOY.parent/'staff/tenant-cutover-count.sql').read_bytes()
        digest = hashlib.sha1(b'blob %d\0' % len(sql)+sql).hexdigest()
        self.gate()
        self.h.git.assert_any_call('cat-file','blob',digest)
        self.assertEqual(sql.strip(),b'SELECT count(*) FROM public.staff_profiles;')

    def test_disjoint_outages_and_failed_closed_switch(self):
        timer = self.m['WebTiming']()
        self.h.clock = Mock(side_effect=[10,18,100,115])
        timer.stop()
        timer.ready()
        timer.stop()
        timer.ready()
        self.assertEqual(timer.intervals,[8,15])
        self.assertEqual(timer.total(),23)
        timer = self.m['WebTiming']()
        self.h.clock = Mock(side_effect=[0,20,31])
        timer.stop()
        timer.stop()
        self.assertEqual(timer.total(),20)
        timer.ready()
        self.assertEqual(timer.intervals,[31])

    def test_capture_before_rollback(self):
        h = self.h
        original = h.log_counts
        logs = (b'ERROR Exception on /api/contacts [GET]\nTraceback\n'
                b'  File "/app/contacts/routes.py", line 530, in list_contacts\n'
                b'  File "/app/private-name.py", line 8, in secret\n'
                b'psycopg2.errors.QueryCanceled: statement timeout\n'
                b'SELECT secret FROM users; STAFF_DOCUMENT_KEY=hidden 1234567890 test@example.test')
        h.healthy = Mock(return_value=['stable'])
        h.panel = Mock(return_value=True)
        h.mark = Mock()
        h.clock = Mock(side_effect=[0,60])
        h.run = Mock(side_effect=[b'stats',logs,b'',b'',b''])
        with self.assertRaisesRegex(RuntimeError,'日志复核出现异常'):
            self.m['observe'](self.tmp,'123')
        path = self.tmp/'errors.json'
        self.assertEqual(path.stat().st_mode & 0o777,0o600)
        text = path.read_text()
        entry = json.loads(text)['services'][h.APP]
        self.assertEqual(entry['counts'],original(h.APP,logs))
        self.assertEqual(entry['frames'],[['contacts/routes.py',530]])
        self.assertIn('QueryCanceled',entry['tags'])
        self.assertTrue(entry['contacts_get'])
        self.assertNotRegex(text,r'private-name|secret|SELECT|DOCUMENT_KEY|hidden|1234567890|example')
        self.assertIs(h.log_counts,original)

    def test_failed_capture_does_not_mask_failure(self):
        h = self.h
        original = h.log_counts
        h.atomic = Mock(side_effect=OSError('sensitive'))
        def observe(*args):
            self.assertEqual(h.log_counts(h.APP,b'ERROR'),[0,0,0,0,1])
            raise RuntimeError('gate failed')
        h.observe = observe
        with self.assertRaisesRegex(RuntimeError,'gate failed'):
            self.m['observe'](self.tmp,'123')
        h.atomic.assert_called_once()
        self.assertNotIn('sensitive',str(h.print.call_args_list))
        self.assertIs(h.log_counts,original)

    def test_early_health_failure_still_captures_available_logs(self):
        h = self.h
        h.observe = Mock(side_effect=RuntimeError('panel'))
        h.run = Mock(side_effect=[b'ERROR SQLSTATE=57014 private',OSError(),b'',b''])
        with self.assertRaisesRegex(RuntimeError,'panel'):
            self.m['observe'](self.tmp,'123')
        entry = json.loads((self.tmp/'errors.json').read_text())['services'][h.APP]
        self.assertEqual(entry['sqlstates'],['57014'])
        self.assertNotIn('private',str(entry))
        self.assertTrue(h.run.call_args.kwargs['stderr_only'])
