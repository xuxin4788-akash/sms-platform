"""The engine tests use synthetic commits, local files and mock services only."""

import contextlib
import hmac
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, call

SCRIPT = Path(__file__).resolve().parents[1] / "deploy/release.py"


class Engine(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("engine", SCRIPT)
        e = self.e = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(e)
        e.BACKUP = e.D = Path(self.enterContext(tempfile.TemporaryDirectory()))
        e.BASE, e.TARGET = "a" * 40, "b" * 40
        e.OLD, e.NEW = "sha256:" + "1" * 64, "sha256:" + "2" * 64
        e.MIGRATIONS = ()
        e.print = Mock()

    def test_cli(self):
        parse = self.e.parse_args
        args = parse(["--prepare", "--target", "main", "--migrate", "payroll,staff", "--reuse-candidate"])
        self.assertEqual(args.migrate, ["staff", "payroll"])
        self.assertFalse(args.allow_delete or args.allow_nginx or args.allow_infra)
        for flag in ("--check-only", "--check-evidence"):
            self.assertTrue(parse([flag, "--receipt", "x"]).check_only)
        valid = ["--switch", "--receipt", "x"]
        for flags in (
            [],
            ["--prepare"],
            ["--switch"],
            ["--check-only"],
            valid + ["--prepare"],
            valid + ["--target", "x"],
            ["--prepare", "--target", "x", "--migrate", "foo"],
            *[
                valid + [flag]
                for flag in (
                    "--allow-any-time",
                    "--allow-outside-window",
                    "--allow-active-staff",
                    "--skip-browser",
                    "--skip-tests",
                    "--reuse-candidate",
                    "--allow-delete",
                    "--allow-infra",
                    "--allow-nginx",
                )
            ],
        ):
            with (
                self.subTest(flags=flags),
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                parse(flags)

    def test_runtime(self):
        e = self.e
        args = e.parse_args(["--switch", "--receipt", "x"])
        e.os, e.sys, e.run, e.lock = Mock(), Mock(), Mock(return_value=b"/dev/pts/4\n"), Mock()
        e.os.geteuid.return_value = 0
        e.os.environ = {}
        e.sys.flags.isolated = False
        with self.assertRaises(RuntimeError):
            e.runtime(args)
        e.sys.flags.isolated = True
        e.sys.flags.dont_write_bytecode = False
        with self.assertRaises(RuntimeError):
            e.runtime(args)
        e.sys.flags.dont_write_bytecode = True
        with self.assertRaises(RuntimeError):
            e.runtime(args)
        e.os.environ["TMUX"] = "session"
        e.os.ttyname.return_value = "/dev/pts/1"
        with self.assertRaises(RuntimeError):
            e.runtime(args)
        e.os.ttyname.return_value = "/dev/pts/4"
        e.runtime(args)
        self.assertEqual(
            e.lock.call_args_list, [call("/run/sms-route-deploy.lock"), call("/run/sms-main-4h.lock")]
        )

    def test_scope(self):
        e = self.e
        files = []

        def git(*args):
            if "--diff-filter=D" in args:
                return b"old" if "old" in files else b""
            return b"".join(x.encode() + b"\0" for x in files)

        e.git = git
        e.versions = lambda rev: dict.fromkeys(e.MODULES, 1)
        e.contract = Mock()
        opts = dict(allow_infra=False, allow_nginx=False, allow_delete=False)
        for path, flag in [
            ("Dockerfile", "allow_infra"),
            ("deploy/a.Dockerfile", "allow_infra"),
            ("nginx/config", "allow_nginx"),
            ("old", "allow_delete"),
        ]:
            files[:] = [path]
            with self.assertRaises(RuntimeError):
                e.validate_scope(opts)
            self.assertEqual(e.validate_scope({**opts, flag: True}), {path})
        for path in ("outside.SQL", "deploy/install-staff.sql"):
            files[:] = [path]
            with self.assertRaises(RuntimeError):
                e.validate_scope(opts)
        e.MIGRATIONS = ("staff",)
        e.validate_scope(opts)
        for n in (0, 2):
            e.versions = lambda rev: dict(staff=1, cases=1 if rev == e.BASE else n, payroll=3)
            with self.assertRaises(RuntimeError):
                e.validate_scope(opts)

    def test_versions_and_contracts(self):
        e = self.e
        e.ref = lambda rev, p: (SCRIPT.parents[1] / p).read_bytes()
        self.assertTrue(all(v > 0 for v in e.versions(e.TARGET).values()))
        for m in e.MODULES:
            self.assertIn(b"EXCEPTION", e.contract(m, e.TARGET))

    def test_legacy_signatures_and_discovery(self):
        e = self.e
        data = dict(target=e.BASE, image=e.OLD, EVIDENCE_OK=1)
        for stem in ("code-c83fba9", "staff-v8-ff27684"):
            p = e.BACKUP / (stem + ".json")
            key = e.BACKUP / ("." + stem + ".key")
            key.write_bytes(b"x" * 32)
            key.chmod(0o600)
            sig = hmac.digest(key.read_bytes(), json.dumps(data, sort_keys=True).encode(), "sha256").hex()
            p.write_text(json.dumps(dict(data, signature=sig)))
            p.chmod(0o600)
            self.assertEqual(e.read_signed(p), data)
            if stem.startswith("code"):
                self.assertEqual(e.base_receipt(None, e.OLD), p)
        with self.assertRaises(RuntimeError):
            e.base_receipt(None, e.OLD)
        self.assertEqual(e.base_receipt(p, e.OLD), p)
        for edit in (dict(target=e.TARGET), dict(signature="0" * 64)):
            p.write_text(json.dumps({**e.sign(data, p), **edit}))
            with self.assertRaises(RuntimeError):
                e.read_signed(p)
        p.write_text(json.dumps(e.sign(data, p)))
        for path in (key, p):
            path.chmod(0o644)
            with self.assertRaises(RuntimeError):
                e.read_signed(p)
            path.chmod(0o600)
        with self.assertRaises(RuntimeError):
            e.base_receipt(None, e.NEW)

    def test_consumed_once(self):
        e = self.e
        e.consume_evidence(e.D / "run")
        with self.assertRaises(FileExistsError):
            e.consume_evidence(e.D / "again")

    def test_real_reporter(self):
        e = self.e
        (e.D / "fixture.py").write_text("""import unittest
class Test(unittest.TestCase):
    def test_sqlite(self):
        print('[time] ERROR in errors: Internal error id=0123456789abcdef')
        print('Traceback (most recent call last):')
        print('ValueError')
    test_postgres = test_sqlite
""")
        log = subprocess.check_output(
            [sys.executable, "-Bu", "-c", e.REPORTER, "nonce", "fixture"],
            cwd=e.D,
            stderr=subprocess.STDOUT,
            text=True,
        )

        def validate(text):
            return e.validate_report(text, "nonce", "tests", ["fixture"])

        self.assertEqual(validate(log)["passed"], 2)
        line = next(x for x in log.splitlines() if x.startswith("__RELEASE_REPORT_"))
        prefix, raw = line.split(":", 1)
        data = json.loads(raw)
        for bad in (log + log, log.replace("nonce", "fake"), raw, log.replace("test_sqlite", "test_other")):
            with self.assertRaises(RuntimeError):
                validate(bad)
        for edit in (
            dict(failures=["x"]),
            dict(errors=["x"]),
            dict(unexpected_successes=["x"]),
            dict(passed=data["passed"][:1], skipped=[[data["passed"][1], "invalid"]]),
            dict(passed=data["passed"][:1], skipped=[[data["passed"][1], "requires PostgreSQL"]]),
        ):
            with self.assertRaises(RuntimeError):
                validate(prefix + ":" + json.dumps({**data, **edit}))

    def test_immediate_failure(self):
        e = self.e
        e.run = Mock(return_value=b"archive")
        e.target_files = Mock(return_value={"app.py": "hash"})
        e.sources = Mock(return_value=["f"])
        e.logged = Mock(side_effect=["f\n", "f\n", "# tests 1\n# fail 1"])
        e.postgres = Mock(side_effect=AssertionError("must stop before PostgreSQL"))
        with self.assertRaises(RuntimeError):
            e.qa("n")
        e.postgres.assert_not_called()

    def test_dynamic_history(self):
        e = self.e
        e.mail_snapshot = Mock(return_value=b"mail")
        query = Mock(
            side_effect=[
                b"users|t|id,name\nmodule_migrations|t|module,version\naudit|f|id\nemail_records|t|id\nsms_records|t|id\n",
                (b"1|" + b"a" * 64 + b"\n") * 4,
                b"0|" + b"b" * 64 + b"\n",
            ]
        )
        schema = e.capture_schema(query)
        e.history(query, schema, {"staff": 7})
        (_, runtime, owner) = query.call_args_list
        self.assertEqual(owner.args[1], "sms_user")
        self.assertIn(b'public."audit"', owner.args[0])
        self.assertIn(b'record_send(ROW(r."id",r."name"))', runtime.args[0])
        self.assertEqual(runtime.args[0].count(b"module='staff' AND version>7"), 1)
        self.assertIn(b"REPEATABLE READ READ ONLY", runtime.args[0])
        self.assertNotRegex(SCRIPT.read_text(), r"(?i)\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+staff_")

    def test_rehearsal(self):
        e = self.e
        e.MIGRATIONS = ("staff", "cases")
        e.installer = lambda m, rev: m.encode()
        e.SQL_PINS = {m: e.sha(m.encode()) for m in e.MIGRATIONS}
        e.capture_schema = Mock(return_value={"existing": 1})
        e.history = Mock(return_value=b"ok")
        e.excluded = e.contracts = Mock()
        query = Mock(return_value=b"stamp")
        e.migrate(query, rehearsal=True)
        self.assertEqual(
            [c.args[0] for c in query.call_args_list if len(c.args) == 1], [b"staff", b"cases"] * 2
        )
        e.history.side_effect = [b"before", b"drift"]
        with self.assertRaises(RuntimeError):
            e.migrate(query, rehearsal=True)

    def test_atomic_restore(self):
        e = self.e
        e.verify_frozen = e.wait_for = Mock()
        e.dbmeta = Mock(side_effect=[b"", b"meta"])
        e.live_oid = Mock(return_value="2")
        e.sql = Mock(return_value=b"1")
        e.admin = Mock()
        e.restore("pre_bbbbbbb_0123456789ab", dict(source="1", oid="2", meta=b"meta"))
        sql = e.admin.call_args.args[0]
        self.assertRegex(
            " ".join(sql.split()),
            r"BEGIN; .*ALLOW_CONNECTIONS false; .*RENAME TO failed_bbbbbbb_0123456789ab; .*RENAME TO sms_platform; .*ALLOW_CONNECTIONS true; COMMIT",
        )
        e.admin.assert_called_once()

    def test_static_rollback(self):
        e = self.e
        e.CHANGES = {"static/new.js"}
        e.tracked = lambda rev: set() if rev == e.BASE else e.CHANGES
        e.NG_TEMPLATE = str(SCRIPT)
        e.ref = Mock(return_value=SCRIPT.read_bytes())
        e.nginx = e.check_rendered = e.panel = Mock(return_value=True)
        e.run = Mock(
            side_effect=[
                b"domain",
                b"conf",
                b'js/app.js data-portal="panel"\n200',
                b'js/app.js data-portal="employee"\n200',
                b"404",
            ]
        )
        e.verify_https(e.BASE)
        self.assertEqual(e.run.call_args.args[-1], "https://127.0.0.1/static/new.js")

    def test_check_only_never_enters_switch_or_backup(self):
        e = self.e
        for name in (
            "runtime initialize health snapshot ports verify_https evidence contracts dbcheck"
        ).split():
            setattr(e, name, Mock())
        e.config, e.mx_digest = Mock(return_value={}), Mock(return_value=b"mx")
        e.RECEIPT = e.D / "test.json"
        e.RECEIPT.write_text("{}")
        e.run = e.switch = e.consume_evidence = e.prepare = Mock(
            side_effect=AssertionError("unexpected mutation")
        )
        e.execute(e.parse_args(["--check-only", "--receipt", str(e.RECEIPT)]), None)
        e.evidence.assert_called_once_with({}, b"mx")
        e.contracts.assert_called_once_with(e.live, False)
        e.snapshot.assert_called_once_with(False)
        e.dbcheck.assert_called_once_with()

    def test_window_and_safe_logging(self):
        e = self.e
        e.time = Mock()
        e.time.time.return_value = 100
        e.START, e.END = 80, 1500
        with self.assertRaises(RuntimeError):
            e.window(1500)
        e.window(900)
        del e.print
        spec = importlib.util.spec_from_file_location("engine", SCRIPT)
        spec.loader.exec_module(e)
        with unittest.mock.patch("builtins.print", side_effect=BrokenPipeError):
            e.print("rollback")

    def test_pg_only_exceptions_are_bound_to_id_and_reason(self):
        e = self.e
        cls = "test_filter_consistency.SnapshotTest"
        row = dict(
            tests_run=2,
            passed=[cls + ".test_postgres"],
            failures=[],
            errors=[],
            unexpected_successes=[],
            cases=[cls + ".test_sqlite", cls + ".test_postgres"],
            skipped=[[cls + ".test_sqlite", "PostgreSQL snapshot only"]],
        )

        def verify():
            return e.validate_report(
                "__RELEASE_REPORT_x__:" + json.dumps(row), "x", "tests", ["test_filter_consistency"]
            )

        self.assertEqual(verify()["passed"], 1)
        row["skipped"][0][1] = "requires PostgreSQL"
        with self.assertRaises(RuntimeError):
            verify()

    def test_js_report(self):
        log = "# tests 48\n# pass 48\n# skipped 0\n# cancelled 0\n# fail 0\n"
        self.assertEqual(self.e.validate_js(log), 48)
        for bad in (
            log + log,
            "not ok 1\n" + log,
            log.replace("pass 48", "pass 47"),
            log.replace("skipped 0", "skipped 1"),
            log.replace("cancelled 0", "cancelled 1"),
        ):
            with self.assertRaises(RuntimeError):
                self.e.validate_js(bad)

    def test_invalid_new_table_and_code_only_drift(self):
        e = self.e
        e.installer = Mock(return_value=b"sql")
        e.SQL_PINS = {"staff": e.sha(b"sql")}
        e.history = Mock(return_value=b"ok")
        e.excluded = e.contracts = Mock()
        for e.MIGRATIONS in ((), ("staff",)):
            e.capture_schema = Mock(side_effect=[{"users": 1}, {"users": 1, "new_table": 1}])
            query = Mock(return_value=b"f")
            with self.assertRaises(RuntimeError):
                e.migrate(query, rehearsal=True)
            if e.MIGRATIONS:
                self.assertIn(b"DELETE,TRUNCATE,REFERENCES,TRIGGER", query.call_args.args[0])
                self.assertIn(b"has_any_column_privilege", query.call_args.args[0])
            else:
                query.assert_not_called()

    def test_offline_module_entry_and_nginx(self):
        e = self.e
        e.ref = lambda rev, p: (SCRIPT.parents[1] / p).read_bytes()
        e.replica_command = Mock(return_value=b"log")
        e.check_output = Mock()
        e.offline_modules("a" * 64, e.D)
        cmd = e.replica_command.call_args.args[0]
        self.assertIn("--read-only", cmd)
        self.assertIn("container:" + "a" * 64, cmd)
        self.assertNotIn("sms-platform-db", str(cmd))
        compile(e.replica_command.call_args.kwargs["data"], "checker", "exec")
        conf = (
            "# configuration file /etc/nginx/conf.d/default.conf:\n" + e.ref(e.TARGET, e.NG_TEMPLATE).decode()
        )
        conf = conf.replace("${DOMAIN}", "example.test").replace("$DOMAIN", "example.test")
        e.check_rendered(conf, e.TARGET, "example.test")
        with self.assertRaises(RuntimeError):
            e.check_rendered(conf.replace("2112k", "5m"), e.TARGET, "example.test")

    def test_reuse_rejects_consumed_directory(self):
        e = self.e
        e.PREFIX = "release-bbbbbbb-"
        e.RECEIPT = e.BACKUP / "release-bbbbbbb.json"
        e.OPTIONS = {}
        directory = e.PREFIX + "abcdefgh"
        (e.BACKUP / directory).mkdir(mode=0o700)
        data = dict(
            base=e.BASE,
            target=e.TARGET,
            image=e.NEW,
            rollback=e.OLD,
            options={},
            directory=directory,
            ses=e.SES,
            EVIDENCE_OK=1,
        )
        e.atomic(e.RECEIPT, json.dumps(e.sign(data, e.RECEIPT)).encode())
        e.verify_image = Mock()
        e.evidence({}, b"mx", True)
        e.verify_image.assert_called_once()
        e.consume_evidence(e.D / "run")
        with self.assertRaises(RuntimeError):
            e.evidence({}, b"mx", True)

    def test_log_classification_and_redaction(self):
        e = self.e
        self.assertFalse(e.classify(e.APP, b"INFO response contains ERROR for query"))
        report = e.classify(e.APP, b"[2026-12-15 10:30:00] ERROR SQLSTATE 23505 secret=private\nTraceback")
        self.assertEqual(report["sqlstates"], ["23505"])
        self.assertEqual(report["errors"], 1)
        self.assertNotIn("private", json.dumps(report))
        self.assertFalse(e.classify(e.NG, b"normal, request: upstream timed out"))
        self.assertEqual(e.classify(e.NG, b"upstream timed out, request: private"), {"upstream": 1})

    def test_only_declared_exact_sql_is_writable(self):
        e = self.e
        e.MIGRATIONS = ("cases",)
        e.installer = Mock(return_value=b"exact")
        e.SQL_PINS = {"cases": e.sha(b"exact")}
        e.sql = Mock()
        e.owner(b"exact")
        e.sql.assert_called_with(b"exact", write=True)
        e.owner(b"other")
        e.sql.assert_called_with(b"other", role="sms_user")
        e.owner(b"exact", "sms_runtime")
        e.sql.assert_called_with(b"exact", role="sms_runtime")

    def test_verify_all_tests_before_restore_or_signing(self):
        e = self.e
        e.OFFLINE = ["docker", "run", "--network", "none"]
        e.run = Mock(return_value=b"archive")
        e.target_files = Mock(return_value={"app.py": "hash"})
        e.sources = Mock(return_value=["f"])
        e.logged = Mock(
            side_effect=[
                "f\n",
                "f\n",
                "# tests 1\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 0",
                "unexpected",
            ]
        )
        e.suites = Mock(return_value={"passwords": [e.PASSWORD], "tests": ["fixture"]})
        e.postgres = Mock(return_value=contextlib.nullcontext("ephemeral"))
        with self.assertRaisesRegex(RuntimeError, "nonce"):
            e.qa("nonce")
        self.assertEqual(
            [x.args[0] for x in e.logged.call_args_list], ["syntax", "python-syntax", "js-tests", "passwords"]
        )
        self.assertIn("container:ephemeral", e.logged.call_args.args)

    def test_prepare_uses_only_offline_checks(self):
        e = self.e
        e.runtime = e.initialize = Mock()
        e.prepare = Mock()
        e.switch = e.health = e.sql = e.run = Mock(side_effect=AssertionError("live access"))
        e.execute(e.parse_args(["--prepare", "--target", "main"]), None)
        e.prepare.assert_called_once_with(False)

    def test_switch_matrix(self):
        for migrate in (False, True):
            for failure in ("migrate", "verify_target", "observe", None):
                with self.subTest(migration=migrate, failure=failure):
                    self.exercise_switch(migrate, failure)

    def exercise_switch(self, migration, failure):
        e = self.e
        e.rollback = False
        e.MIGRATIONS = ("staff",) if migration else ()
        e.signal = Mock()
        e.inspect = Mock(return_value=[dict(Image="ng", Id="original")])
        e.run = Mock(
            side_effect=lambda *a: b'{"services":{"nginx":{"image":"ng"}}}' if "config" in a else b"ng"
        )
        e.git = Mock(return_value=(e.BASE if failure == "migrate" else e.TARGET).encode())
        e.freeze = Mock(return_value=dict(oid="1", source="2"))
        e.history = Mock(return_value=b"data")
        e.migrate = Mock(return_value=e.sha(b"data"))
        for name in (
            "ports pause verify_image gate config bind_old maintenance system wait_for capture_schema "
            "restore contracts snapshot workspace permissions start_web ready isolate end_maintenance "
            "public health verify dbcheck verify_target observe verify_frozen guarded_snapshot idle "
            "verify_https excluded"
        ).split():
            setattr(e, name, Mock(return_value=b"fixed"))
        if failure:
            getattr(e, failure).side_effect = RuntimeError("injected")
        with self.assertRaisesRegex(RuntimeError, "injected") if failure else contextlib.nullcontext():
            e.switch(e.D, (), b"fixed", b"mx", b"fixed", e.WebTiming())
        self.assertEqual(e.freeze.called, migration)
        self.assertEqual(e.restore.called, bool(migration and failure))
        self.assertEqual(e.start_web.call_args.args[0], e.OLD if failure else e.NEW)
        self.assertEqual(e.isolate.call_args.args[2], e.BASE if failure else e.TARGET)
        self.assertEqual(e.public.call_args.args[2], "original")
        self.assertIn(call("start", e.TIMER), e.system.call_args_list)
        self.assertEqual(
            call("reset", "--keep", e.BASE) in e.git.call_args_list, failure in ("verify_target", "observe")
        )
        if failure:
            self.assertEqual(e.signal.signal.call_count, 3)


if __name__ == "__main__":
    unittest.main()
