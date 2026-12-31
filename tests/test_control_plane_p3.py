import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cowork import budget, dashboard, dispatch, monitor, reviews, sessions


class ControlPlaneTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {
            "COWORK_USAGE_FILE": str(self.root / "usage.jsonl"),
            "COWORK_TASK_SESSIONS_FILE": str(self.root / "tasks.json"),
            "COWORK_MONITOR_DIR": str(self.root),
            "COWORK_QUOTA_FILE": str(self.root / "quota.json"),
            "COWORK_SESSIONS_FILE": str(self.root / "bindings.json"),
        }))
        self.enterContext(patch.object(reviews, "STATE_DIR", self.root))

    def test_net_input_and_provenance(self):
        rows = budget._merge_attempts([
            dict(input_tokens=8, cached_input_tokens=2),
            dict(attempt_id="a", input_tokens=100, cached_input_tokens=10, uncached_input_tokens=90),
            dict(attempt_id="a", phase="finish", input_tokens=11, cached_input_tokens=4, uncached_input_tokens=None),
            dict(phase="finish", input_tokens=2, cached_input_tokens=3),
            dict(input_tokens=10, cached_input_tokens=2, uncached_input_tokens=8),
        ])
        self.assertEqual([r["input_complete"] for r in rows], [False, False, False, True])
        self.assertEqual([r["uncached_input_tokens"] for r in rows], [6, 7, 0, 8])
        summary = budget._summarize_attempts(rows, "day")
        for totals in (summary["totals"], summary["by_member"]["unknown"]):
            self.assertEqual(totals["uncached_input_tokens"], 21)

    def test_isolated_cache_and_filtered_copy_outside_lock(self):
        events = [
            dict(task_id="a", attempt_id="one", error={"key": "value"}),
            dict(task_id="b", attempt_id="two"),
            dict(kind="acceptance", source_attempt_id="one", files=[{"name": "x"}]),
        ]
        budget.ledger_path().write_text("\n".join(map(json.dumps, events)))
        self.addCleanup(budget._invalidate_ledger_cache, budget.ledger_path())
        original = budget._copy_snapshot
        counts = []

        def observe(rows, nested):
            self.assertFalse(budget._LEDGER_CACHE_LOCK.locked())
            counts.append(len(rows["attempts"]))
            return original(rows, nested)

        with patch.object(budget, "_copy_snapshot", side_effect=observe):
            for task in (None, "a", None):
                snap = budget.ledger_snapshot(task_id=task, read_only=True)
                self.assertEqual(snap["attempts"][0]["error"]["key"], "value")
                self.assertEqual(snap["acceptances"][0]["files"], [{"name": "x"}])
                snap["attempts"][0]["error"].clear()
                snap["attempts"][0].clear()
                snap["acceptances"][0]["files"][0].clear()
                snap["acceptances"][0]["files"].append("y")
                snap["acceptances"].clear()
            self.assertEqual(counts, [2, 1, 2])

    def test_role_scopes_and_legacy_index(self):
        cwd = str(self.root)
        scope = dict(worker="same", worker_member="same", mode="default", protocol="pi", cwd=cwd)
        legacy = sessions.record_task_session("t", member="same", session_id="legacy", **scope)
        legacy.pop("role")
        path = sessions._task_sessions_path()
        path.write_text(json.dumps({"schema_version": 2, "tasks": {sessions._task_key(legacy): legacy}}))
        keys = set()
        for role in ("reviewer", "author"):
            key, metadata = sessions.binding_scope(("codex", "main"), "same", {"role": role}, cwd)
            self.assertEqual(metadata["role"], role)
            keys.add(key)
            row = sessions.record_task_session("t", member="same", session_id=role, role=role, **scope)
            keys.add(sessions._task_key(row))
        self.assertEqual(len(keys), 4)
        self.assertEqual(len(sessions.list_task_sessions(task_id="t")), 2)
        self.assertIsNone(sessions.get_task_session("t", role=""))
        for role in ("author", "reviewer"):
            row = dispatch._select_dispatch_task_session("t", role=role, meta={}, **scope)
            self.assertEqual(row["session_id"], role)
            self.assertEqual(row, sessions.get_task_session("t", role=role))

    def test_legacy_pi_writing_dispatch_migrates_and_isolates_roles(self):
        worker = "gemini_pi"
        role = dispatch.dispatch_role(worker, "writing", "codex", "dispatch_cli", None)
        self.assertEqual(role, "author")
        scope = dict(worker=worker, worker_member=worker, mode="default", protocol="pi", cwd=str(self.root))
        legacy = dict(scope, task_id="t", member=worker, project_root=str(self.root),
                      session_id="legacy", attempt_count=3, session_file="original.jsonl")
        old_key = json.dumps(["t", worker, "default", str(self.root)], separators=(",", ":"))
        path = sessions._task_sessions_path()
        path.write_text(json.dumps({"schema_version": 2, "tasks": {old_key: legacy}}))
        row = dispatch._select_dispatch_task_session("t", role=role, meta={}, **scope)
        self.assertEqual(row, legacy)
        self.assertEqual(sessions.get_task_session("t", worker=worker, role=role), legacy)
        saved = sessions.record_task_session("t", member=worker, session_id=row["session_id"], role=role, **scope)
        self.assertEqual(saved["attempt_count"], 4)
        self.assertEqual(saved["session_file"], "original.jsonl")
        self.assertNotIn(old_key, json.loads(path.read_text())["tasks"])
        self.assertIsNone(dispatch._select_dispatch_task_session("t", role="reviewer", meta={}, **scope))
        sessions.record_task_session("t", member=worker, session_id="review", role="reviewer", **scope)
        for name, sid in (("author", "legacy"), ("reviewer", "review")):
            self.assertEqual(dispatch._select_dispatch_task_session("t", role=name, meta={}, **scope)["session_id"], sid)

    def test_legacy_task_role_conflicts_and_exact_precedence(self):
        scope = dict(worker="same", worker_member="same", protocol="pi", cwd=str(self.root))
        for mode, existing in (("workspace-write", False), ("default", True)):
            if existing:
                sessions.record_task_session(mode, member="same", mode=mode, session_id="writer", role="author", **scope)
            sessions.record_task_session(mode, member="same", mode=mode, session_id="legacy", **scope)
            self.assertIsNone(sessions.get_task_session(mode, worker="same", role="reviewer"))
            self.assertIsNone(dispatch._select_dispatch_task_session(mode, role="reviewer", mode=mode, meta={}, **scope))
            if existing:
                row = dispatch._select_dispatch_task_session(mode, role="author", mode=mode, meta={}, **scope)
                self.assertEqual(row["session_id"], "writer")

    def test_legacy_binding_migration_on_success_and_recovery(self):
        for write, turns in ((sessions.update_success, 4), (sessions.remember_session, 3)):
            with self.subTest(write=write.__name__):
                identity = ("codex", "main")
                worker = "gemini_pi"
                key, scope = sessions.binding_scope(identity, worker, {"role": "author"}, str(self.root))
                old = dict(scope, session_id="legacy", turns=3, status="active")
                del old["role"]
                material = json.dumps([*identity, worker, "default", str(self.root)], separators=(",", ":"))
                old_key = hashlib.sha256(material.encode()).hexdigest()[:32]
                path = sessions._bindings_path()
                path.write_text(json.dumps({"schema_version": 1, "bindings": {old_key: old}}))
                self.assertEqual(sessions.get_binding(key), old)
                write(key, scope, "legacy")
                self.assertEqual(list(json.loads(path.read_text())["bindings"]), [key])
                self.assertEqual(sessions.get_binding(key)["turns"], turns)
                other, _ = sessions.binding_scope(identity, worker, {"role": "reviewer"}, str(self.root))
                self.assertIsNone(sessions.get_binding(other))

    def test_legacy_binding_with_conflicting_role_is_preserved(self):
        key, scope = sessions.binding_scope(("codex", "main"), "same", {"role": "reviewer"}, str(self.root))
        material = json.dumps(["codex", "main", "same", "default", str(self.root)], separators=(",", ":"))
        old_key = hashlib.sha256(material.encode()).hexdigest()[:32]
        sessions.update_success(old_key, dict(scope, role="author"), "writer")
        self.assertIsNone(sessions.get_binding(key))
        sessions.update_success(key, scope, "review")
        self.assertEqual(sessions.get_binding(old_key)["session_id"], "writer")
        self.assertEqual(sessions.get_binding(key)["session_id"], "review")

    def test_missing_swiftc_fails_both_checks_on_macos(self):
        from tests.test_pill import PillSwiftSourceTests

        with patch("shutil.which", return_value=None), patch.object(Path, "is_file", return_value=False), \
                patch.object(sys, "platform", "darwin"):
            for name in ("test_swift_typecheck_when_toolchain_available", "test_swift_release_compile_zero_warnings"):
                with self.subTest(name=name), self.assertRaisesRegex(AssertionError, "macOS 缺少 swiftc 工具链，无法完成 Swift 编译校验"):
                    getattr(PillSwiftSourceTests(name), name)()

    def test_agy_cross_directory_lookup_is_role_scoped(self):
        scope = dict(worker="agy_rw", worker_member="agy_worker", mode="workspace-write", protocol="agy")
        for role in ("author", "reviewer"):
            sessions.record_task_session("t", member="agy_rw", session_id=role, role=role, cwd=str(self.root), **scope)
        for role in ("author", "reviewer"):
            row = sessions.select_task_session("t", role=role, model=None, effort=None,
                                               cwd=str(self.root.parent), **scope)
            self.assertEqual(row["session_id"], role)

    def test_completed_capacity_evicts_by_expiry(self):
        now = time.time()
        with reviews.database() as db:
            db.executemany("INSERT INTO reviews (id, status, deadline) VALUES (?, 'completed', ?)",
                           [(str(i), now + 500 + i) for i in reversed(range(32))])
        reviews._write_job_artifacts("0", status="completed", result="old")
        with patch.object(reviews.subprocess, "Popen", return_value=Mock(pid=222)), \
                patch.object(reviews, "_ps", return_value="start"):
            key, error = reviews._spawn_job({}, None)
        self.assertIsNone(error)
        with reviews.database(cleanup=False) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0], 32)
            self.assertEqual(db.execute("SELECT status FROM reviews WHERE id=?", (key,)).fetchone()[0], "running")
        self.assertEqual(reviews.read("0")["status"], "unknown")
        self.assertFalse(any(path.exists() for path in reviews._job_artifact_paths("0")))
        self.assertEqual(reviews.read("1")["status"], "completed")

    @patch.dict("os.environ", COWORK_REVIEW_SLOTS="4")
    def test_four_active_jobs_block_spawn(self):
        with reviews.database() as db:
            db.executemany("INSERT INTO reviews (id, status) VALUES (?, 'running')", [(str(i),) for i in range(4)])
        with patch.object(reviews.subprocess, "Popen") as spawn:
            self.assertEqual(reviews._spawn_job({}, None, "full"), (None, "full"))
            spawn.assert_not_called()

    def test_log_rotation_keeps_utf8_lines_and_signature(self):
        path = self.root / "live.log"
        path.write_text("旧消息\n" * 120000 + "最后一条\n")
        before = dashboard._signature()
        monitor._append_live(self.root, "新进度")
        self.assertEqual(dashboard._signature(), before)
        self.assertLessEqual(path.stat().st_size, monitor.LIVE_KEEP_BYTES)
        self.assertTrue(path.read_text().startswith("旧消息\n"))
        previous, last = dashboard._live_tail(2)
        self.assertEqual(previous, "最后一条")
        self.assertTrue(last.endswith("新进度"))

    def test_spawn_does_not_lose_started_job_when_ps_denied(self):
        with patch.object(reviews.subprocess, "Popen", return_value=Mock(pid=os.getpid())), \
                patch.object(reviews, "_ps", side_effect=PermissionError), \
                patch.object(monitor, "_pid_alive", return_value=True) as alive:
            key, error = reviews._spawn_job({}, None)
            self.assertIsNone(error)
            self.assertEqual(reviews.read(key)["status"], "running")
            alive.assert_called_once_with(os.getpid())
