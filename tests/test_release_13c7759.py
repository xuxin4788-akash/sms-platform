"""No Docker, production filesystem or network access."""

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'deploy/release-13c7759.py'
OLD = 'sha256:9d6ddbd640c042dadb36165056e08853ee362295a6da35c8b83f3320a9234a5f'


class CodeRelease(unittest.TestCase):
    def setUp(self):
        self.m = m = types.ModuleType('manual_release')
        m.__file__ = str(SCRIPT)
        exec(compile(SCRIPT.read_bytes(), str(SCRIPT), 'exec'), vars(m))
        self.out = m.BACKUP = Path(self.enterContext(tempfile.TemporaryDirectory()))
        m.RECEIPT = self.out / m.RECEIPT.name
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(ROOT)
        m.load()
        m.h.print = Mock()

    def test_modes(self):
        m = self.m
        for mode in ('prepare', 'check-evidence', 'execute'):
            self.assertTrue(getattr(m.parse_args(['--' + mode]), mode.replace('-', '_')))
        for args in (
            [],
            ['--prepare', '--execute'],
            ['--release'],
            ['--exec'],
            ['--prepare', '--allow-any-time'],
            ['--prepare', '--allow-active-staff'],
            ['--check-evidence', '--allow-any-time'],
            ['--check-evidence', '--allow-active-staff'],
            ['--execute', '--allow-any-time'],
            ['--execute', '--allow-active-staff'],
        ):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                m.parse_args(args)
        with patch.dict(os.environ, {'TMUX': ''}), self.assertRaisesRegex(RuntimeError, 'tmux'):
            m.execute(m.parse_args(['--execute']), Mock())

    def test_scope(self):
        m = self.m
        self.assertEqual(m.BASE, '276de21e387bf3144a632b6f17a892599bf726e2')
        self.assertEqual(m.TARGET, '13c775931d43301428bfb187548bf001e833c1da')
        self.assertEqual(m.PREFIX, 'code-13c7759-')
        self.assertEqual(m.RECEIPT.name, 'code-13c7759.json')
        self.assertEqual(set(m.changed_js()), {
            'static/js/language.js', 'static/js/staff/roster.js',
        })
        self.assertEqual(m.OLD, OLD)
        self.assertIn(b'  staff/portal.py\n', m.manifest())
        with patch.object(m.h, 'git', return_value=m.TARGET.encode()), self.assertRaisesRegex(
            RuntimeError, '实际 HEAD'
        ):
            m.workspace()

    def test_old_image_and_receipt(self):
        m = self.m
        path = self.out / 'payroll-276de21.json'

        def write(**changes):
            receipt = dict(target=m.BASE, EVIDENCE_OK=1, image=OLD)
            path.write_text(json.dumps({**receipt, **changes}))
            path.chmod(0o600)

        items = [dict(Image=OLD, State=dict(Running=True)) for _ in range(3)]
        m.h.inspect = Mock(return_value=items)
        for changes in [dict(target=m.TARGET), dict(EVIDENCE_OK=0), dict(image='latest')]:
            write(**changes)
            with self.assertRaises(RuntimeError):
                m.bind_old()
        write()
        path.chmod(0o644)
        with self.assertRaises(RuntimeError):
            m.bind_old()
        write()
        for item in items:
            with patch.dict(item, Image='different'), self.assertRaises(RuntimeError):
                m.bind_old()
        m.bind_old()
        self.assertEqual(m.t.OLD, OLD)

    def test_real_diff_rejects_sql_deletion_and_static_drift(self):
        import subprocess
        m = self.m
        repo = self.out / 'repo'
        repo.mkdir()
        os.chdir(repo)

        def git(*args):
            return subprocess.check_output(['git', '-c', 'user.name=Fixture', '-c',
                'user.email=fixture@example.org', *args]).decode().strip()

        git('init', '-q')
        for name in ['deploy/staff-guard.py','deploy/install-staff.sql','obsolete',*m.changed_js()]:
            path = Path(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('base')
        git('add', '.')
        git('commit', '-qm', 'baseline')
        m.BASE = git('rev-parse','HEAD')
        for name in m.changed_js():
            Path(name).write_text('updated')
        git('commit', '-qam', 'static')
        clean = m.TARGET = git('rev-parse','HEAD')
        m.validate_scope(b'base')
        for name in ('deploy/install-staff.sql','deploy/new.sql','deploy/test.Dockerfile',
                     'docker-compose.yml','nginx/extra','static/js/extra.js','obsolete'):
            path = Path(name)
            path.parent.mkdir(parents=True,exist_ok=True)
            if name=='obsolete':
                path.unlink()
            else:
                path.write_text('unexpected')
            git('add','.')
            git('commit','-qm','unexpected')
            m.TARGET = git('rev-parse','HEAD')
            with self.subTest(name=name), self.assertRaises((RuntimeError,subprocess.CalledProcessError)):
                m.validate_scope(b'base')
            git('restore','--source='+clean,'--staged','--worktree','.')

    def test_evidence_rechecks_files_script_image_and_backup(self):
        m = self.m
        d = m.t.D = self.out / (m.PREFIX+'abcdefgh')
        d.mkdir(mode=0o700)
        m.t.NEW = 'sha256:'+'1'*64
        config = {'.env':b'fixture'}
        m.validate_logs = Mock(return_value=dict(js=36,python_total=209,passwords=4,chromium=18))
        m.verify_image = Mock()
        for name in ['tests.log','browser.log','passwords.log','syntax.log','manifest.sha256','build.log',
                     'before.dump','before.dump.sha256']:
            m.h.atomic(d/name,b'fixture')
        (d/'syntax.log').write_text('\n'.join(m.changed_js()))
        (d/'before.dump.sha256').write_text(m.h.sha(b'fixture')+'  /daily/fixture.dump\n')
        saved = m.receipt(config,b'mx')

        def write(**changes):
            m.h.atomic(m.RECEIPT,json.dumps({**saved,**changes}).encode())

        write()
        m.evidence(config,b'mx')
        self.assertEqual(m.verify_image.call_count,2)
        for key in ('target','script','rollback','EVIDENCE_OK','tests','directory'):
            write(**{key:'wrong'})
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                m.evidence(config,b'mx')
        write()
        for name in ('tests.log','browser.log','before.dump','syntax.log'):
            path = d/name
            original = path.read_bytes()
            path.write_bytes(b'changed')
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                m.evidence(config,b'mx')
            path.write_bytes(original)
        m.verify_image.side_effect = RuntimeError('image')
        with self.assertRaisesRegex(RuntimeError,'image'):
            m.evidence(config,b'mx')

    def test_prepare_never_calls_live_database_or_services(self):
        m = self.m
        m.t.deployment_locks = Mock()
        m.workspace = Mock()
        m.bind_old = Mock()
        m.t.config = Mock(return_value={'ses_feedback.py':b'fixture'})
        m.mx_digest = Mock(return_value=b'mx')
        h = m.h
        h.run = Mock(return_value=b'0'*64)
        h.git = Mock(return_value=b'archive')
        h.sql = h.system = Mock(side_effect=AssertionError('live'))
        h.healthy = h.wait_for = Mock()
        h.fds = [os.open(os.devnull,os.O_RDONLY)]
        m.keep_backup = Mock()
        m.verify_image = Mock()
        m.manifest = Mock(return_value=b'manifest')
        m.receipt = Mock(return_value={'EVIDENCE_OK':1})
        def run(*args,**kwargs):
            if args[0]=='tar':
                tests = args[-1]/'tests'
                tests.mkdir()
                (tests/'test_staff_onboarding_browser.py').touch()
            if 'inspect' in args:
                return ('sha256:'+'b'*64).encode()
            return b'0'*64
        h.run.side_effect = run
        with patch.object(m.subprocess,'run') as logged:
            m.execute(m.parse_args(['--prepare']),Mock())
        calls = [c.args[0] for c in logged.call_args_list]
        self.assertTrue(any('--staff' in cmd and m.t.NEW in cmd for cmd in calls))
        self.assertTrue(any('test_password_delivery_policy' in cmd for cmd in calls))
        self.assertTrue(any(m.QA in cmd and 'none' in cmd and 'test_staff_onboarding_browser' in cmd
                            for cmd in calls))
        self.assertEqual(m.RECEIPT.stat().st_mode & 0o777,0o600)
        m.keep_backup.assert_called_once_with(m.t.D)

    def test_failed_isolation_restores_base_before_reopening(self):
        m = self.m
        h,t = m.h,m.t
        t.NEW = 'candidate'
        head = m.BASE
        events = []
        def git(*args):
            nonlocal head
            if args[0] in ('merge','reset'):
                head = args[-1]
                events.append(head)
            return head.encode()
        def run(*args,**kwargs):
            if 'config' in args:
                return b'{"services":{"app":{},"db":{},"nginx":{"image":"ng"}}}'
            if 'inspect' in args:
                return b'ng'
            if list(args)==h.DC+list(h.UP)+['nginx']:
                events.append('public')
            return b''
        def isolated(image,mx,rev):
            events.append(('isolated',image,rev))
            if image==t.NEW:
                raise RuntimeError('static mismatch')
        h.run,h.git = run,git
        h.inspect = Mock(return_value=[{'Image':'ng'}])
        h.system,h.permissions,h.verify,h.snapshot,h.wait_for = (Mock() for _ in range(5))
        h.start_web = events.append
        h.sql = Mock(side_effect=AssertionError('unexpected SQL'))
        t.pause,t.ready,t.health = Mock(),Mock(),Mock()
        t.config = Mock(return_value={})
        t.guarded_snapshot = m.gate = Mock(return_value=b'same')
        m.workspace,m.bind_old,m.dbcheck,m.verify_image = (Mock() for _ in range(4))
        m.isolated = isolated
        with patch.object(m.signal,'signal'),self.assertRaisesRegex(RuntimeError,'static mismatch'):
            m.switch(self.out,'baseline',{},b'',b'same',Mock())
        self.assertEqual(events,[m.TARGET,t.NEW,('isolated',t.NEW,m.TARGET),
                                 m.BASE,OLD,('isolated',OLD,m.BASE),'public'])
        h.verify.assert_called_once_with(m.BASE,'baseline')
        t.health.assert_called_once_with(OLD,b'')
        m.dbcheck.assert_called_once()
        self.assertNotIn('static mismatch',(self.out/'errors.json').read_text())

    def test_backup_lock_hardlinks_and_age(self):
        m = self.m
        daily = self.out/'daily'
        daily.mkdir()
        dump = daily/'fixture.dump'
        marker = daily/'fixture.dump.sha256'
        m.h.atomic(dump,b'backup')
        m.h.atomic(marker,m.h.run('sha256sum',dump))
        m.h.lock = m.h.idle = Mock()
        m.h.system = Mock(return_value=b'success')
        m.keep_backup(self.out)
        m.h.lock.assert_any_call(daily/'backup.lock')
        self.assertTrue(dump.samefile(self.out/'before.dump'))
        self.assertTrue(marker.samefile(self.out/'before.dump.sha256'))
        os.utime(dump,(0,0))
        with self.assertRaisesRegex(RuntimeError,'过期'):
            m.keep_backup(self.out)

    def test_strict_window_reserve(self):
        m = self.m
        m.h.START, m.h.END = 1, 2000
        with patch.object(m.time,'time',return_value=500):
            with self.assertRaisesRegex(RuntimeError,'剩余时间'):
                m.h.window(1500)
        with patch.object(m.time,'time',return_value=499):
            m.h.window(1500)

    def test_password_summary_with_buffered_benchmark(self):
        cases = ''.join(f'test_{engine} (test_password_delivery_policy.{cls}.test_{engine}) ... ok\n'
                        for cls in ('Delivery', 'StaffPasswords') for engine in ('postgres', 'sqlite'))
        timing = '500 reset total 122.010s, lock request through response 0.125s\n'
        summary = 'Ran 4 tests in 285.407s\n\nOK\n'
        for n in range(3):
            self.m.validate_passwords(cases + timing*(2-n) + summary + timing*n)
        for bad in (summary.replace('4 tests','3 tests'), summary.replace('OK','FAILED (errors=1)'),
                    summary.replace('OK','OK (skipped=1)'), summary+summary, summary+'unexpected\n',
                    summary+timing*3, summary+timing+'FAILED\n'):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                self.m.validate_passwords(cases+bad)
        for bad in (cases+cases, cases.split('\n',1)[1], cases.replace(' ... ok',' ... skipped')):
            with self.assertRaises(RuntimeError):
                self.m.validate_passwords(bad+summary)
