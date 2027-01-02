import argparse
import json
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cowork import budget, config, dispatch, pm, quota, router, sessions
from cowork.adapters.base import worker_route
from tests._helpers import patch_unpaused_team


class QualityFirstRoutingTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = root
        self.path = root / "quota.json"
        self.cache = root / "provider.json"
        self.team = config.load_team()
        self.members = self.team["members"]
        self.enterContext(patch.dict("os.environ", COWORK_PROVIDER_QUOTA_CACHE="", COWORK_DISABLE_PROVIDER_QUOTA="0"))

    def test_baseline(self):
        self.assertEqual(self.team["channel_routing"]["code"][:2], ["codex_rw", "agy_rw"])
        for member in "codex deepseek grok doubao claude".split():
            self.assertIs(self.members[member]["supports_ro_bash_probe"], True)
        for member in "agy_worker aws_quick gemini_pi codebuddy".split():
            self.assertIs(self.members[member]["supports_ro_bash_probe"], False)
        for member, profile, model, effort in (
            ("codex", "code_review", "gpt-5-pro", "medium"),
            ("claude", "debug", "gpt-5", "medium"),
            ("deepseek", "technical_plan", "deepseek-reasoner", "low"),
            ("deepseek", "doc_review", "deepseek-reasoner", "low"),
            ("aws_quick", "requirements", "quick-smart", "medium"),
            ("gemini_pi", "copy", "gemini-pro", "medium"),
            ("gemini_pi", "research", "gemini-pro", "low"),
            ("doubao", "development", "deepseek-v3", "medium"),
            ("chatgpt_web", "image_default", "gpt-5", "medium"),
            ("google_flow", "image_default", "imagen-4", "high"),
        ):
            entry = self.members[member]
            row = (entry.get("cli") or entry["web"])["task_profiles"][profile]
            self.assertEqual((row["model"], row["effort"]), (model, effort))

    def test_static_top_profiles_stop_at_high(self):
        for member, model in (
            ("codex", "gpt-5-pro"), ("claude", "gpt-5-pro"), ("deepseek", "deepseek-reasoner"),
            ("agy_worker", "gemini-2.5-ultra-high"), ("aws_quick", "quick-smart"),
        ):
            profiles = self.members[member]["cli"]["task_profiles"]
            for profile in ("architecture", "core_review", "decision", "breakthrough"):
                with self.subTest(member=member, profile=profile):
                    row = profiles[profile]
                    expected_effort = "low" if member == "deepseek" and profile != "breakthrough" else "high"
                    self.assertEqual((row["model"], row["effort"]), (model, expected_effort))

    def test_only_explicit_high_quality_extends_worker_ladders(self):
        expected = {
            "codex": ("gpt-5-pro", "max"),
            "claude": ("gpt-5-pro", "xhigh"),
            "agy_worker": ("gemini-2.5-ultra-xhigh", "xhigh"),
            "deepseek": ("deepseek-reasoner", "max"),
        }
        for member, (model, top) in expected.items():
            with self.subTest(member=member):
                base = self.members[member]["cli"]
                quota.set_member_mode(member, "high_quality", duration="1h", path=self.path)
                active = self.apply()[member]["cli"]
                extra = ["xhigh", top] if member == "codex" else [top]
                self.assertEqual(active["worker_effort_levels"], [*base["worker_effort_levels"], *extra])
                self.assertEqual(active["escalation_ladder"][-1], {"model": model, "effort": top})
                expected_effort = dict.fromkeys(("architecture", "core_review", "decision", "breakthrough"), top)
                if member == "codex":
                    expected_effort.update(dict.fromkeys(("technical_plan", "code_review", "debug", "cross_module"), "xhigh"))
                self.assertEqual({k: row["effort"] for k, row in active["task_profiles"].items()
                                  if row["effort"] in ("xhigh", "max")}, expected_effort)
                quota.set_member_mode(member, "cost_effective", path=self.path)
                self.assertEqual(self.apply()[member]["cli"], base)

    def test_agy_requires_separate_static_worker_limits(self):
        for key, value in (("allowed_models", "gemini-2.5-ultra-xhigh"), ("effort_levels", "xhigh"),
                           ("worker_effort_levels", None)):
            data = json.loads(config.TEAM_FILE.read_text())
            cfg = data["members"]["agy_worker"]["cli"]
            if value is None:
                del cfg[key]
            else:
                cfg[key].remove(value)
            self.path.write_text(json.dumps(data))
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "agy_worker"):
                config.load_team(self.path)

    def test_invalid_config(self):
        data = json.loads(config.TEAM_FILE.read_text())
        member = data["members"]["codex"]
        for target, key, value in (
            (member["cli"], "escalation_ladder", []),
            (member["cli"], "escalation_ladder", [{"model": "unknown", "effort": None}]),
            (member["cli"], "escalation_ladder", [{"model": "gpt-5", "effort": "bad"}]),
            (member["cli"], "escalation_ladder", [{"model": "gpt-5-pro", "effort": "xhigh"}]),
            (member["cli"], "escalation_ladder", [{"model": "gpt-5-pro", "effort": "max"}]),
            (member, "supports_ro_bash_probe", 1),
        ):
            old = target[key]
            target[key] = value
            self.path.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                config.load_team(self.path)
            target[key] = old

    def apply(self, now=None):
        return quota.apply_member_modes(self.team, path=self.path, quota_cache_path=self.cache, now=now)["members"]

    def test_cached_watermark(self):
        self.assertEqual(self.apply(), self.members)
        self.cache.write_text("{")
        self.assertEqual(self.apply(), self.members)
        for ratio, age in ((True, 0), (-1, 0), (0.25, 0), (0.1, 3600), (0.18, 0)):
            self.cache.write_text(json.dumps({"members": {
                "codex": {"remaining_ratio": ratio, "fetched_ts": time.time() - age},
            }}))
            routed = self.apply()
            if ratio != 0.18:
                self.assertEqual(routed, self.members)
        self.assertEqual(routed["codex"]["_auto_economy_reason"], "remaining_ratio=0.18<0.2")
        self.assertEqual(routed["codex"]["cli"]["task_profiles"]["debug"]["model"], "gpt-5")
        self.assertEqual(routed["chatgpt_web"]["web"]["default_model"], "gpt-5")
        with patch.object(quota, "_read_cached_quota_windows") as read:
            quota.apply_member_modes(self.team, path=self.path)
            read.assert_not_called()

    def test_reset_grace_and_critical_floor(self):
        now = datetime(2026, 12, 28, 8, tzinfo=timezone.utc)
        for label, remaining, hours, throttle in (
            ("周限额", .19, 15, False), ("weekly", .19, 72, True),
            ("weekly", .20, 72, False), ("weekly", .21, 72, False),
            ("周限额", .03, 10, True), ("MONTH", .05, 18, False),
            ("月限额", .19, 18.01, True), ("plan", .19, 15, False),
            ("5h", .18, 3, True), ("5h", .18, .5, False),
            ("5h", .05, 1, False), ("5h", .049, .5, True),
            ("周限额", .19, 0, True), ("周限额", .19, -1, True),
            ("weekly", .19, None, True), ("weekly", .19, "invalid", True),
        ):
            with self.subTest(label=label, remaining=remaining, hours=hours):
                reset = ((now + timedelta(hours=hours)).isoformat().replace("+00:00", "Z")
                         if isinstance(hours, (int, float)) else hours)
                self.cache.write_text(json.dumps({"members": {"codex": {
                    "fetched_ts": now.timestamp(), "remaining_ratio": remaining,
                    "window_label": label, "reset_at": reset,
                }}}))
                routed = self.apply(now)
                for member in ("codex", "chatgpt_web"):
                    self.assertEqual(routed[member].get("_active_member_mode"),
                                     "auto_economy" if throttle else None)

    def test_tightest_window_and_manual_low_quota(self):
        now = datetime.fromisoformat("2026-12-28T16:00:00+08:00")
        weekly = dict(id="gemini-weekly", label="Gemini", remaining_ratio=.19,
                      reset_at=(now + timedelta(hours=15)).isoformat())
        short = dict(id="gemini-5h", remaining_ratio=.15, reset_at=(now + timedelta(hours=3)).isoformat())
        entry = dict(fetched_ts=now.timestamp(), remaining_ratio=.19, window_label="周限额",
                     reset_at=weekly["reset_at"], windows=[None, {"remaining_ratio": False}, weekly, short])
        self.cache.write_text(json.dumps({"members": {"antigravity": entry}}))
        self.assertEqual(quota._read_cached_remaining_ratios(self.cache, now=now), {"antigravity": .15})
        worker = self.apply(now)["agy_worker"]
        self.assertEqual(worker["_active_member_mode"], "auto_economy")
        self.assertEqual(worker["_auto_economy_reason"], "remaining_ratio=0.15<0.2")
        short["remaining_ratio"] = .30
        self.cache.write_text(json.dumps({"members": {"antigravity": entry}}))
        self.assertEqual(self.apply(now)["agy_worker"], self.members["agy_worker"])
        quota.set_low_quota("antigravity", path=self.path, now=now, team=self.team)
        self.assertEqual(self.apply(now)["agy_worker"]["_auto_economy_reason"], "low_quota")

    def test_reset_grace_does_not_mask_another_low_window(self):
        now = datetime.fromisoformat("2026-12-28T16:00:00+08:00")
        for short_ratio, short_hours, weekly_ratio, weekly_hours in (
            (.15, .5, .19, 72),
            (.19, 3, .15, 10),
        ):
            with self.subTest(short_hours=short_hours, weekly_hours=weekly_hours):
                short = dict(id="gemini-5h", remaining_ratio=short_ratio,
                             reset_at=(now + timedelta(hours=short_hours)).isoformat())
                weekly = dict(id="gemini-weekly", remaining_ratio=weekly_ratio,
                              reset_at=(now + timedelta(hours=weekly_hours)).isoformat())
                entry = dict(fetched_ts=now.timestamp(), remaining_ratio=.15, windows=[short, weekly])
                self.cache.write_text(json.dumps({"members": {"antigravity": entry}}))
                self.assertEqual(quota._read_cached_remaining_ratios(self.cache, now=now), {"antigravity": .15})
                worker = self.apply(now)["agy_worker"]
                self.assertEqual(worker.get("_active_member_mode"), "auto_economy")
                self.assertEqual(worker["_auto_economy_reason"], "remaining_ratio=0.19<0.2")

    def test_doubao_profiles_and_modes(self):
        writer_model = "deepseek-v3"
        cli = self.members["doubao"]["cli"]
        self.assertEqual(cli["default_effort"], "medium")
        self.assertEqual(cli["model_by_task_kind"]["research"], writer_model)
        self.assertEqual(cli["effort_by_task_kind"], {
            **dict.fromkeys(("code", "planning", "doc_review", "second_opinion"), "high"),
            **dict.fromkeys(("script", "research", "writing", "novel_writing"), "medium"),
        })
        quota.set_low_quota("doubao", path=self.path, team=self.team)
        economy = self.apply()["doubao"]
        self.assertEqual(economy["_active_member_mode"], "auto_economy")
        for cfg in (cli, economy["cli"]):
            config._validate_model_capabilities("doubao", cfg)
            for names, model, effort in (
                ("copy extract classify organize screenshot", "Auto", "low"),
                ("script simple_fix document reconstruction design", "doubao-1.5-pro", "medium"),
                ("development research", writer_model, "medium"),
                ("code_review technical_plan debug architecture core_review decision breakthrough", writer_model, "high"),
                ("doc_review", "kimi-k2", "high"),
                ("cross_module", "glm-4-plus", "high"),
                ("requirements visual_acceptance", "qwen-max", "high"),
            ):
                for profile in names.split():
                    row = cfg["task_profiles"][profile]
                    self.assertEqual((row["model"], row["effort"]), (model, effort), profile)
        quota.clear_low_quota("doubao", path=self.path, team=self.team)
        quota.set_member_mode("doubao", "high_quality", duration="1h", path=self.path, team=self.team)
        high = self.apply()["doubao"]
        self.assertEqual(high["_active_member_mode"], "high_quality")
        config._validate_model_capabilities("doubao", high["cli"])
        for profile in quota.REVIEW_AND_CRITICAL_PROFILES:
            self.assertEqual(high["cli"]["task_profiles"][profile], cli["task_profiles"][profile])

    def test_low_quota_exemptions_and_override(self):
        for member in quota.MEMBER_MODE_PRESETS:
            quota.set_low_quota(member, path=self.path, team=self.team)
        routed = self.apply()
        self.assertEqual(routed["google_flow"], self.members["google_flow"])
        for member, modes in quota.MEMBER_MODE_PRESETS.items():
            expected_modes = {"cost_effective", "high_quality"}
            if member == "codex":
                expected_modes.add("gpt_5_pro")
            self.assertEqual(set(modes), expected_modes)
            if member == "google_flow":
                continue
            self.assertEqual(routed[member]["_active_member_mode"], "auto_economy")
            if "cli" in routed[member]:
                profiles = routed[member]["cli"]["task_profiles"]
                for key in quota.REVIEW_AND_CRITICAL_PROFILES:
                    self.assertEqual(profiles[key], self.members[member]["cli"]["task_profiles"][key])
                for key, override in quota._ECONOMY_PROFILES[member].items():
                    self.assertEqual((profiles[key]["model"], profiles[key]["effort"]),
                                     (override["model"], override["effort"]))
        for member, profile, model, effort in (
            ("codex", "technical_plan", "gpt-5", "low"),
            ("claude", "debug", "gpt-5", "low"),
            ("agy_worker", "cross_module", "gemini-2.5-flash-medium", "medium"),
            ("deepseek", "visual_acceptance", "deepseek-reasoner", "off"),
            ("aws_quick", "debug", "quick-balanced", "low"),
            ("gemini_pi", "simple_fix", "gemini-pro", "minimal"),
            ("chatgpt_web", "image_default", "gpt-5", "medium"),
        ):
            entry = routed[member]
            row = (entry.get("cli") or entry["web"])["task_profiles"][profile]
            self.assertEqual((row["model"], row["effort"]), (model, effort), member)
        quota.set_member_mode("codex", "high_quality", duration="1h", path=self.path)
        self.assertEqual(self.apply()["codex"]["_active_member_mode"], "auto_economy")
        quota.clear_low_quota("codex", path=self.path, team=self.team)
        self.assertEqual(self.apply()["codex"]["_active_member_mode"], "high_quality")

    def test_agy_worker_uses_antigravity_quota_sources(self):
        self.cache.write_text(json.dumps({"members": {
            "antigravity": {"remaining_ratio": 0.15, "fetched_ts": time.time()},
        }}))
        for reason in ("remaining_ratio=0.15<0.2", "low_quota"):
            with self.subTest(reason=reason):
                if reason == "low_quota":
                    self.cache.unlink()
                    quota.set_low_quota("antigravity", path=self.path, team=self.team)
                worker = self.apply()["agy_worker"]
                self.assertEqual(worker["_active_member_mode"], "auto_economy")
                self.assertEqual(worker["_auto_economy_reason"], reason)
                profiles = worker["cli"]["task_profiles"]
                self.assertEqual(profiles["cross_module"]["model"], "gemini-2.5-flash-medium")
                for key in ("architecture", "code_review"):
                    self.assertEqual(profiles[key], self.members["agy_worker"]["cli"]["task_profiles"][key])

    def test_read_only_channels_record_code_attempts_as_reviews(self):
        for member in dispatch.READ_ONLY_MEMBERS | {"doubao_ro", "grok_ro", "codebuddy_ro"}:
            with self.subTest(member=member):
                self.assertEqual(dispatch._attempt_role(member, task_kind="code"), "reviewer")

    def test_ladders(self):
        for member, profile, model, effort in (
            ("agy_worker", "development", "gemini-2.5-pro-medium", "medium"),
            ("codex", "development", "gpt-5-pro", "medium"),
            ("codex", "requirements", "gpt-5-pro", "high"),
            ("aws_quick", "research", "quick-smart", "medium"),
            ("gemini_pi", "extract", "gemini-pro", "low"),
            ("gemini_pi", "simple_fix", "gemini-pro", "medium"),
        ):
            options = dict(task_profile=profile, long_context=False, difficulty=None, risk=None,
                           same_hypothesis_failures=1, reasoning_insufficient=True)
            result = worker_route(self.members[member]["cli"], "research", None, options)
            self.assertEqual(result[:2], (model, effort))

    def test_dispatch_rework(self):
        events = []
        with patch.object(dispatch.budget, "ledger_snapshot", return_value={"acceptances": events}), \
                patch.object(dispatch, "enforce_dispatch_gates"):
            def prepare(member="codex_rw"):
                return dispatch.validate_cli_dispatch(
                    member, "test", task_kind="code", task_profile="development",
                    task_id="goal", _entry="antigravity",
                )[-1]

            def reject(aid, reason):
                events.append(dict(task_id="goal", member="codex", source_attempt_id=aid,
                                   outcome="failed", reason=reason))

            reject("env", "verification evidence must be a nonempty string")
            reject("spawn", " SPAWN_ERROR: missing executable")
            reject("timeout", "timeout>30")
            reject("explicit", "[ENV] BypassSandbox timeout")
            self.assertEqual(dispatch._rework_reject_count("goal", "codex"), 0)
            self.assertNotIn("rework_escalated", prepare())
            reject("a", "BypassSandbox timeout permission quota.py")
            self.assertEqual(dispatch._rework_reject_count("goal", "codex"), 1)
            reject("a", "漏掉分支")
            meta = prepare()
            self.assertTrue(meta["rework_escalated"])
            self.assertEqual(meta["rework_reject_count"], 1)
            self.assertEqual(meta["model"], "gpt-5-pro")
            self.assertNotIn("rework_escalated", prepare("codex_ro"))
            reject("b", "缺少边界处理")
            with self.assertRaisesRegex(dispatch.ReworkCircuitOpen, "2 次"):
                prepare()

    def test_pm_reject_category_controls_dispatch_model(self):
        patch_unpaused_team(self, headless=True)
        self.enterContext(patch.object(pm, "ROOT", self.root))
        self.enterContext(patch.object(dispatch, "enforce_dispatch_gates"))
        self.enterContext(patch.object(dispatch, "resolve_bin", return_value="/fake/codex"))
        (self.root / ".git").mkdir()
        parser = argparse.ArgumentParser()
        pm.configure(parser)

        def codex_result(command, **kwargs):
            Path(command[command.index("-o") + 1]).write_text("OK")
            return subprocess.CompletedProcess(command, 0, json.dumps({
                "type": "thread.started", "thread_id": "11111111-1111-4111-8111-111111111111",
            }), "")

        for task, reason, category in (
            ("probe", "P1 quota.py agy_worker 未映射 antigravity 官方探针键", None),
            ("flow", "cowork/quota.py:506 ... quota.check_available('google_flow')", "business"),
            ("prefix", "verification evidence must be a nonempty string", "business"),
            ("env", "工具启动失败", "env"),
        ):
            with self.subTest(task=task), patch.object(dispatch, "_run_command", side_effect=codex_result) as run:
                aid = budget.begin_dispatch(member="codex", task_kind="code", task_id=task,
                                            task_profile="development", model="gpt-5")
                budget.finish_dispatch(aid)
                args = ["reject", "--task-id", task, "--attempt-id", aid, "--reason", reason, "--reviewer", "deepseek"]
                if category:
                    args.extend(["--category", category])
                pm.run(parser.parse_args(args))
                event = budget.ledger_snapshot()["acceptances"][-1]
                self.assertEqual(event["category"], category or "business")
                if task in ("probe", "flow"):
                    legacy = dict(event)
                    del legacy["category"]
                    self.assertFalse(dispatch._is_env_reject_event(legacy))
                count = 0 if category == "env" else 1
                self.assertEqual(dispatch._rework_reject_count(task, "codex"), count)
                result = dispatch.dispatch_cli("codex_rw", "R2", task_kind="code", task_profile="development",
                                               task_id=task, cwd=str(self.root), reviewer="deepseek")
                self.assertEqual(result, "OK")
                self.assertIn("gpt-5-pro" if count else "gpt-5", run.call_args.args[0])

    def test_doubao_development_rework(self):
        patch_unpaused_team(self, headless=True)
        self.enterContext(patch.object(dispatch, "enforce_dispatch_gates"))
        options = dict(task_kind="code", task_profile="development", task_id="doubao-rework")
        writer_model = "deepseek-v3"
        first = dispatch.validate_cli_dispatch("doubao_rw", "R1", **options)[-1]
        self.assertEqual((first["model"], first["effective_effort"]), (writer_model, "medium"))
        aid = budget.begin_dispatch(member="doubao", model=writer_model, **options)
        budget.finish_dispatch(aid)
        budget.record_acceptance(member="doubao", outcome="failed", attempt_id=aid, category="business",
                                 reason="缺少边界处理", require_match=True, **options)
        second = dispatch.validate_cli_dispatch("doubao_rw", "R2", **options)[-1]
        self.assertEqual((second["model"], second["effective_effort"]), (writer_model, "high"))
        self.assertEqual(second["rework_reject_count"], 1)

    def test_codex_task_session_rebuilds_only_for_automatic_route_changes(self):
        patch_unpaused_team(self, headless=True)
        self.enterContext(patch.object(dispatch, "enforce_dispatch_gates"))
        self.enterContext(patch.object(dispatch, "resolve_bin", return_value="/fake/codex"))
        self.enterContext(patch.dict("os.environ", COWORK_PROVIDER_QUOTA_CACHE=str(self.cache)))
        (self.root / ".git").mkdir()
        (self.root / "other").mkdir()
        old_id = "11111111-1111-4111-8111-111111111111"
        new_id = "22222222-2222-4222-8222-222222222222"

        def codex_result(command, **kwargs):
            sid = old_id if run.call_count == 1 else new_id
            Path(command[command.index("-o") + 1]).write_text("OK")
            return subprocess.CompletedProcess(command, 0, json.dumps({
                "type": "thread.started", "thread_id": sid,
            }), "")

        for reason, r1_profile, r2_profile, old_route, new_route in (
            ("rework_escalated", "development", "development",
             ("gpt-5", "medium"), ("gpt-5-pro", "medium")),
            ("auto_economy", "cross_module", "cross_module",
             ("gpt-5", "medium"), ("gpt-5", "low")),
            ("manual", "development", "architecture", ("gpt-5", "medium"), None),
        ):
            with self.subTest(reason=reason), patch.object(dispatch, "_run_command", side_effect=codex_result) as run:
                options = dict(task_kind="code", task_id=f"goal-{reason}", cwd=str(self.root),
                               reviewer="deepseek", fresh_session=False)
                self.assertEqual(dispatch.dispatch_cli("codex_rw", "R1", task_profile=r1_profile, **options), "OK")
                record = sessions.get_task_session(options["task_id"], worker="codex_rw")
                self.assertEqual((record["session_id"], record["model"], record["effort"]), (old_id, *old_route))
                if reason == "rework_escalated":
                    dispatch.budget.record_acceptance(
                        member="codex", task_kind="code", task_id=options["task_id"], outcome="failed",
                        reason="缺少业务分支", reviewer="deepseek", require_match=True,
                    )
                    # The same project root does not make a different cwd eligible.
                    wrong_cwd = dict(options, cwd=str(self.root / "other"))
                    blocked = dispatch.dispatch_cli("codex_rw", "R2", task_profile=r2_profile, **wrong_cwd)
                    self.assertIn("cwd 不匹配", blocked)
                    self.assertEqual(run.call_count, 1)
                if new_route is None:
                    result = dispatch.dispatch_cli("codex_rw", "R2", task_profile=r2_profile, **options)
                    self.assertIn("会话绑定失败", result)
                    self.assertIn("model 不匹配", result)
                    self.assertEqual(run.call_count, 1)
                    continue
                if reason == "auto_economy":
                    self.cache.write_text(json.dumps({"members": {
                        "codex": {"remaining_ratio": 0.15, "fetched_ts": time.time()},
                    }}))
                    self.addCleanup(self.cache.unlink, missing_ok=True)
                with self.assertLogs(dispatch.logger, level="INFO") as logs:
                    result = dispatch.dispatch_cli("codex_rw", "R2", task_profile=r2_profile, **options)
                if reason == "auto_economy":
                    self.cache.unlink()
                self.assertEqual(result, "OK")
                self.assertEqual(run.call_count, 2)
                command = run.call_args.args[0]
                self.assertNotIn("resume", command)
                self.assertNotIn(old_id, command)
                self.assertIn(new_route[0], command)
                self.assertTrue(any(f"reason={reason}" in line for line in logs.output))
                record = sessions.get_task_session(options["task_id"], worker="codex_rw")
                self.assertEqual((record["session_id"], record["model"], record["effort"]), (new_id, *new_route))
                self.assertEqual(record["last_note"], reason)

    def test_deepseek_task_session_rebuilds_for_automatic_effort_change(self):
        patch_unpaused_team(self, headless=True)
        self.enterContext(patch.object(dispatch, "enforce_dispatch_gates"))
        self.enterContext(patch.object(dispatch, "resolve_bin", return_value="/fake/deepseek"))
        self.enterContext(patch.object(Path, "home", return_value=self.root))
        options = dict(task_kind="code", task_profile="technical_plan", task_id="deepseek-economy",
                       cwd=str(self.root), reviewer="codex", fresh_session=False)

        def deepseek_result(sid):
            return subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, [
                {"type": "session", "sessionId": sid},
                {"type": "final", "sessionId": sid, "reason": {"kind": "completed"}, "text": "OK"},
            ])), "")

        with patch.object(dispatch, "_run_command", side_effect=[
            deepseek_result("session-deepseek-old"), deepseek_result("session-deepseek-new"), deepseek_result("session-deepseek-new"),
        ]) as run:
            self.assertEqual(dispatch.dispatch_cli("deepseek_rw", "R1", **options), "OK")
            record = sessions.get_task_session(options["task_id"], worker="deepseek_rw")
            self.assertEqual((record["model"], record["effort"]), ("deepseek-reasoner", "low"))
            quota.set_low_quota("deepseek", path=quota.COOLDOWN_FILE, team=self.team)
            self.assertEqual(dispatch.dispatch_cli("deepseek_rw", "R2", **options), "OK")
            self.assertNotIn("--session-id", run.call_args.args[0])
            record = sessions.get_task_session(options["task_id"], worker="deepseek_rw")
            self.assertEqual((record["session_id"], record["model"], record["effort"], record["last_note"]),
                             ("session-deepseek-new", "deepseek-reasoner", "off", "auto_economy"))
            self.assertEqual(dispatch.dispatch_cli("deepseek_rw", "R3", **options), "OK")
            self.assertIn("session-deepseek-new", run.call_args.args[0])
            self.assertEqual(sessions.get_task_session(options["task_id"], worker="deepseek_rw")["last_note"], "resumed")

    def test_report(self):
        calls, decisions = [], []
        for i, (task, result) in enumerate((("x", "failed"), ("x", "passed"), ("y", "failed"), ("y", "failed"))):
            calls.append(dict(task_id=task, attempt_id=str(i), member="codex", task_profile="development",
                              model="gpt-5", effective_effort="medium", outcome="ok", uncached_input_tokens=10))
            calls.append(dict(task_id=task, attempt_id=f"r{i}", member="deepseek", role="reviewer",
                              model="deepseek-reasoner", effective_effort="low", outcome="ok", output_tokens=12, duration_ms=23))
            decisions.append(dict(source_attempt_id=str(i), outcome=result, reviewer="deepseek"))
        report = router.cost_efficiency_report(snapshot=dict(attempts=calls, acceptances=decisions))
        self.assertEqual(report["avg_rework_per_passed_task"], 1)
        self.assertEqual(report["avg_rework_rounds"], 1.5)
        self.assertEqual(report["overall_completion_rate"], 0.5)
        row = report["profile_quality_matrix"][0]
        self.assertEqual((row["author_attempts"], row["acceptance_rate"], row["avg_uncached_input_tokens"]),
                         (4, 0.25, 10))
        review = report["reviewer_activity_matrix"][0]
        self.assertEqual((review["reviews"], review["reject_rate"], review["avg_duration_ms"],
                          review["avg_output_tokens"]), (4, 0.75, 23, 12))
