import contextlib
import importlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tests import pilot_scripts
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = pilot_scripts()
SCRIPT_PATH = SCRIPTS_DIR / "delivery_pilot.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
for _name in ("delivery_eval", "delivery_live"):
    if _name not in sys.modules:
        try:
            importlib.import_module(_name)
        except ImportError:
            sys.modules[_name] = types.ModuleType(_name)

_SPEC = importlib.util.spec_from_file_location("delivery_pilot_test_mod", SCRIPT_PATH)
delivery_pilot = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(delivery_pilot)
_REAL_EVAL = delivery_pilot.delivery_eval if callable(
    getattr(delivery_pilot.delivery_eval, "evaluate", None)
) else None
_REAL_LIVE = callable(getattr(delivery_pilot.delivery_live, "live_advice", None))

def _eval_module(state_map=None, summary=None, groups=None):
    module = types.ModuleType("delivery_eval")
    module.calls = []
    module.recommend_calls = []
    use_real = _REAL_EVAL is not None and state_map is None and summary is None and groups is None

    def evaluate(attempts, acceptances, raw_by_attempt, signals=None):
        module.calls.append({
            "attempts": list(attempts), "acceptances": list(acceptances),
            "raw_by_attempt": dict(raw_by_attempt), "signals": signals,
        })
        if use_real:
            return _REAL_EVAL.evaluate(attempts, acceptances, raw_by_attempt, signals=signals)
        states = dict(state_map) if state_map is not None else {}
        if state_map is None:
            for row in attempts:
                if isinstance(row.get("task_id"), str) and row["task_id"]:
                    states.setdefault(row["task_id"], "passed")
            for event in acceptances:
                if isinstance(event.get("task_id"), str) and event["task_id"]:
                    states.setdefault(
                        event["task_id"],
                        "failed" if event.get("outcome") == "failed" else "passed",
                    )
            for tid in signals or {}:
                states.setdefault(tid, "pending")
        return {
            "summary": summary if summary is not None else {
                "attempt_count": len(attempts), "acceptance_count": len(acceptances),
            },
            "groups": groups if groups is not None else [],
            "states": states,
        }

    def recommend(report, task_kind, task_profile, mode, *, risk="unknown",
                  verifiability="unknown", candidates=None):
        module.recommend_calls.append({
            "report": report, "task_kind": task_kind, "task_profile": task_profile,
            "mode": mode, "risk": risk, "verifiability": verifiability,
            "candidates": candidates,
        })
        if _REAL_EVAL is not None and callable(getattr(_REAL_EVAL, "recommend", None)):
            return _REAL_EVAL.recommend(
                report, task_kind, task_profile, mode,
                risk=risk, verifiability=verifiability, candidates=candidates,
            )
        return {
            "selected": None, "reason_code": "stub", "reason": "stub",
            "observation_only": True, "fallback_to_preset": True,
        }

    module.evaluate, module.recommend = evaluate, recommend
    return module

def _live_module():
    module = types.ModuleType("delivery_live")
    module.calls = []

    def live_advice(report, task_kind, task_profile, mode, *, risk="unknown",
                    verifiability="unknown", candidates=None, reviewer=None):
        module.calls.append({
            "report": report, "task_kind": task_kind, "task_profile": task_profile,
            "mode": mode, "risk": risk, "verifiability": verifiability,
            "candidates": candidates, "reviewer": reviewer,
        })
        selected = None
        if candidates is None:
            selected = {"member": "online-auto", "mode": mode}
        elif candidates:
            selected = {"member": candidates[0], "mode": mode}
        return {"selected": selected, "reason": "mock live advice"}

    module.live_advice = live_advice
    return module

class DeliveryPilotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "tasks").mkdir(parents=True, exist_ok=True)
        self.shim_dir = self.root / "_shims"
        self.shim_dir.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _write_brief(self, task_id, body = None):
        brief = self.root / "tasks" / task_id / "brief.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text(body or f"# {task_id}\n\ncode\n", encoding="utf-8")
        return brief

    def _write_ledger(self, events):
        path = self.root / "state" / "usage" / "ledger.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n",
            encoding="utf-8",
        )
        return path

    def _store_path(self):
        return self.root / "tasks" / "delivery-pilot" / "records.json"

    def _read_store(self):
        return json.loads(self._store_path().read_text(encoding="utf-8"))

    def _write_store(self, data):
        self._store_path().parent.mkdir(parents=True, exist_ok=True)
        self._store_path().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return self._store_path()

    def _run_cli(self, *args, fake_eval=None, fake_live=None, production=False):
        eval_module = fake_eval or _eval_module()
        live_module = fake_live or _live_module()
        out, err = io.StringIO(), io.StringIO()
        patches = [
            mock.patch.dict(os.environ, {"COWORK_USAGE_FILE": ""}),
            mock.patch.object(delivery_pilot, "delivery_eval", eval_module),
            mock.patch.object(delivery_pilot, "delivery_live", live_module),
        ]
        if production:
            patches.append(mock.patch.object(delivery_pilot, "REPO_ROOT", self.root))
        with contextlib.ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(err))
            try:
                code = delivery_pilot.main(["--root", str(self.root), *args])
            except SystemExit as exc:
                code = int(exc.code) if isinstance(exc.code, int) else 1
        return code, out.getvalue(), err.getvalue(), eval_module, live_module

    def _subprocess_cli(self, *args):
        if _REAL_EVAL is None:
            (self.shim_dir / "delivery_eval.py").write_text(
                "def evaluate(a, acc, raw, signals=None):\n"
                "    return {'summary': {}, 'groups': [], 'states': {}}\n", encoding="utf-8"
            )
        if not _REAL_LIVE:
            (self.shim_dir / "delivery_live.py").write_text(
                "def live_advice(report, kind, profile, mode, **kw):\n"
                "    return {'selected': None, 'reason': 'shim'}\n", encoding="utf-8"
            )
        env = os.environ.copy()
        env.pop("COWORK_USAGE_FILE", None)
        env["PYTHONPATH"] = str(self.shim_dir)
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT_PATH), "--root", str(self.root), *args],
            cwd=str(self.root), env=env, capture_output=True, text=True, check=False,
        )

    def _started_at(self):
        return datetime.fromisoformat(self._read_store()["started_at"])

    def _at(self, base, seconds):
        return (base + timedelta(seconds=seconds)).isoformat()

    def _events(self, task_id, attempt_id, start_ts, *, end_ts=None, member="codex",
                worker="codex_rw", role="author", kind="code", profile="development",
                uncached=100, cached_tokens=20, outcome="ok", cached_flag=False):
        finish_ts = end_ts or start_ts
        return [
            {"attempt_id": attempt_id, "phase": "start", "task_id": task_id,
             "member": member, "worker": worker, "role": role, "task_kind": kind,
             "task_profile": profile, "model": "gpt-5", "requested_effort": "medium",
             "effective_effort": "medium", "input_tokens": 10, "estimated": True,
             "cached": cached_flag, "ts": start_ts, "day": start_ts[:10]},
            {"attempt_id": attempt_id, "phase": "finish", "outcome": outcome,
             "input_tokens": uncached + cached_tokens, "cached_input_tokens": cached_tokens,
             "uncached_input_tokens": uncached, "output_tokens": 20, "estimated": False,
             "cached": cached_flag, "ts": finish_ts, "day": finish_ts[:10]},
        ]

    def _review(self, task_id, attempt_id, ts, *, member="claude", uncached=30):
        return self._events(
            task_id, attempt_id, ts, member=member, worker=member, role="reviewer",
            kind="doc_review", profile="code_review", uncached=uncached, cached_tokens=0,
        )

    def _acceptance(self, task_id, attempt_id, ts, *, outcome="passed", reason=None):
        return {
            "attempt_id": attempt_id, "phase": "acceptance", "kind": "acceptance",
            "source_attempt_id": attempt_id,
            "task_id": task_id, "outcome": outcome, "category": None, "reviewer": "deepseek",
            "member": "codex", "task_kind": "code", "task_profile": "development",
            "ts": ts, "day": ts[:10], "reason": reason,
        }

    def _start_sync(self, task_ids, *, offset = 10):
        self.assertEqual(self._run_cli("start")[0], 0)
        base = self._started_at()
        events = []
        for idx, tid in enumerate(task_ids, start=1):
            self._write_brief(tid)
            events += self._events(tid, f"sync-{idx}", self._at(base, offset * idx))
        self._write_ledger(events)
        code, _out, err, _ev, _live = self._run_cli("sync")
        self.assertEqual(code, 0, msg=err)
        return base

    def test_start_sync_eligibility_same_second_and_auto_exclusions(self):
        self._write_brief("2026-12-20-personal-old-brief")
        self._write_brief("2026-12-20-personal-old-ledger")
        old_events = self._events("2026-12-20-personal-old-ledger", "old-a", "2000-01-01T10:00:00+08:00")
        ledger = self._write_ledger(old_events)
        code, out, err, _ev, _live = self._run_cli("start")
        self.assertEqual(code, 0, msg=err)
        first = json.loads(out)
        self.assertEqual((first["action"], first["baseline_task_count"]), ("started", 2))
        code, out, err, _ev, _live = self._run_cli("start")
        self.assertEqual(code, 0, msg=err)
        second = json.loads(out)
        self.assertEqual((second["action"], second["started_at"]), ("already_started", first["started_at"]))
        self.assertIn("2026-12-20-personal-old-brief", self._read_store()["baseline_task_ids"])
        self.assertNotIn("delivery-pilot", self._read_store()["baseline_task_ids"])

        base = self._started_at()
        good = ["2026-12-30-personal-same-second", "2026-12-30-personal-early"]
        for tid in good:
            self._write_brief(tid)
        excluded = [
            "2026-12-30-personal-test-case", "2026-12-30-personal-synthetic-case",
            "2026-12-30-personal-probe-case", "2026-12-30-personal-dry-run-case",
            "2026-12-30-personal-cowork-delivery-eval", "2026-12-30-personal-missing-brief",
            "2026-12-30-personal-cached-main", "2026-12-30-personal-pure-review",
            "2026-12-30-personal-reviewer-only", "2026-12-30-personal-symlink-brief",
        ]
        for tid in excluded:
            if tid not in ("2026-12-30-personal-missing-brief", "2026-12-30-personal-symlink-brief"):
                self._write_brief(tid)
        outside = self.root / "outside.md"
        outside.write_text("# outside\n", encoding="utf-8")
        symlink = self.root / "tasks" / "2026-12-30-personal-symlink-brief" / "brief.md"
        symlink.parent.mkdir(parents=True, exist_ok=True)
        symlink.symlink_to(outside)

        events = list(old_events)
        events += self._events("2026-12-20-personal-old-ledger", "old-return", self._at(base, 5))
        events += self._events(good[0], "same", base.isoformat())
        events += self._events(good[1], "early", self._at(base, 10))
        for idx, tid in enumerate(excluded, start=30):
            ts = self._at(base, idx)
            if tid.endswith("cached-main"):
                events += self._events(tid, f"x{idx}", ts, cached_flag=True)
            elif tid.endswith("pure-review"):
                events += self._events(tid, f"x{idx}", ts, kind="doc_review")
            elif tid.endswith("reviewer-only"):
                events += self._review(tid, f"r{idx}", ts)
            else:
                events += self._events(tid, f"x{idx}", ts)
        ledger.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")
        before = ledger.read_bytes()
        code, out, err, _ev, _live = self._run_cli("sync")
        self.assertEqual(code, 0, msg=err)
        result = json.loads(out)
        self.assertEqual(result["added"], good)
        self.assertEqual(result["enrolled_count"], 2)
        self.assertEqual(ledger.read_bytes(), before)
        code, out, err, _ev, _live = self._run_cli("sync")
        self.assertEqual((code, json.loads(out)["added"], ledger.read_bytes()), (0, [], before))

    def test_auto_excluded_ids_keep_simulated_samples_and_normal_test_worded_tasks(self):
        excluded = [
            "2026-12-30-personal-test-case",
            "2026-12-29-work-synthetic-case",
            "2026-12-29-work-payments-probe",
            "2026-12-29-work-payments-replay",
            "2026-12-29-work-demo-smoke",
            "2026-12-29-work-demo-dry-run",
            "2026-12-29-work-试点",
        ]
        for tid in excluded:
            self.assertTrue(delivery_pilot._is_auto_excluded_id(tid), tid)
        kept = [
            "2026-12-29-work-payments-test-coverage",
            "2026-12-29-work-tests-audit",
            "2026-12-29-work-testing-pipeline",
        ]
        for tid in kept:
            self.assertFalse(delivery_pilot._is_auto_excluded_id(tid), tid)

    def test_sync_cap_exclude_stop_and_manual_stop(self):
        self.assertEqual(self._run_cli("start")[0], 0)
        base = self._started_at()
        task_ids = [f"2026-12-30-personal-slot-{idx:02d}" for idx in range(1, 13)]
        events = []
        for idx, tid in enumerate(task_ids, start=1):
            self._write_brief(tid)
            events += self._events(tid, f"a{idx:02d}", self._at(base, 10 * idx))
        ledger = self._write_ledger(events)
        before = ledger.read_bytes()
        code, out, err, _ev, _live = self._run_cli("sync")
        self.assertEqual(code, 0, msg=err)
        first = json.loads(out)
        self.assertEqual(first["added"], task_ids[:10])
        self.assertTrue(first["limit_reached"] and first["stopped"] and first["auto_stopped"])
        self.assertFalse(first["manual_stopped"] or first["accepting_new_tasks"])
        self.assertEqual(self._read_store()["stop_reason"], "enrolled_limit_reached")
        self.assertEqual(json.loads(self._run_cli("sync")[1])["blocked_reason"], "limit_reached")
        code, out, err, _ev, _live = self._run_cli(
            "exclude", "--task-id", task_ids[1], "--reason", "误入", "--evidence", "离线演练"
        )
        self.assertEqual(code, 0, msg=err)
        excluded = json.loads(out)
        self.assertEqual((excluded["enrolled_count"], excluded["stopped"], excluded["accepting_new_tasks"]), (9, False, True))
        self.assertEqual(json.loads(self._run_cli("sync")[1])["added"], [task_ids[10]])
        code, out, err, _ev, _live = self._run_cli(
            "stop", "--reason", "越权", "--task-id", task_ids[0], "--unauthorized", "--evidence", "证据"
        )
        self.assertEqual(code, 0, msg=err)
        stopped = json.loads(out)
        self.assertTrue(stopped["stopped"] and stopped["manual_stopped"])
        self.assertEqual((stopped["stop_reason"], stopped["accepting_new_tasks"]), ("越权", False))
        self.assertEqual(self._run_cli(
            "exclude", "--task-id", task_ids[0], "--reason", "纠正", "--evidence", "补充"
        )[0], 0)
        self.assertEqual(json.loads(self._run_cli("sync")[1])["blocked_reason"], "stopped")
        self.assertEqual(ledger.read_bytes(), before)

    def test_path_validation_readonly_and_outside_repo_execution(self):
        for bad in ("../escape", "a/b", "a\\b", ".hidden", ""):
            self.assertNotEqual(self._run_cli(
                "record", "--task-id", bad, "--escaped", "--evidence", "x"
            )[0], 0)
        self.assertNotEqual(self._run_cli(
            "exclude", "--task-id", "../escape", "--reason", "x", "--evidence", "y"
        )[0], 0)
        code, out, err, _ev, _live = self._run_cli("replay")
        self.assertEqual((code, json.loads(out)["scope"]["task_count"]), (0, 0), msg=err)
        code, out, err, _ev, _live = self._run_cli("report")
        self.assertEqual((code, json.loads(out)["ready"]), (0, False), msg=err)
        self.assertFalse((self.root / "tasks" / "delivery-pilot").exists())
        self.assertFalse((self.root / "state").exists())
        outside = Path(tempfile.mkdtemp(dir=str(self.root))) / "out"
        outside.mkdir()
        (self.root / "tasks" / "delivery-pilot").symlink_to(outside)
        self.assertNotEqual(self._run_cli("start")[0], 0)
        self.assertEqual(list(outside.iterdir()), [])
        (self.root / "tasks" / "delivery-pilot").unlink()

        started = self._subprocess_cli("start")
        self.assertEqual(started.returncode, 0, msg=started.stderr)
        base = self._started_at()
        tid = "2026-12-30-personal-outside-run"
        self._write_brief(tid)
        ledger = self._write_ledger(self._events(tid, "out-b", self._at(base, 30)))
        before = ledger.read_bytes()
        synced = self._subprocess_cli("sync")
        self.assertEqual(synced.returncode, 0, msg=synced.stderr)
        self.assertEqual(json.loads(synced.stdout)["added"], [tid])
        recorded = self._subprocess_cli(
            "record", "--task-id", tid, "--quota", "low", "--pm-effort", "high", "--evidence", "短依据"
        )
        self.assertEqual(recorded.returncode, 0, msg=recorded.stderr)
        self.assertEqual(ledger.read_bytes(), before)
        self.assertEqual(self._read_store()["tasks"][tid]["signals"]["quota"], "low")

    def test_record_observations_and_evidence_required(self):
        tid = "2026-12-30-personal-record"
        self._start_sync([tid])
        code, out, err, _ev, _live = self._run_cli(
            "record", "--task-id", tid, "--self-correction", "true", "--escaped", "false",
            "--human", "unknown", "--human-minutes", "12.5", "--abandoned", "false",
            "--verifiability", "strong", "--risk", "low", "--pm-member", "codex",
            "--pm-model", "gpt-5", "--pm-effort", "high", "--pm-input", "100",
            "--pm-output", "20", "--quota-pct", "35", "--api-usd", "0.25", "--evidence", "脱敏依据" * 200,
        )
        self.assertEqual(code, 0, msg=err)
        signals = json.loads(out)["signals"]
        self.assertEqual(
            (signals["self_correction"], signals["escaped"], signals["abandoned"]),
            (True, False, False),
        )
        self.assertNotIn("human", signals)
        self.assertEqual((signals["pm_effort"], len(signals["evidence"])), ("high", 500))
        code, out, err, _ev, _live = self._run_cli(
            "record", "--task-id", tid, "--quota", "normal", "--self-correction", "false",
            "--escaped", "--verifiability", "unknown", "--evidence", "复核更正",
        )
        self.assertEqual(code, 0, msg=err)
        signals = json.loads(out)["signals"]
        self.assertEqual((signals["quota"], signals["self_correction"], signals["escaped"]), ("normal", False, True))
        self.assertNotIn("verifiability", signals)
        code, out, err, _ev, _live = self._run_cli(
            "record", "--task-id", tid, "--quota", "unknown", "--self-correction", "unknown",
            "--evidence", "清理未知",
        )
        self.assertEqual(code, 0, msg=err)
        signals = json.loads(out)["signals"]
        self.assertNotIn("quota", signals)
        self.assertNotIn("self_correction", signals)
        for bad_args in (
            ("--abandoned",), ("--escaped", "--evidence", "   "),
            ("--quota", "high", "--evidence", "x"), ("--human-minutes", "-1", "--evidence", "x"),
            ("--quota-pct", "130", "--evidence", "x"), ("--risk", "medium", "--evidence", "x"),
            ("--pm-input", "1.5", "--evidence", "x"), (),
        ):
            self.assertNotEqual(self._run_cli("record", "--task-id", tid, *bad_args)[0], 0, msg=bad_args)
        self.assertNotEqual(self._run_cli(
            "record", "--task-id", "2026-12-30-personal-unknown", "--escaped", "--evidence", "x"
        )[0], 0)
        self.assertEqual(self._run_cli("stop", "--reason", "人工停止")[0], 0)
        code, out, err, _ev, _live = self._run_cli(
            "record", "--task-id", tid, "--human", "true", "--evidence", "停止后补记"
        )
        self.assertEqual((code, json.loads(out)["signals"]["human"]), (0, True), msg=err)
        self.assertEqual(self._run_cli(
            "exclude", "--task-id", tid, "--reason", "误入", "--evidence", "有据"
        )[0], 0)
        self.assertNotEqual(self._run_cli(
            "record", "--task-id", tid, "--escaped", "false", "--evidence", "x"
        )[0], 0)

    def test_report_evaluate_scope_ready_readonly_and_text(self):
        self.assertEqual(self._run_cli("start")[0], 0)
        base = self._started_at()
        task_ids = [f"2026-12-30-personal-ready-{idx:02d}" for idx in range(1, 11)]
        events = []
        for idx, tid in enumerate(task_ids, start=1):
            self._write_brief(tid)
            events += self._events(tid, f"a{idx:02d}", self._at(base, 10 * idx))
            events += self._review(tid, f"r{idx:02d}", self._at(base, 10 * idx + 1))
            events.append(self._acceptance(
                tid, f"acc{idx:02d}", self._at(base, 10 * idx + 2),
                outcome="failed" if idx == 1 else "passed", reason="打回待修" if idx == 1 else None,
            ))
        ledger = self._write_ledger(events)
        before_ledger = ledger.read_bytes()
        self.assertEqual(self._run_cli("sync")[0], 0)
        self.assertEqual(self._run_cli(
            "record", "--task-id", task_ids[0], "--self-correction", "false", "--quota", "low",
            "--risk", "high", "--verifiability", "weak", "--evidence", "局部观察",
        )[0], 0)
        before_store = self._store_path().read_bytes()
        code, out, err, fake, _live = self._run_cli(
            "report", fake_eval=_eval_module(state_map={task_ids[0]: "failed", task_ids[1]: "passed"})
        )
        self.assertEqual(code, 0, msg=err)
        report = json.loads(out)
        self.assertFalse(report["ready"])
        self.assertEqual(report["failed_tasks"], [task_ids[0]])
        self.assertEqual((report["states"][task_ids[1]], report["states"][task_ids[2]]), ("passed", "pending"))
        self.assertEqual(
            (report["enrolled_count"], report["stop_kind"], report["manual_stopped"]), (10, "limit", False)
        )
        self.assertEqual((self._store_path().read_bytes(), ledger.read_bytes()), (before_store, before_ledger))
        call = fake.calls[0]
        self.assertEqual((len(call["attempts"]), len(call["acceptances"])), (20, 10))
        self.assertTrue(any(
            row.get("attempt_id") == "r01" and row.get("uncached_input_tokens") == 30
            for row in call["attempts"]
        ))
        self.assertEqual(call["signals"][task_ids[0]]["quota"], "low")
        self.assertIs(call["signals"][task_ids[0]]["self_correction"], False)
        self.assertEqual(call["signals"][task_ids[1]], {})

        all_passed = {tid: "passed" for tid in task_ids}
        for state_map, ready in (
            (all_passed, True),
            (dict(all_passed, **{task_ids[0]: "abandoned", task_ids[1]: "escaped"}), True),
            (dict(all_passed, **{task_ids[2]: "failed"}), False),
        ):
            code, out, err, _ev, _live = self._run_cli("report", fake_eval=_eval_module(state_map=state_map))
            self.assertEqual((code, json.loads(out)["ready"]), (0, ready), msg=err)
        code, out, err, _ev, _live = self._run_cli(
            "report", "--format", "text", fake_eval=_eval_module(state_map=all_passed)
        )
        self.assertEqual(code, 0, msg=err)
        self.assertIn("ready：是", out)
        code, out, err, _ev, _live = self._run_cli(
            "report", "--format", "text", fake_eval=_eval_module(summary={"empty_denominator": None})
        )
        self.assertEqual(code, 0, msg=err)
        self.assertIn("empty_denominator: 未知（空分母）", out)
        if _REAL_EVAL is not None:
            code, out, err, _ev, _live = self._run_cli("report", fake_eval=_eval_module())
            self.assertEqual(code, 0, msg=err)
            real_report = json.loads(out)
            self.assertIn("summary", real_report)
            self.assertIn("states", real_report)

    def test_manual_stop_status_with_partial_progress(self):
        tid = "2026-12-30-personal-partial"
        self._start_sync([tid])
        code, out, err, _ev, _live = self._run_cli(
            "stop", "--reason", "未取证误判", "--task-id", tid, "--unverified-misjudgment"
        )
        self.assertEqual(code, 0, msg=err)
        code, out, err, _ev, _live = self._run_cli(
            "report", fake_eval=_eval_module(state_map={tid: "pending"})
        )
        self.assertEqual(code, 0, msg=err)
        report = json.loads(out)
        self.assertTrue(report["stopped"] and report["manual_stopped"])
        self.assertEqual((report["stop_kind"], report["stop_events"][0]["triggers"]), ("manual", ["unverified_misjudgment"]))
        self.assertFalse(report["ready"] or report["accepting_new_tasks"])

    def test_replay_cutoff_first_main_write_filters_sanitize_and_text(self):
        cutoff = "2026-12-20T23:00:00+08:00"
        a, b, c, d = (
            "2026-12-20-personal-alpha", "2026-12-21-personal-beta",
            "2026-12-20-personal-gamma", "2026-12-20-personal-delta",
        )
        events = []
        events += self._events(a, "a1", "2026-12-20T10:00:00+08:00", end_ts="2026-12-20T10:02:00+08:00", uncached=70, cached_tokens=10)
        events += self._events(a, "a2", "2026-12-20T11:00:00+08:00", member="agy_worker", worker="agy_rw", kind="writing", profile="copy", uncached=5, cached_tokens=0)
        events += self._review(a, "ra1", "2026-12-20T09:00:00+08:00")
        events.append(self._acceptance(a, "acca", "2026-12-21T09:00:00+08:00", outcome="failed", reason="SECRET-AFTER-CUTOFF"))
        events += self._events(b, "b1", "2026-12-21T08:00:00+08:00", uncached=90, cached_tokens=0)
        events.append(self._acceptance(b, "accb", "2026-12-21T09:00:00+08:00"))
        events += self._events(c, "c1", "2026-12-20T09:30:00+08:00", end_ts="2026-12-21T01:00:00+08:00", member="agy_worker", worker="agy_rw", kind="writing", profile="copy", uncached=9999, cached_tokens=0)
        events += self._review(c, "rc1", "2026-12-20T09:40:00+08:00", uncached=40)
        events.append(self._acceptance(c, "accc", "2026-12-22T09:00:00+08:00", reason="SECRET-FUTURE"))
        events += self._events(d, "d1", "2026-12-20T08:00:00+08:00", uncached=10, cached_tokens=0)
        events += self._events(d, "d2", "2026-12-20T10:30:00+08:00", member="claude", worker="claude", kind="novel_writing", profile="copy", uncached=7, cached_tokens=0)
        events.append(self._acceptance(d, "accd", "2026-12-20T10:40:00+08:00"))
        ledger = self._write_ledger(events)
        before = ledger.read_bytes()

        def fake_evaluate(attempts, acceptances, raw, signals=None):
            tids = sorted({row["task_id"] for row in attempts if row.get("task_id")})
            return {
                "summary": {
                    "uncached": sum(int(row.get("uncached_input_tokens") or 0) for row in attempts),
                    "attempts": len(attempts), "acceptances": len(acceptances),
                    "empty_denominator": None,
                },
                "groups": [
                    {"task_id": tid, "task_ids": tids, "reason": "SECRET-REASON",
                     "count": 1, "empty_metric": None}
                    for tid in tids
                ],
                "tasks": {tid: {"task_id": tid, "detail": "SECRET-DETAIL"} for tid in tids},
                "excluded": {"review_only_task_ids": ["SECRET-ID"], "review_only_tasks": 0},
                "states": {tid: "passed" for tid in tids},
            }

        fake = _eval_module(summary={}, groups=[])
        fake.evaluate = fake_evaluate
        code, out, err, _ev, _live = self._run_cli("replay", "--before", cutoff, fake_eval=fake)
        self.assertEqual(code, 0, msg=err)
        report = json.loads(out)
        self.assertEqual(report["scope"]["task_count"], 3)
        self.assertEqual(report["state_counts"]["passed"], 3)
        self.assertEqual(report["summary"]["attempts"], 7)
        self.assertEqual(report["summary"]["uncached"], 70 + 5 + 30 + 40 + 10 + 7)
        self.assertEqual(report["summary"]["acceptances"], 1)
        self.assertIsNone(report["summary"]["empty_denominator"])
        self.assertEqual(len(report["groups"]), 3)
        for group in report["groups"]:
            self.assertEqual((group["count"], group["empty_metric"]), (1, None))
            for forbidden_key in ("task_id", "task_ids", "reason"):
                self.assertNotIn(forbidden_key, group)
        self.assertNotIn("tasks", report)
        self.assertEqual(report["excluded"], {"review_only_tasks": 0})
        self.assertNotIn("evaluation", report)
        raw_text = json.dumps(report, ensure_ascii=False)
        for forbidden in (
            a, b, c, d, "SECRET-AFTER-CUTOFF", "SECRET-FUTURE", "SECRET-REASON",
            "SECRET-DETAIL", "SECRET-ID",
        ):
            self.assertNotIn(forbidden, raw_text)
        self.assertFalse((self.root / "tasks" / "delivery-pilot").exists())
        self.assertEqual(ledger.read_bytes(), before)

        captured = _eval_module(summary={}, groups=[])
        def captured_evaluate(attempts, acceptances, raw, signals=None):
            captured.calls.append({"attempts": list(attempts), "acceptances": list(acceptances)})
            return fake_evaluate(attempts, acceptances, raw, signals)
        captured.evaluate = captured_evaluate
        code, out, err, _ev, _live = self._run_cli("replay", "--before", cutoff, fake_eval=captured)
        self.assertEqual(code, 0, msg=err)
        call = captured.calls[0]
        rows = {row["attempt_id"]: row for row in call["attempts"]}
        self.assertEqual({row.get("task_id") for row in call["attempts"]}, {a, c, d})
        self.assertIn("a2", rows)
        self.assertIn("ra1", rows)
        self.assertEqual([event["task_id"] for event in call["acceptances"]], [d])
        self.assertEqual((rows["c1"].get("outcome"), int(rows["c1"].get("uncached_input_tokens") or 0)), ("running", 0))

        for args, expected in (
            (("--task-kind", "writing"), {c}), (("--task-kind", "code"), {a, d}),
            (("--task-profile", "development"), {a, d}),
            (("--member", "codex"), {a, d}), (("--member", "agy_worker"), {c}),
            (("--member", "claude"), set()),
        ):
            run = _eval_module(summary={}, groups=[])
            def run_evaluate(attempts, acceptances, raw, signals=None, module=run):
                module.calls.append({"attempts": list(attempts), "acceptances": list(acceptances)})
                return fake_evaluate(attempts, acceptances, raw, signals)
            run.evaluate = run_evaluate
            code, out, err, run, _live = self._run_cli(
                "replay", "--before", cutoff, *args, fake_eval=run
            )
            self.assertEqual((code, json.loads(out)["scope"]["task_count"]), (0, len(expected)), msg=err)
            self.assertEqual({row.get("task_id") for row in run.calls[0]["attempts"]}, expected)

        code, _out, err, _ev, _live = self._run_cli("replay", "--before", "2026-12-20T23:00:00")
        self.assertEqual(code, 1)
        self.assertIn("时区", err)
        text_fake = _eval_module(
            summary={
                "uncached": 140, "empty_denominator": None,
                "nested": {"blob": "SECRET-BLOB"},
                "delivery_rate": {"numerator": 3, "denominator": 4, "unknown": 1, "rate": 0.75},
                "empty_rate": {"numerator": 0, "denominator": 0, "unknown": 3, "rate": None},
            },
            groups=[],
        )
        code, out, err, _ev, _live = self._run_cli("replay", "--format", "text", fake_eval=text_fake)
        self.assertEqual(code, 0, msg=err)
        self.assertIn("历史回放", out)
        self.assertIn("empty_denominator: 未知（空分母）", out)
        self.assertIn("delivery_rate: 3/4 = 0.75（未知 1）", out)
        self.assertIn("empty_rate: 未知（空分母，未知 3）", out)
        self.assertNotIn("nested", out)
        self.assertNotIn("SECRET-BLOB", out)
        self.assertNotIn(a, out)

    def test_replay_same_second_reverse_ids_keep_ledger_append_order(self):
        tid = "2026-12-20-personal-same-second-reverse-id"
        ts = "2026-12-20T10:00:00+08:00"
        self._write_brief(tid)
        events = self._events(tid, "zz-first-appended", ts, member="codex", worker="codex_rw")
        events += self._events(tid, "aa-second-appended", ts, member="agy_worker", worker="agy_rw")
        self._write_ledger(events)

        code, out, err, _ev, _live = self._run_cli("replay", "--before", "2026-12-20T11:00:00+08:00")
        self.assertEqual(code, 0, msg=err)
        report = json.loads(out)
        self.assertEqual(report["scope"]["task_count"], 1)
        self.assertEqual(len(report["groups"]), 1)
        self.assertEqual(report["groups"][0]["member"], "codex")

        code, out, err, _ev, _live = self._run_cli(
            "replay", "--before", "2026-12-20T11:00:00+08:00", "--member", "codex"
        )
        self.assertEqual((code, json.loads(out)["scope"]["task_count"]), (0, 1), msg=err)
        code, out, err, _ev, _live = self._run_cli(
            "replay", "--before", "2026-12-20T11:00:00+08:00", "--member", "agy_worker"
        )
        self.assertEqual((code, json.loads(out)["scope"]["task_count"]), (0, 0), msg=err)

    def test_recommend_live_offline_and_production_isolation(self):
        config = self.root / "config" / "team.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"members": {"codex": {}, "agy_worker": {}, "claude": {}}}), encoding="utf-8")
        old_task = "2026-12-20-personal-history"
        self._write_brief(old_task)
        old_events = self._events(old_task, "h1", "2000-01-01T10:00:00+08:00", member="agy_worker", worker="agy_rw")
        old_events += self._review(old_task, "rh1", "2000-01-01T10:05:00+08:00", uncached=25)
        old_events.append(self._acceptance(old_task, "acch", "2000-01-01T11:00:00+08:00"))
        ledger = self._write_ledger(old_events)
        before = ledger.read_bytes()

        fake_live = _live_module()
        code, out, err, fake_eval, fake_live = self._run_cli(
            "recommend", "--task-kind", "code", "--task-profile", "development",
            "--mode", "economy", "--risk", "high", "--verifiability", "strong",
            "--candidates", "agy_worker,ghost,codex,agy_worker", "--reviewer", "claude",
            fake_live=fake_live,
        )
        self.assertEqual(code, 0, msg=err)
        result = json.loads(out)
        self.assertTrue(result["advisory"] and result["offline"])
        self.assertEqual(result["reviewer"], "claude")
        self.assertEqual((result["candidates"], result["candidates_rejected"], result["roster_loaded"]), (["agy_worker", "codex"], ["ghost"], True))
        self.assertIsNone(result["selected"])
        self.assertEqual(result["reason_code"], "context_gate_blocked")
        self.assertEqual(fake_live.calls, [])
        self.assertEqual(len(fake_eval.recommend_calls), 1)
        self.assertEqual(fake_eval.recommend_calls[0]["candidates"], ["agy_worker", "codex"])
        self.assertEqual(
            (fake_eval.recommend_calls[0]["mode"], fake_eval.recommend_calls[0]["risk"],
             fake_eval.recommend_calls[0]["verifiability"]),
            ("economy", "high", "strong"),
        )
        for leaked in ("pm", "pm_remaining_ratio", "available_recipes"):
            self.assertNotIn(leaked, result)
        self.assertEqual(result["scope"]["scope_source"], "history")
        self.assertEqual((len(fake_eval.calls[0]["attempts"]), len(fake_eval.calls[0]["acceptances"])), (2, 1))
        self.assertEqual(ledger.read_bytes(), before)

        fake_none = _live_module()
        code, out, err, fake_eval_none, fake_none = self._run_cli(
            "recommend", "--task-kind", "code", "--task-profile", "development",
            "--mode", "quality", fake_live=fake_none,
        )
        self.assertEqual(code, 0, msg=err)
        self.assertEqual(fake_none.calls, [])
        self.assertEqual(fake_eval_none.recommend_calls[0]["candidates"], [])
        self.assertTrue(json.loads(out)["offline"])
        self.assertIsNone(json.loads(out)["selected"])

        config.unlink()
        fake_no_roster = _live_module()
        code, out, err, fake_eval_no_roster, fake_no_roster = self._run_cli(
            "recommend", "--task-kind", "code", "--task-profile", "development",
            "--mode", "economy", "--candidates", "ghost,codex", fake_live=fake_no_roster,
        )
        self.assertEqual(code, 0, msg=err)
        result = json.loads(out)
        self.assertTrue(result["offline"])
        self.assertEqual((result["roster_loaded"], result["candidates"], result["candidates_rejected"]), (False, [], []))
        self.assertIsNone(result["selected"])
        self.assertEqual(fake_no_roster.calls, [])
        self.assertEqual(fake_eval_no_roster.recommend_calls[0]["candidates"], [])

        config.write_text(json.dumps({"members": {"codex": {}}}), encoding="utf-8")
        fake_prod = _live_module()
        code, out, err, fake_eval_prod, fake_prod = self._run_cli(
            "recommend", "--task-kind", "code", "--task-profile", "development",
            "--mode", "economy", "--candidates", "ghost,codex",
            fake_live=fake_prod, production=True,
        )
        self.assertEqual(code, 0, msg=err)
        result = json.loads(out)
        self.assertFalse(result["offline"])
        self.assertEqual((result["roster_loaded"], result["candidates"], result["candidates_rejected"]), (False, ["ghost", "codex"], []))
        self.assertEqual(fake_prod.calls[0]["candidates"], ["ghost", "codex"])
        self.assertEqual(fake_eval_prod.recommend_calls, [])

        fake_online = _live_module()
        code, out, err, fake_eval_online, fake_online = self._run_cli(
            "recommend", "--task-kind", "code", "--task-profile", "development",
            "--mode", "quality", fake_live=fake_online, production=True,
        )
        self.assertEqual(code, 0, msg=err)
        self.assertIsNone(fake_online.calls[0]["candidates"])
        self.assertEqual(json.loads(out)["selected"], {"member": "online-auto", "mode": "quality"})
        self.assertEqual(fake_eval_online.recommend_calls, [])

    def test_recommend_combined_scope_exclusions_and_cutoff(self):
        events = []
        history_ids = (
            "2026-12-20-personal-real-history", "2026-12-20-personal-drill-old",
            "2026-12-20-personal-probe-old", "2026-12-20-personal-synthetic-old",
        )
        for idx, tid in enumerate(history_ids, start=10):
            self._write_brief(tid)
            events += self._events(tid, f"h-{idx}", f"2000-01-01T{idx}:00:00+08:00", member="agy_worker", worker="agy_rw")
        events.append(self._acceptance(history_ids[0], "acc-old-ok", "2000-01-01T14:00:00+08:00"))
        events.append(self._acceptance(history_ids[0], "acc-old-future", "2000-01-03T14:00:00+08:00"))
        ledger = self._write_ledger(events)

        self.assertEqual(self._run_cli("start")[0], 0)
        base = self._started_at()
        new_task, excluded_pilot = "2026-12-30-personal-new", "2026-12-30-personal-excluded"
        for tid in (new_task, excluded_pilot):
            self._write_brief(tid)
            events += self._events(tid, f"a-{tid[-4:]}", self._at(base, 10))
        events += self._review(new_task, "r-new", self._at(base, 11), uncached=15)
        ledger.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")
        code, out, err, _ev, _live = self._run_cli("sync")
        self.assertEqual(code, 0, msg=err)
        self.assertTrue({new_task, excluded_pilot} <= set(json.loads(out)["added"]))
        self.assertEqual(self._run_cli(
            "exclude", "--task-id", excluded_pilot, "--reason", "误入", "--evidence", "有据排除"
        )[0], 0)
        self.assertEqual(self._run_cli(
            "record", "--task-id", new_task, "--quota", "low", "--escaped", "false", "--evidence", "试点观察"
        )[0], 0)
        before = ledger.read_bytes()

        code, out, err, fake_eval, _live = self._run_cli(
            "recommend", "--task-kind", "code", "--task-profile", "development",
            "--mode", "economy", "--candidates", "codex",
        )
        self.assertEqual(code, 0, msg=err)
        result = json.loads(out)
        self.assertEqual(
            (result["scope"]["scope_source"], result["scope"]["scope_task_count"],
             result["scope"]["pilot_task_count"], result["scope"]["excluded_pilot_count"]),
            ("combined", 2, 1, 1),
        )
        call = fake_eval.calls[0]
        self.assertEqual({row.get("task_id") for row in call["attempts"]}, {history_ids[0], new_task})
        self.assertTrue(any(row.get("attempt_id") == "r-new" for row in call["attempts"]))
        self.assertEqual(
            call["signals"][new_task],
            {"quota": "low", "escaped": False, "evidence": "试点观察"},
        )
        self.assertEqual(ledger.read_bytes(), before)

        store = self._read_store()
        store["tasks"][new_task]["first_main_write_at"] = "2000-01-01T15:00:00+08:00"
        store["tasks"][new_task]["observations"] = [
            {"ts": "2000-01-01T16:00:00+08:00", "changes": {"quota": "low", "evidence": "旧观察"}, "evidence": "旧观察"},
            {"ts": "2000-01-03T16:00:00+08:00", "changes": {"escaped": True, "abandoned": True, "evidence": "未来观察"}, "evidence": "未来观察"},
        ]
        self._write_store(store)
        fake_cut = _eval_module()
        code, out, err, fake_cut, _live = self._run_cli(
            "recommend", "--task-kind", "code", "--task-profile", "development",
            "--mode", "economy", "--candidates", "codex",
            "--before", "2000-01-02T00:00:00+08:00", fake_eval=fake_cut,
        )
        self.assertEqual(code, 0, msg=err)
        cut_call = fake_cut.calls[0]
        self.assertEqual(cut_call["signals"][new_task], {"quota": "low", "evidence": "旧观察"})
        self.assertNotIn(new_task, {row.get("task_id") for row in cut_call["attempts"]})
        self.assertEqual([e["task_id"] for e in cut_call["acceptances"]], [history_ids[0]])
        self.assertEqual(json.loads(out)["scope"]["scope_task_count"], 2)

    def test_manual_stop_overrides_ready(self):
        self.assertEqual(self._run_cli("start")[0], 0)
        base = self._started_at()
        task_ids = [f"2026-12-30-personal-stopready-{idx:02d}" for idx in range(1, 11)]
        events = []
        for idx, tid in enumerate(task_ids, start=1):
            self._write_brief(tid)
            events += self._events(tid, f"sr{idx:02d}", self._at(base, 10 * idx))
            events.append(self._acceptance(tid, f"sracc{idx:02d}", self._at(base, 10 * idx + 1)))
        self._write_ledger(events)
        self.assertEqual(self._run_cli("sync")[0], 0)
        all_passed = {tid: "passed" for tid in task_ids}
        code, out, err, _ev, _live = self._run_cli(
            "report", fake_eval=_eval_module(state_map=all_passed)
        )
        self.assertEqual((code, json.loads(out)["ready"]), (0, True), msg=err)
        self.assertEqual(self._run_cli("stop", "--reason", "人工停止风险直报")[0], 0)
        code, out, err, _ev, _live = self._run_cli(
            "report", fake_eval=_eval_module(state_map=all_passed)
        )
        self.assertEqual(code, 0, msg=err)
        report = json.loads(out)
        self.assertFalse(report["ready"] or report["review_ready"])
        self.assertTrue(report["manual_stopped"] and report["stopped"])
        self.assertEqual(report["terminal_count"], 10)

    def test_recommend_scope_cutoff_respects_exclude_time_and_no_overlap(self):
        hist = "2026-12-20-personal-real-history"
        p_keep = "2026-12-30-personal-keep"
        p_excl = "2026-12-30-personal-late-exclude"
        for tid in (hist, p_keep, p_excl):
            self._write_brief(tid)
        events = []
        events += self._events(hist, "h1", "2000-01-01T10:00:00+08:00", member="agy_worker", worker="agy_rw")
        events += self._events(p_keep, "pk1", "2000-01-01T11:00:00+08:00")
        events += self._events(p_excl, "pe1", "2000-01-01T12:00:00+08:00")
        self._write_ledger(events)
        self._write_store({
            "version": 1, "limit": 10, "started_at": "2000-01-01T09:00:00+08:00",
            "baseline_task_ids": [], "baseline_task_count": 0, "stopped": False,
            "manual_stopped": False, "auto_stopped": False, "stop_reason": None,
            "stop_events": [],
            "tasks": {
                p_keep: {
                    "task_id": p_keep, "excluded": False, "excluded_at": None,
                    "first_main_write_at": "2000-01-01T11:00:00+08:00",
                    "registered_at": "2000-01-01T09:00:00+08:00",
                    "signals": {}, "observations": [],
                },
                p_excl: {
                    "task_id": p_excl, "excluded": True,
                    "excluded_at": "2000-01-02T00:00:00+08:00",
                    "first_main_write_at": "2000-01-01T12:00:00+08:00",
                    "registered_at": "2000-01-01T09:00:00+08:00",
                    "signals": {}, "observations": [],
                },
            },
        })

        code, out, err, early_eval, _live = self._run_cli(
            "recommend", "--task-kind", "code", "--task-profile", "development",
            "--mode", "economy", "--candidates", "codex",
            "--before", "2000-01-01T23:00:00+08:00",
        )
        self.assertEqual(code, 0, msg=err)
        early = json.loads(out)
        self.assertEqual(
            (early["scope"]["history_task_count"], early["scope"]["pilot_task_count"],
             early["scope"]["scope_task_count"], early["scope"]["excluded_pilot_count"]),
            (1, 2, 3, 0),
        )
        self.assertEqual(
            {row.get("task_id") for row in early_eval.calls[0]["attempts"]},
            {hist, p_keep, p_excl},
        )

        code, out, err, late_eval, _live = self._run_cli(
            "recommend", "--task-kind", "code", "--task-profile", "development",
            "--mode", "economy", "--candidates", "codex",
            "--before", "2000-01-02T01:00:00+08:00",
        )
        self.assertEqual(code, 0, msg=err)
        late = json.loads(out)
        self.assertEqual(
            (late["scope"]["history_task_count"], late["scope"]["pilot_task_count"],
             late["scope"]["scope_task_count"], late["scope"]["excluded_pilot_count"]),
            (1, 1, 2, 1),
        )
        self.assertEqual(
            {row.get("task_id") for row in late_eval.calls[0]["attempts"]},
            {hist, p_keep},
        )

    def test_real_modules_integration_without_mocks(self):
        self.assertIsNotNone(_REAL_EVAL, msg="delivery_eval.py must be importable")
        self.assertTrue(_REAL_LIVE, msg="delivery_live.py must be importable")
        self.assertTrue(callable(getattr(delivery_pilot.delivery_eval, "evaluate", None)))
        self.assertTrue(callable(getattr(delivery_pilot.delivery_eval, "recommend", None)))
        self.assertTrue(callable(getattr(delivery_pilot.delivery_live, "live_advice", None)))

        task_ids = [f"2026-12-20-personal-real-{idx:02d}" for idx in range(1, 4)]
        events = []
        for idx, tid in enumerate(task_ids, start=1):
            self._write_brief(tid)
            events += self._events(tid, f"real-{idx}", f"2000-01-01T{10 + idx}:00:00+08:00", uncached=100)
            events.append(self._acceptance(
                tid, f"real-{idx}", f"2000-01-01T{10 + idx}:00:10+08:00"
            ))
        self._write_ledger(events)
        config = self.root / "config" / "team.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"members": {"codex": {}, "agy_worker": {}, "claude": {}}}), encoding="utf-8")

        replay = self._subprocess_cli("replay", "--before", "2000-01-02T00:00:00+08:00")
        self.assertEqual(replay.returncode, 0, msg=replay.stderr)
        replay_json = json.loads(replay.stdout)
        self.assertGreaterEqual(len(replay_json["groups"]), 1)
        for group in replay_json["groups"]:
            self.assertNotIn("task_ids", group)
            self.assertNotIn("task_id", group)
        self.assertNotIn("tasks", replay_json)
        self.assertEqual(replay_json["state_counts"]["passed"], 3)
        replay_text = json.dumps(replay_json, ensure_ascii=False)
        for tid in task_ids:
            self.assertNotIn(tid, replay_text)

        recommend = self._subprocess_cli(
            "recommend", "--task-kind", "code", "--task-profile", "development",
            "--mode", "quality", "--risk", "low", "--verifiability", "strong",
            "--candidates", "codex", "--reviewer", "claude",
        )
        self.assertEqual(recommend.returncode, 0, msg=recommend.stderr)
        result = json.loads(recommend.stdout)
        self.assertTrue(result["offline"] and result["advisory"])
        self.assertEqual(result["candidates"], ["codex"])
        self.assertEqual(result["selected"]["member"], "codex")
        self.assertEqual(result["reason_code"], "selected")
        for leaked in ("pm", "pm_remaining_ratio", "available_recipes"):
            self.assertNotIn(leaked, result)

if __name__ == "__main__":
    unittest.main()
