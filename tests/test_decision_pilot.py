"""Isolated unit tests for .agents/skills/code-first-ops/scripts/decision_pilot.py."""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from cowork import budget  # noqa: E402

SCRIPT_PATH = REPO_ROOT / ".agents" / "skills" / "code-first-ops" / "scripts" / "decision_pilot.py"


def _write_brief(root: Path, task_id: str) -> Path:
    brief = root / "tasks" / task_id / "brief.md"
    brief.parent.mkdir(parents=True, exist_ok=True)
    brief.write_text(f"# {task_id}\n\ncode\n", encoding="utf-8")
    return brief


def _write_ledger(path: Path, events: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")


class TestDecisionPilot(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "tasks").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run(self, *args: str, usage_file: Path | None = None) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        if usage_file is None:
            env.pop("COWORK_USAGE_FILE", None)
        else:
            env["COWORK_USAGE_FILE"] = str(usage_file)
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT_PATH), "--root", str(self.root), *args],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_validation_symlinks_replay_and_no_ledger_creation(self) -> None:
        for bad in ("../escape", "a/b", "a\\b", ".hidden", ""):
            self.assertNotEqual(self._run("register", "--task-id", bad).returncode, 0)

        (self.root / "tasks" / "no-brief").mkdir()
        self.assertNotEqual(self._run("register", "--task-id", "no-brief").returncode, 0)

        outside = self.root / "outside.md"
        outside.write_text("# x\n", encoding="utf-8")
        sym_dir = self.root / "tasks" / "sym-brief"
        sym_dir.mkdir()
        (sym_dir / "brief.md").symlink_to(outside)
        self.assertNotEqual(self._run("register", "--task-id", "sym-brief").returncode, 0)

        _write_brief(self.root, "replay-task")
        self.assertNotEqual(self._run("register", "--task-id", "replay-task", "--replay").returncode, 0)

        rep = self._run("report")
        self.assertEqual(rep.returncode, 0, msg=rep.stderr)
        self.assertFalse((self.root / "state").exists(), "Missing ledger must not create state/usage files")

    def test_feedback_separation_preserves_intent_unknown_and_coexistence(self) -> None:
        tid = "2026-12-30-personal-feedback"
        _write_brief(self.root, tid)
        self.assertEqual(self._run("register", "--task-id", tid, "--evidence", "初轮脱敏证据").returncode, 0)

        # New requirement + necessary auth alone MUST NOT clear intent_unknown
        upd1 = self._run("update", "--task-id", tid, "--new-requirement", "--necessary-auth")
        self.assertEqual(upd1.returncode, 0, msg=upd1.stderr)
        rep1 = json.loads(self._run("report").stdout)
        self.assertEqual(rep1["intent_unknown_count"], 1)
        self.assertEqual(rep1["intent_known_count"], 0)
        self.assertEqual(rep1["signal_counts"], {
            "confirmed": 0, "intent_corrected": 0, "new_requirement": 1, "necessary_auth": 1,
        })
        self.assertEqual(rep1["tasks"][0]["intent_status"], "unknown")

        # Confirmed and intent_corrected can coexist without overwriting each other
        upd2 = self._run("register", "--task-id", tid, "--confirmed", "--intent-corrected")
        self.assertEqual(json.loads(upd2.stdout)["action"], "updated")
        rep2 = json.loads(self._run("report").stdout)
        self.assertEqual(rep2["intent_unknown_count"], 0)
        self.assertEqual(rep2["intent_known_count"], 1)
        self.assertEqual(rep2["signal_counts"]["confirmed"], 1)
        self.assertEqual(rep2["signal_counts"]["intent_corrected"], 1)
        self.assertEqual(rep2["tasks"][0]["intent_status"], "confirmed_and_corrected")

    def test_concurrent_cap_ten_and_stop_lifecycle(self) -> None:
        tids = [f"2026-12-30-slot-{i:02d}" for i in range(1, 11)]
        for tid in tids:
            _write_brief(self.root, tid)

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            codes = list(pool.map(lambda t: self._run("register", "--task-id", t).returncode, tids[:8]))
        self.assertEqual(codes, [0] * 8)

        # Test explicit stop blocks new tasks while preserving history & updates on enrolled tasks
        stop_res = self._run("stop", "--reason", "未取证误判", "--task-id", tids[0], "--unverified-misjudgment")
        self.assertEqual(stop_res.returncode, 0, msg=stop_res.stderr)
        self.assertNotEqual(self._run("register", "--task-id", tids[8]).returncode, 0)
        self.assertEqual(
            self._run("update", "--task-id", tids[0], "--intent-corrected", "--unauthorized", "--note", "已补记").returncode,
            0,
        )

        # Fresh root to verify the 10-task cap independently
        other = Path(tempfile.mkdtemp(dir=str(self.root)))
        for i in range(1, 12):
            _write_brief(other, f"cap-{i:02d}")
        for i in range(1, 11):
            res = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "--root", str(other), "register", "--task-id", f"cap-{i:02d}"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res.returncode, 0)
        over = subprocess.run(
            [sys.executable, "-B", str(SCRIPT_PATH), "--root", str(other), "register", "--task-id", "cap-11"],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(over.returncode, 0)

    def test_root_ledger_isolation_env_override_and_incomplete_detection(self) -> None:
        t_ok = "2026-12-30-measured-140"
        t_legacy_start = "2026-12-30-legacy-start-only"
        t_inconsistent = "2026-12-30-inconsistent"
        t_est = "2026-12-30-estimated"
        t_miss = "2026-12-30-missing"
        for tid in (t_ok, t_legacy_start, t_inconsistent, t_est, t_miss):
            _write_brief(self.root, tid)
            self.assertEqual(self._run("register", "--task-id", tid).returncode, 0)

        _write_ledger(
            self.root / "state" / "usage" / "ledger.jsonl",
            [
                {"attempt_id": "a1", "phase": "start", "task_id": t_ok, "member": "codex", "input_tokens": 80, "estimated": True},
                {"attempt_id": "a1", "phase": "finish", "outcome": "ok", "input_tokens": 200, "cached_input_tokens": 60, "uncached_input_tokens": 140, "estimated": False},
                # Legacy start-only event with NO token fields (budget._merge_attempts fills 0s)
                {"attempt_id": "a_old", "phase": "start", "task_id": t_legacy_start, "member": "agy_worker"},
                # Finished without discernible tokens + finished with inconsistent tokens (500 != 0 + 0)
                {"attempt_id": "a_notok", "phase": "start", "task_id": t_inconsistent, "member": "deepseek"},
                {"attempt_id": "a_notok", "phase": "finish", "outcome": "ok"},
                {"attempt_id": "a_bad", "phase": "finish", "task_id": t_inconsistent, "outcome": "ok", "input_tokens": 500, "cached_input_tokens": 0, "uncached_input_tokens": 0, "estimated": False},
                # Acceptance rework records on t_ok
                {"attempt_id": "acc1", "phase": "acceptance", "kind": "acceptance", "task_id": t_ok, "outcome": "failed", "category": "business"},
                # Estimated-only finished attempt
                {"attempt_id": "e1", "phase": "start", "task_id": t_est, "member": "codex", "input_tokens": 250, "estimated": True},
                {"attempt_id": "e1", "phase": "finish", "outcome": "ok", "input_tokens": 250, "estimated": True},
            ],
        )

        # Without COWORK_USAGE_FILE, --root must read <root>/state/usage/ledger.jsonl (not host)
        rep = json.loads(self._run("report").stdout)
        by_id = {r["task_id"]: r["ledger"] for r in rep["tasks"]}

        self.assertEqual(by_id[t_ok]["ledger_status"], "measured")
        self.assertEqual(by_id[t_ok]["measured_uncached_input_tokens"], 140)
        self.assertEqual(by_id[t_ok]["rework_business_count"], 1)

        self.assertEqual(by_id[t_legacy_start]["ledger_status"], "incomplete")
        self.assertIsNone(by_id[t_legacy_start]["measured_uncached_input_tokens"])
        self.assertEqual(by_id[t_legacy_start]["incomplete_input_calls"], 1)

        self.assertEqual(by_id[t_inconsistent]["ledger_status"], "incomplete")
        self.assertIsNone(by_id[t_inconsistent]["measured_uncached_input_tokens"])
        self.assertEqual(by_id[t_inconsistent]["incomplete_input_calls"], 2)

        self.assertEqual(by_id[t_est]["ledger_status"], "estimated_only")
        self.assertIsNone(by_id[t_est]["measured_uncached_input_tokens"])
        self.assertEqual(by_id[t_est]["estimated_input_tokens"], 250)

        self.assertEqual(by_id[t_miss]["ledger_status"], "missing")
        self.assertEqual(rep["measured_uncached_input_tokens_total"], 140)

        # Explicit COWORK_USAGE_FILE override still takes precedence over --root
        override_ledger = self.root / "custom_ledger.jsonl"
        _write_ledger(override_ledger, [
            {"attempt_id": "ov1", "phase": "finish", "task_id": t_ok, "outcome": "ok", "input_tokens": 90, "uncached_input_tokens": 90, "estimated": False},
        ])
        rep_ov = json.loads(self._run("report", usage_file=override_ledger).stdout)
        self.assertEqual(rep_ov["measured_uncached_input_tokens_total"], 90)

        text_out = self._run("report", "--format", "text").stdout
        self.assertIn("原意认可未知", text_out)
        self.assertIn("数据不全", text_out)
        self.assertNotIn("扩招", text_out)

    def test_real_budget_start_estimate_without_finish_input_is_incomplete(self) -> None:
        t_real_gap = "2026-12-30-real-start-est-finish-no-input"
        t_zero_gap = "2026-12-30-real-start-zero-finish-no-input"
        t_finish_est = "2026-12-30-finish-estimated-only"
        t_measured = "2026-12-30-real-measured"
        for tid in (t_real_gap, t_zero_gap, t_finish_est, t_measured):
            _write_brief(self.root, tid)
            self.assertEqual(self._run("register", "--task-id", tid).returncode, 0)

        ledger_path = self.root / "state" / "usage" / "ledger.jsonl"
        team = {"members": {"codex": {}}, "budget": {"enforce": False}}
        with mock.patch.dict(os.environ, {"COWORK_USAGE_FILE": str(ledger_path)}):
            # 1) Real budget start (prompt_chars=1000 -> input_tokens=250, estimated=True) + finish without usage input
            aid_gap = budget.begin_dispatch(member="codex", prompt_chars=1000, task_id=t_real_gap, team=team)
            budget.finish_dispatch(aid_gap, outcome="ok", output_chars=80, usage=None)

            # 2) Real budget start with 0 prompt chars (input_tokens=0, estimated=True) + finish without usage input
            aid_zero = budget.begin_dispatch(member="codex", prompt_chars=0, task_id=t_zero_gap, team=team)
            budget.finish_dispatch(aid_zero, outcome="ok", output_chars=40, usage=None)

            # 3) Real budget start + full measured finish usage
            aid_ok = budget.begin_dispatch(member="codex", prompt_chars=320, task_id=t_measured, team=team)
            budget.finish_dispatch(
                aid_ok,
                outcome="ok",
                output_chars=120,
                usage={"input_tokens": 200, "cached_input_tokens": 60, "output_tokens": 30},
            )

        # 4) Append explicit finish-estimated attempt to verify finish estimation stays estimated_only
        with ledger_path.open("a", encoding="utf-8") as handle:
            for ev in (
                {"attempt_id": "fe1", "phase": "start", "task_id": t_finish_est, "member": "codex", "input_tokens": 250, "estimated": True},
                {"attempt_id": "fe1", "phase": "finish", "outcome": "ok", "input_tokens": 250, "estimated": True},
            ):
                handle.write(json.dumps(ev, ensure_ascii=False) + "\n")

        rep = json.loads(self._run("report").stdout)
        by_id = {r["task_id"]: r["ledger"] for r in rep["tasks"]}

        self.assertEqual(by_id[t_real_gap]["ledger_status"], "incomplete")
        self.assertEqual(by_id[t_real_gap]["incomplete_input_calls"], 1)
        self.assertIsNone(by_id[t_real_gap]["measured_uncached_input_tokens"])
        self.assertEqual(by_id[t_real_gap]["estimated_input_tokens"], 250)

        self.assertEqual(by_id[t_zero_gap]["ledger_status"], "incomplete")
        self.assertEqual(by_id[t_zero_gap]["incomplete_input_calls"], 1)
        self.assertIsNone(by_id[t_zero_gap]["measured_uncached_input_tokens"])
        self.assertIsNone(by_id[t_zero_gap]["estimated_input_tokens"])

        self.assertEqual(by_id[t_finish_est]["ledger_status"], "estimated_only")
        self.assertEqual(by_id[t_finish_est]["incomplete_input_calls"], 0)
        self.assertIsNone(by_id[t_finish_est]["measured_uncached_input_tokens"])
        self.assertEqual(by_id[t_finish_est]["estimated_input_tokens"], 250)

        self.assertEqual(by_id[t_measured]["ledger_status"], "measured")
        self.assertEqual(by_id[t_measured]["incomplete_input_calls"], 0)
        self.assertEqual(by_id[t_measured]["measured_uncached_input_tokens"], 140)
        self.assertIsNone(by_id[t_measured]["estimated_input_tokens"])

        self.assertEqual(rep["tasks_with_incomplete_inputs"], 2)
        self.assertEqual(rep["measured_uncached_input_tokens_total"], 140)
        self.assertEqual(rep["estimated_input_tokens_total"], 500)


if __name__ == "__main__":
    unittest.main()
