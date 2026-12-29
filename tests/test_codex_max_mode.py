import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from cowork import cli, dispatch, quota, router
from cowork.adapters import get_adapter
from cowork.adapters.base import build_cli_command_pipeline, check_budget
from cowork.config import load_team


class CodexMaxModeTests(unittest.TestCase):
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
        quota.set_member_mode("codex", "ultra", duration="30d", now=now)
        result = quota.set_member_mode("codex", "max", duration="14d", now=now)
        active = quota.list_member_modes(now=now)["active"]["codex"]
        persisted = json.loads(self.path.read_text())["member_modes"]["codex"]
        self.assertEqual(persisted, active)
        self.assertEqual(active["mode"], "max")
        self.assertEqual(active["fallback_mode"], "cost_effective")
        expires = now + timedelta(days=14)
        self.assertEqual(datetime.fromisoformat(result["reset_at"]), expires)
        self.assertEqual(quota.list_member_modes(now=expires)["active"], {})
        self.assertEqual(quota.apply_member_modes(self.team, now=expires), self.team)

        # Switching back to ultra and cost_effective works cleanly
        quota.set_member_mode("codex", "ultra", duration="30d", now=now)
        self.assertEqual(quota.list_member_modes(now=now)["active"]["codex"]["mode"], "ultra")
        self.assertTrue(quota.set_member_mode("codex", "cost_effective", now=now)["removed"])
        self.assertEqual(quota.list_member_modes(now=now)["active"], {})

    def test_max_is_codex_only(self):
        with self.assertRaisesRegex(ValueError, "agy_worker.*max"):
            quota.set_member_mode("agy_worker", "max", duration="30d")
        self.assertEqual(quota.list_member_modes()["active"], {})

    def test_dispatch_builds_exact_max_and_lightweight_flags(self):
        baseline_cli = self.team["members"]["codex"]["cli"]
        quota.set_member_mode("codex", "max", duration="30d")
        active_codex = quota.apply_member_modes(self.team)["members"]["codex"]
        self.assertEqual(active_codex["_active_member_mode"], "max")
        self.assertEqual(active_codex["cli"]["effort_by_task_kind"]["code"], "max")
        self.assertEqual(active_codex["cli"]["worker_effort_levels"], ["low", "medium", "high", "max"])
        self.assertNotIn("max", baseline_cli["worker_effort_levels"])
        for member, profile, model, effort in (
            ("codex_rw", "development", "gpt-5-pro", "max"),
            ("codex_ro", "code_review", "gpt-5-pro", "max"),
            ("codex_rw", "architecture", "gpt-5-pro", "max"),
            ("codex_rw", "simple_fix", "gpt-5-pro", "high"),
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
                self.assertEqual(meta["member_mode"], "max")
                self.assertNotIn("effort_clamped", meta)

    def test_cli_status_and_route(self):
        quota.set_member_mode("codex", "max", duration="30d")
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.quota_main(["status"]), 0)
        self.assertEqual(json.loads(out.getvalue())["member_modes"]["codex"]["mode"], "max")
        self.assertEqual(cli.status()["members"]["codex"]["active_mode"]["mode"], "max")
        with patch("cowork.router.quality_matrix", return_value=[]), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["route", "--member", "codex", "--task-kind", "code", "--json"]), 0)
        route = json.loads(out.getvalue())
        self.assertEqual((route["model"], route["effort"]), ("gpt-5-pro", "max"))
        self.assertIsNone(route["clamped_from"])

        with patch("cowork.router.quality_matrix", return_value=[]):
            baseline = router.recommend_route(member="codex", task_kind="code", team=self.team)
        self.assertEqual((baseline["model"], baseline["effort"]), ("gpt-5", "medium"))

    def test_max_clamps_risk_and_difficulty_on_lightweight_tasks(self):
        quota.set_member_mode("codex", "max", duration="30d")
        for member, profile, model, expected_effort, field, requested in (
            ("codex_rw", "simple_fix", "gpt-5-pro", "high", "difficulty", "max"),
            ("codex_rw", "simple_fix", "gpt-5-pro", "high", "risk", "max"),
            ("codex_rw", "simple_fix", "gpt-5-pro", "high", "risk", "xhigh"),
            ("codex_rw", "script", "gpt-5", "high", "difficulty", "max"),
            ("codex_rw", "script", "gpt-5", "high", "risk", "max"),
            ("codex_ro", "copy", "gpt-5-mini", "low", "difficulty", "max"),
        ):
            with self.subTest(profile=profile, field=field, requested=requested):
                command, meta = dispatch.build_cli_command(
                    member, "Keep lightweight", "codex", team=self.team, task_kind="code",
                    task_profile=profile, **{field: requested},
                )
                self.assertEqual(meta["model_id"], model)
                self.assertNotEqual(meta["effective_effort"], "max")
                if profile == "copy":
                    # The public lightweight model's supported levels cap below max; verify it never becomes max
                    self.assertNotIn('model_reasoning_effort="max"', command)
                else:
                    self.assertIn(f'model_reasoning_effort="{expected_effort}"', command)
                    self.assertEqual(meta["effective_effort"], expected_effort)
                    self.assertEqual(meta["effort_clamped"], f"{requested}->{expected_effort}")

    def test_unauthorized_max_and_xhigh_remain_blocked(self):
        with self.assertRaisesRegex(ValueError, "xhigh/max"):
            check_budget("max")
        with self.assertRaisesRegex(ValueError, "xhigh/max"):
            check_budget("xhigh")

        # Default (non-max) mode rejects manual max / xhigh / model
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

        # Even when codex max mode is active, manual effort/model overrides remain blocked
        quota.set_member_mode("codex", "max", duration="30d")
        for kwargs in (
            {"effort": "max"},
            {"effort": "xhigh"},
            {"model": "gpt-5-pro"},
        ):
            with self.subTest(mode="max", kwargs=kwargs), self.assertRaises(ValueError):
                dispatch.build_cli_command(
                    "codex_rw", "Reject", "codex", team=self.team, task_kind="code",
                    task_profile="development", **kwargs,
                )

        # Non-codex or default-mode spec cannot bypass check_budget even if preset says max
        active_codex = quota.apply_member_modes(self.team)["members"]["codex"]
        adapter = get_adapter("codex")
        for label, bad_spec in (
            ("non_codex", {
                "member_id": "agy_worker",
                "member_mode": "max",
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
                    spec=bad_spec, task_kind="code", task_profile="development",
                )
                self.assertEqual(meta["effective_effort"], "high")
                self.assertEqual(meta["effort_clamped"], "max->high")
                self.assertNotIn('model_reasoning_effort="max"', command)

    @patch("cowork.router.quality_matrix", return_value=[])
    def test_max_cli_route_clamps_xhigh_and_allows_max_preset(self, _history):
        quota.set_member_mode("codex", "max", duration="30d")
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main([
                "route", "--member", "codex", "--task-kind", "code",
                "--effort", "xhigh", "--json",
            ]), 0)
        route = json.loads(out.getvalue())
        self.assertEqual(route["model"], "gpt-5-pro")
        self.assertEqual((route["effort"], route["clamped_from"]), ("high", "xhigh"))

    def test_bulk_clear_preserves_pm_mode(self):
        quota.set_member_mode("codex", "direct_author", duration="30d")
        quota.set_member_mode("codex", "max", duration="30d")
        active = quota.list_member_modes()["active"]
        self.assertEqual(active["codex"]["modes"]["quality"]["mode"], "max")
        cleared = quota.set_member_mode("all", "cost_effective")
        self.assertEqual(cleared["cleared_members"], ["codex"])
        active = quota.list_member_modes()["active"]
        self.assertEqual(list(active), ["codex"])
        self.assertEqual(active["codex"]["mode"], "direct_author")
