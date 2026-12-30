from __future__ import annotations

import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tests import pilot_scripts

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = pilot_scripts()
DECISION_SCRIPT = SCRIPTS / "decision_pilot.py"
DELIVERY_SCRIPT = SCRIPTS / "delivery_pilot.py"
SYNC_SCRIPT = SCRIPTS / "sync_pilots.py"
DECISION_START = "2026-12-29T21:39:28+08:00"


def _parse_ts(text: str) -> datetime:
    value = text.strip()
    if match := re.search(r"([+-])(\d{2}):?(\d{2})$", value):
        value = f"{value[:match.start()]}{match.group(1)}{match.group(2)}:{match.group(3)}"
    return datetime.fromisoformat(value)


def _env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("COWORK_ACTIVE_PM", None)
    env.pop("COWORK_USAGE_FILE", None)
    return env


def _write_brief(root: Path, task_id: str, body: str | None = None) -> Path:
    brief = root / "tasks" / task_id / "brief.md"
    brief.parent.mkdir(parents=True, exist_ok=True)
    brief.write_text(body or f"# {task_id}\n\ncode\n\n## 业务目标\n常规小修\n", encoding="utf-8")
    return brief


def _events(
    task_id: str,
    attempt_id: str,
    ts: str,
    *,
    member: str = "codex",
    worker: str = "codex_rw",
    role: str = "author",
    kind: str = "code",
    profile: str = "development",
    cached: bool = False,
) -> list[dict]:
    return [
        {
            "attempt_id": attempt_id, "phase": "start", "task_id": task_id,
            "member": member, "worker": worker, "role": role,
            "task_kind": kind, "task_profile": profile,
            "input_tokens": 10, "estimated": True, "cached": cached,
            "ts": ts, "day": ts[:10],
        },
        {
            "attempt_id": attempt_id, "phase": "finish", "task_id": task_id,
            "outcome": "ok", "input_tokens": 120, "cached_input_tokens": 20,
            "uncached_input_tokens": 100, "output_tokens": 20, "estimated": False,
            "cached": cached, "ts": ts, "day": ts[:10],
        },
    ]


def _write_ledger(root: Path, events: list[dict]) -> Path:
    ledger = root / "state" / "usage" / "ledger.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")
    return ledger


def _run(script: Path, root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(script), "--root", str(root), *args],
        cwd=str(REPO_ROOT), env=_env(), capture_output=True, text=True, check=False,
    )


def _records(root: Path, pilot: str) -> dict:
    return json.loads((root / "tasks" / pilot / "records.json").read_text(encoding="utf-8"))


class TestPilotSync(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "tasks").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_explicit_started_at_required_and_no_default_write(self) -> None:
        self.assertNotEqual(_run(DECISION_SCRIPT, self.root, "sync").returncode, 0)
        self.assertNotEqual(_run(DECISION_SCRIPT, self.root, "sync", "--started-at", "2026-12-29T21:39:28").returncode, 0)
        self.assertNotEqual(_run(SYNC_SCRIPT, self.root).returncode, 0)
        self.assertNotEqual(_run(SYNC_SCRIPT, self.root, "--started-at", "2026-12-29T21:39:28").returncode, 0)
        self.assertFalse((self.root / "tasks" / "decision-pilot").exists())
        self.assertFalse((self.root / "tasks" / "delivery-pilot").exists())

    def test_sync_filters_brief_ledger_and_persists_only_minimal_fields(self) -> None:
        start = _parse_ts(DECISION_START)
        at = lambda seconds: (start + timedelta(seconds=seconds)).isoformat()
        secret = "敏感明文不得持久化"
        profile_ok = "2026-12-29-personal-arch-profile"
        brief_ok = "2026-12-30-personal-brief-trigger"
        ordinary = "2026-12-30-personal-ordinary-fix"
        pilot_build = "2026-12-30-personal-pilot-subsystem"
        replay_task = "2026-12-30-personal-replay-check"
        test_task = "2026-12-30-personal-test-case"
        cached_task = "2026-12-30-personal-cached-main"
        review_task = "2026-12-30-personal-pure-review"
        historical = "2026-12-29-personal-historical-task"
        missing_brief = "2026-12-30-personal-missing-brief"
        not_started = "2026-12-30-personal-not-started"
        for tid in (profile_ok, brief_ok, ordinary, pilot_build, replay_task, test_task, cached_task, review_task, historical, not_started):
            _write_brief(self.root, tid)
        _write_brief(self.root, brief_ok, f"# {brief_ok}\n\n{secret}\n\n## 业务目标\n跨模块架构决策与取舍\n")
        _write_brief(self.root, profile_ok, f"# {profile_ok}\n\n{secret}\n\n## 业务目标\n常规重构\n")
        events: list[dict] = []
        events += _events(profile_ok, "a-profile", at(10), profile="architecture")
        setup = "2026-12-29-personal-cowork-setup"
        _write_brief(self.root, setup, "## 数据用途\n试点搭建\n")
        events += _events(setup, "setup", at(1), profile="architecture")
        events += _events(brief_ok, "a-brief", DECISION_START, profile="development")
        events += _events(ordinary, "a-ordinary", at(2), profile="development")
        events += _events(pilot_build, "a-pilot", at(3), profile="cross_module")
        events += _events(replay_task, "a-replay", at(4), profile="cross_module")
        events += _events(test_task, "a-test", at(5), profile="cross_module")
        events += _events(cached_task, "a-cached", at(6), profile="cross_module", cached=True)
        events += _events(review_task, "a-review", at(7), member="claude", worker="claude", role="reviewer", kind="doc_review", profile="code_review")
        events += _events(historical, "a-old", (start - timedelta(seconds=1)).isoformat(), profile="cross_module")
        events += _events(missing_brief, "a-missing", at(8), profile="cross_module")
        ledger = _write_ledger(self.root, events)
        before = ledger.read_bytes()
        res = _run(DECISION_SCRIPT, self.root, "sync", "--started-at", DECISION_START)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        out = json.loads(res.stdout)
        self.assertEqual(out["added"], [brief_ok, profile_ok])
        self.assertEqual(out["enrolled_count"], 2)
        self.assertEqual(ledger.read_bytes(), before)
        raw = (self.root / "tasks" / "decision-pilot" / "records.json").read_text(encoding="utf-8")
        self.assertNotIn(secret, raw)
        store = _records(self.root, "decision-pilot")
        self.assertEqual(set(store["tasks"]), {brief_ok, profile_ok})
        for entry in store["tasks"].values():
            self.assertEqual(entry["signals"], [])
            self.assertNotIn("evidence", entry)
        again = _run(DECISION_SCRIPT, self.root, "sync", "--started-at", DECISION_START)
        self.assertEqual(again.returncode, 0, msg=again.stderr)
        self.assertEqual(json.loads(again.stdout)["added"], [])
        report = json.loads(_run(DECISION_SCRIPT, self.root, "report").stdout)
        self.assertEqual(report["enrolled_count"], 2)
        self.assertEqual(report["intent_unknown_count"], 2)

    def test_actual_command_crosses_ten_tasks_concurrently_and_reruns(self) -> None:
        start = _parse_ts(DECISION_START)
        events: list[dict] = []
        tids = [f"2026-12-30-personal-slot-{idx:02d}" for idx in range(1, 13)]
        for idx, tid in enumerate(tids, start=1):
            _write_brief(self.root, tid)
            events += _events(tid, f"a{idx:02d}", (start + timedelta(seconds=idx)).isoformat(), profile="cross_module")
        _write_ledger(self.root, events)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            runs = list(pool.map(
                lambda _: _run(DECISION_SCRIPT, self.root, "sync", "--started-at", DECISION_START),
                range(4),
            ))
        self.assertTrue(all(r.returncode == 0 for r in runs), msg=[r.stderr for r in runs])
        added = [tid for r in runs for tid in json.loads(r.stdout)["added"]]
        self.assertEqual(len(added), 10)
        self.assertEqual(len(set(added)), 10)
        self.assertEqual(sorted(_records(self.root, "decision-pilot")["tasks"]), sorted(tids[:10]))
        rerun = _run(DECISION_SCRIPT, self.root, "sync", "--started-at", DECISION_START)
        self.assertEqual(rerun.returncode, 0, msg=rerun.stderr)
        rerun_out = json.loads(rerun.stdout)
        self.assertEqual(rerun_out["added"], [])
        self.assertEqual(rerun_out["enrolled_count"], 10)
        self.assertFalse(rerun_out["accepting_new_tasks"])
        self.assertEqual(rerun_out["blocked_reason"], "limit_reached")

    def _setup_both(self) -> datetime:
        _write_brief(self.root, "2026-12-20-personal-baseline")
        started = _run(DELIVERY_SCRIPT, self.root, "start")
        self.assertEqual(started.returncode, 0, msg=started.stderr)
        existing = "2026-12-30-personal-existing-record"
        _write_brief(self.root, existing)
        reg = _run(DECISION_SCRIPT, self.root, "register", "--task-id", existing, "--evidence", "既有脱敏依据")
        self.assertEqual(reg.returncode, 0, msg=reg.stderr)
        delivery_start = _parse_ts(_records(self.root, "delivery-pilot")["started_at"])
        return max(delivery_start, _parse_ts(DECISION_START))

    def test_sync_pilots_preserves_rules_and_decision_stop_is_independent(self) -> None:
        base = self._setup_both()
        delivery_before = _records(self.root, "delivery-pilot")
        existing_before = dict(_records(self.root, "decision-pilot")["tasks"]["2026-12-30-personal-existing-record"])
        shared = "2026-12-30-personal-shared-sync"
        delivery_only = "2026-12-30-personal-delivery-only"
        for tid, body in (
            (shared, None),
            (delivery_only, "# delivery-only\n\ncode\n\n## 业务目标\n常规小修\n"),
        ):
            _write_brief(self.root, tid, body)
        events: list[dict] = []
        events += _events(shared, "s1", (base + timedelta(seconds=10)).isoformat(), profile="cross_module")
        events += _events(delivery_only, "s2", (base + timedelta(seconds=20)).isoformat(), profile="development")
        ledger = _write_ledger(self.root, events)
        before = ledger.read_bytes()
        res = _run(SYNC_SCRIPT, self.root, "--started-at", DECISION_START)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        out = json.loads(res.stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(out["decision"]["added"], [shared])
        self.assertEqual(out["delivery"]["added"], [shared, delivery_only])
        self.assertEqual(out["results"], {"decision": out["decision"], "delivery": out["delivery"]})
        self.assertEqual(ledger.read_bytes(), before)
        self.assertEqual(
            _records(self.root, "decision-pilot")["tasks"]["2026-12-30-personal-existing-record"],
            existing_before,
        )
        delivery_after = _records(self.root, "delivery-pilot")
        self.assertEqual(delivery_after["started_at"], delivery_before["started_at"])
        self.assertEqual(delivery_after["baseline_task_ids"], delivery_before["baseline_task_ids"])
        stopped = _run(DECISION_SCRIPT, self.root, "stop", "--reason", "隔离停止")
        self.assertEqual(stopped.returncode, 0, msg=stopped.stderr)
        later = "2026-12-30-personal-after-decision-stop"
        _write_brief(self.root, later)
        events += _events(later, "s3", (base + timedelta(seconds=30)).isoformat(), profile="cross_module")
        _write_ledger(self.root, events)
        res2 = _run(SYNC_SCRIPT, self.root, "--started-at", DECISION_START)
        self.assertEqual(res2.returncode, 0, msg=res2.stderr)
        out2 = json.loads(res2.stdout)
        self.assertEqual(out2["decision"]["blocked_reason"], "stopped")
        self.assertEqual(out2["decision"]["added"], [])
        self.assertEqual(out2["delivery"]["added"], [later])
        self.assertEqual(len(_records(self.root, "decision-pilot")["stop_events"]), 1)

    def test_delivery_stop_does_not_block_decision_sync(self) -> None:
        base = self._setup_both()
        stopped = _run(DELIVERY_SCRIPT, self.root, "stop", "--reason", "隔离停止交付试点")
        self.assertEqual(stopped.returncode, 0, msg=stopped.stderr)
        delivery_before = _records(self.root, "delivery-pilot")
        later = "2026-12-30-personal-after-delivery-stop"
        _write_brief(self.root, later)
        _write_ledger(self.root, _events(later, "d1", (base + timedelta(seconds=40)).isoformat(), profile="cross_module"))
        res = _run(SYNC_SCRIPT, self.root, "--started-at", DECISION_START)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        out = json.loads(res.stdout)
        self.assertEqual(out["delivery"]["blocked_reason"], "stopped")
        self.assertEqual(out["delivery"]["added"], [])
        self.assertEqual(out["decision"]["added"], [later])
        delivery_after = _records(self.root, "delivery-pilot")
        self.assertEqual(delivery_after["started_at"], delivery_before["started_at"])
        self.assertEqual(delivery_after["baseline_task_ids"], delivery_before["baseline_task_ids"])


if __name__ == "__main__":
    unittest.main()
