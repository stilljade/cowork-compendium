from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import dashboard, dispatch, monitor, sessions


class LockQueueTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "COWORK_MONITOR_DIR": str(self.root / "monitor"),
            "COWORK_SESSIONS_FILE": str(self.root / "bindings.json"),
            "COWORK_TASK_SESSIONS_FILE": str(self.root / "task_sessions.json"),
        }))

    def test_contending_threads_report_holder_and_acquisition(self):
        waiting = threading.Event()
        acquired = threading.Event()
        holder = {}

        def on_wait(details):
            holder.update(details)
            waiting.set()

        def take_lock():
            with sessions.session_lock("shared", on_wait=on_wait, on_acquired=acquired.set):
                return acquired.is_set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with sessions.session_lock("shared", task_id="owner-task", member="agy_rw"):
                result = pool.submit(take_lock)
                self.assertTrue(waiting.wait(5))
                self.assertFalse(acquired.is_set())
                self.assertEqual(holder["lock_key"], "shared")
                self.assertEqual(holder["holder_pid"], os.getpid())
                self.assertEqual(holder["holder_task_id"], "owner-task")
                self.assertEqual(holder["holder_member"], "agy_rw")
                path = Path(holder["lock_path"])
                self.assertEqual(holder["holder_acquired_at"], json.loads(path.read_text())["acquired_at"])
            self.assertTrue(result.result(timeout=5))
        self.assertEqual(path.read_bytes(), b"")
        with sessions.session_lock("shared"):
            self.assertEqual(json.loads(path.read_text())["pid"], os.getpid())

    def test_wait_callback_failure_still_acquires(self):
        waiting = threading.Event()

        def broken_callback(details):
            waiting.set()
            raise RuntimeError("callback failed")

        with self.assertLogs("cowork.sessions", level="WARNING") as logs:
            with ThreadPoolExecutor(max_workers=1) as pool:
                def take_lock():
                    with sessions.session_lock("shared", on_wait=broken_callback):
                        return True

                with sessions.session_lock("shared"):
                    result = pool.submit(take_lock)
                    self.assertTrue(waiting.wait(5))
                self.assertTrue(result.result(timeout=5))
        self.assertIn("wait callback failed", logs.output[0])

    def test_bound_dispatch_bridges_both_lock_callbacks(self):
        waiting = threading.Event()
        acquired_runs = []

        def on_acquired():
            acquired_runs.extend(monitor.list_runs(active_only=True))

        # Stop after binding lookup so the dispatch uses real locks without launching a CLI.
        with (
            patch.object(sessions, "binding_scope", return_value=("shared", {})),
            patch.object(sessions, "get_binding", side_effect=ValueError("test stop after lock")),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            with sessions.session_lock("shared", task_id="owner-task", member="agy_rw"):
                result = pool.submit(
                    dispatch._dispatch_bound_cli,
                    member="codex_ro", spec={}, specs={}, team={}, meta={},
                    effective_prompt="test", executable="unused", cwd=str(self.root),
                    timeout_sec=None, model=None, effort=None, task_kind=None,
                    transport_debug=False, add_dirs=None, allowed_tools=None, env={},
                    effective_max_chars=1000, log_dir=None, main_identity=("test", "main"),
                    protocol="codex", task_id=None, attempt_id="dispatch-attempt",
                    on_lock_wait=lambda details: waiting.set(), on_lock_acquired=on_acquired,
                )
                self.assertTrue(waiting.wait(5))
                [queued] = monitor.list_runs(active_only=True)
                self.assertEqual(queued["status"], "queued_for_lock")
                self.assertEqual(queued["lock_wait"]["holder_task_id"], "owner-task")
            outcome, _, _ = result.result(timeout=5)
        self.assertIn("test stop after lock", outcome)
        [acquired] = acquired_runs
        self.assertEqual(acquired["status"], "running")
        self.assertIsNone(acquired["lock_wait"])

    def run_agy(self, task_id):
        return dispatch._dispatch_bound_cli_impl(
            member="agy_rw", spec={"member_id": "agy_worker"}, specs={}, team={},
            meta={"model": "test-model", "effort": "test-effort"},
            effective_prompt=task_id, executable="/fake/agy", cwd=str(self.root),
            timeout_sec=None, model=None, effort=None, task_kind="code",
            transport_debug=False, add_dirs=None, allowed_tools=None, env={},
            effective_max_chars=1000, log_dir=None, main_identity=("test", "main"),
            protocol="agy", task_id=task_id,
        )[0]

    @staticmethod
    def agy_result(command):
        suffix = {"task-a": "1", "task-b": "2"}[command[1]]
        return subprocess.CompletedProcess(command, 0, json.dumps({
            "conversation_id": f"55555555-5555-4555-8555-55555555555{suffix}",
            "status": "SUCCESS", "response": f"finished {command[1]}",
        }), "")

    def test_different_tasks_enter_agy_execution_concurrently(self):
        barrier = threading.Barrier(2, timeout=3)

        def run(command, **kwargs):
            barrier.wait()
            return self.agy_result(command)

        with (
            patch.object(dispatch, "build_cli_command", side_effect=lambda member, prompt, executable, *a, **kw: ([executable, prompt], {})),
            patch.object(dispatch, "_run_command", side_effect=run),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            jobs = {task: pool.submit(self.run_agy, task) for task in ("task-a", "task-b")}
            for task, job in jobs.items():
                self.assertIn(f"finished {task}", job.result(timeout=5))
        self.assertEqual({r["task_id"] for r in sessions.list_task_sessions()}, {"task-a", "task-b"})

    def test_same_task_and_member_are_rejected_while_agy_is_executing(self):
        entered = threading.Event()
        release = threading.Event()

        def run(command, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test did not release the first dispatch")
            return self.agy_result(command)

        with (
            patch.object(dispatch, "build_cli_command", return_value=(["/fake/agy", "task-a"], {})),
            patch.object(dispatch, "_run_command", side_effect=run) as worker,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first = pool.submit(self.run_agy, "task-a")
            try:
                self.assertTrue(entered.wait(3))
                duplicate = pool.submit(self.run_agy, "task-a")
                self.assertIn("正被另一派单占用", duplicate.result(timeout=3))
                self.assertEqual(worker.call_count, 1)
            finally:
                release.set()
            self.assertIn("finished task-a", first.result(timeout=5))

    def test_queue_is_active_and_both_acquisition_paths_clear_it(self):
        attempt = "queued-attempt"
        details = {
            "lock_key": "shared", "lock_path": "/tmp/shared.lock", "holder_pid": 22564,
            "holder_task_id": "owner-task", "holder_member": "agy_rw",
            "holder_acquired_at": "2026-12-27T17:00:00+0800",
        }
        monitor.record_run_start(attempt, member="codex_ro", pid=os.getpid())
        monitor.record_run_queued(attempt, **details)
        [queued] = monitor.list_runs(active_only=True)
        self.assertEqual(queued["status"], "queued_for_lock")
        self.assertTrue(queued["pid_alive"])
        self.assertEqual(monitor.running_liveness_signature(), ((attempt, True),))
        self.assertEqual(queued["lock_wait"], dict(details, queued_at=queued["updated_at"]))
        formatted = monitor.format_runs([queued])
        self.assertIn("[queued_for_lock]", formatted)
        self.assertIn("lock_wait: key=shared holder_pid=22564 holder_task=owner-task holder_member=agy_rw", formatted)
        for acquire in (monitor.record_run_lock_acquired, lambda aid: monitor.record_run_pid(aid, os.getpid())):
            self.assertEqual(acquire(attempt)["last_event"], "lock acquired; starting")
            [running] = monitor.list_runs(active_only=True)
            self.assertEqual(running["status"], "running")
            self.assertIsNone(running["lock_wait"])
            if acquire is monitor.record_run_lock_acquired:
                monitor.record_run_queued(attempt, **details)
        events_path = self.root / "monitor" / "events.jsonl"
        events = [json.loads(line)["event"] for line in events_path.read_text().splitlines()]
        self.assertEqual(events, ["start", "queued_for_lock", "lock_acquired", "queued_for_lock", "lock_acquired"])
        live = (self.root / "monitor" / "live.log").read_text()
        self.assertIn("queued for lock (holder pid=22564", live)
        self.assertIn("lock acquired; starting", live)

    def test_reconcile_dead_queued_pid(self):
        with subprocess.Popen([sys.executable, "-c", "pass"]) as process:
            process.wait(timeout=5)
        monitor.record_run_start("orphan", member="codex_ro", pid=process.pid)
        monitor.record_run_queued("orphan")
        self.assertEqual(monitor.list_runs(active_only=True), [])
        self.assertEqual(monitor.reconcile_dead_runs(), 1)
        [run] = monitor.list_runs()
        self.assertEqual((run["status"], run["outcome"]), ("stopped", "aborted"))
        self.assertEqual(run["error"], "process_exited_without_end")
        self.assertIsNone(run["lock_wait"])

    def test_dashboard_preserves_queue_details_and_hud_active_status(self):
        monitor.record_run_start("attempt", member="codex_ro", pid=os.getpid())
        queued = monitor.record_run_queued("attempt", lock_key="shared", holder_pid=1001)
        with (
            patch.dict(os.environ, {
                "COWORK_USAGE_FILE": str(self.root / "ledger.jsonl"),
                "COWORK_QUOTA_FILE": str(self.root / "quota.json"),
            }),
            patch.object(dashboard.pm, "ROOT", self.root),
            patch.object(dashboard.provider_quota, "get_cached_quotas", return_value={}),
            patch.object(dashboard, "_antigravity_recent_usage_rows", return_value=[]),
            patch.object(monitor, "_pid_alive", return_value=True) as alive,
        ):
            [run] = dashboard.build_overview_payload()["runs"]
            self.assertEqual(run["status"], "running")
            self.assertEqual(run["raw_status"], "queued_for_lock")
            self.assertEqual(run["lock_wait"], queued["lock_wait"])
            self.assertEqual(run["last_event"], queued["last_event"])
            self.assertEqual(monitor.list_runs()[0]["status"], "queued_for_lock")
            alive.return_value = False
            self.assertEqual(dashboard.build_overview_payload()["runs"][0]["status"], "queued_for_lock")
        html = (SRC / "cowork" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("run.status==='queued_for_lock'", html)
        self.assertIn("r.raw_status==='queued_for_lock'", html)
        self.assertIn("queued_for_lock:['等锁中','amber']", html)
        self.assertIn("div('run-alert',r.stall_alert)", html)


class AgyHealthTests(unittest.TestCase):
    CONVERSATION = "01234567-89ab-cdef-0123-456789abcdef"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log_dir = self.root / "agy"
        self.log_dir.mkdir()
        self.now = datetime(2026, 12, 27, 17, 5).timestamp()
        self.enterContext(patch.object(monitor, "_now", return_value=self.now))
        self.enterContext(patch.dict(os.environ, {
            "COWORK_AGY_LOG_DIR": str(self.log_dir),
            "COWORK_AGY_STALL_SEC": "240",
            "COWORK_MONITOR_DIR": str(self.root / "monitor"),
        }))
        self.run = {"pid": 1001, "pid_alive": True, "status": "running", "member": "agy_rw"}

    def write_log(self, pid, *lines, name=None):
        path = self.log_dir / (name or f"cli-{pid}.log")
        path.write_text(
            f"I1227 16:00:00.000000 Starting language server process with pid {pid}\n"
            + "\n".join(lines) + "\n", encoding="utf-8",
        )
        os.utime(path, (self.now, self.now))
        return path

    def list_monitored_run(self):
        monitor.record_run_start("agy-attempt", member="agy_rw", pid=1001)
        with patch.object(monitor, "_pid_alive", return_value=True):
            [item] = monitor.list_runs(active_only=True)
        return item

    def test_pid_exact_match_and_no_wrapper_guess(self):
        self.write_log(10010)
        first = self.write_log(1001, "I1227 17:04:00.000000 Sending user message to conversation")
        second = self.write_log(2002, "E1227 17:04:30.000000 HTTP 503")
        self.assertEqual(monitor.inspect_agy_run_health(self.run)["log_path"], str(first))
        other = monitor.inspect_agy_run_health(dict(self.run, pid=2002))
        self.assertEqual(other["log_path"], str(second))
        self.assertIsNone(monitor.inspect_agy_run_health(dict(self.run, pid=9999)))
        first.unlink()
        self.assertIsNone(monitor.inspect_agy_run_health(self.run))
        self.assertIsNone(monitor.inspect_agy_run_health(dict(self.run, status="queued_for_lock")))
        self.assertIsNone(monitor.inspect_agy_run_health(dict(self.run, pid_alive=False)))

    def test_503_retry_and_read_only_conversation_enrichment(self):
        self.write_log(
            1001,
            f"I1227 17:03:00.000000 Created conversation {self.CONVERSATION}",
            "I1227 17:04:00.000000 streamGenerateContent?alt=sse",
            "W1227 17:04:05.000000 HTTP 503",
            "W1227 17:04:06.000000 Resuming stream generation from continuation checkpoint retry=1/3",
        )
        run = self.list_monitored_run()
        self.assertEqual(run["agy_health"]["state"], "retrying")
        self.assertEqual(run["agy_health"]["last_activity_age_sec"], 60.0)
        self.assertIn("retry=1/3", run["stall_alert"])
        self.assertEqual(run["session_id"], self.CONVERSATION)
        persisted = json.loads((self.root / "monitor" / "runs.json").read_text())["runs"][0]
        self.assertIsNone(persisted["session_id"])
        self.assertNotIn("agy_health", persisted)
        self.assertIn("agy_health: state=retrying", monitor.format_runs([run]))
        self.assertIn("ALERT:", monitor.format_runs([run]))

    def test_idle_timeout_and_retry_count(self):
        self.write_log(
            1001,
            "I1227 17:04:00.000000 Tool confirmation for conversation",
            "W1227 17:04:05.000000 Retrying continuation stream dial retry=2/3 stream idle timeout",
        )
        run = self.list_monitored_run()
        health = run["agy_health"]
        self.assertEqual(health["state"], "stalled")
        self.assertEqual((health["retry_count"], health["retry_max"]), (2, 3))
        self.assertIn("stream idle timeout", run["stall_alert"])

    def test_second_retry_stalls_before_idle_threshold(self):
        self.write_log(
            1001,
            "I1227 17:04:00.000000 Tool confirmation for conversation",
            "W1227 17:04:05.000000 Retrying continuation stream dial retry=2/3",
        )
        self.assertEqual(monitor.inspect_agy_run_health(self.run)["state"], "stalled")

    def test_new_progress_clears_retry_alert(self):
        self.write_log(
            1001,
            "E1227 17:02:00.000000 UNAVAILABLE (code 503) retry=2/3",
            "I1227 17:04:20.000000 auto-approving file write",
        )
        run = self.list_monitored_run()
        self.assertEqual(run["agy_health"]["state"], "healthy")
        self.assertIsNone(run["agy_health"]["retry_count"])
        self.assertNotIn("stall_alert", run)

    def test_heartbeats_do_not_mask_stall(self):
        path = self.write_log(
            1001,
            "I1227 16:59:00.000000 Sending user message to conversation",
            "I1227 17:04:40.000000 loadCodeAssist",
            "I1227 17:04:59.000000 fetchAvailableModels",
        )
        self.assertEqual(monitor.inspect_agy_run_health(self.run)["state"], "stalled")
        with path.open("a") as log:
            log.write("I1227 17:04:59.000000 fetchAvailableModels\n" * 1000)
        os.utime(path, (self.now, self.now))
        self.assertEqual(monitor.inspect_agy_run_health(self.run)["state"], "stalled")

    def test_heartbeat_and_remote_control_noise_use_startup_timestamp(self):
        self.write_log(
            1001,
            "I1227 17:04:40.000000 loadCodeAssist",
            "I1227 17:04:59.000000 RemoteControl server.go noise",
        )
        run = self.list_monitored_run()
        self.assertEqual(run["agy_health"]["state"], "stalled")
        self.assertGreaterEqual(run["agy_health"]["last_activity_age_sec"], 240)
        self.assertIn("3900s", run["stall_alert"])

    def test_single_503_ages_into_stalled_without_progress(self):
        path = self.write_log(1001, "W1227 17:04:59.000000 HTTP 503")
        log = path.read_text().replace("I1227 16:00:00.000000 ", "", 1)
        path.write_text(log, encoding="utf-8")
        os.utime(path, (self.now, self.now))
        run = dict(self.run, started_ts=self.now - 239)
        self.assertEqual(monitor.inspect_agy_run_health(run)["state"], "retrying")
        run["started_ts"] -= 2
        health = monitor.inspect_agy_run_health(run)
        self.assertEqual(health["state"], "stalled")
        self.assertEqual(health["last_activity_age_sec"], 241)

    def test_missing_log_dir_degrades_to_none(self):
        self.assertIsNone(monitor.inspect_agy_run_health(self.run, agy_log_dir=self.root / "missing"))
