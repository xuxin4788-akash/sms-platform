"""Local tests without production configuration or Docker access."""
import runpy
import tempfile
import unittest
from pathlib import Path

rotation = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'deploy/rotate-db.py'))
replace = rotation['with_password']


class RotationTests(unittest.TestCase):
    def test_preserve_env(self):
        for line in (b'DB_PASSWORD=', b' export DB_PASSWORD = "previous"', b'DB_PASSWORD=previous'):
            original = b'# DB_PASSWORD=example\n' + line + b'\nDOMAIN=example.invalid\n'
            self.assertEqual(replace(original, b'fresh'),
                             b'# DB_PASSWORD=example\nDB_PASSWORD=fresh\nDOMAIN=example.invalid\n')

    def test_legacy_and_unsafe_inputs(self):
        self.assertEqual(replace(b'KEY=value', b'fresh'), b'KEY=value\nDB_PASSWORD=fresh\n')
        with self.assertRaises(RuntimeError):
            replace(b'DB_PASSWORD=a\nDB_PASSWORD=b', b'fresh')
        with self.assertRaises(RuntimeError):
            replace(b'', b'bad\nvalue')

    def test_private_atomic_write(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / '.env'
            path.write_bytes(b'initial')
            path.chmod(0o644)
            rotation['write_private'](path, b'new')
            self.assertEqual(path.read_bytes(), b'new')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


if __name__ == '__main__':
    unittest.main()
