"""Exercise attachment FK lock order against the real managed profile writer."""

import os
import re
import sys
import time
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

os.environ.setdefault("APP_ENVIRONMENT", "test")

import test_access_policy as base
import test_module_boundaries as boundaries
from database.locks import share_users
from staff import application, crypto, risk, workflow


class Structure(unittest.TestCase):
    def test_single_writer_and_acyclic_imports(self):
        paths = list(ROOT.glob("*.py"))
        for package in ROOT.glob("*/__init__.py"):
            if package.parent.name not in ("tests", "scripts", "deploy"):
                paths.extend(package.parent.rglob("*.py"))
        insert = re.compile(r"INSERT\s+INTO\s+staff_document_log\b", re.I)
        self.assertEqual(
            [p for p in paths for _ in insert.finditer(p.read_text())], [ROOT / "staff/application.py"]
        )
        boundaries.ModuleBoundaries().test_runtime_import_graph()

    def test_key_share(self):
        db = Mock(db_type="postgres")
        share_users(db, False, True, -1, 0, None, "1")
        db.execute.assert_not_called()
        share_users(db, 5, 2, 5, 0, True)
        db.execute.assert_called_once_with(
            "SELECT id FROM users WHERE id = ANY(?) ORDER BY id FOR KEY SHARE", ([2, 5],)
        )
        db.db_type = "sqlite"
        share_users(db, 3)
        self.assertEqual(db.execute.call_count, 1)


class Deadlock(base.PolicyTest):
    @unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "requires PostgreSQL")
    def test_postgres(self):
        self.enterContext(patch.dict(os.environ, PG_POOL_MAX="6"))
        super().test_postgres()

    def check_policy(self, a):
        self.enterContext(patch.dict(os.environ, STAFF_DOCUMENT_KEY=os.urandom(32).hex()))
        self.a = a
        pid = self.pid = uuid4().hex
        self.path = "/api/staff/" + pid
        with a.app.app_context():
            db = a.get_db()
            for role in ("team_admin", "staff_member"):
                db.execute(
                    """INSERT INTO users(username,password_hash,role,country,session_token,must_change_password)
                           VALUES (?,'fixture',?,'ve','fixture',0)""",
                    (role, role),
                )
            self.team, self.employee = [
                db.execute("SELECT id FROM users WHERE username=?", (role,)).fetchone()["id"]
                for role in ("team_admin", "staff_member")
            ]
            db.execute(
                """INSERT INTO staff_profiles(id,number,full_name,team_id,portal_user_id,enabled,
                       created_by,created_at,stage) VALUES (?,'T-1','Fixture',?,?,1,?,?,'confirmed')""",
                (pid, self.team, self.employee, self.team, datetime.utcnow()),
            )
            application.save_identity(db, pid, "TEST0001", None)
            db.commit()
        with patch.dict(a.app.config, PROPAGATE_EXCEPTIONS=False):
            self.check_errors()
        if a.get_db_type() == "postgres":
            self.race()

    def client(self, employee=False):
        c = self.a.app.test_client()
        with c.session_transaction() as sess:
            sess.update(user_id=self.employee if employee else self.team, session_token="fixture")
        return c

    def check_errors(self):
        a = self.a
        client = self.client()
        url = self.path + "/attachments/front"
        pool = a._pg_pool
        for status in (500, 503):
            rolled_back = []

            def fail(db, pid):
                if status == 503:
                    raise a.provider_secrets.SecretError("fixture")
                db.execute("SELECT * FROM nonexistent_deadlock_fixture")

            log_error = a.errors.log_error

            def observe(exc, **kwargs):
                # The handler must already have rolled back before logging.
                rolled_back.append(a.get_db().execute("SELECT 1 AS ok").fetchone()["ok"])
                return log_error(exc, **kwargs)

            with (
                patch.object(workflow, "profile", fail),
                patch.object(a.errors, "log_error", side_effect=observe) as errors,
                patch.object(a.business_policy, "load", wraps=a.business_policy.load) as load,
                self.assertLogs(a.app.logger, level="ERROR"),
            ):
                response = client.get(url)
            self.assertEqual(response.status_code, status)
            self.assertRegex(response.json["error_id"], r"^[0-9a-f]{16}$")
            self.assertEqual(rolled_back, [1])
            self.assertEqual(load.call_count, 1)  # guard only, never after_request
            if status == 500 and a.get_db_type() == "postgres":
                self.assertEqual(errors.call_args.args[0].pgcode, "42P01")
            self.assertIs(a._pg_pool, pool)
            self.assertEqual(client.get("/api/auth/me").status_code, 200)

    def race(self):
        a = self.a
        with a.app.app_context():
            self.assertEqual(a.get_db().conn.server_version // 10000, 16)

        def deadlocks():
            with a.app.app_context():
                return (
                    a.get_db()
                    .execute("SELECT deadlocks FROM pg_stat_database WHERE datname=current_database()")
                    .fetchone()["deadlocks"]
                )

        def read(field):
            return self.client().get(self.path + "/attachments/" + field).status_code

        def documents():
            return (
                self.client()
                .post(
                    self.path + "/documents",
                    headers={"X-Work-User": str(self.team)},
                    data=dict(action="view", field="identity"),
                )
                .status_code
            )

        def capture():
            return self.client(True).post("/api/staff-portal/payout-capture/token", json={}).status_code

        def seed():
            rid = uuid4().hex
            with a.app.app_context():
                db = a.get_db()
                encrypted = crypto.encrypt(crypto.cipher(), self.pid, f"change:{rid}:identity", b"TEST0002")
                db.execute(
                    """INSERT INTO staff_profile_change_requests
                    (id,profile_id,team_id,requested_by,status,changes_json,previous_json,created_at,
                     identity_ciphertext,identity_hash) VALUES (?,?,?,?,'pending','{}','{}',?,?,?)""",
                    (
                        rid,
                        self.pid,
                        self.team,
                        self.employee,
                        datetime.utcnow(),
                        encrypted,
                        risk.fingerprint("identity", "TEST0002"),
                    ),
                )
                db.commit()
            return "/api/staff/change-requests/" + rid

        rounds = 4
        before = deadlocks()
        for _ in range(rounds):
            url = seed()
            self.concurrent(
                [
                    lambda: read("identity"),
                    lambda: read("front"),
                    lambda: read("portrait"),
                    documents,
                    lambda: self.client().get(url + "/identity").status_code,
                ],
                [200, 404, 404, 200, 200],
            )
            self.assertEqual(deadlocks(), before)
            self.concurrent(
                [
                    capture,
                    lambda: (
                        self.client()
                        .post(url + "/review", json=dict(action="reject", note="fixture"))
                        .status_code
                    ),
                ],
                [200, 200],
            )
            self.assertEqual(deadlocks(), before)
        with a.app.app_context():
            db = a.get_db()
            rows = db.execute(
                "SELECT operation,field FROM staff_document_log WHERE profile_id=? AND actor=?",
                (self.pid, self.team),
            ).fetchall()
            self.assertEqual(
                Counter((r["operation"], r["field"]) for r in rows),
                {
                    ("view", "identity"): 3 * rounds,
                    ("missing", "front"): rounds,
                    ("missing", "portrait"): rounds,
                },
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) AS n FROM staff_capture_tokens WHERE profile_id=?", (self.pid,)
                ).fetchone()["n"],
                rounds,
            )

        self.assertGreater(self.employee, self.team)
        correction = "/api/staff/roster/" + self.pid + "/correction"
        requests = "/api/staff-portal/change-requests"

        def submit():
            return self.client(True).post(requests, json={"email": "fixture@example.com"}).status_code

        def cancel():
            return self.client().post(correction + "/cancel").status_code

        for _ in range(rounds):
            with a.app.app_context():
                revision = a.get_db().execute(
                    "SELECT revision FROM staff_profiles WHERE id=?", (self.pid,)
                ).fetchone()["revision"]
            order = dict(revision=revision, fields=["email"], reason="fixture")
            # The manager wins the user locks and invalidates the employee's initial read.
            self.concurrent(
                [submit, lambda: self.client().post(correction, json=order).status_code], [409, 201]
            )
            self.assertEqual(cancel(), 200)
            # With no open order, managed() still locks the profile but the employee can insert.
            self.concurrent([submit, cancel], [201, 409])
            with a.app.app_context():
                pending = a.get_db().execute(
                    """SELECT id FROM staff_profile_change_requests
                       WHERE profile_id=? AND requested_by=? AND team_id=? AND status='pending'""",
                    (self.pid, self.employee, self.team),
                ).fetchall()
            self.assertEqual(len(pending), 1)
            url = requests + "/" + pending[0]["id"] + "/cancel"
            self.assertEqual(self.client(True).post(url).status_code, 200)
            self.assertEqual(deadlocks(), before)

    def concurrent(self, operations, expected):
        # Rendezvous with managed() after its users FOR UPDATE, just before
        # it takes the profile lock. Each reader must still be before its FK.
        barrier = Barrier(len(operations), timeout=10)
        execute = self.a.DBWrapper.execute
        connections = set()

        def sync(db, sql, params=None):
            if (
                "FOR KEY SHARE" in sql or ("FROM staff_profiles" in sql and "FOR UPDATE" in sql)
            ) and db.conn not in connections:
                connections.add(db.conn)
                barrier.wait()
                if "FOR UPDATE" in sql:
                    # Keep the writer on its user locks until every reader
                    # actually waits there, then let it acquire the profile.
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        blocked = execute(
                            db,
                            """SELECT count(*) AS n FROM pg_stat_activity
                            WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid))""",
                        ).fetchone()["n"]
                        if blocked == len(operations) - 1:
                            break
                        time.sleep(0.01)
                    else:
                        self.fail("readers did not wait on managed user locks")
            return execute(db, sql, params)

        with patch.object(self.a.DBWrapper, "execute", sync), ThreadPoolExecutor(len(operations)) as executor:
            futures = [executor.submit(op) for op in operations]
            self.assertEqual([f.result(timeout=25) for f in futures], expected)
        self.assertEqual(len(connections), len(operations))
