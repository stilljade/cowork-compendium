"""Regression tests for ChatGPT Web's shared Codex quota."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from cowork import cli, config, dashboard, gate, quota
from tools import sync_code_first_skill


class SharedQuotaSourceTests(unittest.TestCase):
    def setUp(self):
        self.team = config.load_team()
        self.now = datetime.fromisoformat("2026-12-10T10:00:00+08:00")
        self.reset = (self.now + timedelta(hours=1)).isoformat()
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "quota.json"
        self.enterContext(patch.dict("os.environ", {"COWORK_QUOTA_FILE": str(self.path)}))
        self.enterContext(patch.object(quota, "_now", side_effect=lambda value: value or self.now))

    def _cooldown(self, member="codex", reason="window exhausted"):
        quota.set_cooldown(member, self.reset, reason, team=self.team, path=self.path, now=self.now)

    def _assert_state(self, state, *, parent_state=None):
        availability = quota.member_availability(self.team, path=self.path, now=self.now)
        entry = availability["chatgpt_web"]
        self.assertEqual(entry["state"], state)
        self.assertEqual(entry["available"], state != "cooldown")
        self.assertEqual(entry["quota_source"], "codex")
        self.assertEqual(availability["codex"]["state"], parent_state or state)
        self.assertNotIn("quota_source", availability["codex"])
        live = quota.live_routing(self.team, path=self.path, now=self.now)["image"]
        self.assertEqual(live["available"], ["chatgpt_web", "google_flow"] if state == "available" else ["google_flow"])
        self.assertEqual(live["low_quota"], ["chatgpt_web"] if state == "low_quota" else [])
        self.assertEqual(live["unavailable"], ["chatgpt_web"] if state == "cooldown" else [])
        with patch.object(cli, "load_team", return_value=self.team):
            status = cli.status()
        self.assertEqual(status["members"]["chatgpt_web"], dict(entry, health_circuit=quota.health_circuit("chatgpt_web")))
        self.assertEqual(status["live_routing"]["image"], live)
        self.assertEqual("chatgpt_web" in status["low_quota_members"], state == "low_quota")
        gate_args = {"team": self.team, "quota_path": self.path, "now": self.now}
        if state == "cooldown":
            with self.assertRaisesRegex(ValueError, f"共享额度源 Codex（codex）额度冷却中：window exhausted.*{self.reset.replace('+', '[+]')}"):
                quota.check_available("chatgpt_web", team=self.team, path=self.path, now=self.now)
            skipped = gate.check_skip_member("chatgpt_web", **gate_args)
            self.assertEqual(skipped["state"], "cooldown")
            self.assertEqual(skipped["available_at"], self.reset)
            self.assertEqual(skipped["reason"], entry["reason"])
        else:
            quota.check_available("chatgpt_web", team=self.team, path=self.path, now=self.now)
            with self.assertRaisesRegex(ValueError, "禁止跳过调度"):
                gate.check_skip_member("chatgpt_web", **gate_args)
        return entry

    def test_config_resolves_source_and_preserves_routing(self):
        self.assertEqual(config.resolve_quota_source("chatgpt_web"), "codex")
        self.assertIsNone(config.resolve_quota_source("agy_worker", self.team))
        self.assertEqual(self.team["channel_routing"]["image"], ["chatgpt_web", "google_flow"])

    def test_config_rejects_invalid_sources_and_cycles(self):
        path = self.path.with_name("team.json")
        for source in (None, 1, "", " ", "missing", "codex_ro", "chatgpt_web"):
            with self.subTest(source=source):
                self.team["members"]["chatgpt_web"]["quota_source"] = source
                path.write_text(json.dumps(self.team), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "quota_source"):
                    config.load_team(path)
        self.team["members"]["chatgpt_web"]["quota_source"] = "codex"
        self.team["members"]["codex"]["quota_source"] = "chatgpt_web"
        path.write_text(json.dumps(self.team), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "quota_source.*cycle"):
            config.load_team(path)

    def test_parent_available(self):
        self._assert_state("available")

    def test_parent_low_quota(self):
        quota.set_low_quota("codex", "window tight", reset_at=self.reset, team=self.team, path=self.path, now=self.now)
        entry = self._assert_state("low_quota")
        self.assertEqual(entry["source"], "shared")
        self.assertEqual(entry["available_at"], self.reset)
        self.assertEqual(quota.effective_low_quota(self.team, path=self.path, now=self.now)["chatgpt_web"], {
            "source": "shared", "quota_source": "codex", "reset_at": self.reset,
            "recorded_at": self.now.isoformat(), "reason": "共享额度源 Codex（codex）额度偏紧：window tight",
        })

    def test_parent_cooldown_even_if_parent_also_paused(self):
        self._cooldown()
        self.assertEqual(self._assert_state("cooldown")["source"], "shared_cooldown")
        self.team["members"]["codex"]["paused"] = True
        self._assert_state("cooldown", parent_state="paused")
        later = self.now + timedelta(hours=2)
        quota.check_available("chatgpt_web", team=self.team, path=self.path, now=later)

    def test_parent_pause_alone_does_not_propagate(self):
        self.team["members"]["codex"]["paused"] = True
        self._assert_state("available", parent_state="paused")

    def test_own_quota_state_has_priority(self):
        self._cooldown()
        self._cooldown("chatgpt_web", "own cooldown")
        entry = quota.member_availability(self.team, path=self.path, now=self.now)["chatgpt_web"]
        self.assertEqual((entry["source"], entry["reason"]), ("dynamic", "own cooldown"))
        with self.assertRaisesRegex(ValueError, "own cooldown"):
            quota.check_available("chatgpt_web", team=self.team, path=self.path, now=self.now)
        self.team["members"]["chatgpt_web"].update(paused=True, paused_reason="own pause")
        with self.assertRaisesRegex(ValueError, "own pause"):
            quota.check_available("chatgpt_web", team=self.team, path=self.path, now=self.now)

    def test_dashboard_inherits_official_window_and_shared_cooldown(self):
        official = {"codex": {"remaining_ratio": 0.37, "window_label": "5h", "reset_at": self.reset},
                    "antigravity": {"remaining_ratio": 0.42}}
        with patch.object(dashboard.provider_quota, "get_cached_quotas", return_value=official), \
             patch.object(dashboard.budget, "ledger_snapshot", return_value=[]), \
             patch.object(dashboard.monitor, "list_runs", return_value=[]), \
             patch.object(dashboard.pm, "board", return_value={}), \
             patch.object(dashboard, "_live_tail", return_value=[]):
            rows = {row["id"]: row for row in dashboard.build_overview_payload()["members"]}
            self.assertEqual(rows["chatgpt_web"]["quota"], rows["codex"]["quota"])
            self.assertEqual(rows["chatgpt_web"]["quota"]["remaining_ratio"], 0.37)
            self.assertEqual(rows["agy_worker"]["quota"]["remaining_ratio"], 0.42)
            official["chatgpt_web"] = {"remaining_ratio": 0.62}
            rows = {row["id"]: row for row in dashboard.build_overview_payload()["members"]}
            self.assertEqual(rows["chatgpt_web"]["quota"]["remaining_ratio"], 0.62)
            self._cooldown()
            rows = {row["id"]: row for row in dashboard.build_overview_payload()["members"]}
        web = rows["chatgpt_web"]
        self.assertEqual(web["availability"]["source"], "shared_cooldown")
        self.assertEqual(web["quota"]["state"], "cooldown")
        for key in ("reset_at", "recorded_at", "reason"):
            self.assertEqual(web["quota"][f"cooldown_{key}"], web["cooldown"][key])
        self.assertEqual(web["cooldown"]["reset_at"], self.reset)
        self.assertEqual(web["cooldown"]["recorded_at"], self.now.isoformat())
        self.assertEqual(web["cooldown"]["reason"], "共享额度源 Codex（codex）额度冷却中：window exhausted")

    def test_generated_skill_documents_shared_quota(self):
        import copy

        skill = sync_code_first_skill.DEFAULT_SKILL_PATH.read_text(encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(sync_code_first_skill.main(["--check"]), 0)
        mutated = copy.deepcopy(self.team)
        mutated["members"]["chatgpt_web"]["quota_source"] = "claude"
        ok, detail = sync_code_first_skill.check_skill_sync(skill, mutated)
        self.assertFalse(ok)
        self.assertTrue(detail)
