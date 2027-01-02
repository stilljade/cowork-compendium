import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from cowork import cli, dispatch, quota, router
from cowork.adapters import get_adapter
from cowork.adapters.base import build_cli_command_pipeline, check_budget
from cowork.config import load_team


class HighQualityModeTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(temp) / "quota.json"
        self.enterContext(patch.dict(os.environ, {
            "COWORK_QUOTA_FILE": str(self.path),
            "COWORK_PROVIDER_QUOTA_CACHE": str(Path(temp) / "provider-quota.json"),
        }))
        self.team = load_team()

    def test_persistence_switch_and_expiry(self):
        now = datetime.now().astimezone()
        result = quota.set_member_mode("codex", "high_quality", duration="14d", now=now)
        active = quota.list_member_modes(now=now)["active"]["codex"]
        persisted = json.loads(self.path.read_text())["member_modes"]["codex"]
        self.assertEqual(persisted, active)
        self.assertEqual(active["mode"], "high_quality")
        self.assertEqual(active["fallback_mode"], "cost_effective")
        expires = now + timedelta(days=14)
        self.assertEqual(datetime.fromisoformat(result["reset_at"]), expires)
        self.assertEqual(quota.list_member_modes(now=expires)["active"], {})
        self.assertEqual(quota.apply_member_modes(self.team, now=expires), self.team)

        quota.set_member_mode("codex", "high_quality", duration="1d", now=expires)
        self.assertTrue(quota.set_member_mode("codex", "cost_effective", now=expires)["removed"])
        self.assertEqual(quota.list_member_modes(now=now)["active"], {})

    def test_retired_modes_are_rejected(self):
        self.assertEqual(quota.QUALITY_MODES, ("cost_effective", "high_quality", "gpt_5_pro"))
        self.assertEqual(quota.ACTIVE_QUALITY_MODES, ("high_quality", "gpt_5_pro"))
        for member in quota.MEMBER_MODE_PRESETS:
            for mode in ("max", "ultra"):
                with self.subTest(member=member, mode=mode), self.assertRaises(ValueError):
                    quota.set_member_mode(member, mode, duration="30d")
            if member != "codex":
                with self.subTest(member=member, mode="gpt_5_pro"), self.assertRaises(ValueError):
                    quota.set_member_mode(member, "gpt_5_pro", duration="30d")
        self.assertEqual(quota.list_member_modes()["active"], {})

    def test_gpt_5_pro_mode_fixed_model_and_dynamic_effort(self):
        quota.set_member_mode("codex", "gpt_5_pro", duration="30d")
        active_codex = quota.apply_member_modes(self.team)["members"]["codex"]
        self.assertEqual(active_codex["_active_member_mode"], "gpt_5_pro")
        for member, profile, effort in (
            ("codex_ro", "copy", "low"),
            ("codex_ro", "screenshot", "low"),
            ("codex_rw", "script", "medium"),
            ("codex_rw", "development", "medium"),
            ("codex_rw", "simple_fix", "high"),
            ("codex_ro", "doc_review", "high"),
            ("codex_rw", "technical_plan", "xhigh"),
            ("codex_ro", "code_review", "xhigh"),
            ("codex_rw", "debug", "xhigh"),
            ("codex_rw", "cross_module", "xhigh"),
            ("codex_rw", "architecture", "max"),
            ("codex_ro", "core_review", "max"),
        ):
            with self.subTest(profile=profile):
                command, meta = dispatch.build_cli_command(
                    member, "Verify gpt-5-pro routing", "codex", team=self.team, task_kind="code",
                    task_profile=profile,
                )
                model_flag = command.index("-m")
                effort_arg = f'model_reasoning_effort="{effort}"'
                self.assertEqual(command[model_flag:model_flag + 2], ["-m", "gpt-5-pro"])
                self.assertEqual(command[command.index(effort_arg) - 1], "-c")
                self.assertEqual(meta["model_id"], "gpt-5-pro")
                self.assertEqual(meta["effective_effort"], effort)
                self.assertEqual(meta["member_mode"], "gpt_5_pro")
                self.assertNotIn("effort_clamped", meta)
        _, clamped = dispatch.build_cli_command(
            "codex_rw", "Clamp gpt-5-pro", "codex", team=self.team, task_kind="code",
            task_profile="development", risk="max",
        )
        self.assertEqual(clamped["effective_effort"], "high")
        self.assertEqual(clamped["effort_clamped"], "max->high")
        _, xhigh_clamped = dispatch.build_cli_command(
            "codex_ro", "Clamp xhigh", "codex", team=self.team, task_kind="code",
            task_profile="code_review", risk="max",
        )
        self.assertEqual(xhigh_clamped["effective_effort"], "xhigh")
        self.assertEqual(xhigh_clamped["effort_clamped"], "max->xhigh")

    def test_dispatch_builds_exact_max_and_lightweight_flags(self):
        baseline_cli = self.team["members"]["codex"]["cli"]
        quota.set_member_mode("codex", "high_quality", duration="30d")
        active_codex = quota.apply_member_modes(self.team)["members"]["codex"]
        self.assertEqual(active_codex["_active_member_mode"], "high_quality")
        self.assertEqual(active_codex["cli"]["effort_by_task_kind"]["code"], "medium")
        self.assertEqual(active_codex["cli"]["worker_effort_levels"], ["low", "medium", "high", "xhigh", "max"])
        self.assertNotIn("max", baseline_cli["worker_effort_levels"])
        for member, profile, model, effort in (
            ("codex_rw", "development", "gpt-5-pro", "medium"),
            ("codex_ro", "code_review", "gpt-5-pro", "xhigh"),
            ("codex_rw", "architecture", "gpt-5-pro", "max"),
            ("codex_rw", "simple_fix", "gpt-5", "high"),
            ("codex_rw", "script", "gpt-5", "medium"),
            ("codex_ro", "copy", "gpt-5-mini", "low"),
        ):
            with self.subTest(profile=profile):
                command, meta = dispatch.build_cli_command(
                    member, "Verify max routing", "codex", team=self.team, task_kind="code",
                    task_profile=profile,
                )
                model_flag = command.index("-m")
                effort_arg = f'model_reasoning_effort="{effort}"'
                self.assertEqual(command[model_flag:model_flag + 2], ["-m", model])
                self.assertEqual(command[command.index(effort_arg) - 1], "-c")
                self.assertEqual(meta["model_id"], model)
                self.assertEqual(meta["effective_effort"], effort)
                self.assertEqual(meta["member_mode"], "high_quality")
                self.assertNotIn("effort_clamped", meta)

    def test_cli_status_and_route(self):
        quota.set_member_mode("codex", "high_quality", duration="30d")
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.quota_main(["status"]), 0)
        self.assertEqual(json.loads(out.getvalue())["member_modes"]["codex"]["mode"], "high_quality")
        self.assertEqual(cli.status()["members"]["codex"]["active_mode"]["mode"], "high_quality")
        with patch("cowork.router.quality_matrix", return_value=[]), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["route", "--member", "codex", "--task-kind", "code", "--json"]), 0)
        route = json.loads(out.getvalue())
        self.assertEqual((route["model"], route["effort"]), ("gpt-5-pro", "medium"))
        self.assertIsNone(route["clamped_from"])

        with patch("cowork.router.quality_matrix", return_value=[]):
            baseline = router.recommend_route(member="codex", task_kind="code", team=self.team)
        self.assertEqual((baseline["model"], baseline["effort"]), ("gpt-5", "medium"))

    def test_non_top_profiles_cannot_reach_top_with_risk_or_rework(self):
        for member, channel in (("codex", "codex_rw"), ("claude", "claude"), ("agy_worker", "agy_rw")):
            quota.set_member_mode(member, "high_quality", duration="30d")
            for profile in ("copy", "simple_fix", "development", "code_review", "debug"):
                is_codex_xhigh = member == "codex" and profile in quota.XHIGH_PROFILES
                for field, requested in (("risk", "max"), ("risk", "xhigh"), ("difficulty", "max")):
                    with self.subTest(member=member, profile=profile, field=field, requested=requested):
                        cmd, meta = dispatch.build_cli_command(
                            channel, "Clamp", channel, task_kind="code", task_profile=profile,
                            **{field: requested},
                        )
                        if is_codex_xhigh:
                            expected = "xhigh"
                            self.assertEqual(meta["effective_effort"], expected)
                            if requested == "max":
                                self.assertEqual(meta["effort_clamped"], "max->xhigh")
                            else:
                                self.assertNotIn("effort_clamped", meta)
                        else:
                            expected = "medium" if member == "agy_worker" and profile == "copy" else "high"
                            self.assertEqual(meta["effective_effort"], expected)
                            self.assertEqual(meta["effort_clamped"], f"{requested}->{expected}")
                        self.assertNotIn("gemini-2.5-ultra-xhigh", cmd)
                _, meta = dispatch.build_cli_command(
                    channel, "Rework", channel, task_kind="code", task_profile=profile,
                    same_hypothesis_failures=1, reasoning_insufficient=True,
                )
                if is_codex_xhigh:
                    self.assertEqual(meta["effective_effort"], "xhigh")
                else:
                    self.assertNotIn(meta["effective_effort"], ("max", "xhigh"))

    def test_claude_high_quality_only_changes_top_effort(self):
        base = quota._GPT_HIGH_QUALITY_PRESET
        claude = quota.MEMBER_MODE_PRESETS["claude"]["high_quality"]
        self.assertEqual(claude["worker_effort_levels"], ["low", "medium", "high", "xhigh"])
        self.assertEqual(claude["escalation_ladder"][:-1], base["escalation_ladder"][:-1])
        for key, row in base["task_profiles"].items():
            with self.subTest(profile=key):
                expected = dict(row, effort="xhigh") if key in quota.TOP_PROFILES else row
                self.assertEqual(claude["task_profiles"][key], expected)
        for effort in ("max", "xhigh"):
            with self.subTest(effort=effort), self.assertRaisesRegex(ValueError, "xhigh/max"):
                dispatch.build_cli_command("claude", "Reject", "claude", task_profile="decision", effort=effort)

    def test_claude_and_agy_top_flags_and_manual_overrides(self):
        for member, channel, model, top in (
            ("claude", "claude", "gpt-5-pro", "xhigh"),
            ("agy_worker", "agy_ro", "gemini-2.5-ultra-xhigh", "xhigh"),
        ):
            quota.set_member_mode(member, "high_quality", duration="1h")
            for profile in ("architecture", "core_review", "decision", "breakthrough"):
                with self.subTest(member=member, profile=profile):
                    cmd, meta = dispatch.build_cli_command(channel, "Top", channel, task_profile=profile)
                    self.assertEqual(cmd[cmd.index("--model") + 1], model)
                    self.assertEqual(meta["effective_effort"], top)
                    if member == "claude":
                        self.assertEqual(cmd[cmd.index("--effort") + 1], top)
                    else:
                        self.assertNotIn("--effort", cmd)
                    for manual in ({"model": model}, {"effort": "max"}, {"effort": "xhigh"}):
                        with self.assertRaises(ValueError):
                            dispatch.build_cli_command(channel, "Reject", channel, task_profile=profile, **manual)
        _, meta = dispatch.build_cli_command("claude", "Long", "claude", task_profile="decision", long_context=True)
        self.assertEqual((meta["model"], meta["effective_effort"]), ("gpt-5-pro[1M]", "xhigh"))

    def test_explicit_suffix_cannot_raise_effort(self):
        quota.set_member_mode("agy_worker", "high_quality", duration="1h")
        member = quota.apply_member_modes(self.team)["members"]["agy_worker"]
        cfg = member["cli"]
        spec = {
            "member_id": "agy_worker", "member_mode": "high_quality", "is_pm": True,
            "base_args": list(cfg["variants"]["agy_ro"]), "cli_cfg": cfg,
        }
        with self.assertRaisesRegex(ValueError, "xhigh/max"):
            build_cli_command_pipeline(
                get_adapter("agy"), "agy_ro", "Probe", "agy", spec=spec,
                model="gemini-2.5-ultra-xhigh", task_kind="code",
            )

    def test_unauthorized_max_and_xhigh_remain_blocked(self):
        with self.assertRaisesRegex(ValueError, "xhigh/max"):
            check_budget("max")
        with self.assertRaisesRegex(ValueError, "xhigh/max"):
            check_budget("xhigh")

        for kwargs in (
            {"effort": "max"},
            {"effort": "xhigh"},
            {"model": "gpt-5-pro"},
        ):
            with self.subTest(mode="default", kwargs=kwargs), self.assertRaises(ValueError):
                dispatch.build_cli_command(
                    "codex_rw", "Reject", "codex", team=self.team, task_kind="code",
                    task_profile="development", **kwargs,
                )

        quota.set_member_mode("codex", "high_quality", duration="30d")
        for kwargs in (
            {"effort": "max"},
            {"effort": "xhigh"},
            {"model": "gpt-5-pro"},
        ):
            with self.subTest(mode="high_quality", kwargs=kwargs), self.assertRaises(ValueError):
                dispatch.build_cli_command(
                    "codex_rw", "Reject", "codex", team=self.team, task_kind="code",
                    task_profile="development", **kwargs,
                )

        active_codex = quota.apply_member_modes(self.team)["members"]["codex"]
        adapter = get_adapter("codex")
        for label, bad_spec in (
            ("non_codex", {
                "member_id": "agy_worker",
                "member_mode": "high_quality",
                "base_args": list(active_codex["cli"]["variants"]["codex_rw"]),
                "cli_cfg": active_codex["cli"],
            }),
            ("missing_mode", {
                "member_id": "codex",
                "base_args": list(active_codex["cli"]["variants"]["codex_rw"]),
                "cli_cfg": active_codex["cli"],
            }),
            ("ultra_mode_with_max_preset", {
                "member_id": "codex",
                "member_mode": "ultra",
                "base_args": list(active_codex["cli"]["variants"]["codex_rw"]),
                "cli_cfg": active_codex["cli"],
            }),
        ):
            with self.subTest(label=label):
                command, meta = build_cli_command_pipeline(
                    adapter, "codex_rw", "Clamp forged", "codex",
                    spec=bad_spec, task_kind="code", task_profile="architecture",
                )
                self.assertEqual(meta["effective_effort"], "high")
                self.assertEqual(meta["effort_clamped"], "max->high")
                self.assertNotIn('model_reasoning_effort="max"', command)

    @patch("cowork.router.quality_matrix", return_value=[])
    def test_route_rejects_explicit_top_and_limits_ladder(self, _history):
        quota.set_member_mode("codex", "high_quality", duration="30d")
        for effort in ("xhigh", "max"):
            with self.assertRaisesRegex(ValueError, "xhigh/max"):
                router.recommend_route(member="codex", task_kind="code", explicit_effort=effort)
        route = router.recommend_route(member="codex", task_kind="code")
        self.assertEqual(route["ladder"], ["low", "medium", "high"])

    @patch("cowork.router.quality_matrix", return_value=[])
    def test_task_kind_cannot_authorize_top_effort(self, _history):
        quota.set_member_mode("codex", "high_quality", duration="1h")
        team = quota.apply_member_modes(self.team)
        cli_cfg = team["members"]["codex"]["cli"]
        cli_cfg["default_effort"] = "max"
        cli_cfg["effort_by_task_kind"].pop("code")
        self.assertEqual(router.recommend_route(team, "codex", "code")["effort"], "high")
        cli_cfg["effort_by_task_kind"]["code"] = "max"
        self.assertEqual(router.recommend_route(team, "codex", "code")["effort"], "high")
        cli_cfg["model_by_task_kind"]["code"] = "gpt-5"
        self.assertEqual(router.recommend_route(team, "codex", "code")["effort"], "high")

    def test_bulk_clear_preserves_pm_mode(self):
        quota.set_member_mode("codex", "direct_author", duration="30d")
        quota.set_member_mode("codex", "high_quality", duration="30d")
        active = quota.list_member_modes()["active"]
        self.assertEqual(active["codex"]["modes"]["quality"]["mode"], "high_quality")
        cleared = quota.set_member_mode("all", "cost_effective")
        self.assertEqual(cleared["cleared_members"], ["codex"])
        active = quota.list_member_modes()["active"]
        self.assertEqual(list(active), ["codex"])
        self.assertEqual(active["codex"]["mode"], "direct_author")
