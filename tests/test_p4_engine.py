from __future__ import annotations

import io
import json
import os
import shutil
import site
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cowork import auto_route, budget, check_engine, cli, config, contract, dispatch, gate, pm, quota, reviews, swift_cache
from cowork import queue_scheduler as queue
from tests._helpers import patch_unpaused_team


class P4Tests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.stack.enter_context(patch.dict(os.environ, COWORK_VERIFICATION_DIR=str(self.tmp / "private"),
                                     COWORK_SWIFT_CACHE_DIR=str(self.tmp / "cache"), COWORK_NO_SWIFT_CACHE="1"))

    def test_real_workers_and_serial(self):
        root = self.tmp / "repo"
        tests = root / "tests"
        tests.mkdir(parents=True)
        (tests / "__init__.py").touch()
        (tests / "root_probe.py").write_text("VALUE = 42")
        (root / "src").symlink_to(config.ROOT / "src")
        for suffix in ("alpha", "beta"):
            module = "test_p4_isolation_" + suffix
            self.addCleanup(sys.modules.pop, module, None)
            (tests / (module + ".py")).write_text("""import os, unittest
from pathlib import Path
from cowork import config, sessions, quota, budget, monitor, reviews

class Probe(unittest.TestCase):
    def test_state(self):
        self.assertNotIn("COWORK_ACTIVE_PM", os.environ)
        if os.getenv("P4_PARALLEL"):
            from tests.root_probe import VALUE
            self.assertEqual(VALUE, 42)
            self.assertEqual(os.environ["COWORK_IN_CHECK_WORKER"], "1")
            self.assertEqual(os.environ["COWORK_CHECK_WORKERS"], "1")
            self.assertEqual(os.environ["COWORK_NO_VERIFY_REUSE"], "1")
            self.assertEqual(os.environ["PYTHONDONTWRITEBYTECODE"], "1")
            self.assertEqual(os.environ["PYTHONSAFEPATH"], "1")
            state = config.STATE_DIR
            self.assertEqual(state, Path(os.environ["COWORK_STATE_DIR"]))
            for path in (quota._path(None), sessions.BINDINGS_FILE, monitor.MONITOR_DIR, budget.ledger_path(),
                         reviews._active_state_dir(), Path(os.environ["COWORK_MCP_PID_FILE"])):
                self.assertTrue(path.is_relative_to(state))
            for key in ("HOME", "TMPDIR"):
                self.assertEqual(Path(os.environ[key]).parent, state.parent)
            (state / "exclusive").touch(exist_ok=False)
            print(state)
""")
        before = cli.workspace_fingerprint()
        self.assertIsNotNone(before)
        with patch.object(cli, "ROOT", root), patch.object(config, "ROOT", root), \
                patch.dict(os.environ, COWORK_ACTIVE_PM="codex", P4_PARALLEL=""):
            serial = cli.check(1)["tests"]
            with patch.dict(os.environ, COWORK_IN_CHECK_WORKER="1"):
                nested = cli.check(4)["tests"]
                self.assertFalse(nested["parallel"])
                self.assertEqual(nested["executed_ids"], serial["executed_ids"])
            with patch.dict(os.environ, P4_PARALLEL="yes", COWORK_CHECK_WORKERS="2", PYTHONSAFEPATH="",
                            COWORK_USAGE_FILE=str(self.tmp / "host")):
                os.environ.pop("COWORK_IN_CHECK_WORKER", None)
                parallel = cli.check()["tests"]
            self.assertEqual(os.environ["COWORK_ACTIVE_PM"], "codex")
        for report in (serial, parallel):
            self.assertEqual(report["returncode"], 0, report["stderr"])
            self.assertEqual(report["ran"], 2)
        self.assertEqual(serial["workers"], 1)
        self.assertEqual(parallel["workers"], 2)
        self.assertCountEqual(serial["executed_ids"], parallel["executed_ids"])
        states = set(parallel["output"].splitlines())
        self.assertEqual(len(states), 2)
        self.assertFalse(any(Path(path).exists() for path in states))
        self.assertFalse((self.tmp / "host").exists())
        self.assertEqual(before, cli.workspace_fingerprint())
        self.assertEqual((swift_cache.store() / "check_timings.json").stat().st_mode & 0o777, 0o600)

    def test_worker_preserves_enabled_user_site_with_isolated_home(self):
        root = self.tmp / "repo"
        tests = root / "tests"
        tests.mkdir(parents=True)
        (root / "src").symlink_to(config.ROOT / "src")
        packages = self.tmp / "host" / "site-packages"
        packages.mkdir(parents=True)
        (packages / "p4_user_dependency.py").write_text("VALUE = 42")
        (packages / "p4_local.py").write_text("ORIGIN = 'user'")
        (packages / "colorsys.py").write_text("ORIGIN = 'user'")
        (tests / "p4_local.py").write_text("ORIGIN = 'repo'")
        (tests / "test_site_probe.py").write_text("""import colorsys, importlib.util, os, site, subprocess, sys, unittest
from pathlib import Path

class Probe(unittest.TestCase):
    def test_import(self):
        import p4_local
        self.assertEqual(p4_local.ORIGIN, "repo")
        self.assertEqual(colorsys.rgb_to_hsv(1, 0, 0), (0, 1, 1))
        self.assertEqual(Path(os.environ["PYTHONUSERBASE"]), Path.home() / ".local")
        self.assertEqual(Path(site.getuserbase()), Path.home() / ".local")
        if site.ENABLE_USER_SITE and os.environ["P4_SITE_ENABLED"] == "1":
            import p4_user_dependency
            self.assertEqual(p4_user_dependency.VALUE, 42)
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).parent))
            code = "import p4_user_dependency as dep; print(dep.VALUE)"
            self.assertEqual(subprocess.check_output([sys.executable, "-B", "-c", code], env=env, text=True).strip(), "42")
        else:
            self.assertIsNone(importlib.util.find_spec("p4_user_dependency"))
        code = "import importlib.util; print(importlib.util.find_spec('p4_user_dependency'))"
        self.assertEqual(subprocess.check_output([sys.executable, "-s", "-B", "-c", code], text=True).strip(), "None")
        print(Path.home())
        print(os.environ["PYTHONPATH"])
""")
        ids = ["test_site_probe.Probe.test_import"]
        for enabled in (True, False):
            with self.subTest(enabled=enabled), patch.object(site, "ENABLE_USER_SITE", enabled), \
                    patch.object(site, "getusersitepackages", return_value=str(packages)), \
                    patch.dict(os.environ, PYTHONUSERBASE="/host/leak", P4_SITE_ENABLED=str(int(enabled))):
                shard = self.tmp / f"shard-{enabled}"
                shard.mkdir()
                result = check_engine._worker(root, {"tests/test_site_probe.py": ids}, shard)
                self.assertEqual(result["returncode"], 0, result["stderr"])
                self.assertEqual(result["executed_ids"], ids)
                home, paths = result["output"].splitlines()
                self.assertEqual(Path(home), shard / "home")
                self.assertEqual(paths.split(os.pathsep), list(map(str, [root, root / "src", tests, root / "tools"])))
                links = list((shard / "home/.local").rglob("cowork.pth"))
                self.assertEqual([p.read_text().strip() for p in links], [str(packages)] if enabled else [])

    def test_accept_reexec_requires_run_check(self):
        import manage

        python = self.tmp / "tools/.venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        args = ["accept", "--task-id", "probe", "--json"]
        with patch.object(manage, "ROOT", self.tmp), patch.object(os, "execv") as execute:
            os.environ.pop("COWORK_NO_REEXEC", None)
            manage._maybe_reexec_venv(args)
            execute.assert_not_called()
            args.append("--run-check")
            manage._maybe_reexec_venv(args)
            execute.assert_called_once_with(str(python), [str(python), "-B", str(Path(manage.__file__).resolve()), *args])
            self.assertEqual(os.environ["COWORK_NO_REEXEC"], "1")
            manage._maybe_reexec_venv(args)
            execute.assert_called_once()

    def test_merge_and_lpt(self):
        with self.assertRaisesRegex(ValueError, "workers"):
            cli.check(0)
        groups = {"a": ["a"], "b": ["b"], "c": ["c"]}
        buckets = check_engine.shards(groups, 2, {"a": 7, "b": 2, "c": 1})
        self.assertEqual([list(b) for b in buckets], [["a"], ["b", "c"]])
        row = dict(check_engine._empty(), returncode=0, executed_ids=["a", "b", "c"], ran=3)
        self.assertEqual(check_engine.merge(groups, [groups], [row])["returncode"], 0)
        for invalid in (dict(executed_ids=["a", "b"]), dict(executed_ids=["a", "a", "c"]),
                        dict(ran=2), dict(returncode=1), dict(skipped=1), dict(unexpected_successes=1),
                        dict(errors=1), dict(failures=1)):
            with self.subTest(invalid=invalid):
                self.assertEqual(check_engine.merge(groups, [groups], [row | invalid])["returncode"], 1)

    def test_swift_key(self):
        test = self.tmp / "tests/test_pill.py"
        test.parent.mkdir()
        test.write_bytes(b"test")
        source = self.tmp / "a.swift"
        source.write_bytes(b"src")
        self.stack.enter_context(patch.object(swift_cache, "ROOT", self.tmp))
        self.stack.enter_context(patch.object(shutil, "which", return_value="xcrun"))
        self.stack.enter_context(patch.dict(os.environ, SDKROOT="sdk"))
        probe = self.stack.enter_context(patch.object(swift_cache, "_probe", return_value="v"))
        args = ["-module-cache-path", "one", "-O", "-o", "out", "-swift-version", "6",
                "-framework", "AppKit", str(source)]

        def key(argv=args, real="swiftc"):
            return swift_cache.cache_key(real, argv)[1]

        original = key()
        self.assertEqual(key(["-module-cache-path", "two", "-O", "-o", "next", *args[5:]]), original)
        for argv in (["-typecheck", str(source)], args + ["-warnings-as-errors"],
                     [*args[:6], "5", *args[7:]], [*args[:8], "SwiftUI", str(source)]):
            self.assertNotEqual(key(argv), original)
        self.assertNotEqual(key(real="other"), original)
        for file in (source, test):
            saved = file.read_bytes()
            file.write_bytes(saved + b"x")
            self.assertNotEqual(key(), original)
            file.write_bytes(saved)
        for option in ("--version", "--show-sdk-version", "--show-sdk-path"):
            probe.side_effect = lambda *a: "changed" if a[-1] == option else "v"
            self.assertNotEqual(key(), original)
        probe.side_effect = None
        with patch.dict(os.environ, SDKROOT="other"):
            self.assertNotEqual(key(), original)
        with patch.object(swift_cache.platform, "machine", return_value="other"):
            self.assertNotEqual(key(), original)

    def test_proxy(self):
        os.environ.pop("SDKROOT", None)
        tool = self.tmp / "swiftc"
        tool.write_text("""#!/bin/sh
if [ "$1" = --version ]; then echo tool; exit 0; fi
echo compile >> "$CALLS"
if [ "$1" = -O ]; then printf binary > "$3"; fi
if [ -n "$WARN" ]; then echo warning >&2; fi
""")
        tool.chmod(0o700)
        sdk = self.tmp / "xcrun"
        sdk.write_text("#!/bin/sh\necho SDK\n")
        sdk.chmod(0o700)
        source = self.tmp / "a.swift"
        source.write_text("source")
        output = self.tmp / "out"
        calls = self.tmp / "calls"
        cache = self.tmp / "cache"
        self.stack.enter_context(patch.dict(os.environ, PATH=str(self.tmp), CALLS=str(calls), WARN=""))
        with swift_cache.proxy():
            self.assertEqual(shutil.which("swiftc"), str(tool))
        os.environ["COWORK_NO_SWIFT_CACHE"] = "0"
        with patch.dict(os.environ, PATH=""), swift_cache.proxy():
            self.assertIsNone(shutil.which("swiftc"))

        def run(*args):
            return subprocess.run(["swiftc", *args, str(source)], check=True, capture_output=True)

        release = ("-O", "-o", str(output))
        with swift_cache.proxy() as stats:
            self.assertEqual(swift_cache.compiler(), str(tool))
            for _ in range(2):
                run("-typecheck")
                run(*release)
            self.assertTrue(os.access(output, os.X_OK))
            binary = next(cache.glob("*.bin"))
            binary.write_bytes(b"tampered")
            run(*release)
            self.assertEqual(output.read_bytes(), b"binary")
            binary.unlink()
            binary.symlink_to(source)
            run(*release)
            self.assertFalse(binary.is_symlink())
            self.assertEqual(source.read_text(), "source")
            record = binary.with_suffix(".json")
            record.write_text(json.dumps(dict(json.loads(record.read_text()), hmac="invalid")))
            run(*release)
            run("-unknown")
            with patch.dict(os.environ, WARN="1"):
                for _ in range(2):
                    self.assertIn(b"warning", run("-typecheck", "-warnings-as-errors").stderr)
            modules = self.tmp / "modules"
            modules.mkdir()
            (modules / "foreign.pcm").write_bytes(b"foreign")
            for _ in range(2):
                run("-typecheck", "-module-cache-path", str(modules))
            shim = shutil.which("swiftc")
            env = dict(PATH=str(self.tmp), CALLS=str(calls))
            subprocess.run([shim, "-typecheck", str(source)], env=env, check=True)
            env["COWORK_SWIFT_CACHE_DIR"] = str(cache)
            subprocess.run([shim, "-typecheck", str(source)], env=env, check=True)
            env["COWORK_SWIFT_STATS"] = str(modules)
            subprocess.run([shim, "-typecheck", str(source)], env=env, check=True)
        self.assertEqual(stats["hits"], 2)
        self.assertEqual(stats["misses"], 7)
        self.assertEqual(len(calls.read_text().splitlines()), 11)
        self.assertEqual(cache.stat().st_mode & 0o777, 0o700)
        self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in cache.iterdir()))

    def test_queue_order_scopes_and_quota(self):
        nested = self.tmp / "src"
        nested.mkdir()
        first = queue.metadata("codex_rw", "author", self.tmp, "first")
        second = queue.metadata("agy_rw", "author", nested, "second")
        reader = queue.metadata("codex_ro", "reviewer", self.tmp, "reader")
        other = queue.metadata("deepseek_rw", "author", self.tmp, "other", ["tests"])
        live = {m: {"state": "available"} for m in ("codex", "agy_worker", "deepseek")}
        self.assertTrue(queue.conflicts(first, second))
        self.assertTrue(queue.conflicts(first, other))
        self.assertFalse(queue.conflicts(first, reader))
        self.assertFalse(queue.conflicts(second, other))
        self.assertEqual(queue.plan_dispatch([first, second, reader, other], availability=live), [first, reader])
        self.assertEqual(queue.plan_dispatch([reader, second], [dict(reader, task_id="active")],
                                             availability=live, slots=2), [second])
        scoped = queue.metadata("codex_rw", "author", self.tmp, "scoped", ["src/a", "src/b"])
        self.assertTrue(queue.conflicts(scoped, second))
        self.assertFalse(queue.conflicts(scoped, other))
        for state in ("paused", "cooldown"):
            live["agy_worker"]["state"] = state
            self.assertEqual(queue.plan_dispatch([second, reader, other], availability=live), [reader, other])
        with self.assertRaises(ValueError):
            queue.metadata("codex_rw", "author", nested, "escape", [".."])

    def test_queue_drain_and_release(self):
        self.stack.enter_context(patch.object(reviews, "STATE_DIR", self.tmp))
        self.stack.enter_context(patch.dict(os.environ, COWORK_REVIEW_SLOTS=""))
        self.assertEqual(reviews.running_limit(), 6)
        for task in ("first", "next"):
            queue.submit(task_id=task, member="codex_rw", role="author", cwd=self.tmp, prompt="p4-secret-prompt")
        self.assertNotIn("p4-secret-prompt", json.dumps(queue.status()))
        self.stack.enter_context(patch.object(reviews, "_pid_alive", return_value=True))
        self.stack.enter_context(patch.object(reviews, "_ps", return_value="start"))
        self.stack.enter_context(patch.object(reviews.subprocess, "Popen", return_value=Mock(pid=42)))
        self.stack.enter_context(patch.object(quota, "member_availability", return_value={"codex": {"available": True}}))

        def start(kind, **req):
            meta = queue.metadata(req["member"], req["role"], req["cwd"], req["task_id"], req["write_scopes"])
            key, error = reviews._spawn_job(dict(kind=kind, metadata=meta), None)
            self.assertIsNone(error)
            return dict(job_id=key)

        with patch.object(reviews, "start_job", side_effect=start):
            first = queue.drain()
            self.assertEqual([j["status"] for j in first["jobs"]], ["running", "queued"])
            self.assertFalse(queue.drain()["started"])
            job = first["started"][0]
            meta = json.loads(reviews._job_artifact_paths(job)[1].read_text())
            self.assertEqual(meta["task_id"], "first")
            self.assertEqual(meta["family"], "gpt")
            self.assertEqual(meta["write_scopes"], [str(self.tmp)])
            with reviews.database() as db:
                db.execute("UPDATE reviews SET status='completed' WHERE id=?", (job,))
            self.assertEqual([j["status"] for j in queue.drain()["jobs"]], ["completed", "running"])

    def card(self, examples):
        args = SimpleNamespace(task_id="p4-" + self.tmp.name, goal="fix", scope="local", deliverable="code",
                               verify="test", stop="error", task_kind="code", counterexamples=examples)
        roles = dict(pm="codex", author="codex", reviewer="deepseek")
        return contract.create(self.tmp, args, roles, str(self.tmp), str)

    def test_contract_and_gate(self):
        item = dict(name="missing", argv=[sys.executable, "-B", "-c",
                    "from pathlib import Path; raise SystemExit(not Path('fixed').exists())"])
        after = dict(name="after", argv=[sys.executable, "-B", "-c", "pass"], expect_fail_before_write=False)
        folder = self.card([json.dumps(item), after])
        self.assertEqual(contract.read(folder)["counterexamples"][0]["timeout_sec"], 15)
        author = self.tmp / "author"
        delivery = self.tmp / "fix.py"
        author.write_text("author")
        delivery.write_text("x = 1")
        before = contract.run_counterexamples(folder, "pre_write")
        self.assertTrue(before["ok"])
        self.assertEqual(len(before["results"]), 1)
        self.assertFalse(contract.run_counterexamples(folder, "post_write")["ok"])
        options = dict(author_log=author, delivery_files=[delivery])
        self.assertEqual(gate.check_pre_review(folder, **options)["failures"][0]["check"], "counterexamples")
        (self.tmp / "fixed").touch()
        self.assertFalse(contract.run_counterexamples(folder, "pre_write")["ok"])
        self.assertTrue(contract.run_counterexamples(folder, "post_write")["ok"])
        self.assertTrue(gate.check_pre_review(folder, **options)["ok"])
        with redirect_stdout(io.StringIO()) as out:
            rc = cli.main(["gate", "check-counterexamples", "--task-dir", str(folder), "--phase", "post_write", "--json"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out.getvalue())["ok"])

    def test_contract_legacy_and_invalid(self):
        item = dict(name="missing", argv=["no-such-program-p4"])
        for bad in (dict(name=""), dict(argv=[]), dict(argv=[1]), dict(timeout_sec=0), dict(timeout_sec=61),
                    dict(timeout_sec=True), dict(expect_fail_before_write=1), dict(shell=True)):
            with self.assertRaises(ValueError):
                self.card([item | bad])
        folder = self.card([])
        data = json.loads((folder / "contract.json").read_bytes())
        self.assertNotIn("counterexamples", data)
        self.assertEqual(data.pop("sha256"), contract._digest(data))
        self.assertEqual(contract.read(folder), data)
        self.assertEqual(contract.run_counterexamples(folder, "post_write")["results"], [])

    def test_health(self):
        patch_unpaused_team(self, headless=True)
        now = datetime.now().astimezone()
        events = [dict(member=m, ts=now.isoformat(), outcome=outcome, error="broken")
                  for m in ("codex", "deepseek") for outcome in ("error", "timeout", "error")]
        events.append(dict(member="codex", ts=now.isoformat(), outcome="ok", cached=True))
        self.stack.enter_context(patch.object(budget, "ledger_snapshot", return_value=dict(attempts=events, acceptances=[])))
        circuit = quota.health_circuit("codex")
        self.assertEqual(circuit, dict(state="open", consecutive_failures=3, window_sec=900, last_error="broken"))
        self.assertEqual(cli.status()["members"]["codex"]["health_circuit"], circuit)
        with self.assertRaises(ValueError):
            gate.check_skip_member("codex")
        kwargs = dict(task_kind="doc_review", task_profile="doc_review")
        with self.assertRaises(dispatch.HealthCircuitOpen):
            dispatch.validate_cli_dispatch("codex_ro", "probe", **kwargs)
        with self.assertRaises(dispatch.HealthCircuitOpen):
            dispatch.validate_deepseek_dispatch("probe", author="codex", **kwargs)
        dispatch.validate_cli_dispatch("codex_ro", "probe", allow_health_override=True, **kwargs)
        dispatch.validate_deepseek_dispatch("probe", author="codex", allow_health_override=True, **kwargs)
        self.assertEqual(quota.health_circuit("codex", now=now + timedelta(seconds=901))["state"], "closed")
        events.append(dict(member="codex", ts=now.isoformat(), outcome="ok"))
        self.assertEqual(quota.health_circuit("codex")["state"], "closed")

    def test_patched_discovery_missing_execution_fails(self):
        class Broken(unittest.TestCase):
            def runTest(self):
                self._outcome.result.executed_ids.clear()

        suite = unittest.TestSuite([Broken()])
        with patch.object(unittest.TestLoader, "discover", side_effect=[suite, unittest.TestSuite()]):
            result = cli.check(4)["tests"]
        self.assertEqual(result["ran"], 1)
        self.assertFalse(result["parallel"])
        self.assertEqual(result["returncode"], 1)
        self.assertIn("mismatch", result["stderr"])

    def test_write_permissions_and_aliases(self):
        root = self.tmp / "MixedCase"
        root.mkdir()
        alias = self.tmp / "link"
        alias.symlink_to(root, target_is_directory=True)
        base = queue.metadata("codex_rw", "author", root, "one")
        for member in ("codex_rw", "deepseek_rw", "grok_rw", "agy_rw", "gemini_pi"):
            with self.subTest(member=member):
                row = queue.metadata(member, "reviewer", alias, "two", ["new/nested"])
                self.assertEqual(row["access"], "workspace-write")
                self.assertTrue(queue.conflicts(base, row))
                with self.assertRaisesRegex(ValueError, "invalid write_scopes"):
                    queue.metadata(member, "reviewer", root, "two", [])
        for member in ("claude", "codex_ro", "deepseek_ro", "aws_quick"):
            row = queue.metadata(member, "reviewer", root, "read", [])
            self.assertEqual(row["access"], "read-only")
            self.assertFalse(queue.conflicts(base, row))
        lower = self.tmp / "mixedcase"
        if lower.exists() and lower.samefile(root):
            self.assertTrue(queue.conflicts(base, queue.metadata("grok_rw", "author", lower, "case", ["child"])))
        with patch.object(sys, "platform", "darwin"):
            self.assertTrue(queue.conflicts(queue.metadata("codex_rw", "author", root, "a", ["Café"]),
                                            queue.metadata("deepseek_rw", "author", root, "b", ["CAFE\u0301/sub"])))
        first = root / "one"
        first.touch()
        os.link(first, root / "two")
        self.assertTrue(queue.conflicts(queue.metadata("codex_rw", "author", root, "a", ["one"]),
                                        queue.metadata("grok_rw", "author", root, "b", ["two"])))

    def isolate(self, pm="antigravity"):
        os.environ.pop("COWORK_ACTIVE_PM", None)
        os.environ.update(COWORK_STATE_DIR=str(self.tmp / "state"), COWORK_USAGE_FILE=str(self.tmp / "ledger.jsonl"),
                          COWORK_REVIEW_SLOTS="6")
        patch_unpaused_team(self, headless=True, pm=pm)

    def job(self, task_id, member="codex_rw", **kwargs):
        return dict(task_id=task_id, member=member, cwd=str(self.tmp), prompt="private-job",
                    role="author", task_kind="code", task_profile="development", reviewer="deepseek") | kwargs

    def block_external_process(self):
        self.stack.enter_context(patch.object(reviews, "_ps", return_value="start"))
        self.stack.enter_context(patch.object(reviews, "_pid_alive", return_value=True))
        return self.stack.enter_context(patch.object(reviews.subprocess, "Popen", return_value=Mock(pid=12345)))

    def test_admission_refusals_never_charge_or_trip(self):
        self.isolate()
        spawn = self.block_external_process()
        first = reviews.start_job("cli", **self.job("active", write_scopes=["src"]))
        self.assertIn("job_id", first, first)
        ledger = budget.ledger_path().read_bytes()
        for slots, scope, reason in (("6", "src/sub", reviews.WRITE_CONFLICT), ("1", "tests", reviews.SLOTS_FULL)):
            with patch.dict(os.environ, COWORK_REVIEW_SLOTS=slots):
                for i in range(5):
                    result = reviews.start_job("cli", **self.job(f"blocked-{i}", write_scopes=[scope]))
                    self.assertEqual(result, {"error": reason})
            self.assertEqual(budget.ledger_path().read_bytes(), ledger)
            health = quota.health_circuit("codex")
            self.assertEqual((health["state"], health["consecutive_failures"]), ("closed", 0))
        spawn.assert_called_once()

    def open_circuit(self):
        for i in range(3):
            attempt = budget.begin_dispatch(member="codex", task_id=f"failure-{i}", task_kind="code")
            budget.finish_dispatch(attempt, outcome="error", error="broken")

    def test_queue_skips_unhealthy_and_replans_after_rejection(self):
        self.isolate()
        self.open_circuit()
        spawn = self.block_external_process()
        queue.submit(**self.job("blocked"))
        queue.submit(**self.job("invalid", "grok_rw", task_profile="invalid-profile"))
        queue.submit(**self.job("healthy", "grok_rw"))
        result = queue.drain()
        self.assertFalse(result["ok"])
        self.assertEqual([j["status"] for j in result["jobs"]], ["queued", "failed", "running"], result)
        path = reviews._active_state_dir() / "queue/queue.json"
        rows = json.loads(path.read_text())
        self.assertTrue(rows[1]["error"])
        self.assertNotIn("request", rows[1])
        self.assertNotIn("private-job", json.dumps(rows[1]))
        self.assertEqual(quota.health_circuit("codex")["state"], "open")
        rows[0]["request"]["allow_health_override"] = True
        self.assertEqual(queue.plan_dispatch(rows), [rows[0]])
        spawn.assert_called_once()

    def test_unavailable_and_conflicting_heads_do_not_reserve_other_scopes(self):
        self.isolate()
        first = queue.metadata("codex_rw", "author", self.tmp, "one")
        second = queue.metadata("grok_rw", "author", self.tmp, "two", ["tests"])
        active = queue.metadata("agy_rw", "author", self.tmp, "active", ["src"])
        live = {"grok": {"available": True}, "codex": {"available": True}}
        self.assertEqual(queue.plan_dispatch([first, second], [active], availability=live), [second])
        for state in ("paused", "cooldown"):
            live["codex"] = {"state": state}
            self.assertEqual(queue.plan_dispatch([first, second], availability=live), [second])
        for bad in (dict(prompt=" "), dict(extra_field=True), dict(task="bad")):
            with self.assertRaises(ValueError):
                queue.submit(**self.job("bad", **bad))
        for bad in ({}, dict(task=""), dict(task="ok", prompt="bad")):
            with self.assertRaises(ValueError):
                queue.submit(task_id="bad", member="deepseek", kind="deepseek", cwd=self.tmp, **bad)
        self.assertEqual(queue.status()["jobs"], [])

    def test_file_in_write_scope_does_not_stall_other_jobs(self):
        self.isolate()
        spawn = self.block_external_process()
        (self.tmp / "valid").mkdir()
        queue.submit(**self.job("changed", write_scopes=["parent/child"]))
        queue.submit(**self.job("ready", write_scopes=["valid"]))
        (self.tmp / "parent").touch()
        result = queue.drain()
        self.assertEqual([j["status"] for j in result["jobs"]], ["failed", "running"], result)
        self.assertIn("invalid write_scopes", result["errors"][0]["error"])
        with self.assertRaisesRegex(ValueError, "invalid write_scopes"):
            queue.submit(**self.job("invalid", write_scopes=["parent/child"]))
        spawn.assert_called_once()

    def test_dynamic_state_and_terminal_disk_fallback(self):
        self.isolate()
        self.block_external_process()
        queue.submit(**self.job("live"))
        job, = queue.drain()["started"]
        path = reviews._active_state_dir() / "queue/queue.json"
        with patch.dict(os.environ, COWORK_STATE_DIR=str(self.tmp / "other")):
            self.assertEqual(queue.status()["jobs"], [])
            queue.submit(**self.job("separate"))
            self.assertEqual(queue.status()["jobs"][0]["task_id"], "separate")
            with reviews.database() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM reviews").fetchone()[0], 0)
        reviews._write_job_artifacts(job, status="completed", result="done")
        with reviews.database() as db:
            db.execute("DELETE FROM reviews WHERE id=?", (job,))
        self.assertEqual(queue.status()["jobs"][0]["status"], "completed")
        self.assertEqual(json.loads(path.read_text())[0]["status"], "completed")
        for file in reviews._job_artifact_paths(job):
            file.unlink()
        self.assertEqual(queue.status()["jobs"][0]["status"], "completed")

    def routed_card(self, kind="code", profile="development"):
        route = auto_route.select_route(kind, profile, reviewer="deepseek", root=self.tmp, cwd=self.tmp)
        probe = "from pathlib import Path; Path('ran').touch(); raise SystemExit(not Path('fixed').exists())"
        args = SimpleNamespace(task_id="p4-local-test", task_kind=kind, goal="fix", scope="local",
                               deliverable="output", verify="test", stop="error",
                               counterexamples=[dict(name="probe", argv=[sys.executable, "-B", "-c", probe])])
        return contract.create(self.tmp, args, route, route["cwd"], auto_route.render_route, route)

    def test_first_delegated_launch_and_dry_run(self):
        self.isolate()
        folder = self.routed_card()
        (self.tmp / "fixed").touch()
        preview = auto_route.launch_task(folder.name, "task", root=self.tmp, dry_run=True)
        self.assertNotEqual(preview["channel"], "current_session")
        self.assertFalse((self.tmp / "ran").exists())
        with patch.object(reviews, "start_job", side_effect=AssertionError):
            with self.assertRaisesRegex(ValueError, "pre_write.*probe"):
                auto_route.launch_task(folder.name, "task", root=self.tmp)
        self.assertTrue((self.tmp / "ran").exists())
        self.assertFalse(budget.ledger_snapshot()["attempts"])

    def test_current_session_health_and_counterexample(self):
        self.isolate("codex")
        folder = self.routed_card()
        self.open_circuit()
        with self.assertRaises(dispatch.HealthCircuitOpen):
            auto_route.launch_task(folder.name, "task", root=self.tmp)
        self.assertFalse((self.tmp / "ran").exists())
        budget.finish_dispatch(budget.begin_dispatch(member="codex", task_kind="code"))
        (self.tmp / "fixed").touch()
        with self.assertRaisesRegex(ValueError, "pre_write.*probe"):
            auto_route.launch_task(folder.name, "task", root=self.tmp)
        (self.tmp / "fixed").unlink()
        first = auto_route.launch_task(folder.name, "task", root=self.tmp)
        self.assertEqual(first["channel"], "current_session")
        budget.finish_dispatch(first["attempt_id"], outcome="error")
        (self.tmp / "ran").unlink()
        (self.tmp / "fixed").touch()
        retry = auto_route.launch_task(folder.name, "task", root=self.tmp)
        self.assertIn("attempt_id", retry)
        self.assertFalse((self.tmp / "ran").exists())

    def test_delivery_runs_post_write_without_pre_review(self):
        self.isolate("codex")
        folder = self.routed_card("writing", "copy")
        author = auto_route.launch_task(folder.name, "task", root=self.tmp)["attempt_id"]
        budget.finish_dispatch(author)
        output = self.tmp / "draft.txt"
        output.write_text("final draft")
        review = budget.begin_dispatch(member="deepseek", worker="deepseek_ro", role="reviewer", task_kind="writing",
                                       task_id=folder.name, reviewed_attempt_id=author, reviewed_files=[output])
        budget.finish_dispatch(review)
        author_log = folder / "author.log"
        author_log.write_text("finished")
        review_file = folder / "review.md"
        review_file.write_text("VERDICT: PASS")
        options = dict(task_dir=folder, task_id=folder.name, task_kind="writing", author="codex", reviewer="deepseek",
                       attempt_id=author, reviewer_attempt_id=review, author_log=author_log, review_file=review_file,
                       delivery_files=[output])
        with self.assertRaisesRegex(gate.GateInputError, "post_write.*probe"):
            gate.check_delivery(**options)
        self.assertFalse(budget.ledger_snapshot()["acceptances"])
        (self.tmp / "fixed").touch()
        self.assertTrue(gate.check_delivery(**options)["ok"])
        self.assertEqual(budget.ledger_snapshot()["acceptances"][0]["outcome"], "passed")

    def test_reserved_spawn_and_attempt_cleanup_on_error(self):
        self.isolate()
        process = self.block_external_process()
        with reviews.database(reserve=True) as db:
            key, error = reviews._spawn_job({}, None, reservation=db)
            self.assertIsNone(error)
            self.assertTrue(db.in_transaction)
            with reviews.database(cleanup=False) as reader:
                self.assertIsNone(reader.execute("SELECT id FROM reviews WHERE id=?", (key,)).fetchone())
            db.rollback()

        def failed_job(task_id):
            result = reviews.start_job("cli", **self.job(task_id, allow_health_override=True))
            self.assertTrue(result.get("error"), result)
            attempt, = budget.ledger_snapshot(task_id=task_id)["attempts"]
            self.assertEqual(attempt["outcome"], "error")
            self.assertEqual(attempt["error"], result["error"])
            self.assertIsNotNone(attempt["duration_ms"])
            with reviews.database(cleanup=False) as reader:
                self.assertEqual(reader.execute("SELECT count(*) FROM reviews").fetchone()[0], 0)

        for exc in (OSError("spawn failure"), sqlite3.Error("database failure"), ValueError("invalid job")):
            with self.subTest(exc=exc), patch.object(reviews, "_spawn_job", side_effect=exc):
                failed_job(type(exc).__name__)
        process.side_effect = OSError("process unavailable")
        failed_job("returned-error")
        process.side_effect = None
        spawn = reviews._spawn_job

        def reject_commit(payload, limit, *, reservation):
            result = spawn(payload, limit, reservation=reservation)
            reservation.set_authorizer(lambda action, arg, *_: sqlite3.SQLITE_DENY
                                       if action == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT" else sqlite3.SQLITE_OK)
            return result

        with patch.object(reviews, "_spawn_job", side_effect=reject_commit):
            failed_job("commit-error")
        self.assertEqual([row["outcome"] for row in budget.ledger_snapshot()["attempts"]], ["error"] * 5)

    def test_launch_health_override_and_pm_finish(self):
        self.isolate("codex")
        folder = self.routed_card()
        self.open_circuit()
        for launch in (auto_route.prepare_launch, auto_route.launch_task):
            with self.assertRaisesRegex(ValueError, "allow_health_override"):
                launch(folder.name, "probe", root=self.tmp, allow_health_override=1)
        with self.assertRaises(dispatch.HealthCircuitOpen):
            auto_route.launch_task(folder.name, "probe", root=self.tmp, allow_health_override=False)
        self.assertFalse(budget.ledger_snapshot(task_id=folder.name)["attempts"])

        def invoke(*args):
            with redirect_stdout(io.StringIO()) as out:
                rc = cli.main([*args, "--json"])
            self.assertEqual(rc, 0, out.getvalue())
            return json.loads(out.getvalue())

        delegated = self.tmp / "delegated"
        delegated.mkdir()
        with patch.object(self, "tmp", delegated), patch.object(pm, "ROOT", delegated), \
                patch.object(auto_route.sessions, "get_active_main", return_value=("antigravity", "delegated")):
            with patch.object(quota, "health_circuits", return_value={}):
                card = self.routed_card()
            for args in (["run"], ["pm", "run"], ["pm", "dispatch"]):
                preview = invoke(*args, "--task-id", card.name, "--prompt", "probe", "--dry-run",
                                 "--allow-health-override")
                self.assertEqual(preview["channel"], "codex_rw")
                self.assertIs(preview["request"]["allow_health_override"], True)

        result = auto_route.launch_task(folder.name, "probe", root=self.tmp, allow_health_override=True)
        self.assertEqual(result["channel"], "current_session")
        attempt, = budget.ledger_snapshot(task_id=folder.name)["attempts"]
        self.assertEqual((attempt["attempt_id"], attempt["outcome"]), (result["attempt_id"], "running"))
        self.assertEqual(quota.health_circuit("codex")["state"], "open")
        finished = invoke("pm", "finish", "--task-id", folder.name, "--attempt-id", result["attempt_id"],
                          "--outcome", "ok")
        self.assertEqual(finished["outcome"], "ok")
        self.assertEqual(quota.health_circuit("codex")["state"], "closed")
