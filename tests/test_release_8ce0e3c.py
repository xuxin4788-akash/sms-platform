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
SCRIPT = ROOT / 'deploy/release-8ce0e3c.py'
OLD = 'sha256:' + '1' * 64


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
            ['--execute', '--allow-any'],
            ['--execute', '--allow-active'],
        ):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                m.parse_args(args)
        with patch.dict(os.environ, {'TMUX': ''}), self.assertRaisesRegex(RuntimeError, 'tmux'):
            m.execute(m.parse_args(['--execute']), Mock())

    def test_scope(self):
        m = self.m
        self.assertEqual(m.BASE, '13c775931d43301428bfb187548bf001e833c1da')
        self.assertEqual(m.TARGET, '8ce0e3cbc766e119583f50f24b86dfbb8ec11984')
        self.assertEqual(m.PREFIX, 'code-8ce0e3c-')
        self.assertEqual(m.RECEIPT.name, 'code-8ce0e3c.json')
        self.assertEqual(set(m.h.static_files), {
            'static/css/staff.css', 'static/js/core/spreadsheet.js', 'static/js/labels.js',
            'static/js/language.js', 'static/js/staff/application.js', 'static/js/staff/documents.js',
            'static/js/staff/roster.js', 'static/js/staff/workbench.js',
        })
        self.assertIsNone(m.OLD)
        self.assertEqual(len(m.changed_js()),7)
        self.assertIn(b'  staff/portal.py\n', m.manifest())
        with patch.object(m.h, 'git', return_value=m.TARGET.encode()), self.assertRaisesRegex(
            RuntimeError, '实际 HEAD'
        ):
            m.workspace()

    def test_old_image_and_receipt(self):
        m = self.m
        path = self.out / 'code-13c7759.json'

        def write(**changes):
            receipt = dict(target=m.BASE, EVIDENCE_OK=1, image=OLD)
            path.write_text(json.dumps({**receipt, **changes}))
            path.chmod(0o600)

        items = [dict(Image=OLD, State=dict(Running=True)) for _ in range(3)]
        m.h.inspect = Mock(return_value=items)
        for changes in [dict(target=m.TARGET), dict(EVIDENCE_OK=0), dict(EVIDENCE_OK=True), dict(image='latest')]:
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
        self.assertEqual(m.OLD, OLD)
        m.h.inspect.assert_called_with('sms-platform-app','sms-platform-worker','sms-work-watch')
        with patch.dict(items[1]['State'], Running=False), self.assertRaises(RuntimeError):
            m.bind_old()
        changed = 'sha256:'+'2'*64
        write(image=changed)
        for item in items:
            item['Image'] = changed
        with self.assertRaisesRegex(RuntimeError,'回滚镜像'):
            m.bind_old()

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
        for name in ['deploy/staff-guard.py','deploy/install-staff.sql','obsolete',*m.h.static_files]:
            path = Path(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('base')
        git('add', '.')
        git('commit', '-qm', 'baseline')
        m.BASE = git('rev-parse','HEAD')
        for name in m.h.static_files:
            Path(name).write_text('updated')
        git('commit', '-qam', 'static')
        clean = m.TARGET = git('rev-parse','HEAD')
        m.validate_scope(b'base')
        for name in ('deploy/install-staff.sql','deploy/new.sql','deploy/test.Dockerfile',
                     'docker-compose.yml','Dockerfile','requirements.txt','ses_feedback.py',
                     '.dockerignore','deploy/staff-guard.py','nginx/extra','static/js/extra.js','obsolete'):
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
        m.OLD = m.t.OLD = OLD
        d = m.t.D = self.out / 'code-8ce0e3c-abcdefgh'
        d.mkdir(mode=0o700)
        m.t.NEW = 'sha256:'+'b'*64
        config = {'.env':b'fixture'}
        m.validate_logs = Mock(return_value=dict(js=36,python_total=212,passwords=4,chromium=18))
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
        write(image='sha256:'+'a'*64)
        m.verify_image.side_effect = RuntimeError('image drift')
        with self.assertRaisesRegex(RuntimeError,'image drift'):
            m.evidence(config,b'mx')
        m.verify_image.side_effect = None
        write(EVIDENCE_OK=True)
        with self.assertRaises(RuntimeError):
            m.evidence(config,b'mx')
        for key in ('base','target','script','rollback','EVIDENCE_OK','tests','directory'):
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

    def test_check_only_binds_running_image_and_revalidates_without_switch(self):
        m = self.m
        receipt = self.out / 'code-13c7759.json'
        m.h.atomic(receipt, json.dumps(dict(target=m.BASE,EVIDENCE_OK=1,image=OLD)).encode())
        m.h.inspect = Mock(return_value=[dict(Image=OLD,State=dict(Running=True)) for _ in range(3)])
        m.workspace, m.t.health, m.evidence = Mock(), Mock(), Mock()
        m.t.config = Mock(return_value={})
        m.mx_digest = Mock(return_value=b'mx')
        m.h.run = m.h.sql = m.h.lock = m.switch = m.prepare = Mock(side_effect=AssertionError('unexpected action'))
        m.execute(m.parse_args(['--check-evidence']), Mock())
        m.t.health.assert_called_once_with(OLD,b'mx')
        m.evidence.assert_called_once_with({},b'mx')

    def test_prepare_never_calls_live_database_or_services(self):
        m = self.m
        m.OLD = m.t.OLD = OLD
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
        self.assertTrue(any('-Bu' in cmd and 'test_password_delivery_policy' in cmd for cmd in calls))
        self.assertTrue(any(m.QA in cmd and 'none' in cmd and 'test_staff_onboarding_browser' in cmd
                            for cmd in calls))
        self.assertEqual(m.RECEIPT.stat().st_mode & 0o777,0o600)
        m.keep_backup.assert_called_once_with(m.t.D)

    def test_failed_isolation_restores_base_before_reopening(self):
        self.rollback_scenario(False)

    def test_failed_observation_restores_base_after_opening(self):
        self.rollback_scenario(True)

    def rollback_scenario(self, after_open):
        m = self.m
        m.OLD = m.t.OLD = OLD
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
            if image==t.NEW and not after_open:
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
        h.nginx = Mock()
        m.panel = Mock(return_value=True)
        t.observe = Mock(side_effect=RuntimeError('observation failure'))
        failure = 'observation failure' if after_open else 'static mismatch'
        with patch.object(m.signal,'signal'),self.assertRaisesRegex(RuntimeError,failure):
            m.switch(self.out,'baseline',{},b'',b'same',Mock())
        self.assertEqual(events,[m.TARGET,t.NEW,('isolated',t.NEW,m.TARGET),*(['public'] if after_open else []),
                                 m.BASE,OLD,('isolated',OLD,m.BASE),'public'])
        h.verify.assert_called_with(m.BASE,'baseline')
        t.health.assert_called_with(OLD,b'')
        self.assertEqual(m.dbcheck.call_count,2 if after_open else 1)
        self.assertNotIn(failure,(self.out/'errors.json').read_text())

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

    def test_execution_policy_is_explicit_and_bounded(self):
        m = self.m
        now = m.datetime(2026, 12, 23, 20, tzinfo=m.timezone.utc)  # 16:00 Caracas
        with patch.object(m.time, 'time', return_value=now.timestamp()) as clock:
            for flags in ([], ['--allow-active-staff']):
                with self.assertRaises(SystemExit):
                    m.execution_policy(m.parse_args(['--execute', *flags]), now)
            m.execution_policy(m.parse_args(['--execute', '--allow-any-time']), now)
            self.assertTrue(m.t.require_quiet)
            args = m.parse_args(['--execute', '--allow-any-time', '--allow-active-staff'])
            m.execution_policy(args, now)
            m.h.print.assert_called_with('豁免固定窗口', True, '豁免员工在线', True)
            self.assertFalse(m.t.require_quiet)
            clock.return_value += 7200 - 300
            with self.assertRaises(RuntimeError):
                m.h.window(300)
            morning = now.replace(hour=5)
            clock.return_value = morning.timestamp()
            m.execution_policy(m.parse_args(['--execute']), morning)
            self.assertTrue(m.t.require_quiet)
            self.assertEqual(m.h.END, morning.replace(hour=11).timestamp())
            clock.return_value = m.h.END - 1500
            with self.assertRaises(RuntimeError):
                m.execution_policy(m.parse_args(['--execute', '--allow-active-staff']), morning)

    def test_double_override_keeps_queues_and_mail(self):
        m = self.m
        args = m.parse_args(['--execute', '--allow-any-time', '--allow-active-staff'])
        m.execution_policy(args, m.datetime.now(m.timezone.utc))
        m.h.snapshot = Mock(return_value=b'paused')
        for counts in (b'9|3|1|0', b'9|3|0|1', b'bad'):
            m.h.sql = Mock(return_value=counts)
            with self.assertRaisesRegex(RuntimeError, '短信队列'):
                m.t.guarded_snapshot()
        m.h.sql.return_value = b'9|3|0|0'
        self.assertEqual(m.t.guarded_snapshot(), b'paused')
        m.h.snapshot.assert_called_once_with(False)
        m.h.snapshot.side_effect = RuntimeError('mail')
        with self.assertRaisesRegex(RuntimeError, 'mail'):
            m.t.guarded_snapshot()
        with patch.dict(os.environ, {'TMUX': ''}), self.assertRaisesRegex(RuntimeError, 'tmux'):
            m.execute(args, Mock())

    def test_double_override_execute_reuses_evidence_without_preparing(self):
        m = self.m
        args = m.parse_args(['--execute', '--allow-any-time', '--allow-active-staff'])
        m.t.D = self.out
        m.h.run = Mock(return_value=b'/dev/pts/9')
        m.h.lock = Mock()
        m.h.verify = Mock(return_value=(0, 0))
        m.t.health = Mock()
        m.t.config = Mock(return_value={})
        m.mx_digest = Mock(return_value=b'mx')
        m.prepare = Mock(side_effect=AssertionError('must not rebuild'))
        for name in ('workspace', 'bind_old', 'evidence', 'gate', 'keep_backup', 'dbcheck', 'switch'):
            setattr(m, name, Mock())
        with patch.dict(os.environ, {'TMUX':'fixture', 'TMUX_PANE':'%9'}), patch.object(
                m.sys, 'stdin', Mock()), patch.object(os, 'ttyname', return_value='/dev/pts/9'):
            m.execute(args, Mock())
        self.assertEqual(m.h.lock.call_count, 2)
        m.evidence.assert_called_once_with({}, b'mx')
        m.keep_backup.assert_called_once()
        m.h.verify.assert_called_once_with(m.BASE)
        m.dbcheck.assert_called_once()
        self.assertEqual(m.gate.call_count, 2)
        m.switch.assert_called_once()
        m.prepare.assert_not_called()

    def test_cli_failed_zero_only_with_successful_fixture(self):
        m = self.m
        case = '(test_cli_policy.Maintenance.test_mail_maintenance_no_delivery) ... ok'
        log = '\n'.join([case, 'HEALTHY 0', 'FAILED 0',
                '(test_payroll_policy.FixedBonus.test_country_locked_commissions_and_legacy_reads) ... ok',
                "a ... skipped 'PostgreSQL snapshot only'", "b ... skipped 'requires PostgreSQL'",
                "c ... skipped 'checkout test requires git'", 'Ran 212 tests in 154.139s', '', 'OK (skipped=3)'])
        self.assertEqual(len(m.validate_python(log)), 3)
        m.validate_python(log.replace('FAILED 0\n', ''))
        for bad in ('FAILED', 'FAILED 1', 'FAILED 00', 'FAILED 0 extra', 'FAILED (errors=1)',
                    'FAILED 0\nFAILED 0', 'FAILED 0\nFAILED (failures=1)', 'ERROR: test_x',
                    'FAIL: test_x', 'test_x (x.test_x) ... ERROR'):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                m.validate_python(log.replace('FAILED 0', bad))
        for key in (case, 'requires PostgreSQL', '212', 'OK (skipped=3)'):
            with self.assertRaises(RuntimeError):
                m.validate_python(log.replace(key, 'unexpected'))

    def test_recovery_args(self):
        m = self.m
        for args in ([], ['../' + m.RECOVERY], [m.PREFIX + 'abcdefgh'], [m.RECOVERY, '--execute'],
                     [m.RECOVERY, '--prepare'], [m.RECOVERY, '--allow-active-staff'],
                     [m.RECOVERY, '--allow-any-time']):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                m.parse_args(['--recover-evidence', *args])

    def test_build_log_binds_id_and_tag(self):
        m = self.m
        image = 'sha256:' + 'a'*64
        m.h.run = Mock(return_value=image.encode())
        tag = 'sms-local:' + m.RECOVERY
        log = f'#7 writing image {image} done\n#7 naming to docker.io/library/{tag} done\n'
        self.assertEqual(m.recovered_image(log, tag), image)
        self.assertEqual(m.recovered_image(log.replace('writing image', 'exporting config'), tag), image)
        self.assertEqual(m.recovered_image('Successfully built aaaaaaaaaaaa\nSuccessfully tagged '+tag, tag), image)
        multi = '#7 exporting config sha256:'+'b'*64+' done\n'+log.replace('writing image','exporting manifest list')
        self.assertEqual(m.recovered_image(multi, tag), image)
        for bad in ('', log+log, multi.replace('#7 naming', '#8 naming'), log.replace(tag, 'wrong'), log.replace(image, 'sha256:'+'b'*64)):
            with self.assertRaises(RuntimeError):
                m.recovered_image(bad, tag)

    def recovery_fixture(self):
        m = self.m
        os.chdir(self.out)
        m.OLD = m.t.OLD = OLD
        m.MX_SOURCE = self.out/'mx'
        for p in (m.MX_SOURCE, Path('.env'), Path('docker-compose.override.yml'),
                  Path('ses_feedback.py'), self.out/'code-13c7759.json'):
            m.h.atomic(p,b'config')
        daily = self.out/'daily'
        daily.mkdir()
        dump = daily/'test.dump'
        m.h.atomic(dump,b'dump')
        m.h.atomic(daily/'test.dump.sha256',m.h.run('sha256sum',dump))
        m.h.lock, m.h.idle, m.t.deployment_locks = Mock(), Mock(), Mock()
        m.h.system = Mock(return_value=b'success')
        d = m.t.D = self.out/m.RECOVERY
        d.mkdir(mode=0o700)
        m.keep_backup(d)
        (d/'src').mkdir(mode=0o700)
        (d/'src/app.py').write_bytes(b'app')
        m.target_files = Mock(side_effect=lambda: {'app.py': m.h.sha(b'app')})
        for name, value in {'build.log':'build', 'manifest.sha256':'manifest',
                            'syntax.log':'\n'.join(m.changed_js()), **m.RUN_SUMMARIES}.items():
            with (d/name).open('x') as f:
                os.fchmod(f.fileno(),0o600)
                f.write(value+'\n')
        m.recovered_image = Mock(return_value='sha256:'+'a'*64)
        m.validate_logs = Mock(return_value={'python_total':212})
        m.verify_image = Mock()
        m.workspace, m.bind_old, m.t.health = Mock(), Mock(), Mock()
        m.t.config = Mock(return_value={})
        m.mx_digest = Mock(return_value=b'mx')
        m.switch = m.prepare = m.h.sql = Mock(side_effect=AssertionError('live action'))
        return d

    def test_recover_without_rebuild_or_live_sql(self):
        m = self.m
        d = self.recovery_fixture()
        args = m.parse_args(['--recover-evidence', d.name])
        m.execute(args, Mock())
        m.t.deployment_locks.assert_called_once()
        self.assertEqual(m.verify_image.call_count, 2)
        self.assertEqual(m.validate_logs.call_count, 2)
        m.evidence({}, b'mx')
        before = m.RECEIPT.read_bytes()
        with self.assertRaises(RuntimeError):
            m.execute(args, Mock())
        self.assertEqual(before, m.RECEIPT.read_bytes())

    def test_recovery_rejects_drift(self):
        m = self.m
        d = self.recovery_fixture()
        for fn in (m.verify_image, m.validate_logs):
            fn.side_effect = RuntimeError('rejected')
            with self.assertRaisesRegex(RuntimeError,'rejected'):
                m.recover({},b'mx')
            fn.side_effect = None
        m.recovered_image.side_effect = ['sha256:'+'a'*64,'sha256:'+'b'*64]
        with self.assertRaisesRegex(RuntimeError,'恢复期间'):
            m.recover({},b'mx')
        m.recovered_image.side_effect = None
        (d/'before.dump').unlink()
        m.h.atomic(d/'before.dump', b'dump')
        with self.assertRaisesRegex(RuntimeError,'备份'):
            m.recover({},b'mx')
        (d/'browser.log').write_text('Ran 18 tests in 111.000s\n')
        with self.assertRaisesRegex(RuntimeError,'批次'):
            m.recover({},b'mx')
        (d/'tests.log').unlink()
        (d/'tests.log').symlink_to(d/'browser.log')
        with self.assertRaisesRegex(RuntimeError,'权限'):
            m.recover({},b'mx')
        self.assertFalse(m.RECEIPT.exists())
