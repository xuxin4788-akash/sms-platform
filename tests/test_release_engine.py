"""The engine tests use local Git history or synthetic commits, local files and mock services only."""

import contextlib
import hmac
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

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
        e.OPTIONS = dict(allow_infra=False, allow_delete=False, allow_nginx=False, migrate=[],
                         baseline_deadlocks=0, fast_code=False, ci_run_id=None, allow_active_switch=False)
        e.print = Mock()

    def test_active_switch_prepare_only(self):
        e = self.e
        prepare = ["--prepare", "--target", "main"]
        flag = "--allow-active-switch"
        self.assertFalse(e.parse_args(prepare).allow_active_switch)
        for extra in ([], ["--migrate", "cases,desktop"], ["--fast-code"]):
            args = e.parse_args(prepare + extra + [flag])
            self.assertTrue(args.allow_active_switch)
            e.validate_options(dict(e.OPTIONS, allow_active_switch=True, fast_code=args.fast_code, migrate=args.migrate))
        for argv in (["--bootstrap-baseline"], ["--switch", "--receipt", "x"], ["--check-only", "--receipt", "x"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                e.parse_args(argv + [flag])
        opts = dict(e.OPTIONS, fast_code=True, allow_active_switch=True)
        for key in ("allow_infra", "allow_delete", "allow_nginx"):
            with self.assertRaises(RuntimeError):
                e.validate_options({**opts, key: True})
        for value in (1, 0, None, "true"):
            with self.assertRaises(RuntimeError):
                e.validate_options(dict(opts, allow_active_switch=value))
        del opts["allow_active_switch"]
        with self.assertRaises(RuntimeError):
            e.validate_options(opts)

    def test_active_switch_signed_window(self):
        e = self.e
        e.workspace, e.runpy, e.time, e.window = Mock(), Mock(), Mock(), Mock()
        e.time.time.return_value = 1234.9
        guard_window = Mock(return_value=(100, 200))
        e.runpy.run_path.return_value = {"window": guard_window}
        e.validate_scope = Mock(side_effect=RuntimeError("scope reached"))
        for active in (True, False):
            e.git = Mock(side_effect=[e.BASE.encode(), e.TARGET.encode(), e.BASE.encode()])
            argv = ["--prepare", "--target", "main"] + (["--allow-active-switch"] if active else [])
            with self.assertRaisesRegex(RuntimeError, "scope reached"):
                e.initialize(e.parse_args(argv))
            self.assertIs(e.OPTIONS["allow_active_switch"], active)
            saved = dict(base=e.BASE, target=e.TARGET, previous="base.json", options=e.OPTIONS)
            e.atomic(e.RECEIPT, json.dumps(e.sign(saved, e.RECEIPT)).encode())
            e.window.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "scope reached"):
                e.initialize(e.parse_args(["--switch", "--receipt", str(e.RECEIPT)]))
            e.window.assert_called_once_with(1500)
            self.assertEqual((e.START, e.END), (1234, 4834) if active else (100, 200))
            if active:
                guard_window.assert_not_called()
            else:
                guard_window.assert_called_once()

    def test_active_switch_sms_gate(self):
        e = self.e
        e.snapshot = Mock(return_value=b"summary")
        e.sql = Mock(return_value=b"f\n")
        self.assertEqual(e.guarded_snapshot(), b"summary")
        e.snapshot.assert_called_once_with(True)
        e.sql.assert_not_called()
        e.snapshot.reset_mock()
        e.OPTIONS["allow_active_switch"] = True
        with self.assertRaisesRegex(RuntimeError, "存在待发或15分钟内定时短信"):
            e.guarded_snapshot()
        e.snapshot.assert_not_called()
        query, = e.sql.call_args.args
        self.assertEqual(e.sql.call_args.kwargs, {})
        self.assertIn("SELECT NOT EXISTS (SELECT FROM sms_records WHERE status='pending' "
                      "OR (status='scheduled' AND (scheduled_at IS NULL OR scheduled_at<=now()+interval '15 minutes')))",
                      " ".join(query.split()))
        e.sql.return_value = b"t\n"
        self.assertEqual(e.guarded_snapshot(), b"summary")
        e.snapshot.assert_called_once_with(False)
        self.assertEqual(e.sql.call_count, 2)

    def test_after_open_drift(self):
        e = self.e
        frozen = b"mail\nusers\n"
        e.git = Mock(return_value=e.TARGET.encode())
        e.config = Mock(return_value=b"original")
        e.snapshot = Mock(return_value=b"mail\nchanged\n")
        with self.assertRaisesRegex(RuntimeError, "开放后"):
            e.verify_after_open(b"original", frozen)
        e.OPTIONS["allow_active_switch"] = True
        e.verify_after_open(b"original", frozen)
        e.snapshot.assert_called_with(False)
        e.print.assert_called_once()
        self.assertIn("请复核", e.print.call_args.args[0])
        for snap, config, head in ((b"changed\nusers\n", b"original", e.TARGET),
                                   (frozen, b"changed", e.TARGET), (frozen, b"original", e.BASE)):
            e.snapshot.return_value, e.config.return_value, e.git.return_value = snap, config, head.encode()
            with self.assertRaisesRegex(RuntimeError, "开放后"):
                e.verify_after_open(b"original", frozen)

    def test_fast_cli_and_signed_options(self):
        e = self.e
        prepare = ["--prepare", "--target", "main"]
        fast = prepare + ["--fast-code"]
        self.assertIsNone(e.parse_args(fast).ci_run_id)
        self.assertEqual(e.parse_args(fast + ["--ci-run-id", "123"]).ci_run_id, "123")
        invalid = [prepare + ["--ci-run-id", "1"]]
        for value in ("0", "01", "1.0", "+1", "-1", "", "１", "1\n"):
            invalid.append(fast + ["--ci-run-id", value])
        for flag in (["--migrate", "staff"], ["--allow-delete"], ["--allow-infra"], ["--allow-nginx"]):
            invalid.append(fast + flag)
        for mode in ("--switch", "--check-only", "--check-evidence"):
            for flag in (["--fast-code"], ["--ci-run-id", "12"]):
                invalid.append([mode, "--receipt", "x", *flag])
        for argv in invalid:
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                e.parse_args(argv)
        opts = dict(e.OPTIONS, fast_code=True, ci_run_id="123")
        e.validate_options(opts)
        for bad in (dict(fast_code=1), dict(fast_code=False), dict(migrate=["staff"]),
                    dict(allow_infra=True), dict(allow_delete=True), dict(allow_nginx=True),
                    *(dict(ci_run_id=v) for v in (1, False, "", "0", "01", "x"))):
            with self.assertRaises(RuntimeError):
                e.validate_options({**opts, **bad})
        for key in ("fast_code", "ci_run_id"):
            with self.assertRaises(RuntimeError):
                e.validate_options({k: v for k, v in opts.items() if k != key})

    def test_fast_scope(self):
        e = self.e
        opts = dict(e.OPTIONS, fast_code=True)
        paths = {"staff/profile.py", "static/js/app.js", "templates/app.html", "tests/test_x.py", "README.md"}
        e.git = lambda *args: b"" if "--diff-filter=D" in args else b"".join(p.encode()+b"\0" for p in paths)
        e.versions = Mock(return_value={"staff": 9})
        e.contract = Mock(return_value=b"same")
        self.assertEqual(e.validate_scope(opts), paths)
        for name in ("deploy/README.md", "deploy/install-staff.sql", "deploy/release.py", "deploy/foo.Dockerfile",
                     "nginx/conf", "test.SQL", "ses_feedback.py", ".dockerignore", "Dockerfile", "docker-compose.yml",
                     "requirements.txt", "mobile/pnpm-lock.yaml", "gunicorn.conf.py"):
            paths.add(name)
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                e.validate_scope(opts)
            paths.remove(name)
        with patch.object(e, "git", return_value=b"deleted\0"), self.assertRaisesRegex(RuntimeError, "删除"):
            e.validate_scope(opts)
        e.contract = lambda m, rev: rev
        with self.assertRaisesRegex(RuntimeError, "契约"):
            e.validate_scope(opts)
        e.versions.side_effect = [{"staff": 9}, {"staff": 10}]
        with self.assertRaisesRegex(RuntimeError, "迁移"):
            e.validate_scope(opts)

    def mock_local_release(self):
        e = self.e
        for name in ("runtime workspace ports capacity healthy health verify_https contracts dbcheck").split():
            setattr(e, name, Mock())
        e.runpy = Mock()
        e.inspect = Mock(return_value=[dict(Image=e.OLD, RestartCount=0, State=dict(Running=True, OOMKilled=False))]*3)
        e.config = Mock(return_value={"ses_feedback.py": b"patch"})
        e.SES = e.sha(b"patch")
        e.mx_digest = Mock(return_value=b"mx")
        e.snapshot = Mock(return_value=b"snapshot")
        e.read_live_stats = Mock(return_value=("1", 3, "", "start"))
        e.tracked = Mock(return_value={"main.py", "app.js", ".dockerignore", ".github/test", "ses_feedback.py"})
        e.installer = lambda m, rev: (SCRIPT.parent / f"install-{m}.sql").read_bytes()
        archive = io.BytesIO()
        with e.tarfile.open(fileobj=archive, mode="w") as tar:
            for name in e.tracked(e.BASE):
                item = e.tarfile.TarInfo(name)
                item.size = 1
                tar.addfile(item, io.BytesIO(b"x"))

        def git(*args):
            if args[0] == "ls-tree":
                return b"deploy/install-desktop.sql\n"
            if args[0] == "archive":
                return archive.getvalue()
            if args[0] == "rev-parse":
                return (e.BASE if args[1] == "HEAD" else "b" * 40).encode()
            if args[0] == "diff" and "--diff-filter=D" not in args:
                return b"main.py\0"
            return b""

        e.git = git
        e.run = Mock()
        return e.parse_args(["--bootstrap-baseline", "--baseline-deadlocks", "3"])

    def test_bootstrap_cli_and_locks(self):
        e = self.e
        mode = ["--bootstrap-baseline"]
        self.assertEqual(e.parse_args(mode).baseline_deadlocks, 0)
        for flag in ("--prepare", "--switch", "--check-only", "--check-evidence", "--target x", "--receipt x",
                     "--base-receipt x", "--migrate cases", "--reuse-candidate", "--allow-infra", "--allow-delete",
                     "--allow-nginx", "--fast-code", "--ci-run-id 1", "--baseline-deadlocks -1"):
            with self.subTest(flag=flag), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                e.parse_args(mode + flag.split())
        e.sys, e.os, e.lock = Mock(), Mock(), Mock()
        e.os.environ = {}
        e.os.geteuid.return_value = 0
        e.runtime(e.parse_args(mode))
        self.assertEqual(e.lock.call_args_list, [call("/run/sms-route-deploy.lock"), call("/run/sms-main-4h.lock")])

    def test_bootstrap_recovers_missing_key(self):
        e = self.e
        args = self.mock_local_release()
        old = e.BACKUP / "release-aaaaaaa.json"
        e.atomic(old, b'{"signature":"missing"}')
        e.execute(args, None)
        path = e.BACKUP / "baseline-aaaaaaa.json"
        self.assertEqual(e.base_receipt(None, e.OLD), path)
        saved = e.read_signed(path)
        self.assertTrue(saved["bootstrap"])
        self.assertEqual(saved["baseline_deadlocks"], 3)
        self.assertEqual(saved["snapshot"], e.sha(b"snapshot"))
        manifest = (f"{e.sha(b'x')}  app.js\n{e.sha(b'x')}  main.py\n{e.SES}  ses_feedback.py\n").encode()
        self.assertEqual(saved["manifest"], e.sha(manifest))
        e.run.assert_called_once_with(*e.OFFLINE, "--read-only", "-i", "-w", "/app", "--entrypoint",
                                      "sha256sum", e.OLD, "-c", "-", data=manifest)
        e.health.assert_called_once_with(e.OLD, b"mx")
        e.ports.assert_called_once_with()
        e.verify_https.assert_called_once_with(e.BASE)
        e.contracts.assert_called_once_with(e.live, False)
        e.dbcheck.assert_called_once_with(False)
        e.snapshot.assert_called_once_with(False)
        e.print.assert_called_with("BASELINE_OK=1", e.BASE, e.OLD, path)
        with self.assertRaisesRegex(RuntimeError, "已存在有效"):
            e.execute(args, None)
        e.initialize(e.parse_args(["--prepare", "--target", "main"]))
        self.assertEqual(e.PREVIOUS, path)

    def test_bootstrap_refuses_overwrite_and_drift(self):
        e = self.e
        args = self.mock_local_release()
        path = e.BACKUP / "baseline-aaaaaaa.json"
        path.symlink_to("missing")
        with self.assertRaisesRegex(RuntimeError, "禁止覆盖"):
            e.execute(args, None)
        path.unlink()
        path.write_bytes(b"original")
        with self.assertRaisesRegex(RuntimeError, "禁止覆盖"):
            e.execute(args, None)
        with self.assertRaises(FileExistsError):
            e.atomic(path, b"changed", exclusive=True)
        self.assertEqual(path.read_bytes(), b"original")
        path.unlink()
        e.run.side_effect = subprocess.CalledProcessError(1, "sha256sum")
        with self.assertRaises(subprocess.CalledProcessError):
            e.execute(args, None)
        e.run.side_effect = None
        e.read_live_stats.return_value = ("1", 4, "", "start")
        with self.assertRaisesRegex(RuntimeError, "死锁"):
            e.execute(args, None)
        e.inspect.return_value[0]["RestartCount"] = 1
        with self.assertRaisesRegex(RuntimeError, "容器"):
            e.execute(args, None)
        self.assertFalse(path.exists())

    def prepare_fast(self):
        e = self.e
        self.mock_local_release()
        old = e.BACKUP / "release-aaaaaaa.json"
        legacy = dict(EVIDENCE_OK=1, target=e.BASE, image=e.OLD,
                      options={k: v for k, v in e.OPTIONS.items() if k not in ("fast_code", "ci_run_id")})
        e.atomic(old, json.dumps(e.sign(legacy, old)).encode())
        candidate = e.NEW

        def run(*cmd, **kwargs):
            if cmd[0] == "sha256sum":
                return e.sha(cmd[1].read_bytes()).encode()
            if cmd[:3] == ("docker", "image", "inspect"):
                if len(cmd) == 4:
                    self.assertEqual(cmd[-1], e.NODE)
                return (e.OLD if "rollback" in cmd[-1] else candidate).encode()
            if cmd[-1] == "/app/ses_feedback.py":
                return e.SES.encode()
            if cmd[-2:] == ("-c", "-"):
                self.assertEqual(kwargs["data"], e.manifest())
                self.assertEqual(cmd[-3], candidate)
            else:
                self.assertTrue(cmd[0] == "tar" or cmd[:2] == ("docker", "tag") or "retired" in cmd)
            return b""

        def logged(name, *cmd, **kwargs):
            result = {"build": "ok", "syntax": "app.js\n", "python-syntax": "main.py\nses_feedback.py\n"}[name]
            e.atomic(e.D / (name + ".log"), result.encode())
            return result

        e.run = Mock(side_effect=run)
        e.logged = Mock(side_effect=logged)
        e.verify_image = Mock(wraps=e.verify_image)
        e.qa = e.suites = e.rehearse = e.keep_backup = e.sql = Mock(side_effect=AssertionError("unexpected"))
        args = e.parse_args(["--prepare", "--target", e.TARGET, "--fast-code", "--ci-run-id", "123",
                             "--baseline-deadlocks", "3", "--base-receipt", str(old)])
        e.execute(args, None)
        self.assertEqual(e.verify_image.call_count, 2)
        e.run.assert_any_call("docker", "image", "inspect", e.NODE)
        self.assertEqual([c.args[0] for c in e.logged.call_args_list], ["build", "syntax", "python-syntax"])
        self.assertIn(e.NODE, e.logged.call_args_list[1].args)
        self.assertIn(e.NEW, e.logged.call_args_list[2].args)
        self.assertEqual(e.mx_digest.call_args_list, [call(True), call(True)])
        return e.read_signed(e.RECEIPT)

    def test_fast_receipt_and_replay(self):
        e = self.e
        saved = self.prepare_fast()
        self.assertEqual(saved["tests"], {"mode": "fast_code", "ci_run_id": "123"})
        self.assertIsNone(saved["rehearsal"])
        self.assertEqual(set(saved["files"]), {"build.log", "manifest.sha256", "syntax.log", "python-syntax.log"})
        e.execute(e.parse_args(["--check-only", "--receipt", str(e.RECEIPT)]), None)
        e.contracts.assert_called_once_with(e.live, False)
        e.dbcheck.assert_called_once_with()
        e.evidence(e.config(), b"mx", True)
        with patch.dict(e.OPTIONS, ci_run_id="124"), self.assertRaises(RuntimeError):
            e.evidence(e.config(), b"mx", True)
        signed = e.RECEIPT.read_bytes()
        e.atomic(e.RECEIPT, signed.replace(b'"123"', b'"124"'))
        with self.assertRaisesRegex(RuntimeError, "签名"):
            e.evidence(e.config(), b"mx")
        e.atomic(e.RECEIPT, signed)
        for name in saved["files"]:
            path = e.D / name
            original = path.read_bytes()
            e.atomic(path, b"changed")
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                e.evidence(e.config(), b"mx")
            e.atomic(path, original)
            path.chmod(0o644)
            with self.assertRaisesRegex(RuntimeError, "权限"):
                e.evidence(e.config(), b"mx")
            path.chmod(0o600)
        e.consume_evidence(e.D / "run")
        with self.assertRaisesRegex(RuntimeError, "重放"):
            e.evidence(e.config(), b"mx")

    def test_fast_switch_keeps_backup_and_gates(self):
        e = self.e
        self.prepare_fast()
        e.runpy.run_path.return_value = {"window": lambda now: (0, float("inf"))}
        e.gate, e.verify, e.keep_backup = Mock(), Mock(), Mock()
        offline = e.run.side_effect
        e.run.side_effect = lambda *a, **kw: b"" if a[0] == "bash" else offline(*a, **kw)
        with patch.object(e, "switch") as switch:
            e.execute(e.parse_args(["--switch", "--receipt", str(e.RECEIPT)]), None)
        e.contracts.assert_called_once_with(e.live, False)
        e.dbcheck.assert_called_once_with()
        self.assertEqual(e.gate.call_args_list, [call(900), call(900)])
        e.run.assert_any_call("bash", "deploy/backup-verified.sh", timeout=1100)
        e.keep_backup.assert_called_once()
        switch.assert_called_once()
        self.assertEqual(e.keep_backup.call_args.args[0], switch.call_args.args[0])
        self.assertTrue((e.D / "switch-used").is_file())
        for failure in (None, "observe"):
            with self.subTest(failure=failure):
                self.exercise_switch(False, failure)
                e.observe.assert_called_once()
                self.assertEqual(e.verify_target.call_count, 2)

    def test_baseline_deadlocks_cli_and_signature(self):
        e = self.e
        prepare = ["--prepare", "--target", "main"]
        self.assertEqual(e.parse_args(prepare).baseline_deadlocks, 0)
        args = e.parse_args(prepare + ["--baseline-deadlocks", "3"])
        self.assertEqual(args.baseline_deadlocks, 3)
        for cmd in [prepare + ["--baseline-deadlocks", bad] for bad in ("-1", "1.1", "true", "1_0", "")] + [
            [mode, "--receipt", "x", "--baseline-deadlocks", "0"]
            for mode in ("--switch", "--check-only", "--check-evidence")
        ]:
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                e.parse_args(cmd)
        e.workspace = e.runpy = Mock()
        e.git = Mock(side_effect=[e.BASE.encode(), e.TARGET.encode()])
        e.validate_scope = Mock(side_effect=RuntimeError("scope reached"))
        with self.assertRaisesRegex(RuntimeError, "scope reached"):
            e.initialize(args)
        self.assertEqual(e.OPTIONS["baseline_deadlocks"], 3)
        signed = e.sign(dict(options=e.OPTIONS), e.RECEIPT)
        e.atomic(e.RECEIPT, json.dumps(signed).encode())
        self.assertEqual(e.read_signed(e.RECEIPT)["options"]["baseline_deadlocks"], 3)
        signed["options"]["baseline_deadlocks"] = 0
        e.atomic(e.RECEIPT, json.dumps(signed).encode())
        with self.assertRaises(RuntimeError):
            e.read_signed(e.RECEIPT)

    def test_live_stats(self):
        e = self.e
        e.OPTIONS = dict(baseline_deadlocks=3)
        e.sql = Mock(return_value=b"12|3||2026-12-01T00:00:00.000000Z\n")
        e.anchor_live_stats()
        self.assertEqual(e.sql.call_args.kwargs, dict(role="sms_runtime"))
        self.assertIn(b"AT TIME ZONE 'UTC'", e.sql.call_args.args[0])
        stats = e.LIVE_DB_STATS
        self.assertEqual(stats, ("12", 3, "", "2026-12-01T00:00:00.000000Z"))
        e.verify_live_stats()
        for i, value in [(0, "13"), (1, 4), (1, 2), (2, "reset"), (3, "restart")]:
            e.read_live_stats = Mock(return_value=(*stats[:i], value, *stats[i + 1 :]))
            with self.assertRaises(RuntimeError):
                e.verify_live_stats()
            if i == 1:
                with self.assertRaises(RuntimeError):
                    e.anchor_live_stats()
            self.assertEqual(e.LIVE_DB_STATS, stats)

    def test_restore_stats_rejects_drift(self):
        e = self.e
        e.LIVE_DB_STATS = ("2", 3, "", "start")
        for stats in [
            ("2", 0, "", "start"),
            ("1", 1, "", "start"),
            ("1", 0, "reset", "start"),
            ("1", 0, "", "restart"),
        ]:
            e.read_live_stats = Mock(return_value=stats)
            with self.assertRaises(RuntimeError):
                e.anchor_restored_stats({"oid": "1"})
            self.assertEqual(e.LIVE_DB_STATS, ("2", 3, "", "start"))

    def test_contracts_distinguish_live_and_replica(self):
        e = self.e
        e.OPTIONS = dict(baseline_deadlocks=3)
        e.LIVE_DB_STATS = ("2", 3, "", "start")
        e.read_live_stats = Mock(return_value=e.LIVE_DB_STATS)
        e.contract = Mock(return_value=b"contract")
        e.versions = Mock(return_value={"staff": 1})
        query = Mock(return_value=b"t")

        def result(stmt, role):
            self.assertEqual(role, "sms_runtime")
            return b"staff|1" if b"module_migrations" in stmt else b"t"

        query.side_effect = result
        e.contracts(query, True, rehearsal=True)
        self.assertIn(call(e.runtime_sql(0), "sms_runtime"), query.call_args_list)
        self.assertIn(call(e.NO_WAITERS, "sms_runtime"), query.call_args_list)
        e.read_live_stats.assert_not_called()
        query.reset_mock()
        e.contracts(query, False)
        self.assertIn(call(e.runtime_sql(3), "sms_runtime"), query.call_args_list)
        self.assertNotIn(call(e.NO_WAITERS, "sms_runtime"), query.call_args_list)
        e.read_live_stats.assert_called_once()
        with self.assertRaisesRegex(RuntimeError, "未授予锁"):
            e.contracts(Mock(return_value=b"f"), True, rehearsal=True)
        for invalid in (True, -1, "3"):
            with self.assertRaises(RuntimeError):
                e.runtime_sql(invalid)

    def test_live_verification_boundaries(self):
        e = self.e
        e.LIVE_DB_STATS = ("2", 3, "", "start")
        e.read_live_stats = Mock(return_value=("2", 4, "", "start"))
        e.sql = e.run = Mock(return_value=b"t\n")
        e.check_output = Mock()
        with self.assertRaisesRegex(RuntimeError, "死锁"):
            e.dbcheck(True)
        e.check_output.assert_called_once_with(["t"], True, 3)
        e.CHANGES = set()
        e.image_files = e.tracked = e.contracts = e.dbcheck = Mock()
        with self.assertRaisesRegex(RuntimeError, "死锁"):
            e.verify_target()
        e.inspect = Mock(return_value=[{"NetworkSettings": {"Networks": {"private": {}}}}])
        e.isolated = e.wait_for = e.end_maintenance = Mock()
        with self.assertRaisesRegex(RuntimeError, "死锁"):
            e.isolate(e.NEW, b"mx", e.TARGET, "probe", dict(image="nginx", environment=dict(DOMAIN="test")))
        self.assertEqual(e.read_live_stats.call_count, 3)

    def test_gate_blocks_long_waits(self):
        e = self.e
        e.workspace = e.idle = e.guarded_snapshot = e.verify_live_stats = Mock()
        e.sql = Mock(side_effect=[b"t\n", b"f\n"])
        with self.assertRaisesRegex(RuntimeError, "5 秒"):
            e.gate(0)
        self.assertIn("NOT granted", e.sql.call_args.args[0])
        self.assertIn("waitstart < clock_timestamp() - interval '5 seconds'", e.sql.call_args.args[0])
        e.sql.side_effect = [b"t\n", b"t\n"]
        e.gate(0)

    def test_observation_detects_new_deadlock(self):
        e = self.e
        e.mark = Mock()
        e.healthy = e.panel = Mock(return_value=True)
        e.run = Mock(return_value=b"")
        e.clock = Mock(side_effect=[0, 61])
        e.LIVE_DB_STATS = ("2", 3, "", "start")
        e.read_live_stats = Mock(return_value=("2", 4, "", "start"))
        with self.assertRaisesRegex(RuntimeError, "死锁"):
            e.observe(e.D, "0")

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
            (".dockerignore", "allow_infra"),
            ("deploy/staff-guard.py", "allow_infra"),
            ("ses_feedback.py", "allow_infra"),
            ("deploy/a.Dockerfile", "allow_infra"),
            ("nginx/config", "allow_nginx"),
            ("old", "allow_delete"),
        ]:
            files[:] = [path]
            with self.assertRaises(RuntimeError):
                e.validate_scope(opts)
            self.assertEqual(e.validate_scope({**opts, flag: True}), {path})
        for path in ("Dockerfile", "requirements.txt", "docker-compose.yml"):
            files[:] = [path]
            with self.assertRaisesRegex(RuntimeError, "禁止离线叠加"):
                e.validate_scope({**opts, "allow_infra": True})
        for path in ("outside.SQL", "deploy/install-staff.sql"):
            files[:] = [path]
            with self.assertRaises(RuntimeError):
                e.validate_scope(opts)
        e.MIGRATIONS = ("staff",)
        e.validate_scope(opts)
        for paths in (["deploy/install-cases.sql"], ["deploy/install-staff.sql", "outside.SQL"]):
            files[:] = paths
            with self.assertRaises(RuntimeError):
                e.validate_scope(opts)
        files[:] = ["deploy/install-staff.sql", "deploy/install-cases.sql"]
        for n in (0, 2):
            e.versions = lambda rev: dict(staff=1, cases=1 if rev == e.BASE else n, payroll=3)
            with self.assertRaises(RuntimeError):
                e.validate_scope(opts)

    def test_staff_contract_history(self):
        e = self.e
        e.MODULES = ("staff","cases","payroll")  # Historical revisions precede desktop.
        e.MIGRATIONS = ("staff",)
        opts = dict(allow_infra=False, allow_nginx=False, allow_delete=False)
        paths = {f"deploy/install-{m}.sql" for m in e.MODULES}
        self.enterContext(contextlib.chdir(SCRIPT.parents[1]))
        for base, target, v in (("0de0f13", "315009f", 6), ("c83fba9", "ff27684", 7)):
            with self.subTest(base=base, target=target):
                e.BASE, e.TARGET = base, target
                if (
                    shutil.which("git")
                    and Path(".git").exists()
                    and all(
                        subprocess.run(
                            ["git", "cat-file", "-e", rev + "^{commit}"], stderr=subprocess.DEVNULL
                        ).returncode
                        == 0
                        for rev in (base, target)
                    )
                ):
                    self.assertEqual(e.versions(base), dict(staff=v, cases=2, payroll=3))
                    self.assertEqual(e.versions(target), dict(staff=v + 1, cases=2, payroll=3))
                    changes = e.validate_scope(opts)
                else:
                    # Shallow CI and offline archives replay the same SQL delta.
                    delta = b"".join(p.encode() + b"\0" for p in paths)
                    with patch.multiple(
                        e,
                        git=lambda *a: b"" if "--diff-filter=D" in a else delta,
                        versions=lambda rev: dict(staff=v + (rev == target), cases=2, payroll=3),
                        contract=Mock(),
                    ):
                        changes = e.validate_scope(opts)
                self.assertEqual({p for p in changes if p.endswith(".sql")}, paths)

    def test_staff_payroll_upgrade_scope(self):
        e = self.e
        e.BASE, e.TARGET = "6d9141f", "HEAD"
        args = e.parse_args(["--prepare","--target","HEAD","--migrate","staff,payroll","--baseline-deadlocks","3"])
        e.MIGRATIONS = tuple(args.migrate)
        self.assertEqual(e.MIGRATIONS, ("staff","payroll"))
        self.assertEqual(args.baseline_deadlocks, 3)
        paths = {f"deploy/install-{m}.sql" for m in e.MODULES}
        delta = b"".join(p.encode()+b"\0" for p in paths)
        e.git = lambda *a: b"" if "--diff-filter=D" in a else delta
        e.installer = lambda m, rev: (SCRIPT.parent / f"install-{m}.sql").read_bytes()
        self.assertEqual(e.versions(e.TARGET),dict(staff=11,cases=6,payroll=4,desktop=1))
        versions=e.versions
        e.versions=lambda rev: dict(staff=10,cases=6,payroll=3,desktop=1) if rev==e.BASE else versions(rev)
        self.assertEqual(e.validate_scope(vars(args)), paths)

    def test_cases_only_upgrade_with_payroll_dependency(self):
        e = self.e
        e.BASE, e.TARGET = "8a741d1", "HEAD"
        args = e.parse_args(["--prepare", "--target", "HEAD", "--migrate", "cases", "--baseline-deadlocks", "3"])
        e.MIGRATIONS = tuple(args.migrate)
        paths = {"deploy/install-cases.sql", "deploy/install-payroll.sql"}
        e.git = lambda *a: b"" if "--diff-filter=D" in a else b"".join(p.encode()+b"\0" for p in paths)
        e.installer = lambda m, rev: (SCRIPT.parent / f"install-{m}.sql").read_bytes()
        versions = e.versions
        e.versions = lambda rev: dict(staff=11,cases=5,payroll=4,desktop=1) if rev==e.BASE else versions(rev)
        self.assertEqual(e.validate_scope(vars(args)), paths)

    def test_image_scope_and_host_checks(self):
        e = self.e
        self.enterContext(contextlib.chdir(e.D))
        e.CHANGES = {".github/workflows/check.yml", ".dockerignore", "app.py"}
        for name in e.CHANGES:
            Path(name).parent.mkdir(exist_ok=True, parents=True)
            Path(name).write_text(name)
        e.tracked = lambda rev: e.CHANGES
        e.ref = lambda rev, name: name.encode()
        e.target_files = lambda: {p: e.sha(p.encode()) for p in e.CHANGES}
        digest = e.sha(b"app.py")
        self.assertEqual(e.image_files(), {"app.py": digest})
        self.assertEqual(e.manifest(), f"{digest}  app.py\n".encode())
        e.run = Mock(return_value=digest.encode())
        e.contracts = e.dbcheck = Mock()
        e.verify_live_stats = Mock()
        e.verify_target()
        e.run.assert_called_once_with("docker", "exec", e.APP, "sha256sum", "/app/app.py")
        Path(".dockerignore").write_text("drift")
        with self.assertRaisesRegex(RuntimeError, "工作树"):
            e.verify_target()
        e.sources = Mock(side_effect=RuntimeError("after archive"))
        with self.assertRaisesRegex(RuntimeError, "after archive"):
            e.qa("nonce")
        self.assertEqual(e.run.call_args.kwargs["data"], b"app.py\0")

    def test_prepare_prerequisites(self):
        e = self.e
        self.assertIn("test_release_engine", e.CORE)
        e.run = Mock(side_effect=[b"", b"", RuntimeError("missing QA")])
        e.capacity = Mock()
        with self.assertRaisesRegex(RuntimeError, "missing QA"):
            e.prepare(False)
        e.capacity.assert_not_called()
        self.assertEqual(
            e.run.call_args_list,
            [
                call("docker", "image", "inspect", image)
                for image in ("postgres:16-alpine", "node:22-alpine", e.QA)
            ],
        )

    def test_build_keeps_ignore_and_target_ses(self):
        e = self.e
        e.PREFIX = "release-test-"
        e.CHANGES = {"ses_feedback.py"}
        e.capacity = e.ports = e.healthy = e.mx_digest = e.git = Mock()
        e.config = Mock(return_value={"ses_feedback.py": b"host"})
        e.target_files = Mock(return_value={".dockerignore": "digest"})
        e.tags = Mock(return_value=("new", "old"))
        e.retired = Mock(return_value=[])
        e.keep_backup = Mock()
        e.os = Mock()
        e.fds.append(1)

        def run(*cmd, **kwargs):
            if cmd[0] == "tar":
                (e.D / "src/.dockerignore").write_text(".github/")
                (e.D / "src/ses_feedback.py").write_bytes(b"target")
            return e.SES.encode()

        e.run = run
        e.logged = Mock(side_effect=RuntimeError("build intercepted"))
        with self.assertRaisesRegex(RuntimeError, "build intercepted"):
            e.prepare(False)
        src = e.logged.call_args.args[-1]
        self.assertEqual((src / ".dockerignore").read_text(), ".github/")
        self.assertEqual((src / "ses_feedback.py").read_bytes(), b"target")
        self.assertNotIn(b"RUN mv", e.logged.call_args.kwargs["data"])

    def test_observation_preserves_primary_error(self):
        e = self.e
        e.mark = Mock()
        e.healthy = Mock(side_effect=RuntimeError("primary"))
        e.run = Mock(side_effect=OSError("secondary"))
        with self.assertRaisesRegex(RuntimeError, "primary"):
            e.observe(e.D, "0")
        self.assertEqual([c.kwargs["timeout"] for c in e.run.call_args_list], [5] * len(e.FOUR))
        e.healthy = e.panel = Mock(return_value=True)
        e.clock = Mock(side_effect=[0, 61])
        with self.assertRaisesRegex(OSError, "secondary"):
            e.observe(e.D, "0")

    def test_nginx_permissions(self):
        e = self.e
        self.enterContext(contextlib.chdir(e.D))
        f = Path("nginx/templates/default.conf")
        f.parent.mkdir(mode=0o700, parents=True)
        f.touch(mode=0o600)
        e.git = Mock(return_value=str(f).encode())
        e.permissions()
        self.assertIn("nginx/templates", e.git.call_args.args)
        self.assertEqual(f.stat().st_mode & 0o777, 0o644)
        self.assertEqual(f.parent.stat().st_mode & 0o777, 0o755)

    def test_receipt_paths_options_and_ses(self):
        e = self.e
        alias = e.D / "alias"
        alias.symlink_to(e.D)
        e.BACKUP = alias
        e.git = Mock(return_value=e.BASE.encode())
        e.workspace = e.runpy = Mock()
        opts = dict(
            allow_infra=True, allow_delete=False, allow_nginx=False, migrate=["staff"], baseline_deadlocks=3,
            fast_code=False, ci_run_id=None, allow_active_switch=False
        )
        saved = dict(base=e.BASE, target=e.TARGET, previous="base.json", options=opts)
        args = e.parse_args(["--check-only", "--receipt", str(e.D / "release-bbbbbbb.json")])
        e.validate_scope = Mock(return_value={"ses_feedback.py"})
        for previous in ("../x.json", "a\\b.json", "/x.json", None):
            e.read_signed = Mock(return_value={**saved, "previous": previous})
            with self.assertRaisesRegex(RuntimeError, "纯文件名"):
                e.initialize(args)
        for bad in (
            {},
            None,
            {**opts, "extra": True},
            {k: v for k, v in opts.items() if k != "baseline_deadlocks"},
            *({**opts, "baseline_deadlocks": v} for v in (True, -1, 1.0, "3", None)),
            {**opts, "allow_delete": 1},
            {**opts, "migrate": "staff"},
            {**opts, "migrate": ["staff", "staff"]},
        ):
            e.read_signed = Mock(return_value={**saved, "options": bad})
            with self.assertRaisesRegex(RuntimeError, "发布选项"):
                e.initialize(args)
        e.validate_scope.assert_not_called()
        self.enterContext(contextlib.chdir(e.D))
        Path("ses_feedback.py").write_bytes(b"local")
        e.read_signed = Mock(return_value=saved)
        e.tracked = Mock(return_value=set())
        e.ref = Mock(return_value=b"target")
        with self.assertRaisesRegex(RuntimeError, "禁止静默覆盖"):
            e.initialize(args)

    def test_db_output_future_indexes(self):
        e = self.e
        e.versions = Mock(return_value=dict(staff=8, payroll=3, cases=2))
        lines = [
            "死锁次数 (1, 2, 3, 0)",
            "邮箱全部暂停 True",
            "无效索引数 0",
            "ROLLBACK",
            "证件密钥格式及分机密钥区分检查 True",
            "档案 v8 全部字段、权限及索引契约通过",
            "工资逐日明细账 v3 字段、外键、索引与最小权限检查通过",
            "分案与回款 v2 权限、规则冻结及去重索引检查通过",
            "只读、PG版本、运行账户匹配、非超级用户 ('on', '160015', True, True)",
        ]
        ok = lines + ["档案字段、表权限和六项索引检查 True"]
        e.check_output(ok)
        changed = ["死锁次数 (1, 2, 3, 3)", *ok[1:]]
        e.check_output(changed, expected_deadlocks=3)
        e.check_offline_output(ok + [e.OFFLINE_LOCKS])
        for bad in (ok, changed + [e.OFFLINE_LOCKS], ok + [e.OFFLINE_LOCKS] * 2):
            with self.assertRaises(RuntimeError):
                e.check_offline_output(bad)
        with self.assertRaises(RuntimeError):
            e.check_output(lines + ["档案字段、表权限和六项索引检查 False"])

    def test_main_reports_only_program_and_exit_code(self):
        e = self.e
        e.threading = e.signal = e.parse_args = Mock()
        e.execute = Mock(side_effect=subprocess.CalledProcessError(42, ["/usr/bin/docker", "secret"]))
        with self.assertRaises(SystemExit):
            e.main()
        e.print.assert_any_call("失败程序", "docker", "退出码", 42)
        self.assertNotIn("secret", str(e.print.call_args_list))

    def test_first_desktop_install(self):
        from desktop_watch.schema import contract
        e = self.e
        e.ref = lambda rev, p: (SCRIPT.parents[1] / p).read_bytes()
        e.git = lambda *args: b"deploy/install-desktop.sql\0" if args[0]=="diff" and "-z" in args else b""
        self.assertEqual(e.versions(e.BASE)["desktop"], 0)
        self.assertEqual(e.versions(e.TARGET)["desktop"], 1)
        self.assertEqual(e.contract("desktop", e.TARGET).strip(), contract().encode().strip())
        with self.assertRaises(RuntimeError):
            e.validate_scope(e.OPTIONS)
        e.MIGRATIONS = ("desktop",)
        self.assertEqual(e.validate_scope(e.OPTIONS), {"deploy/install-desktop.sql"})
        self.assertEqual(e.excluded(), {"desktop": 0})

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
        alias = e.D / "alias"
        alias.symlink_to(e.D)
        with patch.object(e, "BACKUP", alias):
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
        nonce = e.secrets.token_hex(24)
        reporter = e.REPORTER.replace("sys.stderr.flush()", "sys.stderr.write('tail'); sys.stderr.flush()")
        log = subprocess.check_output(
            [sys.executable, "-Bu", "-c", reporter, nonce, "fixture"],
            cwd=e.D,
            stderr=subprocess.STDOUT,
            text=True,
        )

        def validate(text):
            return e.validate_report(text, nonce, "tests", ["fixture"])

        self.assertEqual(validate(log + "thread exited\n")["passed"], 2)
        self.assertIn("tail\n__RELEASE_REPORT_", log)
        line = next(x for x in log.splitlines() if x.startswith("__RELEASE_REPORT_"))
        prefix, raw = line.split(":", 1)
        data = json.loads(raw)
        for bad in (log + log, log.replace(nonce, "fake"), raw, log.replace("test_sqlite", "test_other")):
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
            "runtime initialize anchor_live_stats health snapshot ports verify_https evidence contracts dbcheck"
        ).split():
            setattr(e, name, Mock())
        e.config, e.mx_digest = Mock(return_value={}), Mock(return_value=b"mx")
        e.RECEIPT = e.D / "test.json"
        e.RECEIPT.write_text("{}")
        e.run = e.switch = e.consume_evidence = e.prepare = Mock(
            side_effect=AssertionError("unexpected mutation")
        )
        e.execute(e.parse_args(["--check-only", "--receipt", str(e.RECEIPT)]), None)
        e.anchor_live_stats.assert_called_once_with()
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
        log = "# tests 48\n# pass 48\n# skipped 0\n# cancelled 0\n# fail 0\n# todo 0\n"
        self.assertEqual(self.e.validate_js('ok 1 - "not ok" in name\n' + log), 48)
        for bad in (
            log + log,
            log.replace("# todo 0", ""),
            log.replace("todo 0", "todo 1"),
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
        e.replica_command = Mock(side_effect=[b"log", b"t\n"])
        e.check_output = Mock()
        e.offline_modules("a" * 64, e.D)
        cmd = e.replica_command.call_args_list[0].args[0]
        self.assertIn("--read-only", cmd)
        self.assertIn("container:" + "a" * 64, cmd)
        self.assertNotIn("sms-platform-db", str(cmd))
        compile(e.replica_command.call_args_list[0].kwargs["data"], "checker", "exec")
        self.assertIn(e.runtime_sql(0), e.replica_command.call_args.kwargs["data"])
        e.replica_command.side_effect = [b"log", b"f\n"]
        with self.assertRaisesRegex(RuntimeError, "未授予锁"):
            e.offline_modules("a" * 64, e.D)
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
        e.OPTIONS = dict(
            allow_infra=False, allow_delete=False, allow_nginx=False, migrate=[], baseline_deadlocks=1,
            fast_code=False, ci_run_id=None, allow_active_switch=False
        )
        directory = e.PREFIX + "abcdefgh"
        (e.BACKUP / directory).mkdir(mode=0o700)
        data = dict(
            base=e.BASE,
            target=e.TARGET,
            image=e.NEW,
            rollback=e.OLD,
            options=e.OPTIONS,
            directory=directory,
            ses=e.SES,
            script=e.sha(SCRIPT.read_bytes()),
            EVIDENCE_OK=1,
        )
        e.verify_image = Mock()
        for edit in (dict(EVIDENCE_OK=True), dict(EVIDENCE_OK=1.0), dict(script="0" * 64)):
            e.atomic(e.RECEIPT, json.dumps(e.sign({**data, **edit}, e.RECEIPT)).encode())
            with self.assertRaisesRegex(RuntimeError, "证据标志"):
                e.evidence({}, b"mx", True)
        e.verify_image.assert_not_called()
        invalid = {**data, "options": {**e.OPTIONS, "baseline_deadlocks": True}}
        e.atomic(e.RECEIPT, json.dumps(e.sign(invalid, e.RECEIPT)).encode())
        with self.assertRaisesRegex(RuntimeError, "发布选项"):
            e.evidence({}, b"mx", True)
        e.atomic(e.RECEIPT, json.dumps(e.sign(data, e.RECEIPT)).encode())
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

    def test_qa_postgres_capacity(self):
        e = self.e
        e.image_files = Mock(return_value={})
        e.run = Mock(return_value=b"archive")
        e.qa_syntax = e.logged = e.validate_js = e.validate_report = Mock()
        e.suites = Mock(return_value={"passwords": [e.PASSWORD], "tests": ["fixture"]})
        e.postgres = Mock(side_effect=lambda *args: contextlib.nullcontext("ephemeral"))
        e.qa("nonce")

        self.assertEqual(e.postgres.call_count, 2)
        for invocation in e.postgres.call_args_list:
            image, *args = invocation.args
            self.assertEqual(image, "postgres:16-alpine")
            self.assertEqual(args[args.index("--cpus") + 1], "0.6")
            memory = args[args.index("--memory") + 1]
            mount = args[args.index("--tmpfs") + 1]
            self.assertRegex(memory, r"^[0-9]+m$")
            self.assertRegex(mount, r"^/var/lib/postgresql/data:rw,size=[0-9]+m$")
            memory_mb = int(memory[:-1])
            tmpfs_mb = int(mount.split("size=")[1][:-1])
            self.assertGreaterEqual(tmpfs_mb, 1024)
            self.assertGreaterEqual(memory_mb, 1536)
            self.assertGreater(memory_mb, tmpfs_mb)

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
                "# tests 1\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0",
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
            for failure in ("capture_schema", "migrate", "verify_target", "observe", None):
                with self.subTest(migration=migrate, failure=failure):
                    self.exercise_switch(migrate, failure)

    def test_active_switch_observed_user_change(self):
        e = self.e
        e.OPTIONS["allow_active_switch"] = True
        self.exercise_switch(False, None, post_snap=b"fixed\nupdated")
        e.observe.assert_called_once()
        self.assertFalse(e.rollback)
        self.assertTrue(any("保留已上线版本" in str(c) for c in e.print.call_args_list))

    def test_snapshot_drift_during_rollback(self):
        self.exercise_switch(False, "observe", changed=True)
        self.assertTrue(any("保留线上写入" in str(c) for c in self.e.print.call_args_list))
        self.exercise_switch(False, "verify_target", changed=True)
        self.exercise_switch(True, "observe", changed=True)

    def test_code_rollback_after_new_deadlock(self):
        e = self.e
        for phase in ("verify_target", "isolate", "observe"):
            with self.subTest(phase=phase):
                e.print.reset_mock()
                self.exercise_switch(False, phase, deadlock=True)
                e.wait_for.assert_any_call(e.sessions, 40)
                e.print.assert_any_call("警告：NEW 期间新增死锁次数", 1, "OLD 回滚基线", 4)
                e.end_maintenance.assert_called_with(e.maintenance.call_args.args[-1])
                self.assertEqual(e.public.call_args.args[1], e.BASE)
                e.print.assert_any_call("基线恢复通过", e.BASE)

    def test_rollback_stats_reject_drift(self):
        e = self.e
        stats = ("2", 4, "", "start")
        e.read_live_stats = Mock(return_value=stats)
        e.LIVE_DB_STATS = None
        with self.assertRaises(RuntimeError):
            e.anchor_rollback_stats()
        e.LIVE_DB_STATS = ("2", 3, "", "start")
        e.anchor_rollback_stats()
        # A second increase after OLD starts must fail normal checks.
        e.read_live_stats.return_value = ("2", 5, "", "start")
        with self.assertRaises(RuntimeError):
            e.verify_live_stats()
        for i, value in [(0, "1"), (1, 3), (2, "reset"), (3, "restart")]:
            e.read_live_stats.return_value = (*stats[:i], value, *stats[i + 1 :])
            with self.assertRaises(RuntimeError):
                e.anchor_rollback_stats()
            with self.assertRaises(RuntimeError):
                e.verify_live_stats()
            self.assertEqual(e.LIVE_DB_STATS, stats)

    def exercise_switch(self, migration, failure, changed=False, deadlock=False, post_snap=None):
        e = self.e
        e.rollback = False
        e.MIGRATIONS = ("staff",) if migration else ()
        e.signal = Mock()
        e.inspect = Mock(return_value=[dict(Image="ng", Id="original")])
        e.run = Mock(
            side_effect=lambda *a: b'{"services":{"nginx":{"image":"ng"}}}' if "config" in a else b"ng"
        )
        e.git = Mock(return_value=(e.BASE if failure in ("capture_schema", "migrate") else e.TARGET).encode())
        original = ("2", 3, "", "start")
        restored = ("1", 0, "", "start")
        e.LIVE_DB_STATS = original
        e.read_live_stats = Mock(side_effect=lambda: restored if e.restore.called else original)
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
        frozen = b"fixed\nusers"
        e.gate.return_value = e.guarded_snapshot.return_value = e.snapshot.return_value = frozen
        if post_snap is not None:
            def after_observe(quiet):
                e.observe.assert_called_once()
                self.assertFalse(quiet)
                return post_snap

            e.snapshot.side_effect = after_observe
        expected = "injected"
        if deadlock:
            increased = ("2", 4, "", "start")

            def check_phase(*args):
                if not e.rollback:
                    e.read_live_stats = Mock(return_value=increased)
                e.verify_live_stats()

            getattr(e, failure).side_effect = check_phase
            if failure != "isolate":
                e.isolate.side_effect = lambda *args: e.verify_live_stats()
            e.dbcheck.side_effect = e.verify_live_stats
            e.contracts.side_effect = lambda *args: e.verify_live_stats()
            expected = "数据库身份、死锁、统计重置或启动时间变化"
        elif failure:
            getattr(e, failure).side_effect = RuntimeError("injected")
        if changed:
            e.snapshot.side_effect = [frozen, b"changed"] if migration else [b"changed"]
            if migration or failure == "verify_target":
                expected = "恢复后邮件或授权计费摘要变化"
        with self.assertRaisesRegex(RuntimeError, expected) if failure else contextlib.nullcontext():
            e.switch(e.D, (), b"fixed", b"mx", frozen, e.WebTiming())
        if changed:
            e.snapshot.assert_called_with(False)
        reset = failure in ("verify_target", "isolate", "observe")
        if reset:
            index = e.git.call_args_list.index(call("reset", "--keep", e.BASE))
            self.assertEqual(
                e.git.call_args_list[index - 1], call("status", "--short", "--untracked-files=no")
            )
        cloned = migration and failure != "capture_schema"
        baseline = restored if cloned and failure else original
        self.assertEqual(e.LIVE_DB_STATS, increased if deadlock else baseline)
        self.assertEqual(e.freeze.called, cloned)
        self.assertEqual(e.restore.called, bool(cloned and failure))
        self.assertEqual(e.start_web.call_args.args[0], e.OLD if failure else e.NEW)
        self.assertEqual(e.isolate.call_args.args[2], e.BASE if failure else e.TARGET)
        self.assertEqual(e.public.call_args.args[2], "original")
        self.assertIn(call("start", e.TIMER), e.system.call_args_list)
        self.assertEqual(call("reset", "--keep", e.BASE) in e.git.call_args_list, reset)
        if failure:
            self.assertEqual(e.signal.signal.call_count, 3)


if __name__ == "__main__":
    unittest.main()
