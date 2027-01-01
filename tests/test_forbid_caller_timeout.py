"""Regression tests for policies.forbid_caller_timeout_sec fail-closed enforcement."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import budget, config, dispatch, mcp_server, monitor, quota, reviews, sessions


EXPECTED_TIMEOUT_POLICY_ERROR = (
    "中台策略 forbid_caller_timeout_sec=true 已全局禁用人为超时上限："
    "严禁传入 timeout_sec，请省略该参数（保持 None）让成员自然跑完"
)


class ForbidCallerTimeoutPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("cowork.host_dispatch.protected_client", return_value=False))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_root = Path(self.tmp.name)
        for patcher in (
            patch.object(reviews, "STATE_DIR", self.state_root / "reviews_state"),
            patch.object(sessions, "BINDINGS_FILE", self.state_root / "main_sessions" / "bindings.json"),
            patch.object(sessions, "TASK_SESSIONS_FILE", self.state_root / "sessions" / "task_sessions.json"),
            patch.object(budget, "LEDGER_FILE", self.state_root / "usage" / "ledger.jsonl"),
            patch.object(quota, "COOLDOWN_FILE", self.state_root / "quota_cooldowns.json"),
            patch.object(monitor, "MONITOR_DIR", self.state_root / "monitor"),
            patch.dict(
                os.environ,
                {
                    "COWORK_ACTIVE_PM": "antigravity",
                    "COWORK_MONITOR_DIR": str(self.state_root / "monitor"),
                    "COWORK_TERMINAL_AUTO_OPEN": "0",
                },
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        sessions.set_active_main(("antigravity", "timeout-policy-main"))

    def test_real_default_team_json_enables_forbid_caller_timeout_sec(self) -> None:
        team = config.load_team()
        self.assertIs(team["policies"].get("forbid_caller_timeout_sec"), True)
        self.assertEqual(dispatch.FORBID_CALLER_TIMEOUT_ERROR, EXPECTED_TIMEOUT_POLICY_ERROR)

        for invalid_value in ("true", 1, 0, None, []):
            with self.subTest(invalid_value=invalid_value):
                bad_team = copy.deepcopy(team)
                bad_team["policies"]["forbid_caller_timeout_sec"] = invalid_value
                bad_path = self.state_root / "bad_team.json"
                bad_path.write_text(json.dumps(bad_team, ensure_ascii=False), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "forbid_caller_timeout_sec must be a boolean"):
                    config.load_team(bad_path)

    def test_default_team_json_rejects_caller_timeout_sec_fail_closed(self) -> None:
        with patch.object(dispatch, "resolve_bin", return_value="/fake/bin") as resolve_mock, \
             patch.object(dispatch, "_run_command") as run_mock, \
             patch.object(reviews, "_spawn_job") as spawn_mock, \
             patch.object(reviews.subprocess, "Popen") as popen_mock:
            # 1. validate_cli_dispatch (standard CLI + DEEPSEEK channel)
            for member in ("codex_ro", "deepseek_ro"):
                with self.subTest(entry="validate_cli_dispatch", member=member):
                    with self.assertRaises(ValueError) as ctx:
                        dispatch.validate_cli_dispatch(
                            member,
                            "review patch",
                            task_kind="doc_review",
                            task_profile="doc_review",
                            timeout_sec=480,
                        )
                    self.assertEqual(str(ctx.exception), EXPECTED_TIMEOUT_POLICY_ERROR)

            # 2. validate_deepseek_dispatch
            with self.assertRaises(ValueError) as deepseek_ctx:
                dispatch.validate_deepseek_dispatch(
                    "review patch",
                    author="codex",
                    task_kind="doc_review",
                    task_profile="doc_review",
                    timeout_sec=480,
                )
            self.assertEqual(str(deepseek_ctx.exception), EXPECTED_TIMEOUT_POLICY_ERROR)

            # 3. dispatch_cli (standard CLI + DEEPSEEK channel)
            for member in ("codex_ro", "deepseek_ro"):
                with self.subTest(entry="dispatch_cli", member=member):
                    res = dispatch.dispatch_cli(
                        member,
                        "review patch",
                        cwd=str(self.state_root),
                        task_kind="doc_review",
                        task_profile="doc_review",
                        timeout_sec=480,
                    )
                    self.assertEqual(res, f"[ERROR] {EXPECTED_TIMEOUT_POLICY_ERROR}")

            # 4. dispatch_deepseek
            deepseek_res = dispatch.dispatch_deepseek(
                "review patch",
                cwd=str(self.state_root),
                author="codex",
                task_kind="doc_review",
                task_profile="doc_review",
                timeout_sec=480,
            )
            self.assertEqual(deepseek_res, f"[ERROR] {EXPECTED_TIMEOUT_POLICY_ERROR}")

            # 5. reviews.start_job (cli + deepseek)
            cli_job = reviews.start_job(
                "cli",
                member="codex_ro",
                prompt="review patch",
                cwd=str(self.state_root),
                task_kind="doc_review",
                task_profile="doc_review",
                timeout_sec=480,
            )
            self.assertEqual(cli_job, {"error": EXPECTED_TIMEOUT_POLICY_ERROR})

            deepseek_job = reviews.start_job(
                "deepseek",
                task="review patch",
                cwd=str(self.state_root),
                author="codex",
                task_kind="doc_review",
                task_profile="doc_review",
                timeout_sec=480,
            )
            self.assertEqual(deepseek_job, {"error": EXPECTED_TIMEOUT_POLICY_ERROR})

            # 6. MCP server wrappers
            mcp_cli = asyncio.run(
                mcp_server.dispatch_cli(
                    "codex_ro",
                    "review patch",
                    cwd=str(self.state_root),
                    task_kind="doc_review",
                    task_profile="doc_review",
                    timeout_sec=480,
                )
            )
            self.assertEqual(mcp_cli, f"[ERROR] {EXPECTED_TIMEOUT_POLICY_ERROR}")

            mcp_deepseek = asyncio.run(
                mcp_server.dispatch_deepseek(
                    "review patch",
                    cwd=str(self.state_root),
                    author="codex",
                    task_kind="doc_review",
                    task_profile="doc_review",
                    timeout_sec=480,
                )
            )
            self.assertEqual(mcp_deepseek, f"[ERROR] {EXPECTED_TIMEOUT_POLICY_ERROR}")

            mcp_cli_job = asyncio.run(
                mcp_server.start_cli_job(
                    "codex_ro",
                    "review patch",
                    cwd=str(self.state_root),
                    task_kind="doc_review",
                    task_profile="doc_review",
                    timeout_sec=480,
                )
            )
            self.assertEqual(mcp_cli_job, {"error": EXPECTED_TIMEOUT_POLICY_ERROR})

            mcp_deepseek_job = asyncio.run(
                mcp_server.start_deepseek_job(
                    "review patch",
                    cwd=str(self.state_root),
                    author="codex",
                    task_kind="doc_review",
                    task_profile="doc_review",
                    timeout_sec=480,
                )
            )
            self.assertEqual(mcp_deepseek_job, {"error": EXPECTED_TIMEOUT_POLICY_ERROR})

            resolve_mock.assert_not_called()
            run_mock.assert_not_called()
            spawn_mock.assert_not_called()
            popen_mock.assert_not_called()
            self.assertEqual(budget.summarize()["totals"]["calls"], 0)

    def test_default_team_json_allows_omitted_timeout_sec_none(self) -> None:
        team, specs, command, meta = dispatch.validate_cli_dispatch(
            "codex_ro",
            "review patch",
            task_kind="doc_review",
            task_profile="doc_review",
        )
        self.assertIs(team["policies"]["forbid_caller_timeout_sec"], True)
        self.assertIn("codex_ro", specs)
        self.assertTrue(command)
        self.assertEqual(meta["effective_effort"], "medium")

        instruction, deepseek_team = dispatch.validate_deepseek_dispatch(
            "review patch",
            author="codex",
            task_kind="doc_review",
            task_profile="doc_review",
        )
        self.assertEqual(instruction, "review patch")
        self.assertIs(deepseek_team["policies"]["forbid_caller_timeout_sec"], True)

        observed_timeouts: list[int | None] = []

        def fake_run_command(cmd, **kwargs):
            observed_timeouts.append(kwargs.get("timeout_sec"))
            if "-o" in cmd:
                output_file = Path(cmd[cmd.index("-o") + 1])
                output_file.write_text("CODEX_OK", encoding="utf-8")
                stdout = "\n".join([
                    json.dumps({"type": "thread.started", "thread_id": "22222222-2222-4222-8222-222222222222"}),
                    json.dumps({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 2}}),
                ]) + "\n"
                return subprocess.CompletedProcess(cmd, 0, stdout, "")
            deepseek_stdout = json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": "DEEPSEEK_OK"}) + "\n"
            return subprocess.CompletedProcess(cmd, 0, deepseek_stdout, "")

        with patch.object(dispatch, "resolve_bin", return_value="/fake/bin"), \
             patch.object(dispatch, "_run_command", side_effect=fake_run_command):
            cli_out = dispatch.dispatch_cli(
                "codex_ro",
                "review patch",
                cwd=str(self.state_root),
                task_kind="doc_review",
                task_profile="doc_review",
            )
            deepseek_out = dispatch.dispatch_deepseek(
                "review patch",
                cwd=str(self.state_root),
                author="codex",
                task_kind="doc_review",
                task_profile="doc_review",
            )
        self.assertEqual(cli_out, "CODEX_OK")
        self.assertEqual(deepseek_out, "DEEPSEEK_OK")
        self.assertEqual(observed_timeouts, [None, None])

        spawn_limits: list[int | None] = []

        def fake_spawn(payload_data, limit, **kwargs):
            spawn_limits.append(limit)
            return f"job-{len(spawn_limits)}", None

        with patch.object(reviews, "_spawn_job", side_effect=fake_spawn):
            started_cli = reviews.start_job(
                "cli",
                member="codex_ro",
                prompt="review patch",
                cwd=str(self.state_root),
                task_kind="doc_review",
                task_profile="doc_review",
            )
            started_deepseek = reviews.start_job(
                "deepseek",
                task="review patch",
                cwd=str(self.state_root),
                author="codex",
                task_kind="doc_review",
                task_profile="doc_review",
            )
        self.assertEqual(started_cli["job_id"], "job-1")
        self.assertEqual(started_deepseek["job_id"], "job-2")
        self.assertEqual(spawn_limits, [None, None])

    def test_explicit_false_fixture_preserves_legacy_timeout_and_positive_int_checks(self) -> None:
        relaxed_team = config.load_team()
        relaxed_team["policies"]["forbid_caller_timeout_sec"] = False

        with patch.object(dispatch, "load_team", return_value=relaxed_team), \
             patch.object(reviews, "_spawn_job", return_value=("job-ok", None)):
            dispatch.validate_cli_dispatch(
                "codex_ro",
                "review patch",
                task_kind="doc_review",
                task_profile="doc_review",
                timeout_sec=480,
            )
            dispatch.validate_deepseek_dispatch(
                "review patch",
                author="codex",
                task_kind="doc_review",
                task_profile="doc_review",
                timeout_sec=480,
            )
            ok_job = reviews.start_job(
                "cli",
                member="codex_ro",
                prompt="review patch",
                cwd=str(self.state_root),
                task_kind="doc_review",
                task_profile="doc_review",
                timeout_sec=480,
            )
            self.assertEqual(ok_job["job_id"], "job-ok")

            for bad in (0, -5, True):
                with self.subTest(bad=bad):
                    with self.assertRaisesRegex(ValueError, "正整数"):
                        dispatch.validate_cli_dispatch(
                            "codex_ro",
                            "review patch",
                            task_kind="doc_review",
                            task_profile="doc_review",
                            timeout_sec=bad,  # type: ignore[arg-type]
                        )
                    with self.assertRaisesRegex(ValueError, "正整数"):
                        dispatch.validate_deepseek_dispatch(
                            "review patch",
                            author="codex",
                            task_kind="doc_review",
                            task_profile="doc_review",
                            timeout_sec=bad,  # type: ignore[arg-type]
                        )
                    bad_cli = dispatch.dispatch_cli(
                        "codex_ro",
                        "review patch",
                        cwd=str(self.state_root),
                        task_kind="doc_review",
                        task_profile="doc_review",
                        timeout_sec=bad,  # type: ignore[arg-type]
                    )
                    self.assertIn("正整数", bad_cli)
                    bad_job = reviews.start_job(
                        "cli",
                        member="codex_ro",
                        prompt="review patch",
                        cwd=str(self.state_root),
                        task_kind="doc_review",
                        task_profile="doc_review",
                        timeout_sec=bad,
                    )
                    self.assertIn("正整数", bad_job["error"])


if __name__ == "__main__":
    unittest.main()
