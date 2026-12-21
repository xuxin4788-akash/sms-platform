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
        if drift=='guard':
            h.snapshot.side_effect=[RuntimeError('mail guard'),b'ok']
        for key in ('config','health','ready','pause','gate','guarded_snapshot'):
            m[key] = Mock(return_value=b'ok')
        if drift=='before':
            m['guarded_snapshot'].return_value=b'changed'
        with patch('signal.signal'),patch('time.time',return_value=123) as now:
            h.start_web.side_effect=lambda image:setattr(now,'return_value',456)
            args=(self.tmp,(),b'ok',b'mx',b'ok')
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
        self.assertEqual(m['gate'].call_args_list,[call(900),call(900),call(600)])
        if drift!='before':
            self.assertEqual(h.observe.call_args.args[-1],'123')

    def test_closed_drift_rolls_back(self):
        self.scenario('before')

    def test_open_drift_only_warns(self):
        self.scenario('after')

    def test_open_guard_still_rolls_back(self):
        self.scenario('guard')
