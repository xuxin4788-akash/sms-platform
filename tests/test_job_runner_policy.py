"""Exercise real job startup, interruptible waits and cache expiration offline."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch, Mock

import test_access_policy as base
import worker


class Jobs(unittest.TestCase):
    def test_web_import_without_pg_driver_or_job_threads(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, ENABLE_IN_PROCESS_WORKERS='0', SMS_DB_MODE='legacy',
                       APP_ENVIRONMENT='test', DATABASE_URL='')
            subprocess.run([sys.executable, '-B', '-c', """
import sys
from unittest.mock import patch
sys.modules['psycopg2'] = None
with patch('flask.Flask.auto_find_instance_path',return_value=sys.argv[1]), patch('threading.Thread.start') as start:
    import app
    start.assert_not_called()
""", tmp], check=True, env=env, cwd=Path(__file__).resolve().parents[1], timeout=30)

    def test_single_instance_and_signal_shutdown(self):
        # Isolate even the SQLite instance directory. Do not connect to any provider.
        import signal
        import selectors
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, ENABLE_IN_PROCESS_WORKERS='0', SMS_DB_MODE='legacy',
                       APP_ENVIRONMENT='test', DATABASE_URL='', WATCH_STATE_DIR=tmp)
            cmd = [sys.executable, '-B', '-c', """
from unittest.mock import patch
import sys, worker
serve = worker.serve
def ready(app, stop):
    print('ready', flush=True)
    serve(app, stop)
with patch('flask.Flask.auto_find_instance_path',return_value=sys.argv[1]), patch.object(worker,'serve',ready):
    worker.main()
""", tmp]
            for sig in (signal.SIGTERM, signal.SIGINT):
                with subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE) as proc:
                    try:
                        with selectors.DefaultSelector() as selector:
                            selector.register(proc.stdout, selectors.EVENT_READ)
                            self.assertTrue(selector.select(20))
                        self.assertEqual(proc.stdout.readline().strip(), b'ready')
                        contender = subprocess.run(cmd, env=env, capture_output=True, timeout=10)
                        self.assertNotEqual(contender.returncode, 0)
                        self.assertIn(b'BlockingIOError', contender.stderr)
                        proc.send_signal(sig)
                        self.assertEqual(proc.wait(timeout=10), 0)
                    finally:
                        if proc.poll() is None:
                            proc.kill()

    def test_interruptible_jobs(self):
        a = base.V.A
        stop = threading.Event()
        with patch.object(a, '_auto_billing_recompute_once') as billing:
            threads = a.start_background_jobs(stop)
            stop.set()
            for thread in threads:
                thread.join(timeout=2)
                self.assertFalse(thread.is_alive())
            billing.assert_called_once()
            self.assertEqual(len(threads), 6)

    def test_one_maintenance_tick(self):
        stop, application = Mock(), Mock()
        application.start_background_jobs.return_value = []
        stop.wait.side_effect = [False,False,True]
        with patch.object(worker,'cleanup_cache') as tick:
            worker.serve(application, stop)
            tick.assert_called_once_with(application)
        stop.set.assert_called_once()


class CacheExpiry(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            for stamp in (99,100,101):
                db.execute("INSERT INTO stats_cache(cache_key,payload,expires_at) VALUES (?,'{}',?)",
                           (str(stamp),stamp))
            db.commit()
        with patch.object(a,'_now_ts',return_value=100):
            self.assertEqual(worker.cleanup_cache(a),1)
        with a.app.app_context():
            rows = a.get_db().execute("SELECT expires_at FROM stats_cache ORDER BY expires_at").fetchall()
            self.assertEqual([r['expires_at'] for r in rows],[100,101])
