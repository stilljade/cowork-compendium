from __future__ import annotations

import io
import json
import shlex
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from cowork import cli, config, dispatch, quota
from cowork.adapters import codex as codex_mod
from tests._helpers import patch_unpaused_team


class SpeedTierTestBase(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "quota.json"
        self.now = datetime.fromisoformat("2027-01-01T10:00:00+08:00")
        self.team = config.load_team()
        self.enterContext(patch.object(quota, "COOLDOWN_FILE", self.path))
        self.enterContext(patch.object(quota, "_now", side_effect=lambda value: value or self.now))
        self.enterContext(patch.dict("os.environ", {"CODEX_HOME": str(self.root / "codex-home")}))

    def raw_quota(self) -> dict:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def set_priority(self, duration: str = "2h", **kwargs) -> dict:
        return quota.set_member_speed_tier(
            "codex", "priority", duration=duration, reason="speed-test",
            path=self.path, now=self.now, **kwargs,
        )

    def assert_charged_service_flag(self, command: list[str], tier: str) -> None:
        expected = ["-c", f'service_tier="{tier}"']
        positions = [
            index for index in range(len(command) - 1)
            if command[index:index + 2] == expected
        ]
        self.assertEqual(len(positions), 1, command)


class SpeedTierApiTests(SpeedTierTestBase):
    def test_set_get_clear_priority(self):
        result = self.set_priority()
        self.assertTrue(result["ok"])
        self.assertEqual(result["member"], "codex")
        self.assertEqual(result["tier"], "priority")
        self.assertEqual(result["fallback_tier"], "default")
        self.assertEqual(result["reset_at"], (self.now + timedelta(hours=2)).isoformat())
        self.assertEqual(result["reason"], "speed-test")
        self.assertEqual(result["recorded_at"], self.now.isoformat())

        raw = self.raw_quota()
        self.assertEqual(
            raw["speed_tiers"]["codex"],
            {
                "tier": "priority",
                "reset_at": result["reset_at"],
                "fallback_tier": "default",
                "reason": "speed-test",
                "recorded_at": self.now.isoformat(),
            },
        )
        self.assertEqual(quota.get_member_speed_tier("codex", path=self.path, now=self.now), "priority")
        active = quota.active_speed_tiers(path=self.path, now=self.now)
        self.assertEqual(active["codex"]["tier"], "priority")

        cleared = quota.clear_member_speed_tier("codex", path=self.path, now=self.now)
        self.assertTrue(cleared["ok"])
        self.assertEqual(cleared["member"], "codex")
        self.assertTrue(cleared["removed"])
        self.assertEqual(quota.get_member_speed_tier("codex", path=self.path, now=self.now), "default")
        self.assertEqual(quota.active_speed_tiers(path=self.path, now=self.now), {})
        self.assertFalse(quota.clear_member_speed_tier("codex", path=self.path, now=self.now)["removed"])

    def test_default_tier_clears_override(self):
        self.set_priority()
        result = quota.set_member_speed_tier(
            "codex", "default", path=self.path, now=self.now,
        )
        self.assertEqual(
            result,
            {
                "ok": True,
                "member": "codex",
                "tier": "default",
                "fallback_tier": "default",
                "reset_at": None,
                "removed": True,
            },
        )
        self.assertEqual(quota.get_member_speed_tier("codex", path=self.path, now=self.now), "default")
        second = quota.set_member_speed_tier("codex", "default", path=self.path, now=self.now)
        self.assertFalse(second["removed"])

    def test_alias_and_reset_at_string(self):
        result = quota.set_member_speed_tier(
            "codex_ro", "priority", reset_at="2027-01-01T12:30:00+08:00",
            path=self.path, now=self.now, team=self.team,
        )
        self.assertEqual(result["member"], "codex")
        self.assertEqual(result["reset_at"], "2027-01-01T12:30:00+08:00")
        self.assertEqual(result["tier"], "priority")

    def test_expiration_auto_fallback(self):
        self.set_priority(duration="1h")
        before = self.now + timedelta(minutes=59)
        self.assertEqual(quota.get_member_speed_tier("codex", path=self.path, now=before), "priority")
        self.assertIn("codex", quota.active_speed_tiers(path=self.path, now=before))

        at_expiry = self.now + timedelta(hours=1)
        self.assertEqual(quota.get_member_speed_tier("codex", path=self.path, now=at_expiry), "default")
        self.assertEqual(quota.active_speed_tiers(path=self.path, now=at_expiry), {})
        after = self.now + timedelta(hours=2)
        self.assertEqual(quota.get_member_speed_tier("codex", path=self.path, now=after), "default")

        snap = quota.list_cooldowns(path=self.path, now=at_expiry, prune=True)
        self.assertEqual(snap["speed_tiers"], {})
        self.assertNotIn("speed_tiers", self.raw_quota())

    def test_validation_errors(self):
        with self.assertRaisesRegex(ValueError, "不支持速度档位"):
            quota.set_member_speed_tier("claude", "priority", duration="1h", path=self.path, now=self.now)
        with self.assertRaises(ValueError):
            quota.set_member_speed_tier("no_such_member", "priority", duration="1h", path=self.path, now=self.now)
        with self.assertRaisesRegex(ValueError, "不支持的速度档位"):
            quota.set_member_speed_tier("codex", "fast", duration="1h", path=self.path, now=self.now)
        with self.assertRaisesRegex(ValueError, "必须指定 reset_at 或 duration"):
            quota.set_member_speed_tier("codex", "priority", path=self.path, now=self.now)
        with self.assertRaisesRegex(ValueError, "不能同时指定"):
            quota.set_member_speed_tier(
                "codex", "priority", duration="1h", reset_at="2027-01-01T12:00:00+08:00",
                path=self.path, now=self.now,
            )
        with self.assertRaisesRegex(ValueError, "已过"):
            quota.set_member_speed_tier(
                "codex", "priority", reset_at="2027-01-01T09:00:00+08:00",
                path=self.path, now=self.now,
            )
        with self.assertRaises(ValueError):
            quota.set_member_speed_tier("codex", "priority", duration="bad", path=self.path, now=self.now)
        with self.assertRaises(ValueError):
            quota.clear_member_speed_tier("claude", path=self.path, now=self.now)

    def test_backward_compatible_and_preserves_other_state(self):
        self.path.write_text(
            json.dumps(
                {
                    "cooldowns": {
                        "claude": {
                            "reset_at": "2027-01-01T11:00:00+08:00",
                            "reason": "cd",
                            "recorded_at": self.now.isoformat(),
                        },
                    },
                    "member_modes": {
                        "codex": {
                            "mode": "high_quality",
                            "fallback_mode": "cost_effective",
                            "reset_at": "2027-01-01T12:00:00+08:00",
                            "reason": "mode",
                            "recorded_at": self.now.isoformat(),
                        },
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.assertEqual(quota.active_speed_tiers(path=self.path, now=self.now), {})
        self.assertEqual(quota.get_member_speed_tier("codex", path=self.path, now=self.now), "default")
        self.set_priority()
        raw = self.raw_quota()
        self.assertIn("claude", raw["cooldowns"])
        self.assertEqual(raw["member_modes"]["codex"]["mode"], "high_quality")
        self.assertEqual(raw["speed_tiers"]["codex"]["tier"], "priority")

    def test_orthogonal_to_member_modes(self):
        self.set_priority()
        mode_result = quota.set_member_mode(
            "codex", "high_quality", duration="2h", reason="keep-astra",
            path=self.path, now=self.now,
        )
        self.assertTrue(mode_result["ok"])
        raw = self.raw_quota()
        self.assertEqual(raw["member_modes"]["codex"]["mode"], "high_quality")
        self.assertEqual(raw["speed_tiers"]["codex"]["tier"], "priority")

        quota.clear_member_speed_tier("codex", path=self.path, now=self.now)
        self.assertEqual(quota.get_member_speed_tier("codex", path=self.path, now=self.now), "default")
        self.assertEqual(self.raw_quota()["member_modes"]["codex"]["mode"], "high_quality")

        self.set_priority()
        quota.clear_member_mode("codex", path=self.path, now=self.now)
        self.assertEqual(quota.get_member_speed_tier("codex", path=self.path, now=self.now), "priority")
        self.assertNotIn("codex", self.raw_quota().get("member_modes", {}))

    def test_other_quota_writes_preserve_speed_tiers(self):
        self.set_priority()
        actions = (
            lambda: quota.set_cooldown(
                "claude", "2027-01-01T11:00:00+08:00", "cd",
                path=self.path, now=self.now,
            ),
            lambda: quota.clear_cooldown("claude", path=self.path, now=self.now),
            lambda: quota.set_low_quota(
                "aws_quick", "low", path=self.path, now=self.now,
            ),
            lambda: quota.clear_low_quota("aws_quick", path=self.path, now=self.now),
            lambda: quota.set_member_mode(
                "codex", "high_quality", duration="2h",
                path=self.path, now=self.now,
            ),
            lambda: quota.set_member_paused(
                "codex", True, "维护", force=True, path=self.path,
                now=self.now, team=self.team,
            ),
            lambda: quota.set_member_paused(
                "codex", False, "", force=True, path=self.path,
                now=self.now, team=self.team,
            ),
            lambda: quota.list_cooldowns(path=self.path, now=self.now, prune=True),
            lambda: quota.list_member_modes(path=self.path, now=self.now, prune=True),
            lambda: quota.list_low_quota(path=self.path, now=self.now, prune=True),
        )
        for action in actions:
            with self.subTest(action=action):
                action()
                self.assertEqual(
                    self.raw_quota()["speed_tiers"]["codex"]["tier"], "priority",
                )
                self.assertEqual(
                    quota.get_member_speed_tier("codex", path=self.path, now=self.now),
                    "priority",
                )


class CodexSpeedTierFlagTests(SpeedTierTestBase):
    def test_helper_resolves_tier(self):
        self.assertEqual(
            codex_mod.codex_service_tier_flags("priority"),
            ["-c", 'service_tier="priority"'],
        )
        self.assertEqual(
            codex_mod.codex_service_tier_flags("default"),
            ["-c", 'service_tier="default"'],
        )
        self.assertEqual(
            codex_mod.codex_service_tier_flags(),
            ["-c", 'service_tier="default"'],
        )
        self.set_priority()
        self.assertEqual(
            codex_mod.codex_service_tier_flags(),
            ["-c", 'service_tier="priority"'],
        )
        self.assertEqual(
            codex_mod.codex_service_tier_flags("invalid"),
            ["-c", 'service_tier="priority"'],
        )

    def test_assemble_command_default_when_off(self):
        command = codex_mod.CodexAdapter().assemble_command(
            executable="/fake/codex",
            base_args=["exec", "--skip-git-repo-check", "--sandbox", "read-only"],
            flags=["-m", "gpt-5.4"],
            session_flags=["--json"],
            prompt="PROMPT",
        )
        self.assert_charged_service_flag(command, "default")
        self.assertEqual(sum("service_tier=" in arg for arg in command), 1)
        self.assertLess(
            command.index('service_tier="default"'),
            command.index("-m"),
        )

    def test_assemble_command_priority_when_active(self):
        self.set_priority()
        command = codex_mod.CodexAdapter().assemble_command(
            executable="/fake/codex",
            base_args=["exec", "--skip-git-repo-check", "--sandbox", "read-only"],
            flags=["-m", "gpt-5.4"],
            session_flags=["--json"],
            prompt="PROMPT",
        )
        self.assert_charged_service_flag(command, "priority")
        self.assertNotIn('service_tier="default"', command)

    def test_assemble_command_does_not_duplicate_explicit_override(self):
        for explicit in ("priority", "default"):
            with self.subTest(explicit=explicit):
                command = codex_mod.CodexAdapter().assemble_command(
                    executable="/fake/codex",
                    base_args=["exec"],
                    flags=["-c", f'service_tier="{explicit}"', "-m", "gpt-5.4"],
                    session_flags=[],
                    prompt="PROMPT",
                )
                self.assert_charged_service_flag(command, explicit)
                self.assertEqual(sum("service_tier=" in arg for arg in command), 1)
        self.set_priority()
        command = codex_mod.CodexAdapter().assemble_command(
            executable="/fake/codex",
            base_args=["exec"],
            flags=["-c", 'service_tier="default"'],
            session_flags=[],
            prompt="PROMPT",
        )
        self.assert_charged_service_flag(command, "default")
        self.assertEqual(sum("service_tier=" in arg for arg in command), 1)

    def test_build_cli_command_uses_hub_tier(self):
        command, _ = dispatch.build_cli_command(
            "codex_ro", "PROMPT", "/fake/bin", team=self.team,
            task_kind="code", task_profile="development",
        )
        self.assert_charged_service_flag(command, "default")
        self.set_priority()
        command, _ = dispatch.build_cli_command(
            "codex_ro", "PROMPT", "/fake/bin", team=self.team,
            task_kind="code", task_profile="development",
        )
        self.assert_charged_service_flag(command, "priority")

    def test_build_interactive_command_injects_tier(self):
        sid = "11111111-1111-4111-8111-111111111111"
        adapter = codex_mod.CodexAdapter()
        for resume in (False, True):
            with self.subTest(resume=resume):
                command = adapter.build_interactive_command(
                    executable="/fake/codex",
                    meta={"member": "codex_ro", "model": "gpt-5.4", "effective_effort": "low"},
                    cwd="/tmp/proj",
                    session_id=sid,
                    resume=resume,
                )
                tokens = shlex.split(command.split(" && exec ", 1)[1])
                self.assertIn("-c", tokens)
                self.assertEqual(tokens.count('service_tier="default"'), 1)
                self.assertEqual(sum("service_tier=" in token for token in tokens), 1)
                if resume:
                    self.assertIn(f"resume {sid}", command)
        self.set_priority()
        command = adapter.build_interactive_command(
            executable="/fake/codex",
            meta={"member": "codex_rw", "model": "gpt-5.4", "effective_effort": "high"},
            cwd="/tmp/proj",
            session_id=sid,
            resume=True,
        )
        tokens = shlex.split(command.split(" && exec ", 1)[1])
        self.assertEqual(tokens.count('service_tier="priority"'), 1)
        self.assertEqual(sum("service_tier=" in token for token in tokens), 1)


class SpeedTierCliTests(SpeedTierTestBase):
    def run_cli(self, argv: list[str]) -> tuple[int, dict]:
        out = io.StringIO()
        with patch("sys.stdout", out):
            code = cli.main(argv)
        return code, json.loads(out.getvalue())

    def test_quota_speed_clear_and_status_commands(self):
        code, payload = self.run_cli([
            "quota", "speed", "--member", "codex", "--tier", "priority",
            "--duration", "2h", "--reason", "cli-speed", "--json",
        ])
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["member"], "codex")
        self.assertEqual(payload["tier"], "priority")
        self.assertEqual(payload["fallback_tier"], "default")
        self.assertEqual(payload["reset_at"], (self.now + timedelta(hours=2)).isoformat())

        code, status_payload = self.run_cli(["quota", "status", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(status_payload["speed_tiers"]["codex"]["tier"], "priority")
        self.assertEqual(status_payload["speed_tiers"]["codex"]["reset_at"], payload["reset_at"])

        code, clear_payload = self.run_cli([
            "quota", "clear-speed", "--member", "codex", "--json",
        ])
        self.assertEqual(code, 0)
        self.assertTrue(clear_payload["ok"])
        self.assertTrue(clear_payload["removed"])

        code, status_payload = self.run_cli(["quota", "status", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(status_payload["speed_tiers"], {})

    def test_quota_speed_invalid_member_returns_failure(self):
        code, payload = self.run_cli([
            "quota", "speed", "--member", "claude", "--tier", "priority",
            "--duration", "1h", "--json",
        ])
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        code, payload = self.run_cli([
            "quota", "speed", "--member", "codex", "--tier", "fast",
            "--duration", "1h", "--json",
        ])
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])

    def test_status_json_exposes_speed_tier_fields(self):
        code, payload = self.run_cli(["status", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["speed_tiers"], {})
        self.assertEqual(
            payload["members"]["codex"]["speed_tier"],
            {"tier": "default", "reset_at": None, "fallback_tier": "default"},
        )

        self.set_priority()
        code, payload = self.run_cli(["status", "--json"])
        self.assertEqual(code, 0)
        expected_reset = (self.now + timedelta(hours=2)).isoformat()
        self.assertEqual(payload["speed_tiers"]["codex"]["tier"], "priority")
        self.assertEqual(
            payload["members"]["codex"]["speed_tier"],
            {"tier": "priority", "reset_at": expected_reset, "fallback_tier": "default"},
        )

        quota.clear_member_speed_tier("codex", path=self.path, now=self.now)
        code, payload = self.run_cli(["status", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(
            payload["members"]["codex"]["speed_tier"],
            {"tier": "default", "reset_at": None, "fallback_tier": "default"},
        )


if __name__ == "__main__":
    unittest.main()
