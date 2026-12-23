"""Offline checks for the 4824b11 -> 823f064 migration and rollback."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import types
import unittest
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'deploy/release-823f064.py'
BASE = '4824b118d374cbade84e0def1e3d3983d1e92c27'
TARGET = '823f0640268c2ec4480093319472f5f9aed0f4d4'
OLD = 'sha256:2e2de218299402253562002307057731f77942023eae9cb3ed076559da0a3eb9'


class StaffV3Cutover(unittest.TestCase):
    def setUp(self):
        self.m = m = types.ModuleType('release')
        exec(compile(SCRIPT.read_bytes(), str(SCRIPT), 'exec'), vars(m))
        self.assertEqual((m.BASE, m.TARGET, m.OLD), (BASE, TARGET, OLD))
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_real_git_scope_and_rollback_tag(self):
        if not shutil.which('git') or not (ROOT / '.git').exists():
            self.skipTest('requires release git history')
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(ROOT)
        m = self.m
        m.load()
        self.assertEqual((m.h.BASE, m.t.B, m.t.OLD), (BASE, BASE, OLD))
        m.t.D = Path(m.PREFIX + 'abcdefgh')
        self.assertEqual(m.tags()[1], 'sms-local:rollback-4824b11-abcdefgh')
        self.assertEqual(len(m.h.static_files), 14)
        manifest = m.manifest()
        for path in m.h.static_files:
            self.assertIn(f'{m.h.sha(m.h.ref(TARGET, path))}  {path}\n'.encode(), manifest)
        with patch.object(m.h, 'git', return_value=b'976971b'):
            with self.assertRaisesRegex(RuntimeError, '4824b11'):
                m.workspace()

    def test_reject_stale_receipt_before_using_candidate(self):
        m = self.m
        m.BACKUP = self.out
        m.RECEIPT = self.out / 'receipt.json'
        m.h = Mock()
        m.t = Mock()

        def check(ok, message):
            if not ok:
                raise RuntimeError(message)

        m.h.check.side_effect = check
        receipt = dict(EVIDENCE_OK=1, directory=m.PREFIX + 'abcdefgh', image='sha256:' + 'a' * 64,
                       target=TARGET, base=BASE, rollback=OLD)
        m.receipt = Mock(return_value=receipt)
        for change in (dict(base='976971b'), dict(rollback='sha256:' + 'c' * 64), dict(EVIDENCE_OK=0)):
            with self.subTest(change=change):
                m.RECEIPT.write_text(json.dumps({**receipt, **change}))
                with self.assertRaisesRegex(RuntimeError, '阶段 0 版本不符'):
                    m.evidence({}, b'mx')
        m.receipt.assert_not_called()
        m.RECEIPT.write_text(json.dumps(receipt))
        m.evidence({}, b'mx')
        m.receipt.assert_called_once_with({}, b'mx')

    def simulate(self, failure):
        m = self.m
        h = m.h = Mock(DC=[], UP=[], SERVICES=['worker', 'watch'], FOUR=['app', 'worker', 'watch', 'nginx'], phase='test')
        t = m.t = Mock(NEW='candidate')
        h.check.side_effect = self.assertTrue
        h.inspect.return_value = [{'Image': 'ng'}]
        h.sql.return_value = h.snapshot.return_value = t.guarded_snapshot.return_value = b'ok'
        h.verify.return_value = 'baseline'
        t.config.return_value = 'config'

        def run(*args):
            if 'config' in args:
                return b'{"services":{"nginx":{"image":"ng"},"app":{},"db":{}}}'
            if 'image' in args:
                return b'ng'
            if 'sha256sum' in args:
                return b'mx'
            return b''

        h.run.side_effect = run
        h.git.return_value = (BASE if failure == 'before' else TARGET).encode()
        for name in ('gate', 'verify_image', 'retained_digest', 'freeze', 'installer', 'isolated',
                     'dbcheck', 'observe', 'workspace', 'restore'):
            setattr(m, name, Mock(return_value=b'ok'))
        m.contracts = Mock(side_effect=lambda v: f'contract-{v}')
        m.retained_digest.return_value = 'digest'
        m.freeze.return_value = dict(oid=1, source=2)
        trace = Mock()
        for name, action in [('restore', m.restore), ('sql', h.sql), ('git', h.git), ('web', h.start_web)]:
            trace.attach_mock(action, name)
        if failure == 'before':
            m.freeze.side_effect = RuntimeError('before')
        else:
            m.observe.side_effect = RuntimeError('observe')
            if failure == 'restore':
                m.restore.side_effect = RuntimeError('restore')
        with patch('signal.signal'), self.assertRaisesRegex(RuntimeError, failure):
            m.switch(self.out, 'baseline', 'config', b'mx', b'ok', Mock(), 'digest')
        return trace.mock_calls

    def test_before_migration_no_database_swap(self):
        self.simulate('before')
        self.m.restore.assert_not_called()
        self.m.h.start_web.assert_called_once_with(OLD)

    def test_observation_failure_restores_v2_before_code_and_image(self):
        calls = self.simulate('observe')
        m = self.m
        m.restore.assert_called_once_with(m.freeze.call_args.args[0], m.freeze.return_value)
        positions = [calls.index(event) for event in (
            call.web('candidate'), call.restore(*m.restore.call_args.args),
            call.sql('contract-2', role='sms_runtime'), call.git('reset', '--keep', BASE), call.web(OLD),
        )]
        self.assertEqual(positions, sorted(positions))
        m.t.health.assert_called_with(OLD, b'mx')
        m.h.verify.assert_called_with(BASE, 'baseline')
        m.dbcheck.assert_called_with()

    def test_restore_failure_never_starts_old_image(self):
        calls = self.simulate('restore')
        self.assertNotIn(call.git('reset', '--keep', BASE), calls)
        self.m.h.start_web.assert_called_once_with('candidate')

    def test_verbose_sqlstate_without_stderr_or_arguments(self):
        m = self.m
        m.h = Mock(phase='迁移前 cases v1 契约')
        exc = subprocess.CalledProcessError(
            3, ['docker', 'exec', 'secret'], stderr=(
                b'NOTICE: example\nERROR:  42P01: relation "private" does not exist\n'
                b'DETAIL: phone=123456 token=secret\nCONTEXT: SQL statement "SELECT private"'
            ))
        m.restore_and_verify = Mock(side_effect=exc)
        with self.assertRaises(subprocess.CalledProcessError):
            m.rehearsal(self.out, 'digest')
        path, data, mode = m.h.atomic.call_args.args
        self.assertEqual((path, mode), (self.out / 'rehearsal-error.json', 0o600))
        self.assertEqual(json.loads(data), dict(step=m.h.phase, sqlstate='42P01',
                                                error='undefined_table', exit_code=3))
        for word in ('private', 'secret', '123456', 'SELECT'):
            self.assertNotIn(word, str(m.h.print.call_args))

    def test_diagnostic_never_guesses_sqlstate(self):
        m = self.m
        m.h = Mock(phase='pg_restore')
        exc = subprocess.CalledProcessError(1, ['docker'], stderr=b'DETAIL: SQLSTATE 42501 secret')
        self.assertIsNone(m.diagnostic(exc)['sqlstate'])
        self.assertEqual(m.diagnostic(subprocess.TimeoutExpired('cmd', 1))['error'], 'timeout')
        exc.stderr = b'ERROR:  42501: sensitive details'
        self.assertEqual(m.diagnostic(exc)['error'], 'insufficient_privilege')

    def test_reject_pre_cases_or_wrong_staff_dump_without_ddl(self):
        m = self.m
        m.h = Mock()
        m.h.check.side_effect = self.assertTrue
        for value in (b'2|\n', b'3|1\n', b'2|2\n'):
            query = Mock(return_value=value)
            with self.assertRaisesRegex(AssertionError, '已验证备份'):
                m.rehearse_schema(query)
            query.assert_called_once()

    def test_rehearsal_checks_all_contracts_and_snapshots_twice(self):
        m = self.m
        m.h = Mock()
        m.h.check.side_effect = self.assertTrue
        m.h.sha.side_effect = lambda data: data
        m.h.ref.return_value = b'mail'
        m.installer = Mock(return_value=b'migration')
        m.contract_parts = Mock(side_effect=lambda v: (f'v{v}'.encode(), b'cases', b'permissions'))
        query = Mock(side_effect=lambda sql, *args: b'2|1\n' if b'module_migrations' in sql else b'ok')
        self.assertEqual(m.rehearse_schema(query), b'okok')
        self.assertEqual(m.contract_parts.call_args_list, [call(2), call(3), call(3)])
        self.assertEqual(query.call_args_list.count(call(b'migration')), 2)
        for sql in (b'cases', b'permissions'):
            self.assertEqual(query.call_args_list.count(call(sql, 'sms_runtime')), 3)
        for sql in (m.HISTORY, b'mail'):
            self.assertEqual(query.call_args_list.count(call(sql)), 3)

    def test_restore_preserves_acl_and_uses_verbose_psql(self):
        m = self.m
        m.h = Mock(LIVE='sms_platform')
        m.h.check.side_effect = self.assertTrue
        m.h.inspect.side_effect = [[{'Image': 'pg'}], [{'HostConfig': dict(
            NetworkMode='none', Binds=[], PortBindings={})}]]
        m.h.run.return_value = b'a' * 64
        m.capacity = Mock()
        m.replica_command = Mock(side_effect=[b'160015', b'', subprocess.CalledProcessError(1, ['docker'])])
        m.rehearse_schema = Mock()
        (self.out / 'before.dump').touch()
        with patch.object(subprocess, 'run') as cleanup, self.assertRaises(subprocess.CalledProcessError):
            m.restore_and_verify(self.out, 'digest')
        version, role, restore = m.replica_command.call_args_list
        for command in (version, role):
            self.assertIn('VERBOSITY=verbose', command.args[0])
            self.assertIn('ON_ERROR_STOP=1', command.args[0])
        args = restore.args[0]
        self.assertIn('--exit-on-error', args)
        self.assertNotIn('--no-acl', args)
        self.assertNotIn('--no-owner', args)
        cleanup.assert_called_once()
        m.rehearse_schema.assert_not_called()
