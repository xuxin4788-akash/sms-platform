"""Exercise the pinned release state machine without a production host."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import types
import unittest
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'deploy/release-cases-a59c15f.py'
BASE = 'f19e0e5c4a177794c43732fce43fa12d4a46a9c4'
IMAGE_SOURCE = 'c82b2c600b622eeeef393d0b2ce028b2859da243'
TARGET = 'a59c15f31e84acc943d080afa01485e48a2e374b'


class CasesCutover(unittest.TestCase):
    def setUp(self):
        self.m = m = types.ModuleType('release')
        exec(compile(SCRIPT.read_bytes(), str(SCRIPT), 'exec'), vars(m))
        self.assertEqual(m.TARGET, TARGET)
        self.assertEqual(m.BASE, BASE)
        if not shutil.which('git') or not (ROOT / '.git').exists():
            self.skipTest('requires release git history')
        previous = os.getcwd()
        os.chdir(ROOT)
        self.addCleanup(os.chdir, previous)
        m.load()
        self.h, self.t = m.h, m.t
        self.h.print = Mock()
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_production_checkout_and_image_are_pinned_separately(self):
        h, t = self.h, self.t
        self.assertEqual((h.BASE, t.B), (BASE, BASE))
        self.assertEqual(t.OLD, 'sha256:544453447338e9a16242ee53130fda7764f5deb749484c3123d659a47f289db7')
        t.D = self.tmp / (self.m.PREFIX + 'abcd1234')
        self.assertEqual(self.m.tags()[1], 'sms-local:rollback-f19e0e5-abcd1234')
        h.git('diff', '--quiet', IMAGE_SOURCE, BASE, '--', '.', ':!deploy', ':!tests')
        for head in (IMAGE_SOURCE, TARGET):
            with patch.object(h, 'git', side_effect=[b'main', head.encode()]):
                self.assertRaisesRegex(RuntimeError, '生产基线错误', h.clean)

    def test_pins_and_target_manifest(self):
        data = self.m.manifest()
        for name in ('deploy/install-cases.sql', 'tests/test_modal.js', 'static/js/pages/account-stages.js'):
            self.assertIn((self.h.sha(self.h.ref(TARGET, name)) + '  ' + name + '\n').encode(), data)
        self.assertIn((self.t.SES + '  ses_feedback.py').encode(), data)
        with patch.object(subprocess, 'check_output', return_value=b'tampered'):
            self.assertRaises(RuntimeError, self.m.load)

    def test_evidence_rejects_drift(self):
        m, h, t = self.m, self.h, self.t
        m.BACKUP = self.tmp
        m.RECEIPT = self.tmp / 'receipt'
        t.D = self.tmp / (m.PREFIX + 'abcd1234')
        t.D.mkdir(mode=0o700)
        t.NEW = 'sha256:' + '1' * 64
        for name in ('tests.log', 'browser.log', 'manifest.sha256'):
            h.atomic(t.D / name, b'test')
        h.atomic(
            t.D / 'rehearsal.json', json.dumps(dict(backup='a' * 64, history='b' * 64, installs=2)).encode()
        )
        m.verify_image, m.validate_logs = Mock(), Mock()
        cfg = {'.env': b'protected'}
        valid = m.receipt(cfg, b'mx')

        def save(**fields):
            h.atomic(m.RECEIPT, json.dumps({**valid, **fields}).encode())

        save(base=IMAGE_SOURCE)
        self.assertRaises(RuntimeError, m.evidence, cfg, b'mx')
        save(target=m.BASE)
        self.assertRaises(RuntimeError, m.evidence, cfg, b'mx')
        save()
        m.evidence(cfg, b'mx')
        self.assertRaises(RuntimeError, m.evidence, cfg, b'changed')
        self.assertRaises(RuntimeError, m.evidence, {'.env': b'changed'}, b'mx')
        h.atomic(t.D / 'browser.log', b'changed')
        self.assertRaises(RuntimeError, m.evidence, cfg, b'mx')

    def test_window_and_flags(self):
        m = self.m
        args = m.parse_args(['--release'])
        self.assertFalse(args.allow_any_time or args.allow_active_staff)
        for option in ('--allow-any-time', '--allow-active-staff'):
            for mode in ('--prepare', '--check-evidence'):
                with patch('sys.stderr'):
                    self.assertRaises(SystemExit, m.parse_args, [mode, option])
        for hour, minute in ((3, 59), (11, 0), (16, 59), (18, 0), (23, 59)):
            now = datetime(2026, 12, 22, hour, minute, tzinfo=timezone.utc)
            self.assertRaises(SystemExit, m.set_window, False, now)
            m.set_window(True, now)
            self.assertEqual((self.h.START, self.h.END), (0, now.timestamp() + 7200))
        for hour, minute in ((4, 0), (10, 59)):
            m.set_window(False, datetime(2026, 12, 22, hour, minute, tzinfo=timezone.utc))
            self.assertEqual(self.h.END - self.h.START, 7 * 3600)

    def test_lunch_uses_reviewed_guard_and_preserves_reserves(self):
        h = self.h
        self.assertEqual(h.sha((ROOT / 'deploy/staff-guard.py').read_bytes()), self.m.GUARD_PIN)
        for day in (22, 23):
            start = datetime(2026, 12, day, 17, tzinfo=timezone.utc)
            self.m.set_window(False, start.replace(minute=59, second=59))
            self.assertEqual((h.START, h.END), (start.timestamp(), start.timestamp() + 3600))
            for reserve in (1500, 900, 600, 0):
                with patch.object(h.time, 'time', return_value=h.END - reserve - 1):
                    h.window(reserve)
                with patch.object(h.time, 'time', return_value=h.END - reserve):
                    self.assertRaises(RuntimeError, h.window, reserve)

    def test_queue_never_waived(self):
        self.h.snapshot = Mock()
        for quiet in (True, False):
            self.t.require_quiet = quiet
            for counts in (b'4|3|1|0', b'4|3|0|1', b'bad'):
                self.h.sql = Mock(return_value=counts)
                self.assertRaises(RuntimeError, self.t.guarded_snapshot)
            self.h.sql = Mock(return_value=b'4|3|0|0')
            if quiet:
                self.assertRaises(RuntimeError, self.t.guarded_snapshot)
            else:
                self.t.guarded_snapshot()
                self.h.snapshot.assert_called_once_with(False)

    def test_backup_age_checksum_and_links(self):
        m, h = self.m, self.h
        m.BACKUP = self.tmp
        daily = self.tmp / 'daily'
        daily.mkdir()
        dump = daily / 'sample.dump'
        h.atomic(dump, b'test')
        marker = daily / 'sample.dump.sha256'
        h.atomic(marker, b'bad')
        h.idle = h.lock = Mock()
        h.system = Mock(return_value=b'success')
        self.assertRaises(RuntimeError, m.keep_backup, self.tmp)
        h.atomic(marker, h.run('sha256sum', dump))
        now = time.time()
        os.utime(dump, (now, now - 30 * 3600 - 1))
        self.assertRaises(RuntimeError, m.keep_backup, self.tmp)
        os.utime(dump, (now, now - 29 * 3600))
        m.keep_backup(self.tmp)
        self.assertTrue(dump.samefile(self.tmp / 'before.dump'))
        self.assertTrue(marker.samefile(self.tmp / 'before.dump.sha256'))

    def test_read_only_modes(self):
        m, h, t = self.m, self.h, self.t
        h.git = Mock(return_value=TARGET.encode())
        h.run = Mock(return_value=b'mx')
        h.verify, h.dbcheck, h.snapshot = Mock(), Mock(), Mock()
        t.health, t.deployment_locks, t.config = Mock(), Mock(), Mock()
        m.evidence, m.switch, m.migrate, m.set_window = Mock(), Mock(), Mock(), Mock()
        m.execute(m.parse_args(['--check-evidence']), None)
        t.deployment_locks.assert_not_called()
        h.verify.assert_not_called()
        m.execute(m.parse_args(['--release']), None)
        self.assertEqual(m.evidence.call_count, 2)
        t.deployment_locks.assert_called_once()
        h.verify.assert_called_once_with(TARGET)
        h.dbcheck.assert_called_once()
        for fn in (m.switch, m.migrate, m.set_window):
            fn.assert_not_called()

    def test_migration_only_owner_install(self):
        self.h.sql = Mock()
        self.m.migrate(b'checks')
        self.assertEqual(
            self.h.sql.call_args_list,
            [
                call(self.h.ref(TARGET, 'deploy/install-cases.sql'), write=True, role='sms_user'),
                call(b'checks', role='sms_runtime'),
            ],
        )

    def test_failed_rehearsal_cannot_sign(self):
        m, t, h = self.m, self.t, self.h
        m.BACKUP = self.tmp
        m.RECEIPT = self.tmp / 'receipt'
        h.clean = h.run = h.dbcheck = h.snapshot = Mock()
        t.config = Mock(return_value={'ses_feedback.py': b'local'})
        t.health = Mock()
        m.verify_image = m.keep_backup = m.contracts = Mock()
        m.manifest = Mock(return_value=b"fixture")
        m.rehearsal = Mock(side_effect=RuntimeError('fixture'))
        with patch.object(subprocess, 'run'):
            self.assertRaisesRegex(RuntimeError, 'fixture', m.prepare)
        self.assertFalse(m.RECEIPT.exists())
        self.assertFalse(any(i.kwargs.get('write') for i in h.run.call_args_list))

    def test_error_rolls_back_code_only(self):
        m, h, t = self.m, self.h, self.t
        head = m.BASE

        def git(op, *args):
            nonlocal head
            if op in ('merge', 'reset'):
                head = args[-1]
            return head.encode() if op == 'rev-parse' else b''

        def run(*args, **kwargs):
            if 'config' in args:
                return b'{"services":{"app":{},"db":{},"nginx":{"image":"ng"}}}'
            if 'image' in args:
                return b'ng'
            if 'sha256sum' in args:
                return b'mx'
            if h.rollback and 'stop' in args:
                self.assertTrue((self.tmp / 'errors.json').exists())
            return b''

        h.run = Mock(side_effect=run)
        h.git = Mock(side_effect=git)
        h.inspect = Mock(return_value=[{'Image': 'ng'}])
        for key in (
            'verify',
            'window',
            'system',
            'wait_for',
            'permissions',
            'start_web',
            'nginx',
            'dbcheck',
            'snapshot',
            'sql',
        ):
            setattr(h, key, Mock())
        t.config = Mock(return_value={})
        t.health = t.ready = t.pause = Mock()
        m.contracts = Mock(return_value=b'checks')
        h.ref = Mock(return_value=b'\nBEGIN;\nCOMMIT;')
        m.gate = t.guarded_snapshot = Mock(return_value=b'safe')

        def observe(*args):
            counts = h.log_counts(h.APP, b'WARNING [voice-token] {"error":"hidden"}')
            self.assertFalse(any(counts))
            h.check(not any(h.log_counts(h.APP, b'[ERROR] secret-body')), 'failed logs')

        h.observe = observe
        with patch('signal.signal'):
            self.assertRaisesRegex(
                RuntimeError, 'failed logs', m.switch, self.tmp, (0, 0), {}, b'mx', b'safe', t.WebTiming()
            )
        self.assertEqual(head, BASE)
        h.git.assert_any_call('reset', '--keep', BASE)
        h.verify.assert_called_with(BASE, (0, 0))
        self.assertEqual(h.start_web.call_args_list, [call(t.NEW), call(m.OLD)])
        self.assertEqual(sum(bool(c.kwargs.get('write')) for c in h.sql.call_args_list), 1)
        data = (self.tmp / 'errors.json').read_text()
        self.assertNotIn('secret-body', data)
        self.assertEqual(json.loads(data)['services'][h.APP]['counts'], [0, 0, 0, 0, 1])
