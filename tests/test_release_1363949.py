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
SCRIPT = ROOT / 'deploy/release-1363949.py'
OLD = 'sha256:' + 'a' * 64


class PayrollRelease(unittest.TestCase):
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
        self.assertEqual(m.BASE, 'd9aa3e734bb1d244723bfcab56c4561f493c477b')
        self.assertEqual(m.TARGET, '276de21e387bf3144a632b6f17a892599bf726e2')
        self.assertEqual(m.PREFIX, 'payroll-276de21-')
        self.assertEqual(m.RECEIPT.name, 'payroll-276de21.json')
        self.assertEqual(set(m.changed_js()), {
            'static/js/language.js', 'static/js/pages/cases.js', 'static/js/pages/intervals.js',
            'static/js/pages/payroll.js', 'static/js/pages/users.js',
        })
        self.assertNotIn(b'account-stages.js', m.manifest())
        self.assertIn(b'  payroll/schema.py\n', m.manifest())
        with patch.object(m.h, 'git', return_value=m.TARGET.encode()), self.assertRaisesRegex(
            RuntimeError, '实际 HEAD'
        ):
            m.workspace()

    def test_old_image_and_receipt(self):
        m = self.m
        path = self.out / 'payroll-d9aa3e7.json'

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

    def test_rehearse_and_compare_each_install(self):
        m = self.m
        m.history = Mock(return_value=b'same')
        m.contracts = Mock()
        m.stages = Mock(return_value=b'3|A|1\n')
        query = Mock()
        m.migrate(query, self.out, rehearsal=True)
        self.assertEqual(
            [c.args[0] for c in query.call_args_list],
            [m.installer('payroll')] * 2,
        )
        self.assertEqual([c.args[1] for c in m.contracts.call_args_list], [False, True, True])
        self.assertEqual((self.out / 'unassigned.tsv').read_bytes(), b'3\tA\t1\n')
        m.history.side_effect = [b'a', b'a', b'b']
        with self.assertRaisesRegex(RuntimeError, '历史数据'):
            m.migrate(query, self.out, rehearsal=True)

    def test_rehearsal_bound_to_retained_backup(self):
        m = self.m
        m.t.D = self.out
        m.t.NEW = 'candidate'
        digest = m.h.sha(b'dump')
        dump = self.out / 'before.dump'
        dump.write_bytes(b'dump')
        dump.chmod(0o600)
        (self.out / 'before.dump.sha256').write_text(digest + '  backup.dump')
        (self.out / 'rehearsal.json').write_text(
            json.dumps(
                dict(
                    image=m.t.NEW,
                    versions=dict(staff=3, cases=2, payroll=2),
                    pg='160015',
                    dump=digest,
                    history='f' * 64,
                    migration=[m.PAYROLL_PIN] * 2,
                )
            )
        )
        m.check_rehearsal()
        dump.write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError, '备份'):
            m.check_rehearsal()

    def test_incompatible_dump_never_installs(self):
        m = self.m
        for versions in (b'3|2|2|t', b'3|2|1|f', b'3|2||t', b'2|1||t', b'3|1||f', b'3|1|1|t'):
            query = Mock(return_value=versions)
            with self.assertRaisesRegex(RuntimeError, '模块版本'):
                m.migrate(query, self.out, rehearsal=True)
            self.assertFalse(any(call.args[0] == m.installer('payroll') for call in query.call_args_list))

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
            else b'ng' if 'image' in args else b''
        )
        m.t = Mock(NEW='ng')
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
            'verify_payroll',
        ):
            setattr(m, name, Mock(return_value=b'online'))
        m.history = Mock(return_value=b'online')
        m.migrate.return_value = sha(b'online')
        m.freeze.return_value = dict(oid='2', source='1')
        if phase == 'restore':
            m.isolate.side_effect = RuntimeError('isolate')
        if phase == 'mark_open':
            def interrupted(out):
                (out / 'writes-open').write_text(m.TARGET)
                raise RuntimeError('mark_open')
            m.mark_open = interrupted
        else:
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
        self.assertTrue((self.out / 'writes-open').is_file())
        self.m.restore.assert_not_called()
        self.m.h.start_web.assert_not_called()
        self.assertFalse(any(c.args[0] == 'reset' for c in self.m.h.git.call_args_list))

    def test_reject_scope_drift(self):
        m = self.m
        git = m.h.git
        guard = m.h.ref(m.TARGET, 'deploy/staff-guard.py')
        for key, extra, reason in (
            (m.RULE_BASE, b'unexpected.py\n', '奖金规则'),
            ('*.sql', b'deploy/install-cases.sql\n', 'SQL'),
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

    def test_only_target_payroll_can_write(self):
        m = self.m
        sql = m.h.sql = Mock()
        target = m.installer('payroll')
        m.owner(target)
        sql.assert_called_once_with(target, write=True)
        sql.reset_mock()
        m.owner(m.installer('cases'))
        m.owner(m.installer('payroll', m.BASE))
        m.owner(target, 'sms_runtime')
        m.owner(target + b' ')
        self.assertEqual(sql.call_count, 4)
        self.assertFalse(any(c.kwargs.get('write') for c in sql.call_args_list))

    def test_snapshot_requires_v1_and_staff_rows(self):
        m = self.m
        query = Mock(return_value=b'')
        with self.assertRaisesRegex(RuntimeError, '历史摘要'):
            m.history(query)
        for table in ('payroll_daily_rates', 'payroll_unbind_rulings', 'payroll_adjustments',
                      'staff_profiles', 'staff_bindings'):
            self.assertIn(f'FROM {table} r'.encode(), query.call_args.args[0])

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
        m.restore('payroll_v1_abcdef012345', dict(source='1', oid='2', meta=b'meta'))
        m.h.admin.assert_called_once()
        sql = m.h.admin.call_args.args[0]
        self.assertTrue(sql.startswith('BEGIN;') and sql.endswith('COMMIT'))
        self.assertIn('RENAME TO payroll_failed_abcdef012345', sql)
        self.assertIn('payroll_v1_abcdef012345 RENAME TO sms_platform', sql)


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

    def test_only_reviewed_previous_receipt_can_be_reused(self):
        m = self.m
        m.OLD = m.PREVIOUS_ROLLBACK
        m.RECEIPT = self.out / 'receipt.json'
        saved = dict(script=m.PREVIOUS_SCRIPT, target=m.TARGET, base=m.BASE, EVIDENCE_OK=1,
                     directory=m.PREVIOUS_DIRECTORY, image=m.PREVIOUS_IMAGE, rollback=m.OLD,
                     files={'tests.log': 'checked'}, protected={'ses': 'checked'})
        for directory in (saved['directory'], m.PREFIX + '12345678'):
            (self.out / directory).mkdir(mode=0o700)
        m.receipt = Mock(side_effect=lambda *_: dict(saved, script='current', directory=m.t.D.name,
                                                     image=m.t.NEW, rollback=m.OLD))

        def check(**changes):
            m.h.atomic(m.RECEIPT, json.dumps({**saved, **changes}).encode())
            before = m.RECEIPT.read_bytes()
            m.evidence({}, b'mx')
            self.assertEqual(m.RECEIPT.read_bytes(), before)

        check()
        m.receipt.assert_called_once()
        check(script='current')
        for change in (dict(script='unknown'), dict(files={}), dict(protected={}), dict(EVIDENCE_OK=0),
                       dict(image=OLD), dict(directory=m.PREFIX + '12345678')):
            with self.assertRaises(RuntimeError):
                check(**change)
        m.OLD = OLD
        with self.assertRaises(RuntimeError):
            check(rollback=OLD)
