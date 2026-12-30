import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cowork import dispatch, quota
from cowork.config import load_team
from cowork.taxonomy import effort_rank, get_model_capability


class RetiredModeTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(temp) / "quota.json"
        self.enterContext(patch.dict(os.environ, {
            "COWORK_QUOTA_FILE": str(self.path),
            "COWORK_PROVIDER_QUOTA_CACHE": str(Path(temp) / "provider-quota.json"),
        }))
        self.team = load_team()

    def test_flat_and_nested_legacy_records_fall_back(self):
        for mode in ("max", "ultra"):
            for nested in (False, True):
                with self.subTest(mode=mode, nested=nested):
                    slot = {"mode": mode, "reset_at": "2099-01-01T00:00:00+08:00"}
                    record = {"modes": {"quality": slot}} if nested else slot
                    self.path.write_text(json.dumps({"member_modes": {"codex": record}}))
                    self.assertEqual(quota.list_member_modes(prune=False)["active"], {})
                    self.assertEqual(quota.apply_member_modes(self.team), self.team)
                    _, meta = dispatch.build_cli_command("codex_ro", "Probe", "codex", task_profile="decision")
                    self.assertEqual(meta["effective_effort"], "high")
                    self.assertNotIn("member_mode", meta)

    def test_pruning_preserves_pm_slot(self):
        quota.set_member_mode("codex", "direct_author", duration="1h")
        quota.set_member_mode("codex", "high_quality", duration="1h")
        data = json.loads(self.path.read_text())
        record = data["member_modes"]["codex"]
        record["mode"] = record["modes"]["quality"]["mode"] = "ultra"
        self.path.write_text(json.dumps(data))
        self.assertEqual(quota.list_member_modes(prune=True)["active"]["codex"]["mode"], "direct_author")
        self.assertEqual(quota.apply_member_modes(self.team), self.team)
        self.assertTrue(quota.is_pm_direct_author_active("codex"))

    def test_removed_effort_is_invalid(self):
        with self.assertRaises(ValueError):
            effort_rank("ultra")
        for model in ("gpt-5-pro", "gpt-5-pro[1M]"):
            self.assertNotIn("ultra", get_model_capability(model).supported_effort_levels)
        with self.assertRaises(ValueError):
            dispatch.build_cli_command("codex_ro", "Reject", "codex", task_profile="decision", risk="ultra")

    def test_clearing_is_idempotent(self):
        for clear in (
            lambda: quota.set_member_mode("codex", "cost_effective"),
            lambda: quota.clear_member_mode("codex"),
            lambda: quota.set_member_mode("all", "cost_effective"),
        ):
            quota.set_member_mode("codex", "high_quality", duration="30d")
            self.assertTrue(clear()["removed"])
            self.assertFalse(clear()["removed"])
            self.assertEqual(quota.list_member_modes()["active"], {})
            self.assertEqual(quota.apply_member_modes(self.team), self.team)
