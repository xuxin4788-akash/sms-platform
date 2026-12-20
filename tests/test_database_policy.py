"""Failure paths for employee data storage. No production connections."""
import io
import os
from pathlib import Path
import runpy
import unittest
from unittest.mock import MagicMock, patch, call

from cryptography.exceptions import InvalidTag
from database import connections
from staff import crypto

ROOT = Path(__file__).resolve().parents[1]


class DatabasePolicy(unittest.TestCase):
    def test_recycle_closed_and_reset_timezone(self):
        pool = MagicMock()
        dead, live = MagicMock(closed=True), MagicMock(closed=False)
        pool.getconn.side_effect = [dead, live]
        self.assertIs(connections.borrow(pool), live)
        live.cursor.assert_not_called()
        self.assertFalse(live.autocommit)
        connections.release(pool, live)
        self.assertEqual(live.rollback.call_count, 2)
        self.assertEqual(pool.putconn.call_args_list, [call(dead, close=True), call(live)])

    def test_broken_cleanup_discards_connection(self):
        pool, conn = MagicMock(), MagicMock()
        conn.rollback.side_effect = ConnectionError
        connections.release(pool, conn)
        pool.putconn.assert_called_once_with(conn, close=True)

    def test_discard_releases_slot_if_both_close_paths_fail(self):
        pool, conn = MagicMock(), MagicMock()
        pool.putconn.side_effect = ConnectionError
        conn.close.side_effect = ConnectionError
        connections.discard(pool, conn)
        conn.close.assert_called_once_with()
        pool.slots.release.assert_called_once_with()

    def test_cutover_preserves_running_key(self):
        check = runpy.run_path(str(ROOT/'deploy/runtime-db.py'))['verify_document_key']
        check({}, None)
        check({'STAFF_DOCUMENT_KEY':'ab'*32}, None)
        check({'STAFF_DOCUMENT_KEY':'ab'*32}, 'AB'*32)
        for config in ({}, {'STAFF_DOCUMENT_KEY':'ab'*32}, {'STAFF_DOCUMENT_KEY':'cd'*32,'EXTENSION_KEY':'CD'*32}):
            with self.assertRaises(RuntimeError):
                check(config, 'cd'*32)

    def test_rollout_order(self):
        migrate = runpy.run_path(str(ROOT/'deploy/runtime-db.py'))['migrate']
        calls = []
        with patch.dict(migrate.__globals__, sql=calls.append):
            migrate()
            self.assertEqual(calls, [(ROOT/'deploy/install-staff.sql').read_bytes()])
            calls.clear()
            migrate(bootstrap=True)
        self.assertEqual(calls, [(ROOT/'deploy'/name).read_bytes()
                                 for name in ('runtime-grants.sql','install-staff.sql')])

    @patch.dict(os.environ, STAFF_DOCUMENT_KEY='01'*32, EXTENSION_KEY='02'*32)
    def test_restored_fields_require_correct_key_profile_and_count(self):
        def stream():
            return io.StringIO('profile\tidentity\t'+value+'\n')
        value = crypto.encrypt(crypto.cipher(), 'profile', 'identity', b'TEST-012')
        crypto.verify_stream(stream(), 1)
        with self.assertRaises(ValueError):
            crypto.verify_stream(stream(), 2)
        with self.assertRaises(InvalidTag):
            crypto.decrypt(crypto.cipher(), 'another', 'identity', value)
        with patch.dict(os.environ, STAFF_DOCUMENT_KEY='03'*32), self.assertRaises(InvalidTag):
            crypto.verify_stream(stream(), 1)
        with patch.dict(os.environ, STAFF_DOCUMENT_KEY='02'*32), self.assertRaises(ValueError):
            crypto.verify_stream(stream(), 1)

    def test_placeholder_lexer_and_cursor_lifetime(self):
        from database.core import Database
        conn = MagicMock()
        cur = conn.cursor.return_value
        cur.closed = False
        cur.rowcount = cur.rownumber = 1
        db = Database(conn, 'postgres')
        sql = """SELECT 'https://a.test?x=1', 'it''s ? 50%', "?", $$?$$,
                 ? -- ? is_active=?
                 FROM t WHERE is_active=? /* ? */ AND uid=?"""
        db.execute(sql, (4, 0, 9)).fetchone()
        query, values = cur.execute.call_args.args
        self.assertIn("'https://a.test?x=1'", query)
        self.assertIn("'it''s ? 50%%'", query)
        self.assertIn('is_active=%s /* ? */ AND uid=%s', query)
        self.assertEqual(query.count('%s'), 3)
        self.assertIs(values[1], False)
        cur.close.assert_called_once()
        cur.execute.side_effect = ValueError
        with self.assertRaises(ValueError):
            db.execute('invalid')
        self.assertEqual(cur.close.call_count, 2)

    def test_lock_order(self):
        from database.locks import lock_users
        db = MagicMock(db_type='postgres')
        lock_users(db, 7, 2, None, 4, 2, True, 0)
        db.execute.assert_called_once_with('SELECT id FROM users WHERE id = ANY(?) ORDER BY id FOR UPDATE',
                                           ([2, 4, 7],))
        db.db_type = 'sqlite'
        db.conn.in_transaction = False
        lock_users(db, 7, 3)
        db.execute.assert_called_with('BEGIN IMMEDIATE')

    def test_unlock_failure_discards(self):
        from database.locks import advisory_lock
        for outcome in (False, RuntimeError('connection lost')):
            db = MagicMock()
            cur = db.execute.return_value
            cur.fetchone.side_effect = [{'got': True}, outcome if isinstance(outcome, Exception) else {'ok': False}]
            with self.assertRaises((ConnectionError, RuntimeError)):
                with advisory_lock(db, 42) as acquired:
                    self.assertTrue(acquired)
            self.assertTrue(db.discarded)
            db.pool.putconn.assert_called_once_with(db.conn, close=True)
            self.assertLess(db.mock_calls.index(call.rollback()),
                            db.mock_calls.index(call.execute('SELECT pg_advisory_unlock(?) AS ok', (42,))))

    @unittest.skipUnless(os.getenv('TEST_POSTGRES_URL'), 'dedicated PostgreSQL only')
    @patch.dict(os.environ, PG_POOL_MIN='1', PG_POOL_MAX='1')
    def test_aborted_session_and_pool_wait(self):
        import psycopg2
        from concurrent.futures import ThreadPoolExecutor
        from database.core import Database
        from database.locks import advisory_lock
        url = os.environ['TEST_POSTGRES_URL']
        pool = connections.new_pool(url)
        self.addCleanup(pool.closeall)
        db = Database(connections.borrow(pool), 'postgres')
        db.pool = pool
        rows = db.execute("SELECT n FROM generate_series(1,3) AS n")
        self.assertEqual([rows.fetchone()['n'] for _ in range(3)], [1,2,3])
        self.assertTrue(rows.cursor.closed)
        self.assertIsNone(rows.fetchone())
        self.assertEqual(rows.fetchall(), [])
        with self.assertRaises(psycopg2.errors.DivisionByZero):
            with advisory_lock(db, 12345678) as got:
                self.assertTrue(got)
                db.commit()
                db.execute('SELECT 1/0')
        with psycopg2.connect(url) as other, other.cursor() as cur:
            cur.execute('SELECT pg_try_advisory_xact_lock(12345678)')
            self.assertTrue(cur.fetchone()[0])
        other.close()
        with self.assertRaises(TimeoutError):
            connections.borrow(pool, timeout=0.01)
        with ThreadPoolExecutor(1) as executor:
            pending = executor.submit(connections.borrow, pool, 2)
            self.assertFalse(pending.done())
            connections.release(pool, db.conn)
            conn = pending.result()
        with conn.cursor() as cur:
            for name, expected in [('TimeZone','UTC'), ('statement_timeout','15s'),
                                   ('lock_timeout','5s'), ('idle_in_transaction_session_timeout','30s')]:
                cur.execute('SHOW '+name)
                self.assertEqual(cur.fetchone()[0], expected)
        connections.release(pool, conn)

    @patch.dict(os.environ, PROVIDER_SECRET_KEY='ab'*32, STAFF_DOCUMENT_KEY='02'*32, EXTENSION_KEY='03'*32)
    def test_provider_secrets(self):
        from database import provider_secrets as secrets
        records = []
        for table, names in secrets.FIELDS.items():
            for name in names:
                field = table+'.'+name
                value = secrets.seal(field, 'fixture')
                records.append(field+'\t'+value+'\n')
                self.assertNotIn('fixture', value)
                self.assertNotEqual(value, secrets.seal(field, 'fixture'))
                self.assertEqual(secrets.reveal(field, value), 'fixture')
                self.assertEqual(secrets.reveal(field, 'legacy'), 'legacy')
        secrets.verify_stream(records, len(records))
        with self.assertRaises(secrets.SecretError):
            secrets.verify_stream(records, len(records)+1)
        for key in ('', '02'*32, '03'*32, 'invalid'):
            with patch.dict(os.environ, PROVIDER_SECRET_KEY=key):
                with self.assertRaises(secrets.SecretError):
                    secrets.seal(field, 'new')
        for key in ('', '11'*32):
            with patch.dict(os.environ, PROVIDER_SECRET_KEY=key), self.assertRaises(secrets.SecretError):
                secrets.reveal(field, value)
        with self.assertRaises(secrets.SecretError):
            secrets.reveal('sms_api_configs.api_pwd', value)

    def test_pid_scoped_password_workers(self):
        from auth import passwords
        with patch.object(passwords, '_pool', None), patch.object(passwords, '_pid', None), patch.object(
                passwords, 'ThreadPoolExecutor') as executor, patch.object(passwords.os, 'getpid', side_effect=[1,1,2]):
            passwords.hash_batch([])
            passwords.hash_batch([])
            self.assertEqual(executor.call_count, 1)
            passwords.hash_batch([])
            self.assertEqual(executor.call_count, 2)
