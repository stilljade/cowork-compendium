import json
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import cli, dispatch, mcp_server, quota, reviews
from tests._helpers import patch_unpaused_team


class QuotaCooldownTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "quota.json"
        self.now = datetime.fromisoformat("2026-12-10T10:00:00+08:00")

    def tearDown(self):
        self.temp.cleanup()

    def test_time_formats_expired_and_member_aliases(self):
        self.assertEqual(quota.parse_reset_at("10:30:22", now=self.now).hour, 10)
        self.assertEqual(quota.parse_reset_at("2026-12-10T11:00:00+08:00", now=self.now).hour, 11)
        with self.assertRaisesRegex(ValueError, "已过"):
            quota.parse_reset_at("09:59:00", now=self.now)
        with self.assertRaises(ValueError):
            quota.set_cooldown("no_such_member", "2026-12-10T11:00:00+08:00", path=self.path, now=self.now)
        claude = quota.set_cooldown("claude_adb", "2026-12-10T11:00:00+08:00", path=self.path, now=self.now)
        codex = quota.set_cooldown("codex_ro", "2026-12-10T11:30:00+08:00", path=self.path, now=self.now)
        self.assertEqual((claude["member"], codex["member"]), ("claude", "codex"))

    def test_prunes_and_allows_after_reset(self):
        quota.set_cooldown("claude", "2026-12-10T10:01:00+08:00", path=self.path, now=self.now)
        with self.assertRaisesRegex(ValueError, "额度冷却中"):
            quota.check_available("claude", path=self.path, now=self.now)
        result = quota.list_cooldowns(path=self.path, now=datetime.fromisoformat("2026-12-10T10:02:00+08:00"))
        self.assertEqual(result["expired_pruned"], ["claude"])
        quota.check_available("claude", path=self.path, now=datetime.fromisoformat("2026-12-10T10:02:00+08:00"))
        self.assertEqual(json.loads(self.path.read_text())["cooldowns"], {})

    def test_symlink_refused(self):
        other = Path(self.temp.name) / "other.json"
        other.write_text('{"cooldowns": {}}')
        self.path.symlink_to(other)
        with self.assertRaisesRegex(ValueError, "软链接"):
            quota.list_cooldowns(path=self.path, now=self.now)

    def test_dispatch_and_reviews_are_blocked_before_process(self):
        quota.set_cooldown("claude", "2026-12-10T11:00:00+08:00", path=self.path, now=self.now)
        with patch.object(dispatch.quota, "check_available", side_effect=ValueError("冷却拦截")), \
             patch.object(dispatch.subprocess, "run") as run:
            result = dispatch.dispatch_cli("agy_rw", "prompt", reviewer="deepseek", task_kind="code", task_profile="development")
            self.assertIn("冷却拦截", result)
            run.assert_not_called()
        with patch.object(dispatch.quota, "check_available", side_effect=ValueError("冷却拦截")), \
             patch.object(dispatch.subprocess, "run") as run:
            result = dispatch.dispatch_deepseek("task", task_kind="research", task_profile="research")
            self.assertIn("冷却拦截", result)
            run.assert_not_called()
        with patch.object(reviews.quota, "check_available", side_effect=ValueError("冷却拦截")), \
             patch.object(reviews, "database") as db, patch.object(reviews.subprocess, "Popen") as popen:
            result = reviews.start_job("cli", member="codex_ro", prompt="prompt", task_kind="research", task_profile="research")
            self.assertIn("冷却拦截", result["error"])
            db.assert_not_called()
            popen.assert_not_called()

    def test_cli_mcp_and_status_integrations_use_isolated_path(self):
        with patch.object(quota, "COOLDOWN_FILE", self.path), patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            out = __import__("io").StringIO()
            with patch("sys.stdout", out):
                self.assertEqual(cli.main(["quota", "set", "--member", "codex_ro", "--reset-at", "2026-12-10T11:00:00+08:00", "--reason", "test"]), 0)
            self.assertIn('"member": "codex"', out.getvalue())
            self.assertIn("codex", cli.status()["quota_cooldowns"])
            with patch("sys.stdout", out):
                self.assertEqual(cli.main(["quota", "status"]), 0)
            self.assertIn('"codex"', out.getvalue())
            self.assertTrue(mcp_server.quota("status")["active"].get("codex"))
            with patch("sys.stdout", out):
                self.assertEqual(cli.main(["quota", "clear", "--member", "codex"]), 0)
            self.assertTrue(mcp_server.quota("set", member="codex", reset_at="2026-12-10T11:00:00+08:00", reason="mcp")["ok"])
            self.assertTrue(mcp_server.quota("clear", member="codex")["removed"])
            self.assertFalse(mcp_server.quota("status")["active"])

    def test_check_available_skips_bad_entries_and_is_read_only(self):
        original = {"claude": {"reset_at": "2026-12-10T11:00:00+08:00"},
                    "bad": {"reset_at": "not a date"}, "missing": {"reason": "broken"}}
        self.path.write_text(json.dumps({"cooldowns": original}), encoding="utf-8")
        quota.check_available("codex", path=self.path, now=self.now)
        self.assertEqual(json.loads(self.path.read_text()) ["cooldowns"], original)
        with self.assertRaisesRegex(ValueError, "额度冷却中"):
            quota.check_available("claude", path=self.path, now=self.now)
        self.assertEqual(json.loads(self.path.read_text())["cooldowns"], original)
        result = quota.list_cooldowns(path=self.path, now=self.now, prune=True)
        self.assertEqual(set(result["active"]), {"claude"})
        self.assertEqual(set(json.loads(self.path.read_text())["cooldowns"]), {"claude"})

    def test_check_available_does_not_create_files_or_directories(self):
        missing = Path(self.temp.name) / "new" / "quota.json"
        quota.check_available("codex", path=missing, now=self.now)
        self.assertFalse(missing.parent.exists())

    def test_symlink_parent_refused_for_read_and_write(self):
        real = Path(self.temp.name) / "real"
        real.mkdir()
        link = Path(self.temp.name) / "linked"
        link.symlink_to(real, target_is_directory=True)
        target = link / "quota.json"
        with self.assertRaisesRegex(ValueError, "软链接"):
            quota.list_cooldowns(path=target, now=self.now)
        with self.assertRaisesRegex(ValueError, "软链接"):
            quota.set_cooldown("claude", "2026-12-10T11:00:00+08:00", path=target, now=self.now)

    def test_write_fsyncs_file_and_directory_and_uses_lock_file(self):
        with patch.object(quota.os, "fsync", wraps=quota.os.fsync) as fsync:
            quota.set_cooldown("codex", "2026-12-10T11:00:00+08:00", path=self.path, now=self.now)
        self.assertGreaterEqual(fsync.call_count, 2)
        self.assertTrue(Path(str(self.path) + ".lock").exists())

    def test_read_waits_for_writer_lock(self):
        quota.set_cooldown("codex", "2026-12-10T11:00:00+08:00", path=self.path, now=self.now)
        lock_fd = quota.os.open(str(self.path) + ".lock", quota.os.O_RDONLY)
        quota.fcntl.flock(lock_fd, quota.fcntl.LOCK_EX)
        started = threading.Event()
        finished = threading.Event()

        def read_status():
            started.set()
            quota.list_cooldowns(path=self.path, now=self.now, prune=False)
            finished.set()

        worker = threading.Thread(target=read_status)
        worker.start()
        self.assertTrue(started.wait(1))
        time.sleep(0.05)
        self.assertFalse(finished.is_set())
        quota.fcntl.flock(lock_fd, quota.fcntl.LOCK_UN)
        quota.os.close(lock_fd)
        worker.join(1)
        self.assertTrue(finished.is_set())

    def test_dynamic_low_quota_expiry_persistence_and_cli_mcp(self):
        with patch.object(quota, "COOLDOWN_FILE", self.path), patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            # Setting low quota preserves cooldowns and supports optional reset_at.
            quota.set_cooldown("claude", "2026-12-10T11:00:00+08:00", reason="cd", path=self.path, now=self.now)
            low = quota.set_low_quota(
                "grok_ro", "Free 档剩余不多", reset_at="2026-12-10T10:30:00+08:00",
                path=self.path, now=self.now,
            )
            self.assertEqual(low["member"], "grok")
            self.assertEqual(low["reset_at"], "2026-12-10T10:30:00+08:00")
            # Low quota does NOT hard-block check_available.
            quota.check_available("grok", path=self.path, now=self.now)
            # Cooldown is preserved alongside low_quota.
            snap = quota.list_cooldowns(path=self.path, now=self.now, prune=False)
            self.assertIn("claude", snap["active"])
            self.assertIn("grok", snap["low_quota"])
            # Unified availability reflects precedence: cooldown > low_quota > available.
            avail_default = quota.member_availability(path=self.path, now=self.now)
            self.assertEqual(avail_default["codex"]["state"], "available")
            self.assertEqual(avail_default["gemini_pi"]["state"], "available")
            team_low = __import__("copy").deepcopy(__import__("cowork.config", fromlist=["load_team"]).load_team())
            team_low["members"]["codex"]["quota_status"] = "low"
            team_low["members"]["codex"]["quota_note"] = "低额度示例"
            avail = quota.member_availability(path=self.path, now=self.now, team=team_low)
            self.assertEqual(avail["claude"]["state"], "cooldown")
            self.assertFalse(avail["claude"]["available"])
            self.assertEqual(avail["claude"]["available_at"], "2026-12-10T11:00:00+08:00")
            self.assertEqual(avail["grok"]["state"], "low_quota")
            self.assertTrue(avail["grok"]["available"])
            self.assertEqual(avail["grok"]["available_at"], "2026-12-10T10:30:00+08:00")
            self.assertEqual(avail["grok"]["source"], "dynamic")
            self.assertEqual(avail["codex"]["state"], "low_quota")
            self.assertEqual(avail["codex"]["source"], "config")
            self.assertEqual(avail["gemini_pi"]["state"], "available")

            # After reset_at, dynamic low_quota expires automatically.
            later = datetime.fromisoformat("2026-12-10T10:31:00+08:00")
            pruned = quota.list_low_quota(path=self.path, now=later, prune=True)
            self.assertEqual(pruned["expired_pruned"], ["grok"])
            self.assertEqual(pruned["active"], {})
            self.assertEqual(quota.member_availability(path=self.path, now=later)["grok"]["state"], "available")

            # CLI & MCP low / clear-low commands + status/guide integration.
            out = __import__("io").StringIO()
            with patch("sys.stdout", out):
                self.assertEqual(cli.main([
                    "quota", "low", "--member", "aws_quick", "--reason", "试用临期",
                    "--reset-at", "2026-12-10T12:00:00+08:00",
                ]), 0)
            self.assertIn('"member": "aws_quick"', out.getvalue())
            st = cli.status()
            self.assertIn("aws_quick", st["low_quota_members"])
            self.assertEqual(st["members"]["aws_quick"]["state"], "low_quota")
            guide_text = cli.render_guide(cli.guide_payload())
            self.assertIn("[LOW QUOTA:", guide_text)
            self.assertIn("[COOLDOWN:", guide_text)
            with patch("sys.stdout", out):
                self.assertEqual(cli.main(["quota", "clear-low", "--member", "aws_quick"]), 0)
            self.assertTrue(mcp_server.quota("low", member="grok", reason="mcp low")["ok"])
            self.assertIn("grok", mcp_server.quota("status")["low_quota"])
            self.assertTrue(mcp_server.quota("clear_low", member="grok")["removed"])
            self.assertNotIn("grok", mcp_server.quota("status")["low_quota"])

    def test_symlink_lock_raises_value_error_and_legacy_write_preserves_low_quota(self):
        # 1. Symlink .lock file is converted to ValueError (not raw OSError ELOOP) for both read & write.
        decoy = Path(self.temp.name) / "decoy.lock"
        decoy.write_text("decoy", encoding="utf-8")
        lock_file = Path(str(self.path) + ".lock")
        lock_file.symlink_to(decoy)
        with self.assertRaisesRegex(ValueError, "软链接额度锁文件"):
            quota.list_cooldowns(path=self.path, now=self.now, prune=False)
        with self.assertRaisesRegex(ValueError, "软链接额度锁文件"):
            quota.set_cooldown("codex", "2026-12-10T11:00:00+08:00", path=self.path, now=self.now)
        lock_file.unlink()

        # 2. Legacy _write preserves existing low_quota entries.
        quota.set_low_quota("grok", "keep-me", path=self.path, now=self.now)
        quota._write(self.path, {"claude": {"reset_at": "2026-12-10T11:00:00+08:00", "reason": "cd", "recorded_at": self.now.isoformat()}})
        snap = quota.list_cooldowns(path=self.path, now=self.now, prune=False)
        self.assertIn("claude", snap["active"])
        self.assertIn("grok", snap["low_quota"])

    def test_gate_check_skip_member_only_allows_paused_or_cooldown(self):
        from cowork import config, gate as gate_mod
        team = config.load_team()
        # Available and low_quota members CANNOT be skipped (fix_on_error policy).
        for ident in ("aws_quick", "codex", "deepseek"):
            with self.subTest(member=ident), self.assertRaisesRegex(ValueError, "禁止跳过调度"):
                gate_mod.check_skip_member(ident, team=team, quota_path=self.path, now=self.now)
        # Cooldown member CAN be skipped.
        quota.set_cooldown("aws_quick", "2026-12-10T11:00:00+08:00", reason="exhausted", path=self.path, now=self.now, team=team)
        res_cd = gate_mod.check_skip_member("aws_quick", team=team, quota_path=self.path, now=self.now)
        self.assertTrue(res_cd["ok"])
        self.assertEqual(res_cd["state"], "cooldown")
        # Paused member CAN be skipped.
        paused_team = __import__("copy").deepcopy(team)
        paused_team["members"]["claude"]["paused"] = True
        paused_team["members"]["claude"]["paused_reason"] = "停用"
        res_paused = gate_mod.check_skip_member("claude", team=paused_team, quota_path=self.path, now=self.now)
        self.assertTrue(res_paused["ok"])
        self.assertEqual(res_paused["state"], "paused")
        # CLI `gate check-skip` integration.
        with patch.object(quota, "COOLDOWN_FILE", self.path), patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            out = __import__("io").StringIO()
            with patch("sys.stdout", out):
                self.assertEqual(cli.gate_main(["check-skip", "--member", "aws_quick"]), 0)
            self.assertIn('"state": "cooldown"', out.getvalue())
            out_err = __import__("io").StringIO()
            with patch("sys.stdout", out_err):
                self.assertEqual(cli.gate_main(["check-skip", "--member", "codex"]), 1)
            self.assertIn("禁止跳过调度", out_err.getvalue())

    def test_status_exposes_live_routing_and_review_candidates(self):
        from cowork import config
        team_low = __import__("copy").deepcopy(config.load_team())
        team_low["members"]["deepseek"]["quota_status"] = "low"
        team_low["members"]["deepseek"]["quota_note"] = "测试低额度"
        with patch.object(config, "load_team", return_value=team_low), \
             patch.object(cli, "load_team", return_value=team_low), \
             patch.object(quota, "load_team", return_value=team_low), \
             patch.object(quota, "COOLDOWN_FILE", self.path), \
             patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            quota.set_cooldown("grok", "2026-12-10T11:00:00+08:00", reason="rate limit", path=self.path, now=self.now)
            st = cli.status()
            self.assertIn("live_routing", st)
            self.assertIn("live_review_candidates", st)
            so = st["live_routing"]["second_opinion"]
            self.assertIn("codex_ro", so["available"])
            self.assertIn("aws_quick", so["available"])
            self.assertIn("doubao_ro", so["available"])
            self.assertIn("grok_ro", so["unavailable"])
            self.assertNotIn("grok_ro", so["available"])
            self.assertIn("deepseek_ro", so["low_quota"])
            self.assertEqual(st["live_routing"]["deterministic"]["available"], ["local_script"])
            rev_ids = [item["id"] for item in st["live_review_candidates"]]
            self.assertIn("aws_quick", rev_ids)
            self.assertIn("doubao", rev_ids)
            self.assertNotIn("grok", rev_ids)

    def test_fallback_candidates_and_dispatch_cooldown_hint(self):
        with patch.object(quota, "COOLDOWN_FILE", self.path), patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            quota.set_cooldown("grok", "2026-12-10T11:00:00+08:00", reason="usage limit", path=self.path, now=self.now)
            quota.set_low_quota("deepseek", "测试低额度备选", path=self.path, now=self.now)
            cands = quota.fallback_candidates(
                "grok_ro",
                task_kind="second_opinion",
                exclude_families=("gemini",),
                path=self.path,
                now=self.now,
            )
            channels = [c["channel"] for c in cands]
            self.assertEqual(channels[:3], ["codex_ro", "aws_quick", "doubao_ro"])
            self.assertNotIn("grok_ro", channels)
            self.assertTrue(all(c["family"] not in ("gemini", "grok") for c in cands))
            hint = quota.format_fallback_hint(
                "grok_ro",
                task_kind="second_opinion",
                exclude_families=("gemini",),
                path=self.path,
                now=self.now,
            )
            self.assertIn("[fallback-candidates]", hint)
            self.assertIn("codex_ro", hint)
            self.assertIn("aws_quick", hint)
            self.assertIn("doubao_ro", hint)
            self.assertIn("低额度备选", hint)

            with patch.object(dispatch.subprocess, "run") as run:
                blocked = dispatch.dispatch_cli(
                    "grok_ro", "check plan",
                    reviewer="antigravity",
                    task_kind="second_opinion",
                    task_profile="decision",
                )
                run.assert_not_called()
            self.assertIn("额度冷却中", blocked)
            self.assertIn("[fallback-candidates]", blocked)
            self.assertIn("doubao_ro", blocked)

            quota.clear_cooldown("grok", path=self.path)
            with patch.dict("os.environ", {"COWORK_QUOTA_FILE": str(self.path)}):
                err_msg = dispatch._maybe_auto_cooldown(
                    "grok_ro",
                    "[ERROR] grok_ro exit=1",
                    team=None,
                    raw_texts=("Error: You've hit your usage limit",),
                    task_kind="second_opinion",
                    reviewer="antigravity",
                )
            self.assertIn("[auto-cooldown:", err_msg)
            self.assertIn("[fallback-candidates]", err_msg)
            self.assertIn("aws_quick", err_msg)
            self.assertIn("doubao_ro", err_msg)

    def test_deepseek_peak_hours_avoid_window(self):
        morning_peak = datetime.fromisoformat("2026-12-23T10:30:00+08:00")
        afternoon_peak = datetime.fromisoformat("2026-12-23T15:45:00+08:00")
        lunch_break = datetime.fromisoformat("2026-12-23T12:30:00+08:00")
        evening_off = datetime.fromisoformat("2026-12-23T18:15:00+08:00")
        weekend_morning = datetime.fromisoformat("2026-12-26T10:30:00+08:00")

        for ts, expected_window in ((morning_peak, "09:00-12:00"), (afternoon_peak, "14:00-18:00")):
            avail = quota.member_availability(path=self.path, now=ts)
            deepseek = avail["deepseek"]
            self.assertTrue(deepseek["available"])  # soft avoid, not hard-blocked
            self.assertTrue(deepseek["avoid_recommended"])
            self.assertEqual(deepseek["avoid_window"]["window"], expected_window)
            self.assertEqual(deepseek["state"], "low_quota")
            # Deprioritized behind normal and non-avoid low_quota members in review_candidates / fallback
            rev_ids = [item["id"] for item in quota.live_review_candidates(availability=avail)]
            self.assertEqual(rev_ids[-1], "deepseek")
            cands = quota.fallback_candidates("gemini_pi", task_kind="doc_review", availability=avail)
            self.assertEqual(cands[-1]["member"], "deepseek")

        for ts in (lunch_break, evening_off, weekend_morning):
            avail = quota.member_availability(path=self.path, now=ts)
            deepseek = avail["deepseek"]
            self.assertFalse(deepseek["avoid_recommended"])
            self.assertIsNone(deepseek["avoid_window"])
            self.assertIsNotNone(deepseek["avoid_windows_schedule"])

    def test_agy_timed_dynamic_mode_switching_expiry_and_isolation(self):
        from datetime import timedelta
        from cowork import config

        # 1. parse_duration supports d/h/m/s combinations and rejects invalid/non-positive values
        self.assertEqual(quota.parse_duration("2d21h"), timedelta(days=2, hours=21))
        self.assertEqual(quota.parse_duration("3h30m"), timedelta(hours=3, minutes=30))
        self.assertEqual(quota.parse_duration("45m"), timedelta(minutes=45))
        self.assertEqual(quota.parse_duration("90s"), timedelta(seconds=90))
        for bad_dur in ("", "   ", "0m", "0d0h", "-5m", "2w", "10", "30m1h", None):
            with self.subTest(bad_dur=bad_dur), self.assertRaises(ValueError):
                quota.parse_duration(bad_dur)  # type: ignore[arg-type]

        # 2. Fixed-model members (grok/codebuddy/antigravity) and invalid modes are rejected cleanly
        for fixed_member in ("grok", "grok_ro", "codebuddy", "codebuddy_rw", "antigravity"):
            with self.subTest(fixed_member=fixed_member), self.assertRaisesRegex(
                ValueError, "固定模型或不支持品质模式切换"
            ):
                quota.set_member_mode(fixed_member, "high_quality", duration="1h", path=self.path, now=self.now)
        with self.assertRaisesRegex(ValueError, "不支持的成员模式"):
            quota.set_member_mode("agy_worker", "ultra", duration="1h", path=self.path, now=self.now)
        with self.assertRaisesRegex(ValueError, "不能同时指定"):
            quota.set_member_mode(
                "agy_worker", "high_quality",
                reset_at="2026-12-12T10:00:00+08:00", duration="1h",
                path=self.path, now=self.now,
            )
        with self.assertRaisesRegex(ValueError, "必须指定"):
            quota.set_member_mode("agy_worker", "high_quality", path=self.path, now=self.now)

        # 3. Set high_quality with duration, then mutate cooldowns & low_quota -> member_modes MUST survive!
        res = quota.set_member_mode(
            "agy_rw", "high_quality", duration="2d21h", reason="周重置前冲高上限",
            path=self.path, now=self.now,
        )
        expected_reset = (self.now + timedelta(days=2, hours=21)).isoformat()
        self.assertEqual(res["member"], "agy_worker")
        self.assertEqual(res["mode"], "high_quality")
        self.assertEqual(res["fallback_mode"], "cost_effective")
        self.assertEqual(res["reset_at"], expected_reset)

        quota.set_cooldown("grok", "2026-12-10T11:00:00+08:00", reason="cd", path=self.path, now=self.now)
        quota.set_low_quota("aws_quick", "low", reset_at="2026-12-10T12:00:00+08:00", path=self.path, now=self.now)
        quota.clear_cooldown("grok", path=self.path, now=self.now)
        quota.clear_low_quota("aws_quick", path=self.path, now=self.now)

        active = quota.active_member_mode("agy_worker", path=self.path, now=self.now)
        self.assertIsNotNone(active)
        self.assertEqual(active["mode"], "high_quality")
        self.assertEqual(active["reset_at"], expected_reset)

        # 4. Verify all 24 task_profiles & 8 task_kinds in apply_member_modes without mutating baseline team
        base_team = config.load_team()
        base_script_model = base_team["members"]["agy_worker"]["cli"]["task_profiles"]["script"]["model"]
        self.assertEqual(base_script_model, "gemini-2.5-flash-lite-low")

        with patch.dict("os.environ", {"COWORK_QUOTA_FILE": str(self.path)}), \
             patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            hq_team = quota.apply_member_modes(base_team, path=self.path, now=self.now)
            # Baseline team object is NOT mutated
            self.assertEqual(
                base_team["members"]["agy_worker"]["cli"]["task_profiles"]["script"]["model"],
                "gemini-2.5-flash-lite-low",
            )
            hq_cli = hq_team["members"]["agy_worker"]["cli"]
            allowed = set(hq_cli["allowed_models"])
            self.assertEqual(hq_cli["default_model"], "gemini-2.5-pro-high")
            self.assertEqual(hq_cli["default_effort"], "high")
            self.assertEqual(len(hq_cli["task_profiles"]), 24)
            self.assertIsNone(hq_cli["task_profiles"]["local"]["model"])

            light_6 = ("copy", "extract", "classify", "organize", "script", "screenshot")
            daily_9 = (
                "document", "simple_fix", "research", "development", "reconstruction",
                "design", "requirements", "code_review", "doc_review",
            )
            heavy = (
                "visual_acceptance", "technical_plan", "cross_module", "debug",
            )
            top = ("architecture", "core_review", "decision", "breakthrough")
            self.assertEqual(1 + len(light_6) + len(daily_9) + len(heavy) + len(top), 24)
            for p in light_6:
                cmd, meta = dispatch.build_cli_command("agy_rw", "PROMPT", "/fake/agy", task_profile=p)
                self.assertEqual(meta["model"], "gemini-2.5-flash-medium", p)
                self.assertEqual(meta["effective_effort"], "medium", p)
                self.assertEqual(meta["member_mode"], "high_quality", p)
                self.assertIn("gemini-2.5-flash-medium", allowed)
                self.assertIn("gemini-2.5-flash-medium", cmd)
            for p in daily_9:
                cmd, meta = dispatch.build_cli_command("agy_ro", "PROMPT", "/fake/agy", task_profile=p)
                self.assertEqual(meta["model"], "gemini-2.5-pro-high", p)
                self.assertEqual(meta["effective_effort"], "high", p)
                self.assertEqual(meta["member_mode"], "high_quality", p)
                self.assertIn("gemini-2.5-pro-high", allowed)
            for p in top:
                cmd, meta = dispatch.build_cli_command("agy_rw", "PROMPT", "/fake/agy", task_profile=p)
                self.assertEqual(meta["model"], "gemini-2.5-ultra-xhigh", p)
                self.assertEqual(meta["effective_effort"], "xhigh", p)
                self.assertIn("gemini-2.5-ultra-xhigh", cmd)
                self.assertNotIn("--effort", cmd)
            for p in heavy:
                cmd, meta = dispatch.build_cli_command("agy_rw", "PROMPT", "/fake/agy", task_profile=p)
                self.assertEqual(meta["model"], "gemini-2.5-ultra-high", p)
                self.assertEqual(meta["effective_effort"], "high", p)
                self.assertEqual(meta["member_mode"], "high_quality", p)
                self.assertIn("gemini-2.5-ultra-high", allowed)

            # CLI status --json & quota mode / clear-mode integration
            st = cli.status()
            self.assertIn("agy_worker", st["member_modes"])
            self.assertEqual(st["members"]["agy_worker"]["active_mode"]["mode"], "high_quality")

            # Unisolated test runner guard returns None when path=None, COWORK_QUOTA_FILE unset, and COOLDOWN_FILE default
            with patch.dict("os.environ", {"COWORK_QUOTA_FILE": ""}), \
                 patch.object(quota, "COOLDOWN_FILE", quota._DEFAULT_COOLDOWN_FILE):
                self.assertTrue(quota._is_test_runner_unisolated(None))
                self.assertIsNone(quota.active_member_mode("agy_worker"))

            # 5. Auto-expiry immediately reverts to cost_effective without manual clear
            after_expiry = self.now + timedelta(days=2, hours=21, seconds=1)
            self.assertIsNone(quota.active_member_mode("agy_worker", path=self.path, now=after_expiry))
            with patch.object(quota, "_now", side_effect=lambda value: value or after_expiry):
                cmd_exp, meta_exp = dispatch.build_cli_command(
                    "agy_rw", "PROMPT", "/fake/agy", task_profile="script",
                )
                self.assertEqual(meta_exp["model"], "gemini-2.5-flash-lite-low")
                self.assertNotIn("member_mode", meta_exp)
                self.assertIn("gemini-2.5-flash-lite-low", cmd_exp)
            pruned = quota.list_member_modes(path=self.path, now=after_expiry, prune=True)
            self.assertEqual(pruned["expired_pruned"], ["agy_worker"])
            self.assertEqual(pruned["active"], {})

            # 6. CLI `quota mode` and `quota clear-mode` / `--mode cost_effective`
            buf = __import__("io").StringIO()
            with patch("sys.stdout", buf):
                rc = cli.main([
                    "quota", "mode", "--member", "agy_worker", "--mode", "high_quality",
                    "--duration", "3h30m", "--reason", "cli test",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["mode"], "high_quality")

            buf2 = __import__("io").StringIO()
            with patch("sys.stdout", buf2):
                rc2 = cli.main(["quota", "clear-mode", "--member", "agy_worker"])
            self.assertEqual(rc2, 0)
            self.assertTrue(json.loads(buf2.getvalue())["removed"])
            self.assertIsNone(quota.active_member_mode("agy_worker", path=self.path, now=self.now))

            # Setting --mode cost_effective also clears override cleanly
            quota.set_member_mode("agy_worker", "high_quality", duration="1h", path=self.path, now=self.now)
            buf3 = __import__("io").StringIO()
            with patch("sys.stdout", buf3):
                rc3 = cli.main(["quota", "mode", "--member", "agy_worker", "--mode", "cost_effective"])
            self.assertEqual(rc3, 0)
            self.assertEqual(json.loads(buf3.getvalue())["mode"], "cost_effective")
            self.assertIsNone(quota.active_member_mode("agy_worker", path=self.path, now=self.now))

    def test_pm_direct_author_mode_duration_expiry_and_pruning(self):
        from datetime import timedelta

        team = {
            "pm_by_main_cli": {"antigravity": "antigravity"},
            "policies": {
                "pm_by_main_cli": {"antigravity": "antigravity"},
                "pm_direct_author_by_main_cli": {},
            },
            "members": {
                "antigravity": {"name": "Antigravity", "family": "gemini"},
                "agy_worker": {"name": "Agy Worker", "family": "gemini"},
                "deepseek": {"name": "DeepSeek", "family": "deepseek"},
            },
        }
        res = quota.set_member_mode(
            "antigravity", "direct_author", duration="2d18h",
            path=self.path, now=self.now, team=team,
        )
        expected_reset = (self.now + timedelta(days=2, hours=18)).isoformat()
        self.assertEqual(res["member"], "antigravity")
        self.assertEqual(res["mode"], "direct_author")
        self.assertEqual(res["fallback_mode"], "pm_only")
        self.assertEqual(res["reset_at"], expected_reset)
        self.assertIsNotNone(
            quota.is_pm_direct_author_active(
                "antigravity", path=self.path, now=self.now, team=team
            )
        )

        after_expiry = self.now + timedelta(days=2, hours=18, seconds=1)
        self.assertIsNone(
            quota.is_pm_direct_author_active(
                "antigravity", path=self.path, now=after_expiry, team=team
            )
        )
        pruned = quota.list_member_modes(path=self.path, now=after_expiry, prune=True)
        self.assertEqual(pruned["expired_pruned"], ["antigravity"])
        self.assertEqual(pruned["active"], {})

    def test_pm_direct_author_gate_dynamic_allow_and_same_family_guard(self):
        from cowork import gate as gate_mod

        team = {
            "pm_by_main_cli": {"antigravity": "antigravity"},
            "policies": {
                "pm_by_main_cli": {"antigravity": "antigravity"},
                "pm_direct_author_by_main_cli": {},
            },
            "members": {
                "antigravity": {"name": "Antigravity", "family": "gemini"},
                "agy_worker": {"name": "Agy Worker", "family": "gemini"},
                "deepseek": {"name": "DeepSeek", "family": "deepseek"},
            },
        }
        quota.set_member_mode(
            "antigravity", "direct_author", duration="2d18h",
            path=self.path, now=self.now, team=team,
        )
        with patch.object(quota, "COOLDOWN_FILE", self.path), \
             patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            result = gate_mod.check_role(
                author="antigravity", reviewer="deepseek",
                main_cli="antigravity", main_session_id="test-main-session",
                team=team,
            )
            self.assertTrue(result["ok"])
            with self.assertRaisesRegex(ValueError, "same-family review forbidden"):
                gate_mod.check_role(
                    author="antigravity", reviewer="agy_worker",
                    main_cli="antigravity", main_session_id="test-main-session",
                    team=team,
                )

    def test_pm_direct_author_cleared_or_expired_requires_fallback(self):
        from datetime import timedelta
        from cowork import gate as gate_mod

        team = {
            "pm_by_main_cli": {"antigravity": "antigravity"},
            "policies": {
                "pm_by_main_cli": {"antigravity": "antigravity"},
                "pm_direct_author_by_main_cli": {},
            },
            "members": {
                "antigravity": {"name": "Antigravity", "family": "gemini"},
                "agy_worker": {"name": "Agy Worker", "family": "gemini"},
                "deepseek": {"name": "DeepSeek", "family": "deepseek"},
            },
        }
        evidence_file = Path(self.temp.name) / "fallback-evidence.txt"
        evidence_file.write_text("fallback evidence", encoding="utf-8")

        quota.set_member_mode(
            "antigravity", "direct_author", duration="2d18h",
            path=self.path, now=self.now, team=team,
        )
        cleared = quota.clear_member_mode(
            "antigravity", path=self.path, now=self.now, team=team
        )
        self.assertEqual(cleared["mode"], "pm_only")
        with patch.object(quota, "COOLDOWN_FILE", self.path), \
             patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            with self.assertRaisesRegex(ValueError, "PM author requires"):
                gate_mod.check_role(
                    author="antigravity", reviewer="deepseek",
                    main_cli="antigravity", main_session_id="test-main-session",
                    team=team,
                )
            ok = gate_mod.check_role(
                author="antigravity",
                reviewer="deepseek",
                main_cli="antigravity",
                main_session_id="test-main-session",
                fallback_reason="quota_exhausted",
                fallback_evidence=evidence_file,
                team=team,
            )
            self.assertTrue(ok["ok"])

        quota.set_member_mode(
            "antigravity", "direct_author", duration="1h",
            path=self.path, now=self.now, team=team,
        )
        after_expiry = self.now + timedelta(hours=1, seconds=1)
        with patch.object(quota, "COOLDOWN_FILE", self.path), \
             patch.object(
                 quota, "_now",
                 side_effect=lambda value: after_expiry if value is None else value,
             ):
            with self.assertRaisesRegex(ValueError, "PM author requires"):
                gate_mod.check_role(
                    author="antigravity", reviewer="deepseek",
                    main_cli="antigravity", main_session_id="test-main-session",
                    team=team,
                )
            ok = gate_mod.check_role(
                author="antigravity",
                reviewer="deepseek",
                main_cli="antigravity",
                main_session_id="test-main-session",
                fallback_reason="quota_exhausted",
                fallback_evidence=evidence_file,
                team=team,
            )
            self.assertTrue(ok["ok"])

    def test_status_reflects_pm_direct_author_enabled_and_reset_at(self):
        team = {
            "pm_by_main_cli": {"antigravity": "antigravity"},
            "policies": {
                "pm_by_main_cli": {"antigravity": "antigravity"},
                "pm_direct_author_by_main_cli": {},
            },
            "members": {
                "antigravity": {"name": "Antigravity", "family": "gemini"},
                "agy_worker": {"name": "Agy Worker", "family": "gemini"},
                "deepseek": {"name": "DeepSeek", "family": "deepseek"},
            },
        }
        with patch.object(quota, "COOLDOWN_FILE", self.path), \
             patch.object(cli, "load_team", return_value=team), \
             patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            res = quota.set_member_mode(
                "antigravity", "direct_author", duration="2d18h",
                path=self.path, now=self.now, team=team,
            )
            st = cli.status(main_cli="antigravity", main_session_id="test-main-session")
            self.assertTrue(st["pm_direct_author_enabled"])
            self.assertEqual(st["pm_direct_author_reset_at"], res["reset_at"])
            self.assertEqual(st["members"]["antigravity"]["active_mode"]["mode"], "direct_author")
            self.assertEqual(
                st["members"]["antigravity"]["active_mode"]["fallback_mode"], "pm_only"
            )

            quota.clear_member_mode(
                "antigravity", path=self.path, now=self.now, team=team
            )
            cleared_status = cli.status(
                main_cli="antigravity", main_session_id="test-main-session"
            )
            self.assertFalse(cleared_status["pm_direct_author_enabled"])
            self.assertIsNone(cleared_status["pm_direct_author_reset_at"])

    def test_all_nine_tunable_members_dynamic_dual_mode_and_bulk_reset_coexistence(self):
        from datetime import timedelta
        from cowork import config

        expected_tunable = {
            "agy_worker", "claude", "codex", "deepseek", "gemini_pi",
            "aws_quick", "doubao", "chatgpt_web", "google_flow",
        }
        self.assertEqual(set(quota.MEMBER_MODE_PRESETS), expected_tunable)
        self.assertIs(quota.AGY_MODE_PRESETS, quota.MEMBER_MODE_PRESETS["agy_worker"])

        # Fixed-model CLI members cannot set high_quality; non-PM members cannot set direct_author.
        for fixed_id in ("grok", "codebuddy", "antigravity"):
            with self.assertRaisesRegex(ValueError, "固定模型或不支持品质模式切换"):
                quota.set_member_mode(fixed_id, "high_quality", duration="1h", path=self.path, now=self.now)
        for non_pm_id in ("aws_quick", "chatgpt_web", "google_flow"):
            with self.assertRaisesRegex(ValueError, "非主会话 PM 成员"):
                quota.set_member_mode(non_pm_id, "direct_author", duration="1h", path=self.path, now=self.now)
        with self.assertRaisesRegex(ValueError, "仅支持回退至 'cost_effective'"):
            quota.set_member_mode("all", "high_quality", duration="1h", path=self.path, now=self.now)

        base_team = config.load_team()

        # Baseline cost_effective checks across CLI & Web members
        with patch.dict("os.environ", {"COWORK_QUOTA_FILE": str(self.path)}), \
             patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            _, codex_ce = dispatch.build_cli_command("codex_rw", "PROMPT", "/fake/codex", task_profile="development")
            self.assertEqual((codex_ce["model"], codex_ce["effective_effort"]), ("gpt-5", "medium"))
            self.assertNotIn("member_mode", codex_ce)

            _, claude_ce = dispatch.build_cli_command("claude", "PROMPT", "/fake/claude", task_profile="architecture")
            self.assertEqual((claude_ce["model"], claude_ce["effective_effort"]), ("gpt-5-pro", "high"))

            _, aq_ce = dispatch.build_cli_command("aws_quick", "PROMPT", "/fake/aq", task_kind="planning", task_profile="architecture")
            self.assertEqual((aq_ce["model"], aq_ce["effective_effort"]), ("quick-smart", "high"))

            _, doubao_ce = dispatch.build_cli_command("doubao_ro", "PROMPT", "/fake/doubao", task_profile="code_review")
            self.assertEqual((doubao_ce["model"], doubao_ce["effective_effort"]), ("deepseek-v3", "high"))

            _, ds_ce = dispatch.build_deepseek_command("/fake/deepseek", task_profile="visual_acceptance")
            self.assertEqual((ds_ce["model"], ds_ce["effective_effort"]), ("deepseek-reasoner", "low"))

            _, gpi_ce = dispatch.build_cli_command("gemini_pi", "PROMPT", "/fake/gpi", task_profile="research")
            self.assertEqual((gpi_ce["model"], gpi_ce["effective_effort"]), ("gemini-pro", "low"))

            cweb_ce = config.resolve_web_config("chatgpt_web", task_profile="image_complex")
            self.assertEqual((cweb_ce["model"], cweb_ce["effort"]), ("gpt-5-pro", "medium"))
            self.assertNotIn("member_mode", cweb_ce)
            cweb_def_ce = config.resolve_web_config("chatgpt_web", task_kind="image")
            self.assertEqual((cweb_def_ce["model"], cweb_def_ce["effort"]), ("gpt-5", "medium"))

            gflow_ce = config.resolve_web_config("google_flow", task_profile="image_default")
            self.assertEqual((gflow_ce["model"], gflow_ce["effort"], gflow_ce["resolution"]), ("imagen-4", "high", "2K"))
            self.assertNotIn("member_mode", gflow_ce)

            # Activate high_quality on all 8 newly generalized members + direct_author on antigravity PM
            for member_alias in (
                "codex_rw", "claude", "quick", "doubao_ro",
                "deepseek_ro", "gemini_pi", "chatgpt_web", "google_flow",
            ):
                res = quota.set_member_mode(
                    member_alias, "high_quality", duration="2h", reason="精品冲刺",
                    path=self.path, now=self.now,
                )
                self.assertEqual(res["mode"], "high_quality")
                self.assertEqual(res["fallback_mode"], "cost_effective")
            quota.set_member_mode(
                "antigravity", "direct_author", duration="4h", reason="PM 直写授权",
                path=self.path, now=self.now,
            )

            # Validate full high_quality team capabilities across every CLI & Web member
            hq_team = quota.apply_member_modes(base_team, path=self.path, now=self.now)
            for ident in ("claude", "codex", "deepseek", "gemini_pi", "aws_quick", "doubao"):
                config._validate_model_capabilities(ident, hq_team["members"][ident]["cli"])
            known_kinds = config._validate_task_kinds(hq_team["task_kinds"])
            for web_ident in ("chatgpt_web", "google_flow"):
                config._validate_web_config(web_ident, hq_team["members"][web_ident]["web"], known_kinds)

            # Live dispatch/web routing assertions under high_quality
            _, codex_hq = dispatch.build_cli_command("codex_rw", "PROMPT", "/fake/codex", task_profile="technical_plan")
            self.assertEqual((codex_hq["model"], codex_hq["effective_effort"], codex_hq["member_mode"]), ("gpt-5-pro", "high", "high_quality"))

            _, claude_hq = dispatch.build_cli_command("claude", "PROMPT", "/fake/claude", task_profile="architecture")
            self.assertEqual((claude_hq["model"], claude_hq["effective_effort"], claude_hq["member_mode"]), ("gpt-5-pro", "xhigh", "high_quality"))

            aq_fast_cmd, aq_fast_hq = dispatch.build_cli_command("aws_quick", "PROMPT", "/fake/aq", task_kind="research", task_profile="copy")
            self.assertEqual(aq_fast_hq["model"], "quick-fast")
            self.assertIsNone(aq_fast_hq["effective_effort"])
            self.assertNotIn("--thinking", aq_fast_cmd)
            _, aq_hq = dispatch.build_cli_command("aws_quick", "PROMPT", "/fake/aq", task_kind="planning", task_profile="architecture")
            self.assertEqual((aq_hq["model"], aq_hq["effective_effort"], aq_hq["member_mode"]), ("quick-smart", "high", "high_quality"))

            _, doubao_hq = dispatch.build_cli_command("doubao_rw", "PROMPT", "/fake/doubao", task_profile="development")
            self.assertEqual((doubao_hq["model"], doubao_hq["effective_effort"], doubao_hq["member_mode"]), ("glm-4-plus", "high", "high_quality"))
            _, doubao_res_hq = dispatch.build_cli_command("doubao_ro", "PROMPT", "/fake/doubao", task_profile="research")
            self.assertEqual((doubao_res_hq["model"], doubao_res_hq["effective_effort"]), ("qwen-max", "high"))

            _, ds_hq = dispatch.build_deepseek_command("/fake/deepseek", task_profile="visual_acceptance")
            self.assertEqual((ds_hq["model"], ds_hq["effective_effort"], ds_hq["member_mode"]), ("deepseek-reasoner", "high", "high_quality"))

            gpi_auto_cmd, gpi_auto_hq = dispatch.build_cli_command("gemini_pi", "PROMPT", "/fake/gpi", task_profile="copy")
            self.assertEqual(gpi_auto_hq["model"], "gemini-flash")
            self.assertIsNone(gpi_auto_hq["effective_effort"])
            self.assertNotIn("--thinking", gpi_auto_cmd)
            _, gpi_hq = dispatch.build_cli_command("gemini_pi", "PROMPT", "/fake/gpi", task_profile="research")
            self.assertEqual((gpi_hq["model"], gpi_hq["effective_effort"], gpi_hq["member_mode"]), ("gemini-pro", "medium", "high_quality"))

            cweb_hq = config.resolve_web_config("chatgpt_web", task_profile="image_complex")
            self.assertEqual((cweb_hq["model"], cweb_hq["effort"], cweb_hq["member_mode"]), ("gpt-5-pro", "high", "high_quality"))
            cweb_def_hq = config.resolve_web_config("chatgpt_web", task_kind="image")
            self.assertEqual((cweb_def_hq["model"], cweb_def_hq["effort"]), ("gpt-5-pro", "medium"))

            gflow_hq = config.resolve_web_config("google_flow", task_profile="image_default")
            self.assertEqual(
                (gflow_hq["model"], gflow_hq["effort"], gflow_hq["resolution"], gflow_hq["output_count"], gflow_hq["member_mode"]),
                ("imagen-4", "high", "2K", 1, "high_quality"),
            )

            # Expiry after 2h1s automatically drops all 8 high_quality modes while keeping 4h direct_author intact
            after_2h = self.now + timedelta(hours=2, seconds=1)
            with patch.object(quota, "_now", side_effect=lambda value: value or after_2h):
                self.assertEqual(config.resolve_web_config("chatgpt_web", task_kind="image")["model"], "gpt-5")
                self.assertEqual(config.resolve_web_config("google_flow", task_profile="image_default")["effort"], "high")
                _, ds_after = dispatch.build_deepseek_command("/fake/deepseek", task_profile="visual_acceptance")
                self.assertEqual(ds_after["effective_effort"], "low")
                self.assertIsNotNone(quota.is_pm_direct_author_active("antigravity", path=self.path, now=after_2h))

            # Single-member cost_effective clears surviving high_quality without clobbering direct_author on codex
            quota.set_member_mode("codex", "direct_author", duration="3h", path=self.path, now=self.now)
            first_clear = quota.set_member_mode("codex", "cost_effective", path=self.path, now=self.now)
            self.assertTrue(first_clear["removed"])
            self.assertIsNotNone(quota.is_pm_direct_author_active("codex", path=self.path, now=self.now))
            noop_clear = quota.set_member_mode("codex", "cost_effective", path=self.path, now=self.now)
            self.assertFalse(noop_clear["removed"])
            self.assertIsNotNone(quota.is_pm_direct_author_active("codex", path=self.path, now=self.now))
            pm_cleared = quota.set_member_mode("codex", "pm_only", path=self.path, now=self.now)
            self.assertTrue(pm_cleared["removed"])
            self.assertIsNone(quota.is_pm_direct_author_active("codex", path=self.path, now=self.now))

            # CLI `quota mode --member all --mode cost_effective` clears all high_quality and preserves direct_author
            quota.set_member_mode("codex", "high_quality", duration="2h", path=self.path, now=self.now)
            quota.set_member_mode("chatgpt_web", "high_quality", duration="2h", path=self.path, now=self.now)
            quota.set_member_mode("google_flow", "high_quality", duration="2h", path=self.path, now=self.now)
            buf = __import__("io").StringIO()
            with patch.object(quota, "COOLDOWN_FILE", self.path), patch("sys.stdout", buf):
                rc = cli.main(["quota", "mode", "--member", "all", "--mode", "cost_effective"])
            self.assertEqual(rc, 0)
            bulk_res = json.loads(buf.getvalue())
            self.assertTrue(bulk_res["ok"])
            self.assertEqual(bulk_res["member"], "all")
            self.assertEqual(bulk_res["mode"], "cost_effective")
            self.assertTrue(bulk_res["removed"])
            self.assertTrue({"codex", "chatgpt_web", "google_flow"}.issubset(set(bulk_res["cleared_members"])))
            remaining_modes = quota.list_member_modes(path=self.path, now=self.now, prune=False)["active"]
            self.assertEqual(set(remaining_modes), {"antigravity"})
            self.assertEqual(remaining_modes["antigravity"]["mode"], "direct_author")

    def test_orthogonal_dual_slots_coexistence_independent_expiry_and_clearing(self):
        from datetime import timedelta
        from cowork import budget, dashboard, gate as gate_mod

        expected_hq_reset = (self.now + timedelta(hours=2)).isoformat()
        expected_da_reset = (self.now + timedelta(hours=4)).isoformat()

        with patch.dict("os.environ", {"COWORK_QUOTA_FILE": str(self.path)}), \
             patch.object(quota, "COOLDOWN_FILE", self.path), \
             patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            # 1. Forward order: deepseek sets direct_author (4h) FIRST, then high_quality (2h)
            quota.set_member_mode("deepseek", "direct_author", duration="4h", reason="deepseek pm直写", path=self.path, now=self.now)
            quota.set_member_mode("deepseek_ro", "high_quality", duration="2h", reason="deepseek 精品推理", path=self.path, now=self.now)

            ds_da = quota.is_pm_direct_author_active("deepseek", path=self.path, now=self.now)
            self.assertIsNotNone(ds_da)
            self.assertEqual(ds_da["mode"], "direct_author")
            self.assertEqual(ds_da["reset_at"], expected_da_reset)
            self.assertTrue(
                gate_mod.check_role(
                    author="deepseek", reviewer="codex",
                    main_cli="deepseek", main_session_id="deepseek-main",
                )["ok"]
            )
            _, ds_meta = dispatch.build_deepseek_command("/fake/deepseek", task_profile="visual_acceptance")
            self.assertEqual((ds_meta["effective_effort"], ds_meta.get("member_mode")), ("high", "high_quality"))
            st_ds = cli.status(main_cli="deepseek", main_session_id="deepseek-main")
            self.assertTrue(st_ds["pm_direct_author_enabled"])
            self.assertEqual(st_ds["pm_direct_author_reset_at"], expected_da_reset)
            self.assertEqual(st_ds["members"]["deepseek"]["active_mode"]["mode"], "high_quality")
            self.assertEqual(st_ds["members"]["deepseek"]["active_mode"]["pm_mode"]["mode"], "direct_author")

            # 2. Reverse order: codex sets high_quality (2h) FIRST, then direct_author (4h)
            quota.set_member_mode("codex_rw", "high_quality", duration="2h", reason="codex 精品冲刺", path=self.path, now=self.now)
            quota.set_member_mode("codex", "direct_author", duration="4h", reason="codex pm直写", path=self.path, now=self.now)

            _, codex_meta = dispatch.build_cli_command("codex_rw", "PROMPT", "/fake/codex", task_profile="technical_plan")
            self.assertEqual((codex_meta["model"], codex_meta["effective_effort"], codex_meta.get("member_mode")), ("gpt-5-pro", "high", "high_quality"))
            codex_da = quota.is_pm_direct_author_active("codex", path=self.path, now=self.now)
            self.assertIsNotNone(codex_da)
            self.assertEqual(codex_da["mode"], "direct_author")
            self.assertEqual(codex_da["reset_at"], expected_da_reset)
            self.assertTrue(
                gate_mod.check_role(
                    author="codex", reviewer="deepseek",
                    main_cli="codex", main_session_id="codex-main",
                )["ok"]
            )
            st_codex = cli.status(main_cli="codex", main_session_id="codex-main")
            self.assertTrue(st_codex["pm_direct_author_enabled"])
            self.assertEqual(st_codex["pm_direct_author_reset_at"], expected_da_reset)
            self.assertEqual(st_codex["members"]["codex"]["active_mode"]["reset_at"], expected_hq_reset)
            self.assertEqual(st_codex["members"]["codex"]["active_mode"]["pm_mode"]["reset_at"], expected_da_reset)

            # Dashboard overview & signature handle dual-slot records cleanly
            with patch.dict("os.environ", {
                "COWORK_QUOTA_FILE": str(self.path),
                "COWORK_USAGE_FILE": str(Path(self.temp.name) / "dash-ledger.jsonl"),
                "COWORK_MONITOR_DIR": str(Path(self.temp.name) / "dash-monitor"),
                "COWORK_ANTIGRAVITY_BRAIN_DIR": str(Path(self.temp.name) / "empty-brain"),
            }), patch.object(dashboard.provider_quota, "get_cached_quotas", return_value={}):
                ov = dashboard.build_overview_payload(day=budget.today(), live_lines=0)
                codex_ov = next(m for m in ov["members"] if m["id"] == "codex")
                self.assertEqual(codex_ov["active_mode"]["mode"], "high_quality")
                self.assertEqual(codex_ov["active_mode"]["pm_mode"]["mode"], "direct_author")
                with patch.object(dashboard, "datetime", wraps=datetime) as clock:
                    clock.now.return_value = self.now
                    sig_dual = dashboard._signature()
                    self.assertIn(expected_hq_reset, str(sig_dual))

            # 3. Independent expiry: at 2h+1s high_quality expires & reverts to cost_effective, direct_author (4h) survives!
            t_after_2h = self.now + timedelta(hours=2, seconds=1)
            with patch.object(quota, "_now", side_effect=lambda value: value or t_after_2h):
                _, ds_2h = dispatch.build_deepseek_command("/fake/deepseek", task_profile="visual_acceptance")
                self.assertEqual(ds_2h["effective_effort"], "low")
                self.assertNotIn("member_mode", ds_2h)
                _, codex_2h = dispatch.build_cli_command("codex_rw", "PROMPT", "/fake/codex", task_profile="technical_plan")
                self.assertEqual((codex_2h["model"], codex_2h["effective_effort"]), ("gpt-5", "medium"))
                self.assertNotIn("member_mode", codex_2h)

                self.assertIsNotNone(quota.is_pm_direct_author_active("deepseek", path=self.path, now=t_after_2h))
                self.assertIsNotNone(quota.is_pm_direct_author_active("codex", path=self.path, now=t_after_2h))
                st_codex_2h = cli.status(main_cli="codex", main_session_id="codex-main")
                self.assertTrue(st_codex_2h["pm_direct_author_enabled"])
                self.assertEqual(st_codex_2h["pm_direct_author_reset_at"], expected_da_reset)

                with patch.dict("os.environ", {
                    "COWORK_QUOTA_FILE": str(self.path),
                    "COWORK_USAGE_FILE": str(Path(self.temp.name) / "dash-ledger.jsonl"),
                    "COWORK_MONITOR_DIR": str(Path(self.temp.name) / "dash-monitor"),
                    "COWORK_ANTIGRAVITY_BRAIN_DIR": str(Path(self.temp.name) / "empty-brain"),
                }), patch.object(dashboard.provider_quota, "get_cached_quotas", return_value={}):
                    with patch.object(dashboard, "datetime", wraps=datetime) as clock:
                        clock.now.return_value = t_after_2h
                        sig_after = dashboard._signature()
                        self.assertNotEqual(sig_dual, sig_after)
                        self.assertNotIn(expected_hq_reset, str(sig_after))
                        self.assertIn(expected_da_reset, str(sig_after))

                pruned_2h = quota.list_member_modes(path=self.path, now=t_after_2h, prune=True)
                self.assertCountEqual(pruned_2h["expired_pruned"], ["deepseek", "codex"])
                # Normalized back to flat single-slot direct_author records
                for mid in ("deepseek", "codex"):
                    self.assertEqual(pruned_2h["active"][mid]["mode"], "direct_author")
                    self.assertNotIn("modes", pruned_2h["active"][mid])
                    self.assertNotIn("pm_mode", pruned_2h["active"][mid])

            # At 4h+1s both slots have expired and are completely pruned
            t_after_4h = self.now + timedelta(hours=4, seconds=1)
            with patch.object(quota, "_now", side_effect=lambda value: value or t_after_4h):
                self.assertIsNone(quota.is_pm_direct_author_active("deepseek", path=self.path, now=t_after_4h))
                self.assertIsNone(quota.is_pm_direct_author_active("codex", path=self.path, now=t_after_4h))
                pruned_4h = quota.list_member_modes(path=self.path, now=t_after_4h, prune=True)
                self.assertEqual(pruned_4h["active"], {})

            # 4. Independent clearing on dual-slot records
            quota.set_member_mode("codex", "high_quality", duration="2h", path=self.path, now=self.now)
            quota.set_member_mode("codex", "direct_author", duration="4h", path=self.path, now=self.now)
            quota.set_member_mode("deepseek", "direct_author", duration="4h", path=self.path, now=self.now)
            quota.set_member_mode("deepseek", "high_quality", duration="2h", path=self.path, now=self.now)

            # 4a. Single-member cost_effective clears ONLY high_quality, keeping direct_author alive
            ce_single = quota.set_member_mode("codex", "cost_effective", path=self.path, now=self.now)
            self.assertTrue(ce_single["removed"])
            _, codex_after_ce = dispatch.build_cli_command("codex_rw", "PROMPT", "/fake/codex", task_profile="technical_plan")
            self.assertEqual((codex_after_ce["model"], codex_after_ce["effective_effort"]), ("gpt-5", "medium"))
            self.assertIsNotNone(quota.is_pm_direct_author_active("codex", path=self.path, now=self.now))

            # Re-enable codex high_quality (dual-active again), then bulk `all` -> cost_effective
            quota.set_member_mode("codex", "high_quality", duration="2h", path=self.path, now=self.now)
            bulk_ce = quota.set_member_mode("all", "cost_effective", path=self.path, now=self.now)
            self.assertTrue(bulk_ce["removed"])
            self.assertCountEqual(bulk_ce["cleared_members"], ["codex", "deepseek"])
            # Both codex and deepseek revert to cost_effective AND both retain direct_author!
            _, codex_after_all = dispatch.build_cli_command("codex_rw", "PROMPT", "/fake/codex", task_profile="technical_plan")
            self.assertEqual(codex_after_all["model"], "gpt-5")
            _, ds_after_all = dispatch.build_deepseek_command("/fake/deepseek", task_profile="visual_acceptance")
            self.assertEqual(ds_after_all["effective_effort"], "low")
            self.assertIsNotNone(quota.is_pm_direct_author_active("codex", path=self.path, now=self.now))
            self.assertIsNotNone(quota.is_pm_direct_author_active("deepseek", path=self.path, now=self.now))

            # Clear codex direct_author via pm_only
            pm_only_codex = quota.set_member_mode("codex", "pm_only", path=self.path, now=self.now)
            self.assertTrue(pm_only_codex["removed"])
            self.assertIsNone(quota.is_pm_direct_author_active("codex", path=self.path, now=self.now))

            # 4b. Reverse clearing: deepseek dual-active -> pm_only clears ONLY direct_author, high_quality stays alive!
            quota.set_member_mode("deepseek", "high_quality", duration="2h", path=self.path, now=self.now)
            self.assertIsNotNone(quota.is_pm_direct_author_active("deepseek", path=self.path, now=self.now))
            pm_only_ds = quota.set_member_mode("deepseek", "pm_only", path=self.path, now=self.now)
            self.assertTrue(pm_only_ds["removed"])
            self.assertIsNone(quota.is_pm_direct_author_active("deepseek", path=self.path, now=self.now))
            _, ds_still_hq = dispatch.build_deepseek_command("/fake/deepseek", task_profile="visual_acceptance")
            self.assertEqual((ds_still_hq["effective_effort"], ds_still_hq.get("member_mode")), ("high", "high_quality"))
            active_ds_flat = quota.list_member_modes(path=self.path, now=self.now, prune=False)["active"]["deepseek"]
            self.assertEqual(active_ds_flat["mode"], "high_quality")
            self.assertNotIn("modes", active_ds_flat)

    def test_pi_dispatch_auto_cooldown_uses_only_trusted_provider_errors(self):
        import subprocess
        from cowork import sessions as sessions_mod

        sid = "11111111-1111-4111-8111-111111111111"
        session_ev = json.dumps({"type": "session", "id": sid})
        tool_jsonl = "\n".join([
            session_ev,
            json.dumps({"type": "tool_execution_end", "toolName": "read",
                        "result": "HTTP 429 Too Many Requests. Resets at 2026-12-10T15:00:00+08:00"}),
            json.dumps({"type": "message_end", "message": {
                "role": "toolResult",
                "content": [{"type": "text", "text": "OpenAI usage limit reached. Resets at 2026-12-10T15:00:00+08:00"}],
            }}),
        ])
        echo_and_fields_jsonl = "\n".join([
            tool_jsonl,
            json.dumps({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "stop",
                "content": [{"type": "text", "text": "只读回显: HTTP 429 Too Many Requests. Try again in 17 minutes."}],
            }}),
            json.dumps({"type": "error", "text": "HTTP 429 Too Many Requests", "error": {
                "message": "Socket hang up",
                "content": "HTTP 429 Too Many Requests. Try again in 17 minutes.",
                "history": "OpenAI usage limit reached",
            }}),
        ])
        historical_jsonl = "\n".join([
            session_ev,
            json.dumps({"type": "error", "error": "HTTP 429 Too Many Requests. Try again in 17 minutes."}),
            json.dumps({"type": "auto_retry_start", "error": "HTTP 429 Too Many Requests. Try again in 17 minutes."}),
            json.dumps({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "error",
                "errorMessage": "HTTP 429 Too Many Requests. Try again in 17 minutes.", "content": [],
            }}),
            json.dumps({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "retried ok"}],
            }}),
            json.dumps({"type": "error", "error": "Command exited with code 2"}),
        ])
        resume_cwd = str(Path(self.temp.name).resolve())
        resume_file = Path(self.temp.name) / f"sess_{sid}.jsonl"
        resume_file.write_text(json.dumps({"type": "session", "id": sid, "cwd": resume_cwd}) + "\n", encoding="utf-8")
        _, seed_meta = dispatch.build_cli_command(
            "gemini_pi", "seed", "/fake/gemini_pi", task_kind="research", task_profile="research",
        )

        cases = (
            ("neg-downgrade", tool_jsonl + "\n" + json.dumps({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "error",
                "errorMessage": "Requested model (gemini-flash) unavailable [MODEL_DOWNGRADE_REJECTED]", "content": [],
            }}), "", "[MODEL_DOWNGRADE_REJECTED]", None, False),
            ("neg-tool-spilled", tool_jsonl, "", "exit=1", None, False),
            ("neg-resume-tool", tool_jsonl, "", "续接失败", None, True),
            ("neg-body-echo-and-fields", echo_and_fields_jsonl, "", "exit=1", None, False),
            ("neg-historical-errors", historical_jsonl, "", "exit=1", None, False),
            ("pos-assistant-errmsg", tool_jsonl + "\n" + json.dumps({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "error",
                "errorMessage": "HTTP 429 Too Many Requests. Resets at 2026-12-10T11:30:00+08:00", "content": [],
            }}), "", "429", "2026-12-10T11:30:00+08:00", False),
            ("pos-top-error-str", tool_jsonl + "\n" + json.dumps({
                "type": "error", "error": "HTTP 429 Too Many Requests. Try again in 17 minutes.",
            }), "", "exit=1", "2026-12-10T10:17:00+08:00", False),
            ("pos-top-error-dict-message", tool_jsonl + "\n" + json.dumps({
                "type": "error", "error": {"message": "HTTP 429 Too Many Requests. Try again in 17 minutes."},
            }), "", "exit=1", "2026-12-10T10:17:00+08:00", False),
            ("pos-resume-top-error-errmsg-reset", tool_jsonl + "\n" + json.dumps({
                "type": "error", "error": {"errorMessage": "HTTP 429 Too Many Requests", "resetAt": "2026-12-10T11:45:00+08:00"},
            }), "", "续接失败", "2026-12-10T11:45:00+08:00", True),
            ("pos-stderr", tool_jsonl, "Error: HTTP 429 Too Many Requests. Resets at 2026-12-10T12:00:00+08:00",
             "exit=1", "2026-12-10T12:00:00+08:00", False),
            ("pos-plaintext", "Error: You've hit your usage limit. Resets at 2026-12-10T13:15:00+08:00", "",
             "exit=1", "2026-12-10T13:15:00+08:00", False),
        )

        with patch.object(quota, "COOLDOWN_FILE", self.path), \
             patch.object(quota, "_now", side_effect=lambda value: value or self.now), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/gemini_pi"), \
             patch.object(dispatch, "_run_command") as run_cmd:
            for name, stdout, stderr, snippet, expected_reset, resume in cases:
                with self.subTest(case=name):
                    task_id = f"test-pi-{name}"
                    if resume:
                        sessions_mod.record_task_session(
                            task_id, member="gemini_pi", worker_member="gemini_pi",
                            protocol="pi", mode="default", cwd=resume_cwd, session_id=sid, role="author",
                            model=seed_meta["model"], effort=seed_meta["effective_effort"],
                            status="completed", session_file=str(resume_file),
                        )
                    run_cmd.return_value = subprocess.CompletedProcess(
                        args=["gemini_pi"], returncode=1, stdout=stdout, stderr=stderr,
                    )
                    out = dispatch.dispatch_cli(
                        "gemini_pi", "run", cwd=resume_cwd,
                        task_id=task_id, task_kind="research", task_profile="research",
                    )
                    self.assertIn(snippet, out)
                    active = quota.list_cooldowns(path=self.path, now=self.now, prune=False)["active"]
                    if expected_reset is None:
                        self.assertNotIn("[auto-cooldown:", out)
                        self.assertEqual(active, {})
                    else:
                        self.assertIn("[auto-cooldown:", out)
                        self.assertEqual(active["gemini_pi"]["reset_at"], expected_reset)
                        quota.clear_cooldown("gemini_pi", path=self.path)

    def test_google_gemini_quota_exhausted_replay_filtering_recovery_and_negatives(self):
        import subprocess
        from datetime import timedelta

        trace_err = (
            "[ERROR] gemini_pi Google Gemini quota exhausted for this account. "
            "Please wait for your usage window to reset or try gemini-2.5-flash."
        )
        raw_provider_err = (
            "Google Gemini quota exhausted for this account. "
            "Please wait for your usage window to reset or try gemini-2.5-flash."
        )
        for sample in (
            trace_err,
            raw_provider_err,
            "google gemini quota exhausted",
            "GOOGLE GEMINI QUOTA EXHAUSTED",
            '{"error": {"code": "QUOTA_EXHAUSTED", "message": "Google Gemini quota exhausted for this account."}}',
            "Error: [gemini-app] quota-exhausted",
            "Gemini quota is exhausted for this account",
            "Account quota has been exhausted",
            "Error: out of quota",
            "Error: You've hit your usage limit",
        ):
            with self.subTest(positive=sample):
                self.assertIsNotNone(quota.detect_quota_exhaustion(sample))

        for sample in (
            "Google Gemini quota not exhausted",
            "Google Gemini quota is not exhausted",
            "Google Gemini quota hasn't been exhausted",
            "not quota exhausted",
            "not Google Gemini quota exhausted",
            "no quota exhausted",
            "non-quota-exhausted",
            "non_quota_exhausted",
            "quota unexhausted",
            "Please wait for your usage window to reset or try gemini-2.5-flash.",
            "Requested model (gemini-pro) unavailable [MODEL_DOWNGRADE_REJECTED]",
            "Model gemini-pro unavailable, fallback to gemini-2.5-flash",
            "成员 gemini_pi 处于额度冷却期，预计 11:00 恢复",
            "[auto-cooldown: 已自动登记 gemini_pi 冷却至 2026-12-10T11:00:00+08:00]",
        ):
            with self.subTest(negative=sample):
                self.assertIsNone(quota.detect_quota_exhaustion(sample))

        with patch.dict("os.environ", {"COWORK_QUOTA_FILE": str(self.path)}), \
             patch.object(quota, "COOLDOWN_FILE", self.path), \
             patch.object(quota, "_now", side_effect=lambda value: value or self.now):
            recorded = quota.auto_record_cooldown(
                "gemini_pi", trace_err, path=self.path, now=self.now,
            )
            self.assertIsNotNone(recorded)
            self.assertEqual(recorded["member"], "gemini_pi")
            expected_reset = (self.now + timedelta(minutes=quota.DEFAULT_AUTO_COOLDOWN_MINUTES)).isoformat()
            self.assertEqual(recorded["reset_at"], expected_reset)

            with self.assertRaisesRegex(ValueError, "额度冷却中"):
                quota.check_available("gemini_pi", path=self.path, now=self.now)

            avail = quota.member_availability(path=self.path, now=self.now)
            self.assertEqual(avail["gemini_pi"]["state"], "cooldown")
            self.assertFalse(avail["gemini_pi"]["available"])
            routing = quota.live_routing(availability=avail)
            self.assertIn("gemini_pi", routing["research"]["unavailable"])
            self.assertNotIn("gemini_pi", routing["research"]["available"])
            rev_ids = [item["id"] for item in quota.live_review_candidates(availability=avail)]
            self.assertNotIn("gemini_pi", rev_ids)
            fb_members = [item["member"] for item in quota.fallback_candidates("codex_ro", task_kind="research", availability=avail)]
            self.assertNotIn("gemini_pi", fb_members)

            with patch.object(dispatch.subprocess, "run") as run_mock:
                blocked = dispatch.dispatch_cli(
                    "gemini_pi", "check", task_id="test-gemini-blocked",
                    task_kind="research", task_profile="research",
                )
                run_mock.assert_not_called()
            self.assertIn("额度冷却中", blocked)

            after_reset = self.now + timedelta(minutes=quota.DEFAULT_AUTO_COOLDOWN_MINUTES, seconds=1)
            pruned = quota.list_cooldowns(path=self.path, now=after_reset, prune=True)
            self.assertEqual(pruned["expired_pruned"], ["gemini_pi"])
            self.assertEqual(pruned["active"], {})
            quota.check_available("gemini_pi", path=self.path, now=after_reset)
            avail_after = quota.member_availability(path=self.path, now=after_reset)
            self.assertEqual(avail_after["gemini_pi"]["state"], "available")
            self.assertTrue(avail_after["gemini_pi"]["available"])

            grok_rec = quota.auto_record_cooldown(
                "grok_ro",
                "Error: You've hit your usage limit. Try again in 30 minutes.",
                path=self.path,
                now=self.now,
            )
            self.assertIsNotNone(grok_rec)
            self.assertEqual(grok_rec["member"], "grok")
            self.assertEqual(grok_rec["reset_at"], (self.now + timedelta(minutes=30)).isoformat())
            quota.clear_cooldown("grok", path=self.path)

            sid = "22222222-2222-4222-8222-222222222222"
            session_ev = json.dumps({"type": "session", "id": sid})
            untrusted_tool = "\n".join([
                session_ev,
                json.dumps({"type": "tool_execution_end", "toolName": "read", "result": raw_provider_err}),
                json.dumps({"type": "message_end", "message": {
                    "role": "toolResult", "content": [{"type": "text", "text": trace_err}],
                }}),
                json.dumps({"type": "message_end", "message": {
                    "role": "assistant", "stopReason": "stop",
                    "content": [{"type": "text", "text": f"引用错误: {raw_provider_err}"}],
                }}),
            ])
            trusted_assistant_err = "\n".join([
                session_ev,
                json.dumps({"type": "message_end", "message": {
                    "role": "assistant", "stopReason": "error",
                    "errorMessage": raw_provider_err, "content": [],
                }}),
            ])
            with patch.object(dispatch, "resolve_bin", return_value="/fake/gemini_pi"), \
                 patch.object(dispatch, "_run_command") as run_cmd:
                run_cmd.return_value = subprocess.CompletedProcess(
                    args=["gemini_pi"], returncode=1, stdout=untrusted_tool, stderr="",
                )
                neg_out = dispatch.dispatch_cli(
                    "gemini_pi", "run", cwd=self.temp.name,
                    task_id="test-gemini-untrusted", task_kind="research", task_profile="research",
                )
                self.assertNotIn("[auto-cooldown:", neg_out)
                self.assertEqual(quota.list_cooldowns(path=self.path, now=self.now, prune=False)["active"], {})

                run_cmd.return_value = subprocess.CompletedProcess(
                    args=["gemini_pi"], returncode=1, stdout=trusted_assistant_err, stderr="",
                )
                pos_out = dispatch.dispatch_cli(
                    "gemini_pi", "run", cwd=self.temp.name,
                    task_id="test-gemini-trusted", task_kind="research", task_profile="research",
                )
                self.assertIn("[auto-cooldown:", pos_out)
                active_after = quota.list_cooldowns(path=self.path, now=self.now, prune=False)["active"]
                self.assertEqual(active_after["gemini_pi"]["reset_at"], expected_reset)

    def test_detect_quota_exhaustion_negation_429_and_mixed_text_boundaries(self):
        negatives = (
            "not quota exceeded",
            "no rate limit exceeded",
            "not resource exhausted",
            "本次未触发限流，额度正常",
            "line 429 rate=0.5",
            "usage limit is 100",
            "not HTTP 429 Too Many Requests",
            "did not hit your usage limit",
            "you haven't hit your usage limit",
            "row 429 limit=100",
            "processed 429 items, rate=12/s",
            "daily usage limit: 500 requests",
            "并未超出配额",
            "没有触发限流",
            "不存在额度不足",
        )
        for i, msg in enumerate(negatives):
            with self.subTest(negative=msg):
                self.assertIsNone(quota.detect_quota_exhaustion(msg))
                isolated = Path(self.temp.name) / f"neg_{i}.json"
                rec = quota.auto_record_cooldown("gemini_pi", msg, path=isolated, now=self.now)
                self.assertIsNone(rec)
                self.assertFalse(isolated.exists())

        positives = (
            "HTTP 429 Too Many Requests",
            "You've hit your usage limit. Try again in 5h.",
            "Google Gemini quota exhausted for this account.",
            "not quota exceeded. But HTTP 429 Too Many Requests",
            "resource_exhausted",
            "触发限流",
            "not quota exceeded; later quota exceeded",
            "先前未触发限流，但刚刚触发限流",
            "没额度，触发限流",
            "没额度了，额度已用尽",
            "账号没额度导致额度不足",
            "HTTP/1.1 429 Too Many Requests",
            '{"status": 429, "error": "rate_limit_exceeded"}',
            "Error 429: quota exceeded",
            "429 额度已用尽",
            "OpenAI usage limit reached. Resets at 2026-12-10T15:00:00+08:00",
        )
        for i, msg in enumerate(positives):
            with self.subTest(positive=msg):
                self.assertIsNotNone(quota.detect_quota_exhaustion(msg))
                isolated = Path(self.temp.name) / f"pos_{i}.json"
                rec = quota.auto_record_cooldown("gemini_pi", msg, path=isolated, now=self.now)
                self.assertIsNotNone(rec)
                self.assertTrue(isolated.exists())


if __name__ == "__main__":
    unittest.main()
