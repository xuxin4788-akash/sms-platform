import fcntl
import hashlib
import os
from pathlib import Path
import tempfile
import time
import unittest

from deploy.maintenance import DAY, level, retention


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / 'daily'
        self.root.mkdir()
        self.lock = self.root / 'backup.lock'
        self.lock.touch()
        self.now = int(time.time())
        self.latest = self.create(0)
        self.previous = self.create(1)
        self.old = self.create(15)

    def create(self, days):
        stamp = self.now - days * DAY
        name = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(stamp))
        path = self.root / (name + '-iw5BxIrE.dump')
        path.write_bytes(b'dump')
        check = Path(str(path) + '.sha256')
        check.write_text(f'{hashlib.sha256(b"dump").hexdigest()}  {path}\n')
        for file in (path, check):
            os.utime(file, (stamp, stamp))
        return path

    def test_limits(self):
        self.assertEqual([level(n) for n in (74.99, 75, 89.99, 90)], [6, 4, 4, 2])

    def test_scope(self):
        keep = self.create(16)
        Path(str(keep) + '.keep').touch()
        incomplete = self.create(17)
        Path(str(incomplete) + '.sha256').unlink()
        archived = self.root.parent / 'sms-v4.dump'
        archived.write_bytes(b'archive')
        link = self.create(18)
        link.unlink()
        link.symlink_to(archived)
        boundary = self.create(14)
        self.assertEqual(retention(self.root, self.now), 1)
        self.assertTrue(self.old.exists())
        self.assertEqual(retention(self.root, self.now, True), 1)
        self.assertFalse(self.old.exists())
        self.assertFalse(Path(str(self.old) + '.sha256').exists())
        for file in (keep, incomplete, boundary, archived, link, self.latest, self.previous):
            self.assertTrue(file.exists())
        self.assertEqual(retention(self.root, self.now, True), 0)

    def test_invalid_latest(self):
        self.latest.write_bytes(b'wrong')
        with self.assertRaises(ValueError):
            retention(self.root, self.now, True)
        self.assertTrue(self.old.exists())

    def test_invalid_old_prevents_any_removal(self):
        file = self.create(19)
        file.write_bytes(b'wrong')
        os.utime(file, (1, 1))
        with self.assertRaises(ValueError):
            retention(self.root, self.now, True)
        self.assertTrue(self.old.exists())

    def test_lock_and_stale(self):
        with self.lock.open() as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                retention(self.root, self.now, True)
        with self.assertRaises(ValueError):
            retention(self.root, self.now + 2 * DAY, True)
        self.assertTrue(self.old.exists())

    def test_two_generations(self):
        self.previous.unlink()
        self.assertEqual(retention(self.root, self.now, True), 0)
        self.assertTrue(self.old.exists())


class BuilderCacheTests(unittest.TestCase):
    def invoke(self, mode, flags):
        import subprocess
        script = Path(__file__).resolve().parents[1] / 'deploy/builder-cache.sh'
        with tempfile.TemporaryDirectory() as tmp:
            docker = Path(tmp) / 'docker'
            docker.write_text("""#!/bin/bash
if [[ "$*" == "builder prune --help" ]]; then
    echo "$FLAGS"
else
    echo "EXEC $*"
fi
""")
            docker.chmod(0o700)
            return subprocess.run(['bash', str(script), mode], text=True,
                                  capture_output=True,
                                  env={'PATH': tmp + ':/usr/bin:/bin', 'FLAGS': flags})

    def test_check_never_prunes(self):
        for flag in ('--keep-storage', '--max-used-space'):
            result = self.invoke('check', flag)
            self.assertEqual(result.returncode, 0)
            self.assertNotIn('EXEC', result.stdout)

    def test_supported_options(self):
        for flag in ('--keep-storage', '--max-used-space'):
            result = self.invoke('run', flag)
            self.assertEqual(result.returncode, 0)
            self.assertIn(f'EXEC builder prune -af {flag} 4GB', result.stdout)

    def test_unsupported_fails_closed(self):
        for mode in ('check', 'run'):
            result = self.invoke(mode, '--reserved-space')
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn('EXEC', result.stdout)
