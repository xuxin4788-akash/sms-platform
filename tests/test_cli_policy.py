"""Offline checks for maintenance entry points and their startup boundaries."""
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import cli

ROOT = Path(__file__).resolve().parents[1]


class Maintenance(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, SMS_DB_MODE='runtime', ENABLE_IN_PROCESS_WORKERS='1'))
        self.deps = {k: Mock(return_value=0) for k in (
            'prepare', 'audit_routes', 'audit_infinity', 'watch', 'scan', 'sync', 'close')}
        self.db = Mock()
        self.deps['get_db'] = Mock(return_value=self.db)

    def dispatch(self, *args):
        code = cli.main(args, **self.deps)
        self.assertEqual(os.environ['ENABLE_IN_PROCESS_WORKERS'], '0')
        return code

    def test_commands(self):
        self.assertEqual(self.dispatch('audit-routes'), 0)
        self.deps['audit_routes'].assert_called_once_with()
        self.assertEqual(self.dispatch('audit-infinity', '2026-12-01'), 0)
        self.deps['audit_infinity'].assert_called_once_with('2026-12-01')
        self.assertEqual(self.dispatch('scan-work'), 0)
        self.deps['scan'].assert_called_once_with()
        self.deps['close'].assert_not_called()
        self.assertEqual(self.dispatch('watch-work'), 0)
        self.deps['watch'].assert_called_once_with()
        self.deps['close'].assert_called_once_with()
        self.deps['sync'].return_value = 1
        self.assertEqual(self.dispatch('sync-infinity'), 1)
        self.assertEqual(self.deps['prepare'].call_count, 5)

    def test_runtime_only_before_initialization(self):
        os.environ['SMS_DB_MODE'] = 'legacy'
        for name in ('scan-work','watch-work','audit-routes','audit-infinity'):
            with self.assertRaises(RuntimeError):
                self.dispatch(name)
        self.deps['prepare'].assert_not_called()

    def test_mail_maintenance_no_delivery(self):
        with patch.object(sys,'stdin',io.StringIO('{}\n{}\n')), patch.object(cli.mail_guard,'import_permission') as ingest:
            self.assertEqual(self.dispatch('import-mail-permissions'), 0)
            self.assertEqual(ingest.call_count, 2)
            self.assertEqual(self.db.commit.call_count, 2)
        self.deps['prepare'].assert_not_called()
        with patch.dict(sys.modules, boto3=Mock()), patch.object(cli.mail_guard,'sync') as sync:
            for state, expected in [('HEALTHY',0), ('FAILED',2)]:
                sync.return_value = (state, 0)
                self.assertEqual(self.dispatch('sync-ses'), expected)

    def test_both_entry_points_skip_bootstrap_and_threads(self):
        with tempfile.TemporaryDirectory() as tmp:
            # sitecustomize also applies after exec. No network or real database.
            Path(tmp,'sitecustomize.py').write_text("""
import threading, sqlite3, os
def forbidden(*args, **kwargs):
    os._exit(90)
threading.Thread.start = forbidden
def fake(*args, **kwargs):
    from unittest.mock import MagicMock
    return MagicMock()
sqlite3.connect = fake
""")
            env = dict(os.environ, PYTHONPATH=tmp+os.pathsep+os.environ.get('PYTHONPATH',''),
                       DATABASE_URL='', SMS_DB_MODE='invalid', APP_ENVIRONMENT='test')
            for entry in ('app.py','cli.py'):
                result = subprocess.run([sys.executable,'-B',entry,'import-mail-permissions'],
                                        cwd=ROOT, env=env, input=b'', capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
