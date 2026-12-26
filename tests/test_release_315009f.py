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
SCRIPT = ROOT / 'deploy/release-315009f.py'
OLD = 'sha256:' + '1' * 64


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
        for mode in ('prepare', 'check-evidence', 'check-only', 'switch'):
            self.assertTrue(getattr(m.parse_args(['--' + mode]), mode.replace('-', '_')))
        for args in (
            [],
            ['--prepare', '--switch'],
            ['--release'],
            ['--exec'],
            ['--check-only', '--switch'],
            ['--check-only', '--allow-outside-window'],
            ['--prepare', '--allow-any-time'],
            ['--prepare', '--allow-active-staff'],
            ['--check-evidence', '--allow-any-time'],
            ['--check-evidence', '--allow-active-staff'],
            ['--switch', '--allow-any'],
        ):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                m.parse_args(args)
        with patch.dict(os.environ, {'TMUX': ''}), self.assertRaisesRegex(RuntimeError, 'tmux'):
            m.execute(m.parse_args(['--switch']), Mock())

    def test_scope(self):
        m = self.m
        self.assertEqual(m.BASE, '0de0f13e7ce1ad82ba45dec2212d8020c57df267')
        self.assertEqual(m.TARGET, '315009f0c71ca2de8f22e29c00b3d391e1618f8c')
        self.assertEqual(m.MIGRATIONS, ('staff',))
        self.assertEqual(m.BASE_SCRIPT, 'edc39a8b66cbf08a232fa8f1fd74165f64a9306d7688080d3a5de8ad764ec6a6')
        self.assertEqual(m.RECEIPT.name, 'staff-v7-315009f.json')
        self.assertEqual(m.PREFIX, f'staff-v7-{m.TARGET[:7]}-')
        self.assertTrue(m.parse_args(['--switch','--allow-outside-window']).allow_any_time)
        self.assertEqual([k[:7] for k,_ in m.CHAIN],['09bea80', '28534c4', '476a910', '66afe23', 'd4a9461', '315009f'])
        self.assertIn('staff/schedule.py',m.PYTHON_FILES)
        self.assertIn('staff/duty.py',m.PYTHON_FILES)
        self.assertIn('tests/test_payroll.js',m.javascript())
        self.assertEqual(m.STATIC, (
            'static/css/staff.css',
            'static/css/style.css',
            'static/js/app.js',
            'static/js/core/api.js',
            'static/js/labels.js',
            'static/js/pages/cases.js',
            'static/js/pages/payroll.js',
            'static/js/pages/reports.js',
            'static/js/pages/users.js',
            'static/js/staff/directory.js',
            'static/js/staff/documents.js',
            'static/js/staff/insights.js',
            'static/js/staff/preview.js',
            'static/js/staff/roster.js',
            'static/js/staff/schedule.js',
            'static/js/staff/workbench.js',
            'static/js/work-watch.js',
        ))
        self.assertIn(b'  payroll/schema.py\n', m.manifest())
        self.assertIn(b'  deploy/install-staff.sql\n', m.manifest())
        self.assertEqual(m.h.sha(m.installer('payroll')), m.PAYROLL_PIN)

    def test_old_image_and_receipt(self):
        m = self.m
        path = self.out / 'staff-v6-0de0f13.json'

        def write(**changes):
            receipt = dict(script=m.BASE_SCRIPT, target=m.BASE, EVIDENCE_OK=1, image=OLD)
            path.write_text(json.dumps(m.sign({**receipt, **changes}, path)))
            path.chmod(0o600)

        items = [dict(Image=OLD, State=dict(Running=True, OOMKilled=False), RestartCount=0) for _ in range(3)]
        m.h.inspect = Mock(return_value=items)
        for changes in [dict(image='sha256:'+'2'*64),
                        dict(target='faee55ef11ddc549b613a0204e3eb5147510dff8'),
                        dict(target=m.TARGET), dict(EVIDENCE_OK=0), dict(image='latest'), dict(script="wrong"), dict(EVIDENCE_OK=True)]:
            write(**changes)
            with self.assertRaises(RuntimeError):
                m.bind_old()
        write()
        signed = json.loads(path.read_bytes())
        path.write_text(json.dumps(dict(signed, signature='0'*64)))
        with self.assertRaisesRegex(RuntimeError, '签名'):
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
            dict(Id='original', Image='ng', State=dict(Running=True, OOMKilled=False), RestartCount=0)
        ] * 3
        h.guard = {'compare': Mock(), 'mount_plan': Mock()}
        h.git.return_value = m.TARGET.encode()
        h.snapshot.return_value = b'online'
        h.sql.return_value = b'2' if phase == 'migrate' else b'3'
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
            'isolate', 'ports', 'verify_https',
            'verify_frozen',
            'workspace',
            'public',
            'contracts',
            'dbcheck',
            'gate',
            'verify_target', 'maintenance', 'end_maintenance',
        ):
            setattr(m, name, Mock(return_value=b'online'))
        m.history = Mock(return_value=b'online')
        m.migrate.return_value = sha(b'online')
        m.freeze.return_value = dict(oid='2', source='1')
        if phase == 'observe':
            m.t.observe.side_effect = RuntimeError('observe')
        elif phase == 'restore':
            m.isolate.side_effect = RuntimeError('isolate')
            m.restore.side_effect = RuntimeError('restore')
        elif phase:
            getattr(m, phase).side_effect = [RuntimeError(phase), None]
        trace = Mock()
        for k, obj in [('restore', m.restore), ('git', h.git), ('start', h.start_web)]:
            trace.attach_mock(obj, k)
        expected = self.assertRaisesRegex(RuntimeError, phase) if phase else contextlib.nullcontext()
        with patch('signal.signal'), expected:
            m.switch(self.out, (), {}, b'mx', b'online', Mock())
        return trace.mock_calls

    def test_switch_success(self):
        self.fail_at(None)
        m = self.m
        m.h.git.assert_any_call('merge', '--ff-only', m.TARGET)
        m.h.start_web.assert_called_once_with(m.t.NEW)
        self.assertEqual(m.isolate.call_args.args[:3], (m.t.NEW, b'mx', m.TARGET))
        m.public.assert_called_once_with(unittest.mock.ANY, m.TARGET, 'original')
        m.t.observe.assert_called_once()
        m.restore.assert_not_called()
        self.assertRegex(json.loads((self.out / 'clone.json').read_bytes())['name'], r'^staff_v6_[0-9a-f]{12}$')

    def test_preopen_failure_restores_database_before_git_and_web(self):
        calls = self.fail_at('isolate')
        actions = [c[0] for c in calls if c[0] != 'git' or c.args[0] == 'reset']
        self.assertEqual(actions, ['start', 'restore', 'git', 'start'])
        self.m.h.git.assert_any_call('reset', '--keep', self.m.BASE)
        self.m.h.start_web.assert_called_with(OLD)
        self.m.dbcheck.assert_called_once_with()
        self.m.public.assert_called_once_with(unittest.mock.ANY, self.m.BASE, 'original')

    def test_staff_migration_failure_restores_frozen_copy(self):
        self.fail_at('migrate')
        self.m.restore.assert_called_once()
        self.m.contracts.assert_called_with(self.m.live, False)
        self.m.h.start_web.assert_called_with(OLD)

    def test_no_old_web_after_restore_error(self):
        self.fail_at('restore')
        self.m.h.start_web.assert_called_once_with(self.m.t.NEW)

    def test_observation_failure_stops_writers_and_swaps_back(self):
        self.fail_at('observe')
        m = self.m
        m.restore.assert_called_once()
        m.contracts.assert_called_with(m.live, False)
        m.h.start_web.assert_called_with(OLD)
        self.assertEqual(m.isolate.call_args.args[:3], (OLD, b'mx', m.BASE))
        m.public.assert_called_with(unittest.mock.ANY, m.BASE, 'original')
        m.t.health.assert_called_with(OLD, b'mx')

    def test_reject_scope_drift(self):
        m = self.m
        git = m.h.git
        guard = m.h.ref(m.TARGET, 'deploy/staff-guard.py')
        for key, extra, reason in (
            ('--name-status', b'M\tunknown.py\n', '完整发布'),
            (':(icase)*.sql', b'deploy/unexpected.sql\n', 'SQL'),
            ('--parents', b'bad', '提交链'),
            ('--diff-filter=D', b'gone.py\n', '删除'),
            (':(glob)**/*.py', b'extra.py\n', 'Python'),
            ('static/', b'static/js/new.js\n', '静态'),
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
        m.owner(m.installer('payroll'))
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
        m.h.sql.return_value = b'1'
        m.h.admin = Mock()
        m.h.dbmeta = Mock(side_effect=[b'meta', b'', b'meta'])
        m.live_oid = Mock(side_effect=['1', '2'])
        m.frozen_oid = Mock(return_value='2')
        m.h.wait_for = Mock()
        m.restore('staff_v6_abcdef012345', dict(source='1', oid='2', meta=b'meta'))
        m.h.admin.assert_called_once()
        sql = m.h.admin.call_args.args[0]
        self.assertTrue(sql.startswith('BEGIN;') and sql.endswith('COMMIT'))
        self.assertIn('RENAME TO staff_v7_failed_abcdef012345', sql)
        self.assertIn('staff_v6_abcdef012345 RENAME TO sms_platform', sql)


    def test_frozen_identity_and_metadata(self):
        m = self.m
        clone = dict(oid='2', source='1', meta=b'meta')
        for oid, live, meta in [('3','1',b'meta'), ('2','0',b'meta'), ('2','1',b'wrong')]:
            m.live_oid = Mock(return_value=live)
            m.frozen_oid = Mock(return_value=oid)
            m.h.dbmeta = Mock(return_value=meta)
            m.h.admin = Mock()
            with self.assertRaises(RuntimeError):
                m.restore('staff_v6_abcdef012345', clone)
            m.h.admin.assert_not_called()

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
                "c ... skipped 'checkout test requires git'", 'Ran 239 tests in 154.139s', '', 'OK (skipped=3)'])
        self.assertEqual(len(m.validate_python(log)), 3)
        m.validate_python(log.replace('FAILED 0\n', ''))
        for bad in ('FAILED', 'FAILED 1', 'FAILED 00', 'FAILED 0 extra', 'FAILED (errors=1)',
                    'FAILED 0\nFAILED 0', 'FAILED 0\nFAILED (failures=1)', 'ERROR: test_x',
                    'FAIL: test_x', 'test_x (x.test_x) ... ERROR'):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                m.validate_python(log.replace('FAILED 0', bad))
        for key in (case, 'requires PostgreSQL', '239', 'OK (skipped=3)'):
            with self.assertRaises(RuntimeError):
                m.validate_python(log.replace(key, 'unexpected'))

    def test_rehearsal_requires_two_installs_and_stable_history(self):
        m = self.m
        m.history = Mock(return_value=b'same')
        m.contracts = Mock()
        def run(data,role='sms_user'):
            if data.startswith(b'SELECT module,version'):
                return b'staff|7|t2\n'
            return b'0\n'
        query = Mock(side_effect=run)
        m.migrate(query, self.out, rehearsal=True)
        self.assertEqual([c.args[1] for c in m.contracts.call_args_list], [False, True, True])
        self.assertEqual([c.args[0] for c in query.call_args_list if not c.args[0].startswith(b'SELECT')],
                         [m.installer('staff')] * 2)
        m.history.side_effect = [b'same', b'same', b'different']
        with self.assertRaisesRegex(RuntimeError, '历史数据变化'):
            m.migrate(query, self.out, rehearsal=True)

    def test_contracts_reject_stale_versions_and_residual_schema(self):
        m = self.m
        for upgraded, version, residual in [(True, b'1,2,3,4,5,6|2|3|t', b't'), (False, b'1,2,3,4,5,6|2|3|t', b'f'),
                                            (False, b'1,2,3,4,5,6|2|2|t', b't')]:
            query = Mock(side_effect=[b''] * 4 + [version, residual])
            with self.assertRaises(RuntimeError):
                m.contracts(query, upgraded)
        query = Mock(side_effect=[b''] * 4 + [b'1,2,3,4,5,6|2|3|t', b't'])
        m.contracts(query, False)
        for i, module in enumerate(('staff', 'cases', 'payroll')):
            self.assertEqual(query.call_args_list[i].args, (m.contract(module, m.BASE), 'sms_runtime'))
        guard = query.call_args_list[-1].args[0]
        self.assertIn(b"payroll_lead_daily_marks') IS NOT NULL", guard)
        self.assertIn(b"attname='pay_mode'", guard)
        for table in (b'staff_duty_schedules', b'staff_duty_change_requests', b'staff_duty_one_pending'):
            self.assertIn(table + b"') IS NULL", guard)
        for token in (b'schedule_unbind', b'staff_duty_one_pending', b'DELETE', b'TRUNCATE'):
            self.assertIn(token, m.contract('staff'))
        query = Mock(side_effect=[b''] * 4 + [b'1,2,3,4,5,6,7|2|3|t'])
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
        signature = m.sign(payload, m.RECEIPT)['signature']
        m.receipt = Mock(return_value=payload)
        m.RECEIPT.write_text(json.dumps(dict(payload, signature=signature)))
        m.RECEIPT.chmod(0o600)
        m.evidence({}, b'mx')
        m.consume_evidence(self.out)
        with self.assertRaises(FileExistsError):
            m.consume_evidence(self.out)
        with self.assertRaisesRegex(RuntimeError,'禁止重放'):
            m.evidence({},b'mx')
        m.t.D = self.out / (m.PREFIX+'ijklmnop')
        m.t.D.mkdir(mode=0o700)
        payload['directory'] = m.t.D.name
        signature = m.sign(payload,m.RECEIPT)['signature']
        m.RECEIPT.write_text(json.dumps(dict(payload,signature=signature)))
        m.receipt.return_value = dict(payload, script='changed')
        with self.assertRaisesRegex(RuntimeError, '证据或受保护文件变化'):
            m.evidence({}, b'mx')
        m.RECEIPT.write_text(json.dumps(dict(payload, script='changed', signature=signature)))
        with self.assertRaisesRegex(RuntimeError, '签名'):
            m.evidence({}, b'mx')

    def test_check_only_binds_running_image_and_revalidates_without_switch(self):
        m = self.m
        receipt = self.out / 'staff-v6-0de0f13.json'
        m.h.atomic(receipt, json.dumps(m.sign(dict(script=m.BASE_SCRIPT, target=m.BASE,EVIDENCE_OK=1,image=OLD),receipt)).encode())
        m.h.inspect = Mock(return_value=[dict(Image=OLD,State=dict(Running=True, OOMKilled=False), RestartCount=0) for _ in range(3)])
        m.ports = m.verify_https = Mock()
        m.workspace, m.t.health, m.evidence = Mock(), Mock(), Mock()
        m.t.config = Mock(return_value={})
        m.mx_digest = Mock(return_value=b'mx')
        m.h.snapshot = Mock()
        m.contracts, m.dbcheck = Mock(), Mock()
        m.h.run = m.h.sql = m.h.lock = m.switch = m.prepare = Mock(side_effect=AssertionError('unexpected action'))
        m.execute(m.parse_args(['--check-only']), Mock())
        m.h.snapshot.assert_called_once_with(False)
        m.contracts.assert_called_once_with(m.live, False)
        m.dbcheck.assert_called_once_with()
        m.t.health.assert_called_once_with(OLD,b'mx')
        m.evidence.assert_called_once_with({},b'mx')
        m.execute(m.parse_args(['--check-evidence']), Mock())
        self.assertEqual(m.evidence.call_count,2)

    def test_prepare_never_calls_live_database_or_services(self):
        m = self.m
        m.OLD = m.t.OLD = OLD
        m.t.deployment_locks = Mock()
        m.workspace = Mock()
        m.bind_old = Mock()
        m.t.config = Mock(return_value={'ses_feedback.py':b'fixture'})
        m.mx_digest = Mock(return_value=b'mx')
        h = m.h
        suite = m.regression_suite()
        h.run = Mock(return_value=b'0'*64)
        m.javascript = Mock(return_value=['static/js/labels.js','tests/test_payroll.js'])
        h.git = Mock(return_value=b'archive')
        h.sql = h.system = Mock(side_effect=AssertionError('live'))
        h.healthy = h.wait_for = Mock()
        h.fds = [os.open(os.devnull,os.O_RDONLY)]
        m.RECEIPT = self.out / m.RECEIPT.name
        m.capacity = Mock()
        m.keep_backup = Mock(return_value='f'*64)
        m.restore_and_verify = Mock()
        m.verify_image = Mock()
        m.manifest = Mock(return_value=b'0'*64+b'  app.py\n')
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
        m.regression_suite = Mock(return_value=suite)
        with patch.object(m.subprocess,'run') as logged:
            m.execute(m.parse_args(['--prepare']),Mock())
        calls = [c.args[0] for c in logged.call_args_list]
        syntax = next(cmd for cmd in calls if 'syntax' in cmd)
        self.assertTrue(any('python3' in cmd and set(m.PYTHON_FILES) <= set(cmd) for cmd in calls))
        self.assertEqual(list(syntax[-len(m.javascript()):]),m.javascript())
        job = next(c for c in logged.call_args_list if '--staff' in c.args[0])
        self.assertIn(m.t.NEW, job.args[0])
        self.assertEqual(job.kwargs['input'], suite)
        for name in (b'test_schedule_policy', b'test_impersonation_policy', b'test_payroll_policy',
                     b'test_staff_policy', b'test_staff_onboarding_policy', b'test_watch_performance',
                     b'test_module_boundaries', b'test_timezone_audit'):
            self.assertEqual(suite.count(name), 1)
        export = next(c for c in h.run.call_args_list if '--null' in c.args)
        self.assertIn(m.t.NEW, export.args)
        self.assertEqual(export.kwargs['data'], b'app.py\0')
        browser = next(c for c in logged.call_args_list if m.QA in c.args[0])
        options = browser.args[0][:browser.args[0].index(m.QA)]
        for flag, value in (('--memory', '2048m'), ('--shm-size', '512m'),
                            ('--cpus', '1'), ('--network', 'none')):
            with self.subTest(flag=flag):
                self.assertEqual(options.count(flag), 1)
                self.assertEqual(options[options.index(flag) + 1], value)
        self.assertIn('test_user_filters', browser.args[0])
        self.assertIn(m.VOICE_SMOKE, browser.args[0])
        shell = browser.args[0][browser.args[0].index('-ec') + 1]
        self.assertIn('VOICE_SMOKE_OK=1', shell)
        m.subprocess.run(['sh', '-n', '-c', shell], check=True)
        self.assertEqual(browser.kwargs['input'], b'0'*64)
        self.assertTrue(any('-Bu' in cmd and 'test_password_delivery_policy' in cmd for cmd in calls))
        self.assertTrue(any(m.QA in cmd and 'none' in cmd and 'test_staff_onboarding_browser' in cmd
                            for cmd in calls))
        self.assertEqual(m.RECEIPT.stat().st_mode & 0o777,0o600)
        m.keep_backup.assert_called_once_with(m.t.D)
        m.restore_and_verify.assert_called_once_with(m.t.D, 'f'*64)
        for call in m.mx_digest.call_args_list:
            self.assertEqual(call.kwargs, {'offline':True})

    def test_only_http_and_https_ports(self):
        m = self.m
        cfg = {'80/tcp':[{'HostPort':'80'}], '443/tcp':[{'HostPort':'443'}]}
        m.h.inspect = Mock(return_value=[dict(HostConfig=dict(PortBindings=cfg))])
        m.h.run = Mock(return_value=b'')
        m.ports()
        with patch.dict(cfg, {'8080/tcp': []}), self.assertRaises(RuntimeError):
            m.ports()
        with patch.dict(cfg, {'443/tcp': [{'HostPort':'8443'}]}), self.assertRaises(RuntimeError):
            m.ports()
        m.h.run.return_value = b'5000'
        with self.assertRaises(RuntimeError):
            m.ports()

    def test_rehearsal_evidence_matches_backup_and_both_installs(self):
        m = self.m
        m.t.D, m.t.NEW = self.out, 'sha256:'+'b'*64
        m.h.atomic(self.out/'before.dump', b'backup')
        digest = m.h.sha(b'backup')
        m.h.atomic(self.out/'before.dump.sha256', digest.encode())
        record = dict(image=m.t.NEW, versions=dict(staff=7,cases=2,payroll=3),
                      baseline=dict(staff=6,cases=2,payroll=3),mail_billing='b'*64,
                      dump=digest, migration=[m.STAFF_PIN,m.STAFF_PIN], pg='160015', history='a'*64)
        path = self.out/'rehearsal.json'
        path.write_text(json.dumps(record))
        m.check_rehearsal()
        for change in (dict(image=OLD), dict(baseline=dict(staff=6,cases=2,payroll=2)), dict(migration=[m.PAYROLL_PIN]),
                       dict(dump='0'*64), dict(pg='150012'),dict(mail_billing=''),dict(migration=[m.PAYROLL_PIN,m.STAFF_PIN]*2),dict(history='bad')):
            path.write_text(json.dumps(dict(record, **change)))
            with self.assertRaises(RuntimeError):
                m.check_rehearsal()

    def test_monthly_gate_and_payroll_engines(self):
        m = self.m
        for cls in ('LeadPay', 'PayrollUpgrade'):
            for engine in ('postgres', 'sqlite'):
                module = 'test_payroll_policy.' + cls
                line = f'test_{engine} ({module}.test_{engine}) ...'
                m.require_engine_case([line+' ok'], module, engine)
                for bad in ([], [line+' skipped'], [line+' ok']*2):
                    with self.assertRaises(RuntimeError):
                        m.require_engine_case(bad, module, engine)
        with self.assertRaisesRegex(RuntimeError, 'JS'):
            m.validate_logs('# tests 47\n# pass 47\n# fail 0\n# skipped 0', '', '')

    def test_each_pinned_blob_and_template_scope(self):
        m = self.m
        ref = m.h.ref
        guard = ref(m.TARGET, 'deploy/staff-guard.py')
        for path in [m.NG_TEMPLATE, *('deploy/install-'+k+'.sql' for k in m.SQL_PINS)]:
            def drift(revision, name):
                return ref(revision, name) + (b' ' if name == path else b'')
            with self.subTest(path=path), patch.object(m.h, 'ref', drift), self.assertRaises(RuntimeError):
                m.validate_scope(guard)

    def test_rendered_config_and_stale_mount(self):
        m = self.m
        marker = '# configuration file /etc/nginx/conf.d/default.conf:\n'
        def render(template):
            return marker + template.replace('${DOMAIN}', 'demo.test').replace('$DOMAIN', 'demo.test')
        for revision in (m.BASE, m.TARGET):
            template = m.h.ref(revision, m.NG_TEMPLATE).decode()
            m.check_rendered(render(template), revision, 'demo.test')
            with self.assertRaises(RuntimeError):
                m.check_rendered(render(template)+'extra', revision, 'demo.test')
        for directive in ('client_max_body_size 2112k;', 'client_body_buffer_size 2112k;',
                          'access_log off;', '/(api/staff/)?capture/ 0;', 'location ^~ /api/staff/capture/'):
            damaged = template.replace(directive, '')
            with self.subTest(directive=directive), patch.object(m.h, 'ref', return_value=damaged.encode()), \
                    self.assertRaises(RuntimeError):
                m.check_rendered(render(damaged), m.TARGET, 'demo.test')

    def test_reuse_original_nginx_and_isolate_probe(self):
        m = self.m
        m.h.wait_for, m.verify_https, m.isolated, m.end_maintenance = Mock(), Mock(), Mock(), Mock()
        m.h.inspect = Mock(return_value=[dict(Id='original', NetworkSettings=dict(Networks={'internal':{}}))])
        m.h.run = Mock()
        for rev in (m.BASE,m.TARGET):
            original = m.h.NG
            m.isolate('app', b'mx', rev, 'proxy', dict(environment=dict(DOMAIN='demo.test'), image='ng'))
            self.assertEqual(original, m.h.NG)
            self.assertNotIn('-p', m.h.run.call_args.args)
            m.public(Mock(), rev, 'original')
            m.h.run.assert_called_with('docker','start','original')
            m.verify_https.assert_called_with(rev)
        with self.assertRaises(RuntimeError):
            m.public(Mock(), m.TARGET, 'wrong')

    def test_public_probes_all_assets_and_rejects_wrong_employee_portal(self):
        m = self.m
        m.h.nginx, m.check_rendered, m.panel = Mock(), Mock(), Mock(return_value=True)
        m.h.https = Mock(side_effect=lambda path: m.h.ref(m.TARGET, path[1:]))
        normal = b'js/app.js data-portal="panel"\n200'
        employee = b'js/app.js data-portal="employee"\n200'
        m.h.run = Mock(side_effect=[b'demo.test', b'config', normal, employee])
        with patch.object(m.h, 'ref', side_effect=lambda rev, path: path.encode()):
            m.verify_https(m.TARGET)
            self.assertEqual([c.args[0] for c in m.h.https.call_args_list], ['/'+p for p in m.STATIC])
        self.assertEqual(m.h.run.call_args_list[1].args[-2:], ('nginx','-T'))
        self.assertTrue(m.h.run.call_args.args[-1].endswith('/empleado'))
        m.h.run.side_effect = [b'demo.test', b'config', normal, normal]
        with self.assertRaisesRegex(RuntimeError, 'empleado'):
            m.verify_https(m.TARGET)

    history_tables = (
        b'users module_migrations payroll_lead_configs payroll_lead_daily_marks staff_capture_tokens '
        b'staff_profiles staff_bindings staff_handover_log staff_profile_change_requests '
        b'staff_profile_corrections staff_change_attachments case_assignments payroll_daily_rates email_records sms_records'
    ).split()

    def test_live_migration_rejects_history_drift_even_when_counts_match(self):
        m = self.m
        m.contracts = Mock()
        tables = self.history_tables
        catalog = b'\n'.join(k + b'|t' for k in tables)
        rows = [b'1|' + b'a' * 64] * len(tables)
        mail = b'0|0|0|0|0|0|0\n' + b'f' * 32 + b'\n'
        frozen = m.history(Mock(side_effect=[catalog, b'\n'.join(rows), mail]))
        for table in tables:
            with self.subTest(table=table):
                changed = rows.copy()
                changed[tables.index(table)] = b'1|' + b'b' * 64
                query = Mock(side_effect=[b'', b'0', b'staff|7|now', catalog, b'\n'.join(changed), mail])
                with self.assertRaisesRegex(RuntimeError, '历史数据变化'):
                    m.migrate(query, self.out, rehearsal=False, baseline=frozen)
                self.assertEqual([c.args for c in query.call_args_list if len(c.args) == 1],
                                 [(m.installer('staff'),)])

    def test_history_hashes_full_staff_v6_and_hashes_all_payroll_v3_columns(self):
        m = self.m
        tables = self.history_tables
        query = Mock(side_effect=[b'\n'.join(k+b'|t' for k in tables), (b'1|'+b'a'*64+b'\n')*len(tables),
                                  b'0|0|0|0|0|0|0\n'+b'f'*32+b'\n'])
        m.history(query)
        sql = query.call_args_list[1].args[0]
        self.assertIn(b'FROM public."staff_handover_log"', sql)
        for name in (b'payroll_lead_configs', b'payroll_lead_daily_marks'):
            self.assertIn(b'record_send(r)) d FROM public."' + name + b'"', sql)
        self.assertNotIn(b"module='payroll'", sql)
        self.assertIn(b"module='staff' AND version=7",sql)
        for name in (b'staff_profile_change_requests', b'staff_profile_corrections', b'staff_change_attachments'):
            self.assertIn(b'record_send(r)) d FROM public."' + name + b'"', sql)
        self.assertNotIn(b'ROW(', sql)
        self.assertTrue(all(c.args[1]=='sms_runtime' for c in query.call_args_list))
        m.contracts, m.history = Mock(), Mock(return_value=b'same')
        with self.assertRaisesRegex(RuntimeError, '非空'):
            m.migrate(Mock(return_value=b'1'), self.out, rehearsal=True)

    def test_old_faee55e_is_not_the_authorized_base(self):
        m = self.m
        m.h.git = Mock(side_effect=[b'main\n', b'faee55ef11ddc549b613a0204e3eb5147510dff8\n'])
        m.t.deployment_locks = Mock()
        m.bind_old, m.prepare, m.switch = Mock(), Mock(), Mock()
        with self.assertRaisesRegex(RuntimeError, 'faee55e'):
            m.execute(m.parse_args(['--prepare']), Mock())
        m.bind_old.assert_not_called()
        m.prepare.assert_not_called()
        m.switch.assert_not_called()

    def test_staff_installer_failure_stops_before_any_post_upgrade_checks(self):
        m = self.m
        m.contracts = Mock()
        m.history = Mock()
        query = Mock(side_effect=RuntimeError('staff'))
        with self.assertRaisesRegex(RuntimeError, 'staff'):
            m.migrate(query, self.out, rehearsal=False, baseline=b'frozen')
        self.assertEqual([c.args for c in query.call_args_list],
                         [(m.installer('staff'),)])
        m.contracts.assert_called_once_with(query, False)
        m.history.assert_not_called()

    def test_replay_rejects_changed_migration_timestamp_and_empty_tables(self):
        m = self.m
        m.history = Mock(return_value=b'same')
        m.contracts = Mock()
        stamp = b'staff|7|b\n'
        query = Mock(side_effect=[b'', b'0', stamp, b'', b'0',
                                  stamp.replace(b'7|b', b'7|c')])
        with self.assertRaisesRegex(RuntimeError, '登记异常'):
            m.migrate(query, self.out, rehearsal=True)
        sql, role = query.call_args_list[1].args
        self.assertEqual(role, 'sms_runtime')
        for clause in (b'public.staff_duty_schedules', b'public.staff_duty_change_requests'):
            self.assertIn(clause, sql)

    def test_mail_rejects_pending_and_owner_only_audit_is_included(self):
        m = self.m
        with self.assertRaisesRegex(RuntimeError, '邮件'):
            m.mail_snapshot(Mock(return_value=b'1|0|1|0|0|0|0\n'+b'f'*32+b'\n'))
        tables = self.history_tables
        row = b'1|'+b'a'*64+b'\n'
        query = Mock(side_effect=[b'\n'.join(k+b'|t' for k in tables)+b'\nstaff_document_log|f',
                                  row*len(tables), row, b'1|1|0|0|0|0|0\n'+b'f'*32+b'\n'])
        self.assertIn(b'staff_document_log|1|', m.history(query))
        self.assertEqual([c.args[1] for c in query.call_args_list],
                         ['sms_runtime','sms_runtime','sms_user','sms_runtime'])
        audit = query.call_args_list[2].args[0]
        self.assertIn(b'READ ONLY', audit)
        self.assertIn(b'public."staff_document_log"', audit)
        self.assertNotIn(b'payroll_lead_configs', audit)

    def test_baseline_probes_require_schedule_asset_absent(self):
        m = self.m
        m.h.nginx, m.check_rendered, m.panel = Mock(), Mock(), Mock(return_value=True)
        m.h.https = Mock(side_effect=lambda path: m.h.ref(m.BASE, path[1:]))
        for status in (b'404', b'200', b'500'):
            with self.subTest(status=status):
                m.h.run = Mock(side_effect=[b'domain', b'config', b'js/app.js data-portal="panel"\n200',
                                            b'js/app.js data-portal="employee"\n200', status])
                m.h.https.reset_mock()
                with patch.object(m.h, 'ref', side_effect=lambda rev, path: path.encode()):
                    if status == b'404':
                        m.verify_https(m.BASE)
                        self.assertEqual([c.args[0] for c in m.h.https.call_args_list],
                                         ['/'+p for p in m.STATIC if p != 'static/js/staff/schedule.js'])
                    else:
                        with self.assertRaisesRegex(RuntimeError, '排班资源'):
                            m.verify_https(m.BASE)
                self.assertTrue(m.h.run.call_args.args[-1].endswith('/static/js/staff/schedule.js'))

    def test_suite_is_pinned(self):
        m = self.m
        with patch.object(m.h, 'ref', return_value=b'test_watch_performance)'):
            with self.assertRaisesRegex(RuntimeError, '测试入口'):
                m.regression_suite()
