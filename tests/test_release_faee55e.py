"""No Docker, production filesystem or network access."""

import ast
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
SCRIPT = ROOT / 'deploy/release-faee55e.py'
OLD = 'sha256:5dddec1f3547ad5562bbc72195731492f25184edcbcc05b38b317c3d6c23c35a'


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
        for mode in ('prepare', 'check-evidence', 'switch'):
            self.assertTrue(getattr(m.parse_args(['--' + mode]), mode.replace('-', '_')))
        for args in (
            [],
            ['--prepare', '--switch'],
            ['--release'],
            ['--recover-evidence', 'staff-v5-21837f9-wqkeeg0w'],
            ['--exec'],
            ['--prepare', '--allow-any-time'],
            ['--prepare', '--allow-active-staff'],
            ['--check-evidence', '--allow-any-time'],
            ['--check-evidence', '--allow-active-staff'],
            ['--switch', '--allow-any'],
            ['--switch', '--allow-active'],
        ):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                m.parse_args(args)
        with patch.dict(os.environ, {'TMUX': ''}), self.assertRaisesRegex(RuntimeError, 'tmux'):
            m.execute(m.parse_args(['--switch']), Mock())

    def test_scope(self):
        m = self.m
        self.assertEqual(m.BASE, '21837f9360b40e23cb5688ec56582653c61b2167')
        self.assertEqual(m.STAFF_RELEASE, 'bce13f92dbae076c1c7740dd9cae509dc2d959ee')
        self.assertEqual(m.STAFF_FIX, '7302f2ec62eeec127828f440631ae46e3301f50f')
        self.assertEqual(m.MAPPING, '6829a79f98bc2dd5384b8f609ea7137d7dcb9378')
        self.assertEqual(m.TARGET, 'faee55ef11ddc549b613a0204e3eb5147510dff8')
        self.assertEqual(m.PREFIX, 'code-faee55e-')
        self.assertEqual(m.RECEIPT.name, 'code-faee55e.json')
        self.assertEqual(set(m.CHANGED_STATIC), {
            'static/css/style.css', 'static/js/labels.js', 'static/js/pages/cases.js',
            'static/js/pages/intervals.js', 'static/js/pages/mapping.js',
        })
        self.assertIsNone(m.OLD)
        self.assertEqual(m.BASE_IMAGE, OLD)
        manifest = m.manifest()
        for name in m.syntax_files():
            self.assertIn(m.h.sha(m.h.ref(m.TARGET,name)).encode()+b'  '+name.encode()+b'\n',manifest)
        for name in m.RETIRED:
            self.assertNotIn(b'  '+name.encode()+b'\n',manifest)
        with patch.object(m.h, 'git', side_effect=[b'main',m.TARGET.encode()]), self.assertRaisesRegex(
            RuntimeError, '实际 HEAD'
        ):
            m.workspace()

    def test_engine_checks_match_the_pinned_test_sources(self):
        # Detect stale class names before running the expensive offline suites.
        m = self.m
        tree = ast.parse(SCRIPT.read_text())
        validator = next(n for n in tree.body if getattr(n, 'name', '') == 'validate_logs')
        modules = {n.value for n in ast.walk(validator) if isinstance(n, ast.Constant)
                   and isinstance(n.value, str) and n.value.startswith('test_')
                   and n.value.count('.') == 1}
        self.assertTrue({'test_staff_onboarding_policy.StaffV5Upgrade',
                         'test_staff_attachments_policy.CaptureRetention',
                         'test_cases_import_policy.Cases', 'test_payroll_policy.Payroll'} <= modules)
        sources = {}
        for name in modules:
            module, cls = name.split('.')
            if module not in sources:
                source = m.h.ref(m.TARGET, 'tests/' + module + '.py')
                sources[module] = {n.name for n in ast.parse(source).body if isinstance(n, ast.ClassDef)}
            self.assertIn(cls, sources[module], name)

    def test_old_image_and_receipt(self):
        m = self.m
        path = self.out / 'staff-v5-21837f9.json'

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

    def test_scope_rejects_drift_in_each_commit(self):
        m = self.m
        git = m.h.git
        guard = m.h.ref(m.BASE, 'deploy/staff-guard.py')
        def drift(*args):
            if args[:3] == ('diff','--name-status','--no-renames') and args[-1] == end:
                return git(*args) + extra
            return git(*args)
        for end in (m.STAFF_RELEASE, m.STAFF_FIX, m.MAPPING, m.TARGET):
            for extra in (b'A\tdeploy/new.sql\n', b'D\tnginx/extra\n', b'M\t.dockerignore\n',
                          b'M\tstatic/js/app.js\n', b'M\tDockerfile\n', b'M\tdeploy/staff-guard.py\n'):
                with self.subTest(end=end,extra=extra), patch.object(m.h,'git',side_effect=drift), \
                        self.assertRaisesRegex(RuntimeError,'范围'):
                    m.validate_scope(guard)
        with patch.object(m,'CHANGED_STATIC',m.CHANGED_STATIC[:-1]), self.assertRaisesRegex(RuntimeError,'静态'):
            m.validate_scope(guard)
        def merge(*args):
            return git(*args) + (b' extra-parent' if args[0]=='rev-list' else b'')
        with patch.object(m.h,'git',side_effect=merge), self.assertRaisesRegex(RuntimeError,'提交链'):
            m.validate_scope(guard)

    def test_evidence_rechecks_files_script_image_and_backup(self):
        m = self.m
        m.OLD = m.t.OLD = OLD
        d = m.t.D = self.out / 'code-faee55e-abcdefgh'
        d.mkdir(mode=0o700)
        m.t.NEW = 'sha256:'+'b'*64
        config = {'.env':b'fixture'}
        m.validate_logs = Mock(return_value=dict(js=46,python_total=220,passwords=4,chromium=18))
        m.verify_image = Mock()
        for name in ['tests.log','browser.log','passwords.log','syntax.log','manifest.sha256','build.log',
                     'before.dump','before.dump.sha256']:
            m.h.atomic(d/name,b'fixture')
        (d/'syntax.log').write_text('\n'.join(m.CHANGED_STATIC))
        m.h.atomic(d/'python-syntax.log','\n'.join(m.PYTHON_FILES).encode())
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
        for name in ('tests.log','browser.log','before.dump','syntax.log','python-syntax.log'):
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
        receipt = self.out / 'staff-v5-21837f9.json'
        m.h.atomic(receipt, json.dumps(m.sign(dict(target=m.BASE,EVIDENCE_OK=1,image=OLD),receipt)).encode())
        m.h.inspect = Mock(return_value=[dict(Image=OLD,State=dict(Running=True)) for _ in range(3)])
        m.workspace, m.t.health, m.evidence = Mock(), Mock(), Mock()
        m.t.config = Mock(return_value={})
        m.mx_digest = Mock(return_value=b'mx')
        m.h.run = m.h.sql = m.h.lock = m.switch = m.prepare = Mock(side_effect=AssertionError('unexpected action'))
        m.dbcheck = Mock()
        m.h.snapshot = Mock()
        m.verify_https = Mock()
        m.execute(m.parse_args(['--check-evidence']), Mock())
        m.verify_https.assert_called_once_with(m.BASE)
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
        self.assertEqual(tuple(syntax[-5:]),m.CHANGED_STATIC)
        python = next(cmd for cmd in calls if '-IB' in cmd)
        self.assertIn(m.t.NEW, python)
        self.assertEqual(tuple(python[-len(m.PYTHON_FILES):]),m.PYTHON_FILES)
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

    def test_success_and_digest_drift(self):
        self.rollback_scenario(True, success=True)
        self.rollback_scenario(True, drift=True)

    def rollback_scenario(self, after_open, success=False, drift=False):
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
        m.verify_https = Mock()
        h.nginx = Mock()
        m.panel = Mock(return_value=True)
        h.snapshot.return_value = b'same'
        if success:
            t.observe = Mock()
            m.switch(self.out,'baseline',{},b'',b'same',Mock())
            self.assertEqual(events,[m.TARGET,t.NEW,('isolated',t.NEW,m.TARGET),'public'])
            t.observe.assert_called_once()
            h.verify.assert_called_once_with(m.TARGET,'baseline')
            m.verify_https.assert_called_once_with(m.TARGET)
            return
        if drift:
            t.observe = Mock()
            h.snapshot.side_effect = [b'drift', b'same']
            failure = '授权计费摘要变化'
        else:
            t.observe = Mock(side_effect=RuntimeError('observation failure'))
            failure = 'observation failure' if after_open else 'static mismatch'
        with patch.object(m.signal,'signal'),self.assertRaisesRegex(RuntimeError,failure):
            m.switch(self.out,'baseline',{},b'',b'same',Mock())
        self.assertEqual(events,[m.TARGET,t.NEW,('isolated',t.NEW,m.TARGET),*(['public'] if after_open else []),
                                 m.BASE,OLD,('isolated',OLD,m.BASE),'public'])
        self.assertEqual([c.args[0] for c in m.verify_https.call_args_list],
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
                    m.execution_policy(m.parse_args(['--switch', *flags]), now)
            m.execution_policy(m.parse_args(['--switch', '--allow-any-time']), now)
            self.assertTrue(m.t.require_quiet)
            args = m.parse_args(['--switch', '--allow-any-time', '--allow-active-staff'])
            m.execution_policy(args, now)
            m.h.print.assert_called_with('豁免固定窗口', True, '豁免员工在线', True)
            self.assertFalse(m.t.require_quiet)
            clock.return_value += 7200 - 300
            with self.assertRaises(RuntimeError):
                m.h.window(300)
            morning = now.replace(hour=5)
            clock.return_value = morning.timestamp()
            m.execution_policy(m.parse_args(['--switch']), morning)
            self.assertTrue(m.t.require_quiet)
            self.assertEqual(m.h.END, morning.replace(hour=11).timestamp())
            clock.return_value = m.h.END - 1500
            with self.assertRaises(RuntimeError):
                m.execution_policy(m.parse_args(['--switch', '--allow-active-staff']), morning)

    def test_double_override_keeps_queues_and_mail(self):
        m = self.m
        args = m.parse_args(['--switch', '--allow-any-time', '--allow-active-staff'])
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
        args = m.parse_args(['--switch', '--allow-any-time', '--allow-active-staff'])
        m.t.D = self.out
        m.h.run = Mock(return_value=b'/dev/pts/9')
        m.h.lock = Mock()
        m.h.verify = Mock(return_value=(0, 0))
        m.t.health = Mock()
        m.t.config = Mock(return_value={})
        m.mx_digest = Mock(return_value=b'mx')
        m.prepare = Mock(side_effect=AssertionError('must not rebuild'))
        for name in ('workspace', 'bind_old', 'evidence', 'gate', 'keep_backup', 'dbcheck', 'switch', 'verify_https'):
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
                "c ... skipped 'checkout test requires git'", 'Ran 220 tests in 154.139s', '', 'OK (skipped=3)'])
        self.assertEqual(len(m.validate_python(log)), 3)
        m.validate_python(log.replace('FAILED 0\n', ''))
        for bad in ('FAILED', 'FAILED 1', 'FAILED 00', 'FAILED 0 extra', 'FAILED (errors=1)',
                    'FAILED 0\nFAILED 0', 'FAILED 0\nFAILED (failures=1)', 'ERROR: test_x',
                    'FAIL: test_x', 'test_x (x.test_x) ... ERROR'):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                m.validate_python(log.replace('FAILED 0', bad))
        for key in (case, 'requires PostgreSQL', '220', 'OK (skipped=3)'):
            with self.assertRaises(RuntimeError):
                m.validate_python(log.replace(key, 'unexpected'))

    def test_wrong_image_even_when_all_containers_match_receipt(self):
        m = self.m
        wrong = 'sha256:'+'f'*64
        path = self.out/'staff-v5-21837f9.json'
        m.h.atomic(path,json.dumps(m.sign(dict(target=m.BASE,EVIDENCE_OK=1,image=wrong),path)).encode())
        m.h.inspect = Mock(return_value=[dict(Image=wrong,State=dict(Running=True)) for _ in range(3)])
        with self.assertRaisesRegex(RuntimeError, '回滚镜像'):
            m.bind_old()
        self.assertIsNone(m.OLD)

    def test_require_main_and_current_batch(self):
        m = self.m
        with patch.object(m.h, 'git', return_value=b'detached'), self.assertRaisesRegex(RuntimeError, 'main'):
            m.workspace()
        m.h.atomic(m.RECEIPT, json.dumps(m.sign(dict(directory='staff-v5-21837f9-wqkeeg0w',
            image='sha256:'+'a'*64, base=m.BASE, target=m.TARGET, EVIDENCE_OK=1, rollback=OLD),m.RECEIPT)).encode())
        with self.assertRaisesRegex(RuntimeError,'候选清单'):
            m.evidence({}, b'mx')

    def test_base_receipt_signature_and_candidate_tampering(self):
        m = self.m
        base = self.out/'staff-v5-21837f9.json'
        key = self.out/'.staff-v5-21837f9.key'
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

    def test_https_on_both_revisions(self):
        m = self.m
        m.h.nginx = Mock()
        m.panel = Mock(return_value=True)
        domain = 'qa.invalid'
        template = m.h.ref(m.BASE, m.NG_TEMPLATE).decode()
        conf = ('# configuration file /etc/nginx/conf.d/default.conf:\n' +
                template.replace('${DOMAIN}',domain).replace('$DOMAIN',domain)).encode()
        http = {'/panel':b'js/app.js data-portal="panel"\n200',
                '/empleado':b'js/app.js data-portal="employee"\n200',
                '/'+m.NEW_ASSET:b'404'}
        def run(*args,**kwargs):
            if args[0]=='git':
                return m.subprocess.check_output(args)
            if args[-1]=='DOMAIN':
                return domain.encode()
            if args[-1]=='-T':
                return conf
            return http[args[-1].removeprefix('https://127.0.0.1')]
        m.h.run = run
        for rev in (m.BASE,m.TARGET):
            files = {'/'+p:m.h.ref(rev,p) for p in m.CHANGED_STATIC if rev!=m.BASE or p!=m.NEW_ASSET}
            m.h.https = Mock(side_effect=files.__getitem__)
            m.verify_https(rev)
            self.assertEqual({c.args[0] for c in m.h.https.call_args_list},set(files))
            for path in files:
                with patch.dict(files,{path:b'wrong'}),self.assertRaisesRegex(RuntimeError,'静态文件'):
                    m.verify_https(rev)
            for path in ('/panel','/empleado'):
                with patch.dict(http,{path:b'js/app.js\n200'}),self.assertRaisesRegex(RuntimeError,'登录入口'):
                    m.verify_https(rev)
            for token in (b'2112k',b'access_log off;',b'/(api/staff/)?capture/ 0;'):
                with self.assertRaises(RuntimeError):
                    m.check_rendered(conf.replace(token,b'bad').decode(),rev,domain)
            if rev==m.BASE:
                with patch.dict(http,{'/'+m.NEW_ASSET:b'200'}),self.assertRaisesRegex(RuntimeError,'残留'):
                    m.verify_https(rev)

    def test_readonly_contract_requires_staff_v5_and_append_only(self):
        m = self.m
        output = """只读、PG版本、运行账户匹配、非超级用户 ('on', '160015', True, True)
邮箱全部暂停 True
无效索引数 0
工资逐日明细账 v2 字段、外键、索引与最小权限检查通过
分案与回款 v2 权限、规则冻结及去重索引检查通过
档案 v5 全部字段、权限及索引契约通过
staff_capture_tokens 缺少字段 [] 缺少权限 [] 额外权限 []
staff_handover_log 缺少字段 [] 缺少权限 [] 额外权限 []
档案字段、表权限和五项索引检查 True
证件密钥格式及分机密钥区分检查 True
ROLLBACK"""
        m.h.run = Mock(return_value=output.encode())
        m.h.sql = Mock(return_value=b't\n')
        m.dbcheck()
        m.h.run.assert_called_once_with('bash','deploy/check-db-modules.sh')
        for marker in ('v5','staff_capture_tokens','staff_handover_log','额外权限 []','邮箱全部暂停 True','工资逐日明细账','分案与回款','ROLLBACK'):
            m.h.run.return_value = output.replace(marker,'invalid').encode()
            with self.subTest(marker=marker),self.assertRaises(RuntimeError):
                m.dbcheck()
