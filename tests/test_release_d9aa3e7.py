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
SCRIPT = ROOT / 'deploy/release-d9aa3e7.py'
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
            ['--execute', '--allow-any-time'],
            ['--execute', '--allow-active-staff'],
        ):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                m.parse_args(args)
        with patch.dict(os.environ, {'TMUX': ''}), self.assertRaisesRegex(RuntimeError, 'tmux'):
            m.execute(m.parse_args(['--execute']), Mock())

    def test_scope(self):
        m = self.m
        self.assertEqual(m.BASE, 'a8feb10c73c161374c1088b7085ef8501e7b9fe4')
        self.assertEqual(m.TARGET, 'd9aa3e734bb1d244723bfcab56c4561f493c477b')
        self.assertEqual(len(m.changed_js()), 7)
        self.assertNotIn(b'account-stages.js', m.manifest())
        self.assertIn(b'  payroll/schema.py\n', m.manifest())
        with patch.object(m.h, 'git', return_value=m.TARGET.encode()), self.assertRaisesRegex(
            RuntimeError, '实际 HEAD'
        ):
            m.workspace()

    def test_old_image_and_receipt(self):
        m = self.m
        path = self.out / 'code-a8feb10.json'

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
            [m.installer(n) for n in ('cases', 'payroll', 'payroll')],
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
                    versions=dict(staff=3, cases=2, payroll=1),
                    pg='160015',
                    dump=digest,
                    history='f' * 64,
                    migration=[m.h.sha(m.installer(n)) for n in ('cases', 'payroll')],
                )
            )
        )
        m.check_rehearsal()
        dump.write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError, '备份'):
            m.check_rehearsal()

    def test_incompatible_dump_never_installs(self):
        m = self.m
        for versions in (b'3|2||t', b'2|1||t', b'3|1||f', b'3|1|1|t'):
            query = Mock(return_value=versions)
            with self.assertRaisesRegex(RuntimeError, '模块版本'):
                m.migrate(query, self.out, rehearsal=True)
            self.assertFalse(any(call.args[0] == m.installer('cases') for call in query.call_args_list))

    def fail_at(self, phase):
        m = self.m
        m.OLD = OLD
        atomic = m.h.atomic
        h = m.h = Mock(DC=[], UP=[], FOUR=['app', 'worker', 'watch', 'nginx'], SERVICES=['worker', 'watch'])
        h.check.side_effect = self.assertTrue
        h.atomic = atomic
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
        m.freeze.return_value = dict(oid='2', source='1')
        if phase == 'restore':
            m.isolate.side_effect = RuntimeError('isolate')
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
