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
        live.cursor.return_value.__enter__.return_value.execute.assert_called_once_with("SET TIME ZONE 'UTC'")
        self.assertFalse(live.autocommit)
        connections.release(pool, live)
        self.assertEqual(live.rollback.call_count, 2)
        self.assertEqual(pool.putconn.call_args_list, [call(dead, close=True), call(live)])

    def test_broken_cleanup_discards_connection(self):
        pool, conn = MagicMock(), MagicMock()
        conn.rollback.side_effect = ConnectionError
        connections.release(pool, conn)
        pool.putconn.assert_called_once_with(conn, close=True)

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
