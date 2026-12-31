import argparse
import copy
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cowork import auto_route, budget, cli, config, dispatch, pm, quota, reviews
from tests._helpers import patch_unpaused_team


def _attempt_events(
    attempt_id,
    task_id,
    *,
    member="codex",
    worker="codex_rw",
    model="gpt-5",
    effort="medium",
    task_kind="code",
    task_profile="development",
    outcome="ok",
    uncached_input=1000,
    cached_input=200,
    ts="2026-12-20T10:00:00+08:00",
):
    day = ts[:10]
    return [
        {
            "attempt_id": attempt_id, "phase": "start", "ts": ts, "day": day,
            "task_id": task_id, "member": member, "worker": worker,
            "role": "author", "task_kind": task_kind, "task_profile": task_profile,
            "model": model, "requested_effort": effort, "effective_effort": effort,
            "input_tokens": 50, "estimated": True, "outcome": "running",
        },
        {
            "attempt_id": attempt_id, "phase": "finish", "ts": ts, "day": day,
            "outcome": outcome, "input_tokens": uncached_input + cached_input,
            "cached_input_tokens": cached_input, "uncached_input_tokens": uncached_input,
            "output_tokens": 20, "estimated": False,
        },
    ]


def _acceptance_event(task_id, attempt_id, *, member="codex", outcome="passed", ts="2026-12-20T10:02:00+08:00"):
    return {
        "attempt_id": f"acc-{task_id}-{attempt_id}-{outcome}",
        "phase": "acceptance", "kind": "acceptance", "ts": ts, "day": ts[:10],
        "task_id": task_id, "source_attempt_id": attempt_id,
        "member": member, "task_kind": "code", "task_profile": "development",
        "outcome": outcome,
    }


class AutoRouteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        patch_unpaused_team(self, pm="claude")
        self.old_env = os.environ.pop("COWORK_ACTIVE_PM", None)
        self.addCleanup(self._restore_env)
        self.ledger = self.root / "state" / "usage" / "ledger.jsonl"
        self.quota_path = self.root / "state" / "quota.json"
        self.env = self.enterContext(patch.dict(os.environ, {
            "COWORK_USAGE_FILE": str(self.ledger),
            "COWORK_QUOTA_FILE": str(self.quota_path),
            "COWORK_PROVIDER_QUOTA_CACHE": str(self.root / "state" / "provider.json"),
        }))
        self.enterContext(patch.object(pm, "ROOT", self.root))
        self.enterContext(patch.object(reviews, "STATE_DIR", self.root / "state"))
        self.parser = argparse.ArgumentParser()
        pm.configure(self.parser)

    def _restore_env(self):
        if self.old_env is not None:
            os.environ["COWORK_ACTIVE_PM"] = self.old_env
        else:
            os.environ.pop("COWORK_ACTIVE_PM", None)

    def _run_pm(self, line):
        return pm.run(self.parser.parse_args(line.split()))

    def _start_auto(self, task_id, *, mode="quality", risk="high", verifiability="weak",
                    task_kind="code", task_profile="development", reviewer="agy_worker"):
        return self._run_pm(
            f"start --task-id {task_id} --task-kind {task_kind} --author auto "
            f"--reviewer {reviewer} --task-profile {task_profile} --mode {mode} "
            f"--risk {risk} --verifiability {verifiability} --cwd {self.root} "
            "--goal 目标 --scope 范围 --deliverable 产物 --verify 验收 --stop 停止"
        )

    def _write_ledger(self, events):
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        text = "\n".join(json.dumps(event, ensure_ascii=False) for event in events)
        self.ledger.write_text(text + ("\n" if text else ""), encoding="utf-8")

    def _append_ledger(self, events):
        existing = []
        if self.ledger.is_file():
            existing = [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
        self._write_ledger(existing + events)

    def _recipe(self, member, profile="development"):
        team = quota.apply_member_modes(config.load_team())
        return team["members"][member]["cli"]["task_profiles"][profile]

    def _history(self, member, worker, count, uncached, prefix):
        recipe = self._recipe(member)
        events = []
        for idx in range(count):
            task_id = f"2026-12-20-personal-{prefix}-{idx + 1:02d}"
            attempt_id = f"hist-{prefix}-{idx + 1:02d}"
            events.extend(_attempt_events(
                attempt_id, task_id, member=member, worker=worker,
                model=recipe["model"], effort=recipe["effort"], uncached_input=uncached,
            ))
            events.append(_acceptance_event(task_id, attempt_id, member=member))
        return events

    def _rich_history(self):
        self._write_ledger(
            self._history("codex", "codex_rw", 4, 5000, "alpha")
            + self._history("grok", "grok_rw", 3, 1000, "beta")
        )

    def test_resolve_mode_matrix(self):
        self.assertEqual(auto_route.resolve_mode("auto", "low", "strong", "code", "development"), "economy")
        for risk, verifiability in (("high", "strong"), ("unknown", "strong"), ("low", "weak"), ("low", "unknown")):
            self.assertEqual(auto_route.resolve_mode("auto", risk, verifiability, "code", "development"), "quality")
        self.assertEqual(auto_route.resolve_mode("auto", "low", "strong", "code", "architecture"), "quality")
        self.assertEqual(auto_route.resolve_mode("quality", "low", "strong", "code", "development"), "quality")
        self.assertEqual(auto_route.resolve_mode("economy", "high", "weak", "code", "development"), "economy")

    def test_auto_start_uses_preset_despite_history_and_writes_brief(self):
        self._rich_history()
        quality = self._start_auto("card-quality", mode="quality", risk="high", verifiability="weak")
        self.assertEqual((quality["author"], quality["channel"], quality["route"]["mode"]),
                         ("codex", "codex_rw", "quality"))
        self.assertEqual((quality["route"]["model"], quality["route"]["effort"]),
                         (self._recipe("codex")["model"], self._recipe("codex")["effort"]))
        self.assertFalse(quality["route"]["fallback_to_preset"])
        self.assertEqual(quality["reason_code"], "preset")
        brief = (self.root / "tasks" / "card-quality" / "brief.md").read_text(encoding="utf-8")
        self.assertIn("PM claude · 主写 codex · 复核 agy_worker", brief)
        parsed = auto_route.parse_route(brief)
        self.assertEqual(parsed["channel"], "codex_rw")

        economy = self._start_auto("card-economy", mode="auto", risk="low", verifiability="strong")
        self.assertEqual((economy["author"], economy["channel"], economy["route"]["mode"]),
                         ("codex", "codex_rw", "economy"))
        self.assertEqual((economy["route"]["model"], economy["route"]["effort"]),
                         (self._recipe("codex")["model"], self._recipe("codex")["effort"]))
        self.assertFalse(economy["route"]["fallback_to_preset"])

        high_risk = self._start_auto("card-high-risk", mode="auto", risk="high", verifiability="strong")
        self.assertEqual((high_risk["author"], high_risk["route"]["mode"]), ("codex", "quality"))
        weak_verify = self._start_auto("card-weak-verify", mode="auto", risk="low", verifiability="weak")
        self.assertEqual((weak_verify["author"], weak_verify["route"]["mode"]), ("codex", "quality"))

    def test_auto_start_preset_respects_live_order_without_history(self):
        card = self._start_auto("card-preset", mode="economy", risk="high", verifiability="strong")
        self.assertEqual((card["author"], card["channel"], card["route"]["mode"]),
                         ("codex", "codex_rw", "economy"))
        self.assertFalse(card["route"]["fallback_to_preset"])
        self.assertEqual(card["route"]["reason_code"], "preset")
        self.assertIn("codex_rw", card["route"]["reason"])
        self.assertEqual(card["route"]["model"], self._recipe("codex")["model"])
        quota.set_cooldown("codex", "2099-01-01T00:00:00+08:00", path=self.quota_path)
        next_card = self._start_auto("card-next")
        self.assertNotEqual(next_card["author"], "codex")
        self.assertEqual(next_card["route"]["reason_code"], "preset")

        critical = self._start_auto(
            "card-critical", mode="auto", risk="low", verifiability="strong",
            task_profile="architecture",
        )
        self.assertEqual(critical["route"]["mode"], "quality")
        self.assertFalse(critical["route"]["fallback_to_preset"])

    def test_auto_start_respects_high_quality_top_profiles(self):
        quota.set_member_mode("codex", "high_quality", duration="1h", path=self.quota_path)
        applied = quota.apply_member_modes(config.load_team())
        codex_profiles = applied["members"]["codex"]["cli"]["task_profiles"]
        self.assertEqual(sum(1 for row in codex_profiles.values() if row.get("effort") == "max"), 4)
        self._write_ledger(self._history("codex", "codex_rw", 4, 5000, "gamma"))
        card = self._start_auto("card-max", task_profile="architecture", mode="quality", risk="high", verifiability="weak")
        self.assertEqual((card["author"], card["channel"]), ("codex", "codex_rw"))
        self.assertEqual((card["route"]["model"], card["route"]["effort"], card["route"]["member_mode"]),
                         ("gpt-5-pro", "max", "high_quality"))
        dry = self._run_pm(
            f"run --task-id card-max --prompt 执行任务 --cwd {self.root} --dry-run"
        )
        self.assertTrue(dry["dry_run"])
        self.assertEqual((dry["model"], dry["effort"]), ("gpt-5-pro", "max"))
        with self.assertRaisesRegex(ValueError, "档位已变化"):
            quota.clear_member_mode("codex", path=self.quota_path)
            self._run_pm(f"run --task-id card-max --prompt 执行任务 --cwd {self.root} --dry-run")

    def test_pm_run_dry_run_never_dispatches(self):
        self._rich_history()
        self._start_auto("card-dry", mode="quality", risk="high", verifiability="weak")
        before = self.ledger.read_bytes()
        with patch.object(reviews, "start_job", side_effect=AssertionError("must not dispatch")) as start:
            result = self._run_pm(
                f"run --task-id card-dry --prompt 执行任务 --cwd {self.root} --preview"
            )
            start.assert_not_called()
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertTrue(result["dry_run"])
        self.assertFalse(result["dispatched"])
        request = result["request"]
        self.assertEqual((request["member"], request["task_kind"], request["task_profile"], request["reviewer"]),
                         ("codex_rw", "code", "development", "agy_worker"))
        self.assertNotIn("timeout_sec", request)
        self.assertNotIn("model", request)
        self.assertNotIn("effort", request)

    def test_pm_run_starts_job_through_fake_process(self):
        self._rich_history()
        self._start_auto("card-run", mode="quality", risk="high", verifiability="weak")
        captured = {}

        class FakeProc:
            pid = 424242

            def __init__(self, args, **kwargs):
                stdin = kwargs.get("stdin")
                captured["argv"] = list(args)
                captured["payload"] = json.loads(stdin.read().decode("utf-8"))

        with patch.object(reviews.subprocess, "Popen", FakeProc), \
                patch.object(reviews.subprocess, "run", return_value=MagicMock(returncode=1, stdout="", stderr="")):
            result = self._run_pm(
                f"run --task-id card-run --prompt 执行任务 --cwd {self.root}"
            )
        self.assertTrue(result["ok"])
        self.assertTrue(result["dispatched"])
        self.assertTrue(result["job_id"])
        payload = captured["payload"]
        self.assertEqual(payload["kind"], "cli")
        request = payload["request"]
        self.assertEqual(request["member"], "codex_rw")
        self.assertEqual(request["task_kind"], "code")
        self.assertEqual(request["task_profile"], "development")
        self.assertEqual(request["reviewer"], "agy_worker")
        self.assertEqual(request["task_id"], "card-run")
        self.assertEqual(request["cwd"], str(self.root))
        self.assertEqual(request["prompt"], "执行任务")
        self.assertNotIn("timeout_sec", request)
        self.assertNotIn("model", request)
        self.assertNotIn("effort", request)
        self.assertNotIn("risk", request)
        events = [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
        start_events = [event for event in events if event.get("phase") == "start" and event.get("task_id") == "card-run"]
        self.assertEqual(len(start_events), 1)
        self.assertEqual((start_events[0]["member"], start_events[0]["task_kind"]), ("codex", "code"))

    def test_pm_run_rejects_stale_or_mismatched_card(self):
        self._rich_history()
        self._start_auto("card-stale", mode="quality", risk="high", verifiability="weak")
        with self.assertRaisesRegex(ValueError, "任务类型"):
            self._run_pm(f"run --task-id card-stale --prompt 执行 --cwd {self.root} --task-kind script --dry-run")
        with self.assertRaisesRegex(ValueError, "复核人"):
            self._run_pm(f"run --task-id card-stale --prompt 执行 --cwd {self.root} --reviewer grok --dry-run")
        other = self.root / "sub"
        other.mkdir()
        with self.assertRaisesRegex(ValueError, "cwd"):
            self._run_pm(f"run --task-id card-stale --prompt 执行 --cwd {other} --dry-run")
        with self.assertRaisesRegex(ValueError, "不存在"):
            self._run_pm(f"run --task-id missing-card --prompt 执行 --cwd {self.root} --dry-run")
        self.enterContext(patch.dict(os.environ, {"COWORK_ACTIVE_PM": "codex"}))
        with self.assertRaisesRegex(ValueError, "PM 身份已变化"):
            self._run_pm(f"run --task-id card-stale --prompt 执行 --cwd {self.root} --dry-run")
        os.environ.pop("COWORK_ACTIVE_PM", None)
        quota.set_cooldown("codex", "2099-01-01T00:00:00+08:00", path=self.quota_path)
        with self.assertRaisesRegex(ValueError, "不可用"):
            self._run_pm(f"run --task-id card-stale --prompt 执行 --cwd {self.root} --dry-run")
        quota.clear_cooldown("codex", path=self.quota_path)
        quota.set_member_mode("codex", "high_quality", duration="1h", path=self.quota_path)
        with self.assertRaisesRegex(ValueError, "档位已变化"):
            self._run_pm(f"run --task-id card-stale --prompt 执行 --cwd {self.root} --dry-run")
        quota.clear_member_mode("codex", path=self.quota_path)
        brief = self.root / "tasks" / "card-stale" / "brief.md"
        original = brief.read_text(encoding="utf-8")
        brief.write_text(original.replace("主写 codex", "主写 grok"), encoding="utf-8")
        self.assertTrue(self._run_pm(f"run --task-id card-stale --prompt 执行 --cwd {self.root} --dry-run")["ok"])
        (brief.parent / "contract.json").unlink()
        with self.assertRaisesRegex(ValueError, "不一致"):
            self._run_pm(f"run --task-id card-stale --prompt 执行 --cwd {self.root} --dry-run")
        brief.write_text(original, encoding="utf-8")
        brief.write_text(brief.read_text(encoding="utf-8").split("## 自动路由")[0], encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "自动路由记录"):
            self._run_pm(f"run --task-id card-stale --prompt 执行 --cwd {self.root} --dry-run")

    def test_pm_run_rejects_running_and_other_author_allows_same_rework(self):
        self._rich_history()
        self._start_auto("card-rework", mode="quality", risk="high", verifiability="weak")
        recipe = self._recipe("codex")
        running = _attempt_events(
            "run-open", "card-rework", member="codex", worker="codex_rw",
            model=recipe["model"], effort=recipe["effort"],
            ts="2026-12-29T12:00:00+08:00",
        )
        self._append_ledger([running[0]])
        with self.assertRaisesRegex(ValueError, "运行中"):
            self._run_pm(f"run --task-id card-rework --prompt 执行 --cwd {self.root} --dry-run")

        self._write_ledger(
            _attempt_events(
                "old-other", "card-rework", member="grok", worker="grok_rw",
                model=self._recipe("grok")["model"], effort=self._recipe("grok")["effort"],
                ts="2026-12-29T12:00:00+08:00",
            )
        )
        with self.assertRaisesRegex(ValueError, "返修不得换人"):
            self._run_pm(f"run --task-id card-rework --prompt 执行 --cwd {self.root} --dry-run")

        self._write_ledger(
            _attempt_events(
                "old-same", "card-rework", member="codex", worker="codex_rw",
                model=recipe["model"], effort=recipe["effort"],
                ts="2026-12-29T12:00:00+08:00",
            )
            + [_acceptance_event(
                "card-rework", "old-same", member="codex", outcome="failed",
                ts="2026-12-29T12:02:00+08:00",
            )]
        )
        result = self._run_pm(f"run --task-id card-rework --prompt 返修 --cwd {self.root} --dry-run")
        self.assertEqual((result["author"], result["channel"]), ("codex", "codex_rw"))

    def test_no_candidates_and_disabled_reviewer_rejected(self):
        self._rich_history()
        quota.set_cooldown("codex", "2099-01-01T00:00:00+08:00", path=self.quota_path)
        quota.set_cooldown("doubao", "2099-01-01T00:00:00+08:00", path=self.quota_path)
        quota.set_cooldown("grok", "2099-01-01T00:00:00+08:00", path=self.quota_path)
        quota.set_cooldown("deepseek", "2099-01-01T00:00:00+08:00", path=self.quota_path)
        quota.set_cooldown("codebuddy", "2099-01-01T00:00:00+08:00", path=self.quota_path)
        with self.assertRaisesRegex(ValueError, "无可用候选"):
            self._start_auto("card-none")
        quota.clear_cooldown("codex", path=self.quota_path)
        quota.set_cooldown("agy_worker", "2099-01-01T00:00:00+08:00", path=self.quota_path)
        with self.assertRaisesRegex(ValueError, "复核人"):
            self._start_auto("card-no-reviewer")

    def test_eligible_candidates_skip_read_only_and_pm(self):
        team = copy.deepcopy(quota.apply_member_modes(config.load_team()))
        team["channel_routing"]["code"] = ["codex_ro", "deepseek", "codex_rw", "grok_rw"]
        status = {"live_routing": {"code": {"available": ["codex_ro", "deepseek", "codex_rw", "grok_rw"]}}}
        candidates = auto_route._eligible_candidates(
            status, team, team, "code", "development", "agy_worker", "claude",
        )
        self.assertEqual([(channel, member) for channel, member, _ in candidates],
                         [("codex_rw", "codex"), ("grok_rw", "grok")])
        no_pm = auto_route._eligible_candidates(
            status, team, team, "code", "development", "agy_worker", "codex",
        )
        self.assertEqual([(channel, member) for channel, member, _ in no_pm],
                         [("grok_rw", "grok")])
        team["channel_routing"]["research"] = ["codex_ro", "grok_ro"]
        status = {"live_routing": {"research": {"available": ["codex_ro", "grok_ro"]}}}
        allowed_research = auto_route._eligible_candidates(
            status, team, team, "research", "research", "agy_worker", "claude",
        )
        self.assertEqual([(channel, member) for channel, member, _ in allowed_research],
                         [("codex_ro", "codex"), ("grok_ro", "grok")])

    def test_research_read_only_channel_can_preview_and_dispatch(self):
        quota.set_cooldown("gemini_pi", "2099-01-01T00:00:00+08:00", path=self.quota_path)
        card = self._start_auto(
            "card-research", mode="quality", risk="unknown", verifiability="unknown",
            task_kind="research", task_profile="research", reviewer="codex",
        )
        self.assertEqual((card["author"], card["channel"]), ("agy_worker", "agy_ro"))
        self.assertFalse(card["route"]["fallback_to_preset"])
        dry = self._run_pm(
            f"run --task-id card-research --prompt 调研任务 --cwd {self.root} --dry-run"
        )
        self.assertEqual(dry["channel"], "agy_ro")
        self.assertEqual((dry["model"], dry["effort"]),
                         (self._recipe("agy_worker", "research")["model"],
                          self._recipe("agy_worker", "research")["effort"]))

    def test_text_authors_use_read_only_routes(self):
        quota.set_cooldown("gemini_pi", "2099-01-01T00:00:00+08:00", path=self.quota_path)
        for kind in ("planning", "writing", "novel_writing"):
            with self.subTest(kind=kind):
                task = "text-" + kind
                card = self._start_auto(task, task_kind=kind, task_profile="research", reviewer="codex")
                self.assertEqual(card["channel"], "agy_ro")
                preview = self._run_pm(f"run --task-id {task} --prompt 创作 --dry-run")
                self.assertEqual(preview["request"]["role"], "author")
                path = self.root / "tasks" / task / "contract.json"
                data = json.loads(path.read_text())
                self.assertEqual(data["route"], card["route"])
                data["roles"]["author"] = "deepseek"
                path.write_text(json.dumps(data))
                with self.assertRaisesRegex(ValueError, "contract.json"):
                    self._run_pm(f"run --task-id {task} --prompt 创作 --dry-run")

    def _set_deepseek_peak_time(self):
        peak = datetime.fromisoformat("2026-12-23T10:30:00+08:00")
        self.enterContext(patch.object(quota, "_now", side_effect=lambda value: value or peak))
        status = cli.status()
        deepseek = status["members"]["deepseek"]
        self.assertEqual((deepseek["state"], deepseek["source"]), ("low_quota", "avoid_window"))
        return status

    def test_deepseek_can_review_research_and_code_during_peak_hours(self):
        status = self._set_deepseek_peak_time()
        for kind, profile in (("research", "research"), ("code", "development")):
            with self.subTest(task_kind=kind):
                task = "peak-review-" + kind
                card = self._start_auto(task, task_kind=kind, task_profile=profile, reviewer="deepseek")
                self.assertTrue(card["ok"])
                self.assertEqual(card["reviewer"], "deepseek")
                self.assertIn(card["channel"], status["live_routing"][kind]["available"])
                dry = self._run_pm(f"run --task-id {task} --prompt 执行 --cwd {self.root} --dry-run")
                self.assertTrue(dry["dry_run"])
                self.assertFalse(dry["dispatched"])
                self.assertEqual((dry["request"]["member"], dry["request"]["reviewer"]), (card["channel"], "deepseek"))

    def test_deepseek_cannot_be_last_research_author_during_peak_hours(self):
        status = self._set_deepseek_peak_time()
        research = status["live_routing"]["research"]
        self.assertIn("deepseek_ro", research["low_quota"])
        for channel in research["available"]:
            member = config.resolve_member_id(channel)
            if member not in (status["pm"], "codex", "deepseek"):
                quota.set_cooldown(member, "2099-01-01T00:00:00+08:00", path=self.quota_path)
        with self.assertRaisesRegex(ValueError, "无可用候选："):
            self._start_auto("peak-author", task_kind="research", task_profile="research", reviewer="codex")

    def test_deepseek_cannot_review_during_cooldown(self):
        self._set_deepseek_peak_time()
        quota.set_cooldown("deepseek", "2099-01-01T00:00:00+08:00", path=self.quota_path)
        with self.assertRaisesRegex(ValueError, "复核人 deepseek 当前不可用（cooldown）"):
            self._start_auto("cooldown-review", reviewer="deepseek")

    def test_research_author_can_be_returned_for_rework(self):
        for member in ("gemini_pi", "agy_worker"):
            quota.set_cooldown(member, "2099-01-01T00:00:00+08:00", path=self.quota_path)
        for author, reviewer in (("codex", "deepseek"), ("deepseek", "codex")):
            if author == "deepseek":
                self.enterContext(patch.object(quota, "active_avoid_window", return_value=None))
                for member in ("aws_quick", "doubao", "grok", "codebuddy"):
                    quota.set_cooldown(member, "2099-01-01T00:00:00+08:00", path=self.quota_path)
            task = "research-" + author
            card = self._start_auto(task, task_kind="research", task_profile="research", reviewer=reviewer)
            self.assertEqual(card["channel"], author + "_ro")
            with patch.object(reviews, "_spawn_job", return_value=("isolatedjobid", None)):
                self._run_pm(f"run --task-id {task} --prompt research --cwd {self.root}")
            row, = budget.ledger_snapshot(task_id=task)["attempts"]
            self.assertEqual(row["role"], "author")
            budget.finish_dispatch(row["attempt_id"])
            response = self._run_pm(f"reject --task-id {task} --attempt-id {row['attempt_id']} --reason recheck")
            self.assertTrue(response["ok"])
            self.assertEqual(budget.ledger_snapshot(task_id=task)["acceptances"][0]["outcome"], "failed")
            self.assertEqual(dispatch._attempt_role(card["channel"], task_kind="doc_review", reviewer=reviewer), "reviewer")
            self.assertEqual(dispatch._attempt_role(card["channel"], task_kind="research", reviewer=reviewer), "author")

    def test_chatgpt_pm_is_default_author_even_without_author_option(self):
        self.enterContext(patch.object(auto_route.sessions, "get_active_main", return_value=("chatgpt", "thread")))
        with patch.object(reviews, "start_job", side_effect=AssertionError) as jobs:
            for index, flag in enumerate(("", "--author codex", "--author auto")):
                task = f"primary-{index}"
                card = self._run_pm(
                    f"start --task-id {task} --task-kind code --task-profile development {flag} "
                    "--reviewer deepseek --goal target --scope local --deliverable file --verify run --stop send"
                )
                self.assertEqual((card["pm"], card["author"], card["channel"]), ("codex", "codex", "current_session"))
                active = self._run_pm(f"run --task-id {task} --prompt main")
                self.assertFalse(active["dispatched"])
                row, = budget.ledger_snapshot(task_id=task)["attempts"]
                self.assertEqual((row["member"], row["role"], row["session_id"]), ("codex", "author", "thread"))
                self._run_pm(f"finish --task-id {task} --attempt-id {active['attempt_id']} --outcome ok")
            jobs.assert_not_called()

    def test_explicit_start_unchanged(self):
        result = self._run_pm(
            "start --task-id explicit-card --task-kind code --author deepseek --reviewer codex "
            "--goal 目标 --scope 范围 --deliverable 产物 --verify 验收 --stop 停止"
        )
        self.assertEqual((result["author"], result["reviewer"], result["pm"]), ("deepseek", "codex", "claude"))
        folder = self.root / "tasks" / "explicit-card"
        self.assertEqual({path.name for path in folder.iterdir()}, {"brief.md", "contract.json"})
        text = (folder / "brief.md").read_text(encoding="utf-8")
        self.assertNotIn("## 自动路由", text)
        self.assertIsNone(auto_route.parse_route(text))



    def test_entry_execution_matrix(self):
        from itertools import product
        for entry in ("chatgpt", "codex", "antigravity", "agy"):
            with patch.object(auto_route.sessions, "get_active_main", return_value=(entry, "thread")):
                for risk, check, profile, local in product(auto_route.RISKS, auto_route.VERIFIABILITIES,
                                                          ("simple_fix", "architecture", "cross_module"), (True, False)):
                    result = auto_route.decide("code", profile, risk, check, isolated=local)
                    small = local and risk == "low" and check == "strong" and profile == "simple_fix"
                    expected = ("pm_author" if entry in ("chatgpt", "codex") else
                                "solo" if entry == "antigravity" and small else "team")
                    self.assertEqual(result["execution"], expected)
                    self.assertEqual(result["requires_review"], not small or expected == "team")
                for kind in ("image", "video", "second_opinion"):
                    self.assertEqual(auto_route.decide(kind, "simple_fix", "low", "strong", isolated=True)["execution"], "team")
        with patch.object(auto_route.sessions, "get_active_main", return_value=None):
            with self.assertRaises(ValueError):
                auto_route.decide("code", "simple_fix", "low", "strong")

    def test_current_session_never_starts_a_worker(self):
        current = self.enterContext(patch.object(auto_route.sessions, "get_active_main", return_value=("chatgpt", "active")))
        launch = self.enterContext(patch.object(reviews, "start_job", side_effect=AssertionError))
        with self.assertRaisesRegex(ValueError, "same-family"):
            self._start_auto("bad-review", reviewer="claude")
        card = self._start_auto("active")
        self.assertEqual((card["pm"], card["author"], card["channel"]), ("codex", "codex", "current_session"))
        cmd = "run --task-id active --prompt verify"
        self.assertFalse(self._run_pm(cmd + " --dry-run")["dispatched"])
        self.assertFalse(self.ledger.exists())
        run = self._run_pm(cmd)
        self.assertFalse(run["dispatched"])
        with self.assertRaisesRegex(ValueError, "进行中"):
            self._run_pm(cmd)
        finish = "finish --task-id active --outcome ok --attempt-id " + run["attempt_id"]
        current.return_value = ("chatgpt", "other")
        with self.assertRaisesRegex(ValueError, "本会话"):
            self._run_pm(finish)
        current.return_value = ("chatgpt", "active")
        self.assertFalse(self._run_pm(finish)["accepted"])
        with self.assertRaises(ValueError):
            self._run_pm(cmd)
        with self.assertRaisesRegex(ValueError, "self-CLI"):
            dispatch.enforce_dispatch_gates("codex_rw", task_kind="code", reviewer="deepseek", allow_self_cli=True,
                                           fallback_reason="manual", fallback_evidence=card["brief"])
        self.assertEqual([json.loads(s)["phase"] for s in self.ledger.read_text().splitlines()], ["start", "finish"])
        launch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
