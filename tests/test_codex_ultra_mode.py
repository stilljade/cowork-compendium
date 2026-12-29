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
from cowork.config import load_team
from cowork.taxonomy import effort_rank, get_model_capability


class CodexUltraModeTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(temp) / "quota.json"
        self.enterContext(patch.dict(os.environ, {
            "COWORK_QUOTA_FILE": str(self.path),
            "COWORK_PROVIDER_QUOTA_CACHE": str(Path(temp) / "provider-quota.json"),
        }))
        self.team = load_team()

    def test_persistence_and_expiry(self):
        now = datetime.now().astimezone()
        result = quota.set_member_mode("codex", "ultra", duration="30d", now=now)
        active = quota.list_member_modes(now=now)["active"]["codex"]
        persisted = json.loads(self.path.read_text())["member_modes"]["codex"]
        self.assertEqual(persisted, active)
        self.assertEqual(active["mode"], "ultra")
        self.assertEqual(active["fallback_mode"], "cost_effective")
        expires = now + timedelta(days=30)
        self.assertEqual(datetime.fromisoformat(result["reset_at"]), expires)
        self.assertEqual(quota.list_member_modes(now=expires)["active"], {})
        self.assertEqual(quota.apply_member_modes(self.team, now=expires), self.team)

    def test_dispatch_builds_exact_ultra_flags(self):
        baseline_cli = self.team["members"]["codex"]["cli"]
        quota.set_member_mode("codex", "ultra", duration="30d")
        active_codex = quota.apply_member_modes(self.team)["members"]["codex"]
        self.assertEqual(active_codex["_active_member_mode"], "ultra")
        self.assertEqual(active_codex["cli"]["effort_by_task_kind"]["code"], "ultra")
        self.assertNotIn("ultra", baseline_cli["worker_effort_levels"])
        for member, profile, model, effort in (
            ("codex_rw", "development", "gpt-5-pro", "ultra"),
            ("codex_ro", "code_review", "gpt-5-pro", "ultra"),
            ("codex_rw", "architecture", "gpt-5-pro", "ultra"),
            ("codex_rw", "simple_fix", "gpt-5-pro", "high"),
            ("codex_rw", "script", "gpt-5", "medium"),
            ("codex_ro", "copy", "gpt-5-mini", "low"),
        ):
            with self.subTest(profile=profile):
                command, meta = dispatch.build_cli_command(
                    member, "Verify the routing", "codex", team=self.team, task_kind="code",
                    task_profile=profile,
                )
                model_flag = command.index("-m")
                effort_arg = f'model_reasoning_effort="{effort}"'
                self.assertEqual(command[model_flag:model_flag + 2], ["-m", model])
                self.assertEqual(command[command.index(effort_arg) - 1], "-c")
                self.assertEqual(meta["model_id"], model)
                self.assertEqual(meta["effective_effort"], effort)
                self.assertEqual(meta["member_mode"], "ultra")
                self.assertNotIn("effort_clamped", meta)

    def test_ultra_is_codex_and_gpt5_pro_only(self):
        with self.assertRaisesRegex(ValueError, "agy_worker.*ultra"):
            quota.set_member_mode("agy_worker", "ultra", duration="30d")
        self.assertEqual(quota.list_member_modes()["active"], {})
        self.assertGreater(effort_rank("ultra"), effort_rank("max"))
        self.assertIn("ultra", get_model_capability("gpt-5-pro[1M]").supported_effort_levels)
        self.assertNotIn("ultra", get_model_capability("gpt-5-mini").supported_effort_levels)

    def test_replaces_high_quality_and_restores_baseline(self):
        quota.set_member_mode("codex", "high_quality", duration="30d")
        high_quality = quota.apply_member_modes(self.team)
        self.assertEqual(high_quality["members"]["codex"]["cli"]["task_profiles"]["development"]["effort"], "medium")
        quota.set_member_mode("codex", "ultra", duration="30d")
        quota.set_member_mode("codex", "high_quality", duration="30d")
        self.assertEqual(quota.apply_member_modes(self.team), high_quality)

        for clear in (
            lambda: quota.set_member_mode("codex", "cost_effective"),
            lambda: quota.clear_member_mode("codex"),
            lambda: quota.set_member_mode("all", "cost_effective"),
        ):
            quota.set_member_mode("codex", "ultra", duration="30d")
            self.assertTrue(clear()["removed"])
            self.assertFalse(clear()["removed"])
            self.assertEqual(quota.list_member_modes()["active"], {})
            self.assertEqual(quota.apply_member_modes(self.team), self.team)

    def test_bulk_clear_preserves_pm_mode(self):
        quota.set_member_mode("codex", "direct_author", duration="30d")
        quota.set_member_mode("codex", "ultra", duration="30d")
        quota.set_member_mode("agy_worker", "high_quality", duration="30d")
        active = quota.list_member_modes()["active"]
        self.assertEqual(active["codex"]["modes"]["quality"]["mode"], "ultra")
        cleared = quota.set_member_mode("all", "cost_effective")
        self.assertCountEqual(cleared["cleared_members"], ["codex", "agy_worker"])
        active = quota.list_member_modes()["active"]
        self.assertEqual(list(active), ["codex"])
        self.assertEqual(active["codex"]["mode"], "direct_author")

    def test_cli_status_and_route(self):
        quota.set_member_mode("codex", "ultra", duration="30d")
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.quota_main(["status"]), 0)
        self.assertEqual(json.loads(out.getvalue())["member_modes"]["codex"]["mode"], "ultra")
        self.assertEqual(cli.status()["members"]["codex"]["active_mode"]["mode"], "ultra")
        with patch("cowork.router.quality_matrix", return_value=[]), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["route", "--member", "codex", "--task-kind", "code", "--json"]), 0)
        route = json.loads(out.getvalue())
        self.assertEqual((route["model"], route["effort"]), ("gpt-5-pro", "ultra"))
        self.assertIsNone(route["clamped_from"])

    def test_ultra_dispatch_clamps_filtered_levels(self):
        quota.set_member_mode("codex", "ultra", duration="30d")
        for field, requested in (("difficulty", "max"), ("risk", "xhigh")):
            with self.subTest(field=field):
                command, meta = dispatch.build_cli_command(
                    "codex_rw", "Fix", "codex", task_kind="code",
                    task_profile="simple_fix", **{field: requested},
                )
                self.assertIn('model_reasoning_effort="high"', command)
                self.assertEqual(meta["effective_effort"], "high")
                self.assertEqual(meta["effort_clamped"], f"{requested}->high")

    @patch("cowork.router.quality_matrix", return_value=[])
    def test_ultra_cli_clamps_filtered_levels(self, _history):
        quota.set_member_mode("codex", "ultra", duration="30d")
        for requested in ("xhigh", "max"):
            with self.subTest(requested=requested), redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main([
                    "route", "--member", "codex", "--task-kind", "code",
                    "--effort", requested, "--json",
                ]), 0)
                route = json.loads(out.getvalue())
                self.assertEqual(route["model"], "gpt-5-pro")
                self.assertEqual((route["effort"], route["clamped_from"]), ("high", requested))

    @patch("cowork.router.quality_matrix", return_value=[])
    def test_default_route_applies_ultra_without_overriding_explicit_team(self, _history):
        quota.set_member_mode("codex", "ultra", duration="30d")
        route = router.recommend_route(member="codex", task_kind="code")
        self.assertEqual((route["model"], route["effort"]), ("gpt-5-pro", "ultra"))
        self.assertIsNone(route["clamped_from"])
        baseline = router.recommend_route(member="codex", task_kind="code", team=self.team)
        self.assertEqual((baseline["model"], baseline["effort"]), ("gpt-5", "medium"))
