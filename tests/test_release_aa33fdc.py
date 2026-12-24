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
SCRIPT = ROOT / 'deploy/release-aa33fdc.py'
OLD = 'sha256:a033f88aa9a047fd3b38311843961482d215c8749ed8a1d2838ba94303208129'


class StaffRelease(unittest.TestCase):
    def setUp(self):
        self.m = m = types.ModuleType('manual_release')
        m.__file__ = str(SCRIPT)
        exec(compile(SCRIPT.read_bytes(), str(SCRIPT), 'exec'), vars(m))
        self.out = m.BACKUP = Path(self.enterContext(tempfile.TemporaryDirectory()))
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
        ):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                m.parse_args(args)
        with patch.dict(os.environ, {'TMUX': ''}), self.assertRaisesRegex(RuntimeError, 'tmux'):
            m.execute(m.parse_args(['--execute']), Mock())

    def test_scope(self):
        m = self.m
        self.assertEqual(m.BASE, '49145d4b60a70dc3d2719c307429ad4918649d07')
        self.assertEqual(m.TARGET, 'aa33fdc5bd8640b3b6363dd777dec369d74bc3f5')
        self.assertEqual(m.RECEIPT.name, 'staff-v4-aa33fdc.json')
        self.assertEqual(m.PREFIX, f'staff-v4-{m.TARGET[:7]}-')
        self.assertEqual(m.XLSX_BASE, '1d816eab5e7cd86ba2ca5aed759831159a059d32')
        self.assertEqual(len(m.changed_js()), 8)
        self.assertIn(b'  staff/handover.py\n', m.manifest())
        self.assertIn(b'  deploy/install-staff.sql\n', m.manifest())
        self.assertEqual(m.h.sha(m.installer('staff')), m.STAFF_PIN)

    def test_old_image_and_receipt(self):
        m = self.m
        path = self.out / 'code-49145d4.json'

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


    def fail_at(self, phase):
        m = self.m
        m.OLD = OLD
        atomic, sha = m.h.atomic, m.h.sha
        h = m.h = Mock(DC=[], UP=[], FOUR=['app', 'worker', 'watch', 'nginx'], SERVICES=['worker', 'watch'])
        h.check.side_effect = self.assertTrue
        h.atomic, h.sha = atomic, sha
        h.inspect.return_value = [
            dict(Image='ng', State=dict(Running=True, OOMKilled=False), RestartCount=0)
        ] * 3
        h.guard = {'compare': Mock(), 'mount_plan': Mock()}
        h.git.return_value = m.TARGET.encode()
        h.snapshot.return_value = b'online'
        h.run.side_effect = lambda *args: (
            b'{"services":{"nginx":{"image":"ng"},"app":{"environment":{}},"db":{}}}'
            if 'config' in args
            else b'ng' if 'image' in args else b'mx' if 'mx' in args else b'ses' if 'sha256sum' in args else b''
        )
        m.t = Mock(NEW='ng', SES='ses', MX='mx')
        m.t.config.return_value = {}
        m.t.guarded_snapshot.return_value = b'online'
        for name in (
            'verify_image',
            'bind_old',
            'freeze',
            'restore',
            'migrate',
            'isolate',
            'verify_frozen',
            'workspace',
            'public',
            'contracts',
            'dbcheck',
            'gate',
            'verify_staff', 'maintenance', 'end_maintenance',
        ):
            setattr(m, name, Mock(return_value=b'online'))
        m.history = Mock(return_value=b'online')
        m.migrate.return_value = sha(b'online')
        m.freeze.return_value = dict(oid='2', source='1')
        if phase == 'observe':
            m.t.observe.side_effect = RuntimeError('observe')
        if phase == 'restore':
            m.isolate.side_effect = RuntimeError('isolate')
        if phase == 'mark_open':
            def interrupted(out):
                (out / 'writes-open').write_text(m.TARGET)
                raise RuntimeError('mark_open')
            m.mark_open = interrupted
        else:
            if phase != 'observe':
                getattr(m, phase).side_effect = RuntimeError(phase)
        trace = Mock()
        for k, obj in [('restore', m.restore), ('git', h.git), ('start', h.start_web)]:
            trace.attach_mock(obj, k)
        with patch('signal.signal'), self.assertRaisesRegex(RuntimeError, phase):
            m.switch(self.out, (), {}, b'mx', b'online', Mock())
        return trace.mock_calls

    def test_preopen_failure_restores_database_before_git_and_web(self):
        calls = self.fail_at('isolate')
        actions = [c[0] for c in calls if c[0] != 'git' or c.args[0] == 'reset']
        self.assertEqual(actions, ['restore', 'git', 'start'])
        self.m.h.start_web.assert_called_once_with(OLD)
        self.m.dbcheck.assert_called_once()

    def test_partial_migration(self):
        self.fail_at('migrate')
        self.m.restore.assert_called_once()

    def test_no_old_web_after_restore_error(self):
        self.fail_at('restore')
        self.m.h.start_web.assert_not_called()

    def test_after_open_no_restore(self):
        self.fail_at('public')
        self.m.t.observe.assert_called_once()
        self.assertTrue((self.out / 'writes-open').is_file())
        self.m.restore.assert_not_called()
        self.m.h.start_web.assert_not_called()
        self.assertFalse(any(c.args[0] == 'reset' for c in self.m.h.git.call_args_list))

    def test_reject_scope_drift(self):
        m = self.m
        git = m.h.git
        guard = m.h.ref(m.TARGET, 'deploy/staff-guard.py')
        for key, extra, reason in (
            ('--name-status', b'M\tstatic/js/core/spreadsheet.js\n', 'XLSX'),
            ('*.sql', b'deploy/unexpected.sql\n', 'SQL'),
            ('--diff-filter=D', b'gone.py\n', '删除'),
            ('static/', b'static/js/new.js\0', '静态'),
        ):
            def changed(*args):
                return git(*args) + (extra if key in args else b'')

            with self.subTest(key=key), patch.object(m.h, 'git', changed), self.assertRaisesRegex(
                RuntimeError, reason
            ):
                m.validate_scope(guard)
        with patch.object(m, 'installer', return_value=b'wrong'), self.assertRaisesRegex(RuntimeError, 'SQL'):
            m.validate_scope(guard)

    def test_only_target_staff_can_write(self):
        m = self.m
        sql = m.h.sql = Mock()
        target = m.installer('staff')
        m.owner(target)
        sql.assert_called_once_with(target, write=True)
        sql.reset_mock()
        m.owner(m.installer('cases'))
        m.owner(m.installer('staff', m.BASE))
        m.owner(target, 'sms_runtime')
        m.owner(target + b' ')
        self.assertEqual(sql.call_count, 4)
        self.assertFalse(any(c.kwargs.get('write') for c in sql.call_args_list))

    def test_clone_namespace_and_atomic_swap(self):
        m = self.m
        m.h.sql = Mock()
        with self.assertRaisesRegex(RuntimeError, '副本名称'):
            m.frozen_oid('cases_v1_821031016e18')
        m.h.sql.assert_not_called()
        m.h.admin = Mock()
        m.h.dbmeta = Mock(side_effect=[b'meta', b'', b'meta'])
        m.live_oid = Mock(side_effect=['1', '2'])
        m.frozen_oid = Mock(return_value='2')
        m.h.wait_for = Mock()
        m.restore('staff_v3_abcdef012345', dict(source='1', oid='2', meta=b'meta'))
        m.h.admin.assert_called_once()
        sql = m.h.admin.call_args.args[0]
        self.assertTrue(sql.startswith('BEGIN;') and sql.endswith('COMMIT'))
        self.assertIn('RENAME TO staff_failed_abcdef012345', sql)
        self.assertIn('staff_v3_abcdef012345 RENAME TO sms_platform', sql)


    def test_marker_visible_even_if_directory_sync_fails(self):
        self.fail_at('mark_open')
        self.m.restore.assert_not_called()
        self.m.h.start_web.assert_not_called()
        self.assertFalse(any(c.args[0] == 'reset' for c in self.m.h.git.call_args_list))

    def test_only_expected_timeout_logging_allowed(self):
        m = self.m
        mod = 'test_report_speed_policy.ReportSpeed'
        for engine, expected in [('postgres', 'psycopg2.errors.QueryCanceled: cancel'), ('sqlite', 'TimeoutError')]:
            line = f'test_{engine} ({mod}.test_{engine}) ... ERROR in errors: Internal error id=0123456789abcdef'
            m.require_engine_case([line, expected, 'ok'], mod, engine)
            for tail in (['ValueError', 'ok'], [expected, 'ERROR'], [expected, 'skipped'], [expected]):
                with self.assertRaises(RuntimeError):
                    m.require_engine_case([line, *tail], mod, engine)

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

    def test_observation_failure_keeps_maintenance_and_new_data(self):
        self.fail_at('observe')
        self.assertTrue((self.out / 'writes-open').exists())
        self.m.restore.assert_not_called()
        self.m.end_maintenance.assert_not_called()
        self.m.public.assert_not_called()

    def test_rehearsal_requires_two_installs_and_stable_history(self):
        m = self.m
        m.history = Mock(return_value=b'same')
        m.contracts = Mock()
        query = Mock(return_value=b'0\n')
        m.migrate(query, self.out, rehearsal=True)
        self.assertEqual([c.args[1] for c in m.contracts.call_args_list], [False, True, True])
        self.assertEqual([c.args[0] for c in query.call_args_list if not c.args[0].startswith(b'SELECT')],
                         [m.installer('staff')] * 2)
        m.history.side_effect = [b'same', b'same', b'different']
        with self.assertRaisesRegex(RuntimeError, '历史数据变化'):
            m.migrate(query, self.out, rehearsal=True)

    def test_contracts_reject_write_privileges_and_stale_versions(self):
        m = self.m
        for version, privileges in [(b'3|2|2|t', b't|t|f|f'), (b'4|2|2|t', b't|t|t|f'),
                                    (b'4|2|2|t', b't|t|f|t')]:
            query = Mock(side_effect=[b''] * 4 + [version, privileges])
            with self.assertRaises(RuntimeError):
                m.contracts(query, True)
        query = Mock(side_effect=[b''] * 4 + [b'4|2|2|t', b't|t|f|f'])
        m.contracts(query, True)
        for i, module in enumerate(('staff','cases','payroll')):
            self.assertEqual(query.call_args_list[i].args, (m.contract(module), 'sms_runtime'))

    def test_offline_checker_has_no_production_endpoint(self):
        m = self.m
        m.check_output = Mock()
        m.replica_command = Mock(return_value=b'checked')
        m.offline_modules('a'*64, self.out)
        script = m.replica_command.call_args.kwargs['data']
        self.assertNotIn(b'docker compose', script)
        self.assertNotIn(b'/opt/sms-platform', script)
        self.assertIn(b'--network "container:$1"', script)
        self.assertIn(b'sms_runtime@127.0.0.1', script)
        self.assertIn(b'c.execute(payroll_contract())', script)
        m.check_output.assert_called_once_with(['checked'], True)

    def test_receipt_signature_and_current_script(self):
        m = self.m
        m.RECEIPT = self.out / 'receipt.json'
        m.OLD = OLD
        payload = dict(EVIDENCE_OK=1, base=m.BASE, target=m.TARGET, rollback=OLD, script='current',
                       directory=m.PREFIX+'abcdefgh', image='sha256:'+'b'*64)
        (self.out / payload['directory']).mkdir(mode=0o700)
        signature = m.seal(payload, create=True)
        m.receipt = Mock(return_value=payload)
        m.RECEIPT.write_text(json.dumps(dict(payload, signature=signature)))
        m.RECEIPT.chmod(0o600)
        m.evidence({}, b'mx')
        m.receipt.return_value = dict(payload, script='changed')
        with self.assertRaisesRegex(RuntimeError, '证据或受保护文件变化'):
            m.evidence({}, b'mx')
        m.RECEIPT.write_text(json.dumps(dict(payload, script='changed', signature=signature)))
        with self.assertRaisesRegex(RuntimeError, '签名'):
            m.evidence({}, b'mx')

    def test_check_only_binds_running_image_and_revalidates_without_switch(self):
        m = self.m
        receipt = self.out / 'code-49145d4.json'
        m.h.atomic(receipt, json.dumps(dict(target=m.BASE,EVIDENCE_OK=1,image=OLD)).encode())
        m.h.inspect = Mock(return_value=[dict(Image=OLD,State=dict(Running=True)) for _ in range(3)])
        m.workspace, m.t.health, m.evidence = Mock(), Mock(), Mock()
        m.t.config = Mock(return_value={})
        m.mx_digest = Mock(return_value=b'mx')
        m.h.snapshot = Mock()
        m.h.run = m.h.sql = m.h.lock = m.switch = m.prepare = Mock(side_effect=AssertionError('unexpected action'))
        m.execute(m.parse_args(['--check-evidence']), Mock())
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
        m.RECEIPT = self.out / m.RECEIPT.name
        m.keep_backup = Mock(return_value='f'*64)
        m.restore_and_verify = Mock()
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
        self.assertEqual(list(syntax[-8:]),m.changed_js())
        self.assertTrue(any('--staff' in cmd and m.t.NEW in cmd for cmd in calls))
        self.assertTrue(any('-Bu' in cmd and 'test_password_delivery_policy' in cmd for cmd in calls))
        self.assertTrue(any(m.QA in cmd and 'none' in cmd and 'test_staff_onboarding_browser' in cmd
                            for cmd in calls))
        self.assertEqual(m.RECEIPT.stat().st_mode & 0o777,0o600)
        m.keep_backup.assert_called_once_with(m.t.D)
        m.restore_and_verify.assert_called_once_with(m.t.D, 'f'*64)
        for call in m.mx_digest.call_args_list:
            self.assertEqual(call.kwargs, {'offline':True})
