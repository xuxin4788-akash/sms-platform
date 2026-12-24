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
SCRIPT = ROOT / 'deploy/release-2800f8f.py'
OLD = 'sha256:330987250395d77ca761e61220fa4f2da89904c8106abc0d6f46770cfe995f87'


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
            ['--recover-evidence', 'code-6ea75a3-wqkeeg0w'],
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
        self.assertEqual(m.BASE, '6ea75a377de28faf9626b8b0952fe61c7c36347f')
        self.assertEqual(m.PREVIOUS_RELEASE, '83271799ab55d7fabb8024e0275de68d7c81cb16')
        self.assertEqual(m.TARGET, '2800f8f998d07f77566bc083c99de9f146d759b6')
        self.assertEqual(m.PREFIX, 'code-2800f8f-')
        self.assertEqual(m.RECEIPT.name, 'code-2800f8f.json')
        self.assertEqual(set(m.STATIC_PROBES), {
            'static/js/staff/directory.js', 'static/css/staff.css', 'static/js/staff/insights.js', 'static/js/language.js',
            'static/js/staff/roster.js', 'static/js/staff/workbench.js',
        })
        self.assertIsNone(m.OLD)
        self.assertEqual(m.BASE_IMAGE,OLD)
        self.assertEqual(len(m.syntax_files()),5)
        manifest = m.manifest()
        for name in ('staff/attachments.py','tests/test_staff_attachments_policy.py','staff/portal.py','staff/insights.py','staff/reviews.py','tests/test_staff_onboarding_policy.py'):
            self.assertIn(b'  '+name.encode()+b'\n',manifest)
        for name in m.LEAD_FILES:
            self.assertIn(m.h.sha(m.h.ref(m.TARGET,name)).encode()+b'  '+name.encode()+b'\n',manifest)
        for name in m.RETIRED:
            self.assertNotIn(b'  '+name.encode()+b'\n',manifest)
        with patch.object(m.h, 'git', side_effect=[b'main',m.TARGET.encode()]), self.assertRaisesRegex(
            RuntimeError, '实际 HEAD'
        ):
            m.workspace()

    def test_old_image_and_receipt(self):
        m = self.m
        path = self.out / 'code-6ea75a3.json'

        def write(**changes):
            receipt = dict(target=m.BASE, EVIDENCE_OK=1, image=OLD)
            path.write_text(json.dumps(m.sign({**receipt, **changes},path)))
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
        business = ('AGENTS.md','DATA_SPEC.md','auth/routes.py','staff/accounts.py','staff/portal.py',
                    'static/css/staff.css','static/js/language.js','static/js/staff/directory.js',
                    'static/js/staff/roster.js','tests/test_staff_onboarding_policy.py',
                    'tests/test_staff_onboarding_browser.py')
        retired = ('deploy/release-18c3061.py','tests/test_release_18c3061.py')
        os.chdir(repo)

        def git(*args):
            return subprocess.check_output(['git', '-c', 'user.name=Fixture', '-c',
                'user.email=fixture@example.org', *args]).decode().strip()

        git('init', '-q')
        for name in ['deploy/staff-guard.py','deploy/install-staff.sql','obsolete',
                     *business,*retired]:
            path = Path(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('base')
        git('add', '.')
        git('commit', '-qm', 'baseline')
        m.BASE = git('rev-parse','HEAD')
        git('rm','-q',*retired)
        for name in ('deploy/release-6ea75a3.py','tests/test_release_6ea75a3.py'):
            Path(name).write_text('tool')
        git('add','.')
        git('commit','-qm','release tooling')
        m.PREVIOUS_RELEASE = git('rev-parse','HEAD')
        for name in business:
            Path(name).write_text('updated')
        git('commit','-qam','lead dismissal')
        clean = m.TARGET = git('rev-parse','HEAD')
        m.validate_scope(b'base')
        with patch.object(m,'PREVIOUS_RELEASE',m.BASE), self.assertRaises(RuntimeError):
            m.validate_scope(b'base')
        with patch.object(m,'CHANGED_STATIC',m.CHANGED_STATIC[:-1]), self.assertRaisesRegex(RuntimeError,'静态'):
            m.validate_scope(b'base')
        # Identical final tree with an extra parent step must still be rejected.
        git('commit','-qm','unexpected step','--allow-empty')
        with patch.object(m,'TARGET',git('rev-parse','HEAD')), self.assertRaisesRegex(RuntimeError,'提交链'):
            m.validate_scope(b'base')
        git('switch','-q','--detach',clean)
        for name in ('staff/attachments.py','deploy/release-18c3061.py','staff/insights.py',
                     'deploy/release-6ea75a3.py','deploy/install-staff.sql','deploy/new.sql',
                     'staff/unexpected.SQL','deploy/test.Dockerfile',
                     'docker-compose.yml','Dockerfile','requirements.txt','ses_feedback.py',
                     '.dockerignore','deploy/staff-guard.py','nginx/extra','static/js/extra.js','obsolete',*m.CHANGED_STATIC):
            path = Path(name)
            path.parent.mkdir(parents=True,exist_ok=True)
            if name in m.CHANGED_STATIC:
                git('restore','--source='+m.PREVIOUS_RELEASE,'--worktree',name)
            elif name=='obsolete':
                path.unlink()
            else:
                path.write_text('unexpected')
            git('add','.')
            git('commit','--amend','-qm','unexpected')
            m.TARGET = git('rev-parse','HEAD')
            with self.subTest(name=name), self.assertRaises((RuntimeError,subprocess.CalledProcessError)):
                m.validate_scope(b'base')
            git('restore','--source='+clean,'--staged','--worktree','.')
            git('switch','-q','--detach',clean)
        # The end trees match, but a reverted SQL edit must still block release.
        Path('deploy/install-staff.sql').write_text('temporary change')
        git('commit','-qam','touch SQL')
        git('restore','--source='+clean,'--worktree','deploy/install-staff.sql')
        git('commit','-qam','restore SQL')
        m.TARGET = git('rev-parse','HEAD')
        git('diff','--quiet',clean,m.TARGET)
        with self.assertRaisesRegex(RuntimeError,'SQL'):
            m.validate_scope(b'base')


    def test_evidence_rechecks_files_script_image_and_backup(self):
        m = self.m
        m.OLD = m.t.OLD = OLD
        d = m.t.D = self.out / 'code-2800f8f-abcdefgh'
        d.mkdir(mode=0o700)
        m.t.NEW = 'sha256:'+'b'*64
        config = {'.env':b'fixture'}
        m.validate_logs = Mock(return_value=dict(js=39,python_total=216,passwords=4,chromium=18))
        m.verify_image = Mock()
        for name in ['tests.log','browser.log','passwords.log','syntax.log','manifest.sha256','build.log',
                     'before.dump','before.dump.sha256']:
            m.h.atomic(d/name,b'fixture')
        (d/'syntax.log').write_text('\n'.join(m.syntax_files()))
        (d/'before.dump.sha256').write_text(m.h.sha(b'fixture')+'  /daily/fixture.dump\n')
        saved = m.receipt(config,b'mx')

        def write(**changes):
            m.h.atomic(m.RECEIPT,json.dumps(m.sign({**saved,**changes},m.RECEIPT)).encode())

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
        receipt = self.out / 'code-6ea75a3.json'
        m.h.atomic(receipt, json.dumps(m.sign(dict(target=m.BASE,EVIDENCE_OK=1,image=OLD),receipt)).encode())
        m.h.inspect = Mock(return_value=[dict(Image=OLD,State=dict(Running=True)) for _ in range(3)])
        m.workspace, m.t.health, m.evidence = Mock(), Mock(), Mock()
        m.t.config = Mock(return_value={})
        m.mx_digest = Mock(return_value=b'mx')
        m.h.run = m.h.sql = m.h.lock = m.switch = m.prepare = Mock(side_effect=AssertionError('unexpected action'))
        m.dbcheck = Mock()
        m.h.snapshot = Mock()
        m.execute(m.parse_args(['--check-evidence']), Mock())
        m.dbcheck.assert_called_once()
        m.h.snapshot.assert_called_once_with(False)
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
        syntax = next(cmd for cmd in calls if 'syntax' in cmd)
        self.assertEqual(list(syntax[-5:]),m.syntax_files())
        self.assertTrue(all(c.kwargs=={'offline':True} for c in m.mx_digest.call_args_list))
        self.assertFalse(any(c.args[:2]==('docker','exec') and c.args[2] in h.FOUR
                             for c in h.run.call_args_list))
        build = logged.call_args_list[0].kwargs['input'].decode()
        self.assertEqual(build, f'FROM {m.tags()[1]}\nWORKDIR /app\nRUN rm -f -- {" ".join(m.RETIRED)}\nCOPY . /app/\n')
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
        m.verify_static = Mock()
        h.nginx = Mock()
        m.panel = Mock(return_value=True)
        t.observe = Mock(side_effect=RuntimeError('observation failure'))
        failure = 'observation failure' if after_open else 'static mismatch'
        with patch.object(m.signal,'signal'),self.assertRaisesRegex(RuntimeError,failure):
            m.switch(self.out,'baseline',{},b'',b'same',Mock())
        self.assertEqual(events,[m.TARGET,t.NEW,('isolated',t.NEW,m.TARGET),*(['public'] if after_open else []),
                                 m.BASE,OLD,('isolated',OLD,m.BASE),'public'])
        self.assertEqual([c.args[0] for c in m.verify_static.call_args_list],
                         [m.TARGET,m.BASE] if after_open else [m.BASE])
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
                "c ... skipped 'checkout test requires git'", 'Ran 216 tests in 154.139s', '', 'OK (skipped=3)'])
        self.assertEqual(len(m.validate_python(log)), 3)
        m.validate_python(log.replace('FAILED 0\n', ''))
        for bad in ('FAILED', 'FAILED 1', 'FAILED 00', 'FAILED 0 extra', 'FAILED (errors=1)',
                    'FAILED 0\nFAILED 0', 'FAILED 0\nFAILED (failures=1)', 'ERROR: test_x',
                    'FAIL: test_x', 'test_x (x.test_x) ... ERROR'):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                m.validate_python(log.replace('FAILED 0', bad))
        for key in (case, 'requires PostgreSQL', '216', 'OK (skipped=3)'):
            with self.assertRaises(RuntimeError):
                m.validate_python(log.replace(key, 'unexpected'))

    def test_wrong_image_even_when_all_containers_match_receipt(self):
        m = self.m
        wrong = 'sha256:'+'f'*64
        path = self.out/'code-6ea75a3.json'
        m.h.atomic(path,json.dumps(m.sign(dict(target=m.BASE,EVIDENCE_OK=1,image=wrong),path)).encode())
        m.h.inspect = Mock(return_value=[dict(Image=wrong,State=dict(Running=True)) for _ in range(3)])
        with self.assertRaisesRegex(RuntimeError, '回滚镜像'):
            m.bind_old()
        self.assertIsNone(m.OLD)

    def test_require_main_and_current_batch(self):
        m = self.m
        with patch.object(m.h, 'git', return_value=b'detached'), self.assertRaisesRegex(RuntimeError, 'main'):
            m.workspace()
        m.h.atomic(m.RECEIPT, json.dumps(m.sign(dict(directory='code-6ea75a3-wqkeeg0w',
            image='sha256:'+'a'*64, base=m.BASE, target=m.TARGET, EVIDENCE_OK=1, rollback=OLD),m.RECEIPT)).encode())
        with self.assertRaisesRegex(RuntimeError,'候选清单'):
            m.evidence({}, b'mx')

    def test_base_receipt_signature_and_candidate_tampering(self):
        m = self.m
        base = self.out/'code-6ea75a3.json'
        key = self.out/'.code-6ea75a3.key'
        m.h.atomic(key,b'k'*32)
        original = dict(target=m.BASE,image=OLD,EVIDENCE_OK=1)
        import hmac
        signature = hmac.digest(key.read_bytes(),json.dumps(original,sort_keys=True).encode(),'sha256').hex()
        m.h.atomic(base,json.dumps(dict(original,signature=signature)).encode())
        m.h.inspect = Mock(return_value=[dict(Image=OLD,State=dict(Running=True))]*3)
        m.bind_old()
        m.h.atomic(base,json.dumps(dict(original,signature=signature,script='changed')).encode())
        with self.assertRaisesRegex(RuntimeError,'签名'):
            m.bind_old()
        payload = m.sign(dict(target=m.TARGET),m.RECEIPT)
        m.h.atomic(m.RECEIPT,json.dumps(dict(payload,target=m.BASE)).encode())
        with self.assertRaisesRegex(RuntimeError,'签名'):
            m.evidence({},b'mx')

    def test_rollback_checks_only_baseline_static_assets(self):
        m = self.m
        m.h.https = Mock(side_effect=lambda path:m.h.ref(m.BASE,path[1:]))
        m.verify_static(m.BASE)
        self.assertEqual(m.h.https.call_count,6)
        m.h.https.assert_any_call('/static/js/staff/insights.js')
        m.h.https = Mock(side_effect=lambda path:m.h.ref(m.TARGET,path[1:]))
        m.verify_static(m.TARGET)
        self.assertEqual(m.h.https.call_count,6)
        for name in m.CHANGED_STATIC:
            m.h.https.assert_any_call('/'+name)
        for name in m.CHANGED_STATIC:
            with self.subTest(stale=name), self.assertRaisesRegex(RuntimeError,'静态文件不符'):
                m.h.https = Mock(side_effect=lambda path:m.h.ref(
                    m.BASE if path=='/'+name else m.TARGET,path[1:]))
                m.verify_static(m.TARGET)
        m.h.https = Mock(return_value=b'wrong')
        with self.assertRaises(RuntimeError):
            m.verify_static(m.TARGET)

    def test_readonly_contract_requires_staff_v4_and_append_only(self):
        m = self.m
        output = """只读、PG版本、运行账户匹配、非超级用户 ('on', '160015', True, True)
邮箱全部暂停 True
无效索引数 0
工资逐日明细账 v2 字段、外键、索引与最小权限检查通过
分案与回款 v2 权限、规则冻结及去重索引检查通过
档案 v4 全部字段、权限及索引契约通过
staff_handover_log 缺少字段 [] 缺少权限 [] 额外权限 []
档案字段、表权限和五项索引检查 True
证件密钥格式及分机密钥区分检查 True
ROLLBACK"""
        m.h.run = Mock(return_value=output.encode())
        m.h.sql = Mock(return_value=b't\n')
        m.dbcheck()
        m.h.run.assert_called_once_with('bash','deploy/check-db-modules.sh')
        for marker in ('v4','额外权限 []','邮箱全部暂停 True','工资逐日明细账','分案与回款','ROLLBACK'):
            m.h.run.return_value = output.replace(marker,'invalid').encode()
            with self.subTest(marker=marker),self.assertRaises(RuntimeError):
                m.dbcheck()
