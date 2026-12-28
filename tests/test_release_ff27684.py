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
SCRIPT = ROOT / 'deploy/release-ff27684.py'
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
        self.assertEqual(m.BASE, 'c83fba9fde4c983482d01b61fa72a51a3574104c')
        self.assertEqual(m.TARGET, 'ff276849617df9b725ef26a43375e5dbdf2e3ff8')
        self.assertEqual(m.MIGRATIONS, ('staff',))
        self.assertEqual(m.BASE_SCRIPT, 'fdd72c8aa078bf710c4784cd9596c8578fc5bd047e61efb7121aebf920b552b6')
        self.assertEqual(m.RECEIPT.name, 'staff-v8-ff27684.json')
        self.assertEqual(m.PREFIX, f'staff-v8-{m.TARGET[:7]}-')
        self.assertEqual([k[:7] for k,_ in m.CHAIN],['f33eb67','6fec94e','2287a7b','c139c79','bfd61f1','fe5210d','ff27684'])
        self.assertEqual(m.CHAIN[0][0], m.PREVIOUS_RELEASE)
        self.assertEqual(m.TEMPLATES, ('templates/capture.html','templates/index.html','templates/staff-apply.html'))
        self.assertEqual(m.STATIC, tuple(m.h.git('diff','--name-only',m.BASE,m.TARGET,'--','static/').decode().splitlines()))
        self.assertIn('static/js/core/download.js',m.STATIC)
        self.assertIn('staff/invitations.py',m.PYTHON_FILES)
        self.assertIn('tests/test_payroll.js',m.javascript())
        self.assertIn(b'  payroll/schema.py\n', m.manifest())
        self.assertIn(b'  deploy/install-staff.sql\n', m.manifest())
        self.assertEqual(m.h.sha(m.installer('payroll')), m.PAYROLL_PIN)

    def test_old_image_and_receipt(self):
        m = self.m
        path = self.out / 'code-c83fba9.json'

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
        self.assertRegex(json.loads((self.out / 'clone.json').read_bytes())['name'], r'^staff_v7_[0-9a-f]{12}$')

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
            ('templates/', b'templates/drift.html\n', '模板'),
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
        m.restore('staff_v7_abcdef012345', dict(source='1', oid='2', meta=b'meta'))
        m.h.admin.assert_called_once()
        sql = m.h.admin.call_args.args[0]
        self.assertTrue(sql.startswith('BEGIN;') and sql.endswith('COMMIT'))
        self.assertIn('RENAME TO staff_v8_failed_abcdef012345', sql)
        self.assertIn('staff_v7_abcdef012345 RENAME TO sms_platform', sql)


    def test_frozen_identity_and_metadata(self):
        m = self.m
        clone = dict(oid='2', source='1', meta=b'meta')
        for oid, live, meta in [('3','1',b'meta'), ('2','0',b'meta'), ('2','1',b'wrong')]:
            m.live_oid = Mock(return_value=live)
            m.frozen_oid = Mock(return_value=oid)
            m.h.dbmeta = Mock(return_value=meta)
            m.h.admin = Mock()
            with self.assertRaises(RuntimeError):
                m.restore('staff_v7_abcdef012345', clone)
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

    def test_execution_policy(self):
        m = self.m
        m.h.maintenance_window = Mock(return_value=(100,2000))
        m.h.window = Mock()
        m.execution_policy(m.parse_args(['--switch']), 101)
        self.assertTrue(m.t.require_quiet)
        self.assertEqual((m.h.START,m.h.END),(100,2000))
        m.h.window.assert_called_once_with(1500)

    def test_password_delivery_expected_errors(self):
        error = ('[2026-12-28 00:06:37,123] ERROR in errors: Internal error id=0123456789abcdef\n'
                 'Traceback (most recent call last):\n'
                 '  File "/qa/app.py", line 1, in _password_file\n'
                 'ValueError\n')
        cases = ''.join(f'test_{engine} (test_password_delivery_policy.{cls}.test_{engine}) ... '
                        + (error * 3 if cls == 'Delivery' else '') + 'ok\n'
                        for cls in ('Delivery', 'StaffPasswords') for engine in ('postgres', 'sqlite'))
        log = cases + 'Ran 4 tests in 285.407s\n\nOK\n'
        self.m.validate_passwords(log)
        for bad in (log.replace('ValueError', 'RuntimeError', 1),
                    log.replace('ValueError\n', '', 1),
                    log.replace('ValueError\nok', 'ok', 1),
                    log.replace('0123456789abcdef', 'invalid', 1),
                    log.replace(' ... ok', ' ... ' + error + 'ok', 1)):
            with self.assertRaises(RuntimeError):
                self.m.validate_passwords(bad)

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
        for bad in (cases+cases, cases.split('\n',1)[1], cases.replace(' ... ok',' ... skipped'),
                    cases.replace(' ... ok',' ... FAIL',1), cases.replace(' ... ok',' ... ',1)):
            with self.assertRaises(RuntimeError):
                self.m.validate_passwords(bad+summary)

    def test_cli_failed_zero_only_with_successful_fixture(self):
        m = self.m
        case = '(test_cli_policy.Maintenance.test_mail_maintenance_no_delivery) ... ok'
        log = '\n'.join([case, 'HEALTHY 0', 'FAILED 0',
                '(test_payroll_policy.FixedBonus.test_country_locked_commissions_and_legacy_reads) ... ok',
                "a ... skipped 'PostgreSQL snapshot only'", "b ... skipped 'requires PostgreSQL'",
                "c ... skipped 'checkout test requires git'", 'Ran 241 tests in 154.139s', '', 'OK (skipped=3)'])
        self.assertEqual(len(m.validate_python(log)), 3)
        m.validate_python(log.replace('FAILED 0\n', ''))
        for bad in ('FAILED', 'FAILED 1', 'FAILED 00', 'FAILED 0 extra', 'FAILED (errors=1)',
                    'FAILED 0\nFAILED 0', 'FAILED 0\nFAILED (failures=1)', 'ERROR: test_x',
                    'FAIL: test_x', 'test_x (x.test_x) ... ERROR'):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                m.validate_python(log.replace('FAILED 0', bad))
        for key in (case, 'requires PostgreSQL', '241', 'OK (skipped=3)'):
            with self.assertRaises(RuntimeError):
                m.validate_python(log.replace(key, 'unexpected'))

    def test_rehearsal_requires_two_installs_and_stable_history(self):
        m = self.m
        m.history = Mock(return_value=b'same')
        m.contracts = Mock()
        def run(data,role='sms_user'):
            if data.startswith(b'SELECT module,version'):
                return b'staff|8|t2\n'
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
        for upgraded, version, residual in [(True, b'1,2,3,4,5,6,7|2|3|t', b't'), (False, b'1,2,3,4,5,6,7|2|3|t', b'f'),
                                            (False, b'1,2,3,4,5,6,7|2|2|t', b't')]:
            query = Mock(side_effect=[b''] * 4 + [version, residual])
            with self.assertRaises(RuntimeError):
                m.contracts(query, upgraded)
        query = Mock(side_effect=[b''] * 4 + [b'1,2,3,4,5,6,7|2|3|t', b't'])
        m.contracts(query, False)
        for i, module in enumerate(('staff', 'cases', 'payroll')):
            self.assertEqual(query.call_args_list[i].args, (m.contract(module, m.BASE), 'sms_runtime'))
        guard = query.call_args_list[-1].args[0]
        self.assertIn(b"staff_apply_capture_tokens') IS NULL",guard)
        self.assertIn(b"staff_duty_schedules') IS NOT NULL",guard)
        for token in (b'schedule_unbind', b'staff_duty_one_pending', b'DELETE', b'TRUNCATE'):
            self.assertIn(token, m.contract('staff'))
        query = Mock(side_effect=[b''] * 4 + [b'1,2,3,4,5,6,7,8|2|3|t', b't'])
        invalid = Mock(side_effect=[b'']*4 + [b'1,2,3,4,5,6,7,8|2|3|t', b'f'])
        with self.assertRaisesRegex(RuntimeError,'实拍表权限'):
            m.contracts(invalid, True)
        self.assertIn(b'DELETE,TRUNCATE',invalid.call_args.args[0])
        m.contracts(query, True)
        for i, module in enumerate(('staff','cases','payroll')):
            self.assertEqual(query.call_args_list[i].args, (m.contract(module), 'sms_runtime'))

    def test_offline_checker_has_no_production_endpoint(self):
        m = self.m
        m.check_output = Mock()
        m.replica_command = Mock(return_value=b'checked')
        m.t.NEW = 'sha256:'+'b'*64
        m.offline_modules('a'*64, self.out)
        script = m.replica_command.call_args.kwargs['data']
        self.assertNotIn(b'docker compose', script)
        self.assertNotIn(b'/opt/sms-platform', script)
        command = m.replica_command.call_args.args[0]
        self.assertIn('container:'+'a'*64,command)
        self.assertIn('TEST_POSTGRES_URL=postgresql://sms_runtime@127.0.0.1:5432/sms_platform',command)
        self.assertIn('--read-only',command)
        compile(script,'checker','exec')
        with self.assertRaises(RuntimeError):
            m.offline_modules('not-a-container',self.out)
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
        receipt = self.out / 'code-c83fba9.json'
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
        self.prepare_fixture(False)

    def test_prepare_retags_verified_candidate_and_repeats_qa(self):
        self.prepare_fixture(True)

    def prepare_fixture(self, reuse):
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
        m.capacity = m.ports = Mock()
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
        m.reuse_image = Mock(return_value='sha256:'+'b'*64)
        with patch.object(m.subprocess,'run') as logged:
            m.execute(m.parse_args(['--prepare']+(['--reuse-candidate'] if reuse else [])),Mock())
        self.assertEqual(m.reuse_image.call_count,int(reuse))
        if reuse:
            h.run.assert_any_call('docker','tag',m.t.NEW,m.tags()[0])
            self.assertIn(m.t.NEW,(m.t.D/'build.log').read_text())
        calls = [c.args[0] for c in logged.call_args_list]
        self.assertEqual(sum('build' in cmd for cmd in calls), int(not reuse))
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
        for flag, value in (('--memory', '4g'), ('--shm-size', '1g'),
                            ('--cpus', '1'), ('--network', 'none')):
            with self.subTest(flag=flag):
                self.assertEqual(options.count(flag), 1)
                self.assertEqual(options[options.index(flag) + 1], value)
        self.assertIn('test_agent_sort', browser.args[0])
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
        record = dict(image=m.t.NEW, versions=dict(staff=8,cases=2,payroll=3),
                      baseline=dict(staff=7,cases=2,payroll=3),mail_billing='b'*64,
                      dump=digest, migration=[m.STAFF_PIN,m.STAFF_PIN], pg='160015', history='a'*64)
        path = self.out/'rehearsal.json'
        path.write_text(json.dumps(record))
        m.check_rehearsal()
        for change in (dict(image=OLD), dict(baseline=dict(staff=7,cases=2,payroll=2)), dict(migration=[m.PAYROLL_PIN]),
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
            self.assertEqual([c.args[0] for c in m.h.https.call_args_list], ['/'+p for p in m.STATIC_PROBES])
        self.assertEqual(m.h.run.call_args_list[1].args[-2:], ('nginx','-T'))
        self.assertTrue(m.h.run.call_args.args[-1].endswith('/empleado'))
        m.h.run.side_effect = [b'demo.test', b'config', normal, employee]
        m.h.https.side_effect = lambda path: (b'stale' if path.endswith('/core/download.js')
                                             else m.h.ref(m.TARGET, path[1:]))
        with patch.object(m.h,'ref',side_effect=lambda rev,path:path.encode()), self.assertRaisesRegex(RuntimeError, 'download.js'):
            m.verify_https(m.TARGET)
        m.h.run.side_effect = [b'demo.test', b'config', normal, normal]
        with self.assertRaisesRegex(RuntimeError, 'empleado'):
            m.verify_https(m.TARGET)

    history_tables = (
        b'users module_migrations payroll_lead_configs payroll_lead_daily_marks staff_capture_tokens '
        b'staff_profiles staff_attachments staff_duty_schedules staff_duty_change_requests staff_bindings staff_handover_log staff_profile_change_requests '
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
                query = Mock(side_effect=[b'', b'0', b'staff|8|now', catalog, b'\n'.join(changed), mail])
                with self.assertRaisesRegex(RuntimeError, '历史数据变化'):
                    m.migrate(query, self.out, rehearsal=False, baseline=frozen)
                self.assertEqual([c.args for c in query.call_args_list if len(c.args) == 1],
                                 [(m.installer('staff'),)])

    def test_history_hashes_full_staff_v7_and_hashes_all_payroll_v3_columns(self):
        m = self.m
        tables = self.history_tables
        query = Mock(side_effect=[b'\n'.join(k+b'|t' for k in tables), (b'1|'+b'a'*64+b'\n')*len(tables),
                                  b'0|0|0|0|0|0|0\n'+b'f'*32+b'\n'])
        m.history(query)
        sql = query.call_args_list[1].args[0]
        self.assertIn(b"relname <> 'staff_apply_capture_tokens'",query.call_args_list[0].args[0])
        self.assertIn(b'REPEATABLE READ READ ONLY',sql)
        self.assertIn(b'FROM public."staff_handover_log"', sql)
        for name in (b'payroll_lead_configs', b'payroll_lead_daily_marks'):
            self.assertIn(b'record_send(r)) d FROM public."' + name + b'"', sql)
        self.assertNotIn(b"module='payroll'", sql)
        self.assertIn(b"module='staff' AND version=8",sql)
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
        stamp = b'staff|8|b\n'
        query = Mock(side_effect=[b'', b'0', stamp, b'', b'0',
                                  stamp.replace(b'8|b', b'8|c')])
        with self.assertRaisesRegex(RuntimeError, '登记异常'):
            m.migrate(query, self.out, rehearsal=True)
        sql, role = query.call_args_list[1].args
        self.assertEqual(role, 'sms_runtime')
        self.assertIn(b'public.staff_apply_capture_tokens', sql)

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

    def test_baseline_probes_require_download_asset_absent(self):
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
                                         ['/'+p for p in m.STATIC_PROBES if p != 'static/js/core/download.js'])
                    else:
                        with self.assertRaisesRegex(RuntimeError, '下载资源'):
                            m.verify_https(m.BASE)
                self.assertTrue(m.h.run.call_args.args[-1].endswith('/static/js/core/download.js'))

    def test_suite_is_pinned(self):
        m = self.m
        with patch.object(m.h, 'ref', return_value=b'test_watch_performance)'):
            with self.assertRaisesRegex(RuntimeError, '测试入口'):
                m.regression_suite()

    def browser_log(self):
        import ast
        m = self.m
        lines = ['=> 11 passed, 0 failed','VOICE_SMOKE_OK=1']
        modules = [Path(p).stem for p in m.h.git('ls-tree','-r','--name-only',m.TARGET,'tests').decode().splitlines()
                   if Path(p).match('tests/test_*browser.py')]
        for mod in modules+['test_user_filters','test_agent_sort','test_language_regression']:
            tree = ast.parse(m.h.ref(m.TARGET,'tests/'+mod+'.py'))
            for cls in tree.body:
                if isinstance(cls,ast.ClassDef):
                    for method in cls.body:
                        if isinstance(method,ast.FunctionDef) and method.name.startswith('test_'):
                            lines.append(f'{method.name} ({mod}.{cls.name}.{method.name}) ... ok')
        self.assertEqual(len(lines)-2,21)
        log = '\n'.join(lines+['Ran 21 tests in 170.000s','','OK'])
        return log

    def test_browser_logs_require_named_cases(self):
        m = self.m
        log = self.browser_log()
        m.validate_browser(log)
        for result in ('skipped', 'ERROR', 'FAIL', 'unknown'):
            with self.assertRaises(RuntimeError):
                m.validate_browser(log.replace(' ... ok', ' ... '+result, 1))
        for missing in ('test_screen_mode_browser','test_agent_sort','test_group_lead_browser','test_staff_onboarding_browser',
                        'test_language_regression','test_work_watch_browser','VOICE_SMOKE_OK=1','Ran 21'):
            with self.assertRaises(RuntimeError):
                m.validate_browser(log.replace(missing,'other'))

    def test_module_output_requires_all_three_and_paused_mail(self):
        lines = [
            "只读、PG版本、运行账户匹配、非超级用户 ('on', '160015', True, True)",
            "数据库字节数、临时文件数及字节数、死锁次数（统计重置以来） (1600, 2, 3, 0)",
            "邮箱全部暂停 True", "无效索引数 0",
            "工资逐日明细账 v3 字段、外键、索引与最小权限检查通过",
            "分案与回款 v2 权限、规则冻结及去重索引检查通过",
            "staff_apply_capture_tokens 缺少字段 [] 缺少权限 [] 额外权限 []",
            "档案 v8 全部字段、权限及索引契约通过",
            "档案字段、表权限和五项索引检查 True",
            "证件密钥格式及分机密钥区分检查 True", "ROLLBACK",
        ]
        self.m.check_output(lines)
        for i in range(len(lines)):
            with self.subTest(missing=lines[i]), self.assertRaises(RuntimeError):
                self.m.check_output(lines[:i]+lines[i+1:])

    def test_restore_only_in_disposable_postgres(self):
        m = self.m
        cid = 'a'*64
        m.t.NEW = 'candidate'
        (self.out/'before.dump').write_bytes(b'dump')
        m.capacity = m.h.wait_for = Mock()
        m.h.ref = Mock(return_value=m.h.ref(m.TARGET,'deploy/staff-snapshot.sql'))
        m.h.run = Mock(return_value=cid.encode())
        m.h.inspect = Mock(side_effect=[
            [dict(Image='pg',Mounts=[dict(Source='/data',Destination='/var/lib/postgresql/data')])],
            [dict(HostConfig=dict(NetworkMode='none',Binds=[],PortBindings={}))]])
        m.h.sql = Mock(side_effect=AssertionError)
        m.offline_modules = Mock()
        m.migrate = Mock(return_value='c'*64)
        queries = []
        def replica(cmd, *, data=None, stdin=None, timeout=None):
            self.assertEqual(cmd[:4],['docker','exec','-i',cid])
            if 'pg_restore' in cmd:
                self.assertEqual(stdin.read(),b'dump')
                self.assertNotIn('--no-acl',cmd)
                return
            queries.append(data)
            if data.startswith(b'SHOW'):
                return b'160015'
            if b'module_migrations' in data:
                return b'1,2,3,4,5,6,7|2|3|t'
            if b'email_config' in data:
                return b'1|2|0|0|0|0|0\n'+b'a'*32+b'\n'
        m.replica_command = replica
        with patch.object(m.subprocess,'run') as cleanup:
            m.restore_and_verify(self.out,'d'*64)
        self.assertIn('none',m.h.run.call_args.args)
        m.offline_modules.assert_called_once_with(cid,self.out)
        cleanup.assert_called_once_with(['docker','rm','-fv',cid],timeout=60,check=True,
                                       stdout=m.subprocess.DEVNULL,stderr=m.subprocess.DEVNULL)
        self.assertTrue(queries[-1].startswith(b'SET default_transaction_read_only=on;'))
        m.migrate.assert_called_once_with(unittest.mock.ANY,self.out,rehearsal=True)
        self.assertEqual(sum(b'email_config' in q for q in queries),1)
        self.assertNotRegex(b' '.join(queries),rb'(?i)(CREATE|ALTER|DROP)\s+(TABLE|DATABASE)')
        self.assertEqual(json.loads((self.out/'rehearsal.json').read_text())['versions'],
                         dict(staff=8,cases=2,payroll=3))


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

    def test_candidate_rollback_tags_and_manifest_must_match(self):
        m = self.m
        m.t.D = self.out
        m.t.NEW = 'sha256:'+'a'*64
        m.OLD = OLD
        m.manifest = Mock(return_value=b'pinned')
        manifest = self.out/'manifest.sha256'
        manifest.write_bytes(b'pinned')
        for pair in ((OLD,OLD),(m.t.NEW,m.t.NEW)):
            m.h.run = Mock(side_effect=[i.encode() for i in pair])
            with self.assertRaisesRegex(RuntimeError,'标签'):
                m.verify_image()
        m.h.run = Mock(side_effect=[m.t.NEW.encode(),OLD.encode(),b''])
        manifest.write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError,'清单'):
            m.verify_image()

    def test_reuse_requires_signed_unspent_image_and_current_script(self):
        m = self.m
        self.assertTrue(m.parse_args(['--prepare','--reuse-candidate']).reuse_candidate)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            m.parse_args(['--switch','--reuse-candidate'])
        m.OLD = OLD
        m.RECEIPT = self.out / m.RECEIPT.name
        directory = self.out / (m.PREFIX+'abcdefgh')
        directory.mkdir(mode=0o700)
        m.verify_image = Mock()
        image = 'sha256:'+'b'*64
        payload = dict(base=m.BASE, target=m.TARGET, rollback=OLD, image=image,
                       directory=directory.name, EVIDENCE_OK=1, script=m.h.sha(SCRIPT.read_bytes()))

        def save(**updates):
            data = m.sign({**payload, **updates}, m.RECEIPT)
            m.RECEIPT.write_text(json.dumps(data))
            m.RECEIPT.chmod(0o600)

        for updates in (dict(image=OLD), dict(rollback=image), dict(target=m.BASE),
                        dict(directory='../tmp'), dict(script='stale'), dict(EVIDENCE_OK=True)):
            save(**updates)
            with self.assertRaises(RuntimeError):
                m.reuse_image()
        save()
        self.assertEqual(m.reuse_image(),image)
        self.assertEqual((m.t.D,m.t.NEW),(directory,image))
        (directory/'switch-used').touch()
        with self.assertRaises(RuntimeError):
            m.reuse_image()
        m.verify_image.assert_called_once_with()

    def test_verify_target_includes_all_templates_and_asset_bytes(self):
        m = self.m
        m.h.APP = 'fixture'
        files = {path:m.h.ref(m.TARGET,path) for path in
                 (*m.PYTHON_FILES,*m.TEMPLATES,*m.STATIC,'deploy/check-db-modules.sh',*(f'deploy/install-{k}.sql' for k in m.SQL_PINS))}
        m.h.ref = Mock(side_effect=lambda rev,path: files[path])
        m.contracts = m.dbcheck = Mock()
        m.h.run = Mock(side_effect=lambda *args: m.h.sha(
            Path(args[-1].removeprefix('/app/')).read_bytes()).encode())
        m.verify_target()
        checked = {call.args[-1] for call in m.h.run.call_args_list}
        self.assertTrue({'/app/'+p for p in (*m.TEMPLATES,*m.STATIC)} <= checked)
        for name in m.TEMPLATES:
            real = m.h.run.side_effect
            with patch.object(m.h,'run',side_effect=lambda *a: b'wrong' if a[-1]=='/app/'+name else real(*a)):
                with self.assertRaisesRegex(RuntimeError,'目标镜像'):
                    m.verify_target()

    def test_invalid_module_launcher_and_deadlocks(self):
        m = self.m
        m.replica_command = Mock()
        source = m.h.ref(m.TARGET,'deploy/check-db-modules.sh')
        with patch.object(m.h,'ref',return_value=source.replace(b'--local-test',b'--different')):
            with self.assertRaisesRegex(RuntimeError,'入口'):
                m.offline_modules('a'*64,self.out)
        m.replica_command.assert_not_called()
        with self.assertRaisesRegex(RuntimeError,'死锁'):
            m.check_output(['死锁次数 (1, 2, 3, 1)'],False)

    def test_combined_logs_match_target_and_reject_missing_or_failed_cases(self):
        # Collect case names only. Never execute the target suite or contact its databases.
        import re
        m = self.m
        suite = m.regression_suite().decode()
        groups = re.findall(r'cases\+?=\(([^)]+)\)',suite)
        modules = [mod for group in groups for mod in group.split()]
        self.assertIn('node --test tests/*.js',suite)
        self.assertIn('python -B -m unittest -bv',suite)
        # Parse the pinned sources without importing Flask, Playwright or database drivers.
        import ast
        tests = []
        for module in modules:
            tree = ast.parse(m.h.ref(m.TARGET, 'tests/'+module+'.py'))
            for cls in tree.body:
                if not isinstance(cls, ast.ClassDef):
                    continue
                methods = {f.name for f in cls.body if isinstance(f,ast.FunctionDef)
                           and f.name.startswith('test_')}
                if any(ast.unparse(base).endswith('PolicyTest') for base in cls.bases):
                    methods.update(('test_postgres','test_sqlite'))
                tests.extend(f'{module}.{cls.name}.{method}' for method in sorted(methods))
        self.assertEqual(len(set(tests)),241)
        self.assertEqual(len(tests),241)

        skips = {'test_filter_consistency.SnapshotTest.test_sqlite':'PostgreSQL snapshot only',
                 'test_voice_reports_audit.VoiceAudit.test_sqlite':'requires PostgreSQL',
                 'test_staff_release_policy.StaffRelease.test_exit_trap_restores_both_workers_and_keeps_overlay':
                     'checkout test requires git'}
        lines = ['# tests 48','# pass 48','# fail 0','# skipped 0']
        for path in m.javascript():
            if not path.startswith('tests/'):
                continue
            lines.extend('# Subtest: '+title for title in re.findall(
                r"""(?m)^\s*test\(\s*['"\x60](.+?)['"\x60]\s*,""",m.h.ref(m.TARGET,path).decode()))
        for name in tests:
            status = 'skipped '+repr(skips[name]) if name in skips else 'ok'
            lines.append(f'{name.split(".")[-1]} ({name}) ... {status}')
        self.assertEqual(sum(' ... skipped ' in line for line in lines),3)
        log = '\n'.join(lines+['Ran 241 tests in 154.139s','','OK (skipped=3)'])
        passwords = ''.join(f'test_{e} (test_password_delivery_policy.{c}.test_{e}) ... ok\n'
                            for c in ('Delivery','StaffPasswords') for e in ('postgres','sqlite'))
        passwords += 'Ran 4 tests in 285.407s\n\nOK\n'
        browser = self.browser_log()
        result = m.validate_logs(log,browser,passwords)
        self.assertEqual((result['js'],result['python_passed'],result['chromium'],result['passwords']),
                         (48,238,21,4))
        for key in ('test_staff_onboarding_policy.StaffV8Upgrade.test_postgres',
                    'test_staff_documents_policy.StaffDocuments.test_sqlite',
                    'test_agent_scope_regression.FiveMemberScope.test_postgres',
                    'test_group_lead_policy.GroupLeadTest.test_sqlite',
                    'test_impersonation_policy.Switch.test_postgres',
                    'test_staff_attachments_policy.CaptureRetention.test_sqlite',
                    'test_schedule_policy.Duty.test_postgres','# pass 48','Ran 241 tests'):
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                m.validate_logs(log.replace(key,'missing'),browser,passwords)
        for bad in ('not ok 1 - x','# fail 1','FAILED (errors=1)','ERROR: test_case'):
            with self.assertRaises(RuntimeError):
                m.validate_logs(bad+'\n'+log,browser,passwords)

    def test_switch_cli_consumes_evidence_without_rebuild(self):
        m = self.m
        h = m.h
        m.t.D = self.out
        m.OLD = OLD
        m.prepare = Mock(side_effect=AssertionError)
        m.workspace = m.bind_old = m.capacity = m.ports = m.verify_https = m.dbcheck = Mock()
        m.keep_backup, m.t.deployment_locks, m.t.health = Mock(), Mock(), Mock()
        m.t.config = Mock(return_value={})
        m.mx_digest = Mock(return_value=b'mx')
        m.gate = Mock(return_value=b'snapshot')
        m.verify_image = Mock()
        h.snapshot = m.contracts = Mock()
        h.verify = Mock(return_value='baseline')
        h.run = Mock(return_value=b'/dev/pts/1\n')
        h.maintenance_window = Mock(return_value=(0,2**40))
        m.switch = Mock()
        m.evidence = Mock(side_effect=RuntimeError('unsigned'))
        with patch.dict(os.environ,TMUX='session'), patch.object(m.sys,'stdin') as stdin, \
                patch.object(m.os,'ttyname',return_value='/dev/pts/1'):
            stdin.isatty.return_value = True
            with self.assertRaisesRegex(RuntimeError,'unsigned'):
                m.execute(m.parse_args(['--switch']),Mock())
            m.switch.assert_not_called()
            m.evidence.side_effect = None
            m.execute(m.parse_args(['--switch']),Mock())
        self.assertEqual(m.keep_backup.call_args.args[0], m.switch.call_args.args[0])
        self.assertIsInstance(m.keep_backup.call_args.args[1], int)
        h.run.assert_any_call('bash','deploy/backup-verified.sh',timeout=1100)
        with self.assertRaises(FileExistsError):
            m.consume_evidence(m.switch.call_args.args[0])
        m.verify_image.assert_called_once()
        m.switch.assert_called_once()
        self.assertTrue((self.out/'switch-used').exists())
        self.assertTrue(m.t.require_quiet)
        self.assertFalse(any('build' in c.args for c in h.run.call_args_list))
