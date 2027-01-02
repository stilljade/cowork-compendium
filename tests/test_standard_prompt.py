"""Unit tests for Code-First standard complex-task prompt injection."""

from __future__ import annotations

import asyncio
import copy
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cowork import config, dispatch, mcp_server, quota, reviews
from tests._helpers import patch_unpaused_team


class StandardPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        patch_unpaused_team(self, headless=True, pm="deepseek")
        self.enterContext(patch.dict(os.environ, COWORK_ACTIVE_PM="deepseek"))
        self.team = config.load_team()
        self.cfg = self.team["dispatch_prompts"]["complex_task_prefix"]
        self.rw_prefix = self.cfg["read_write_prefix"]
        self.ro_prefix = self.cfg["read_only_prefix"]

    def test_team_json_defines_code_first_prompt_truth(self) -> None:
        self.assertIsInstance(self.cfg["enabled"], bool)
        self.assertEqual(
            set(self.cfg["members"]),
            {"agy_worker", "claude", "codex", "deepseek", "aws_quick", "grok", "doubao", "codebuddy"},
        )
        self.assertEqual(set(self.cfg["task_kinds"]), {"doc_review", "second_opinion"})
        for exempt_kind in ("deterministic", "research", "script", "code", "writing", "planning"):
            self.assertNotIn(exempt_kind, self.cfg["task_kinds"])

    def test_read_write_and_read_only_prefix_selection(self) -> None:
        # planning / code / script / writing are exempt from verbose prefix to save tokens
        for kind in ("planning", "code", "script", "writing"):
            self.assertEqual(
                dispatch.apply_standard_prompt("codex_rw", "重构派单模块", task_kind=kind, team=self.team),
                "重构派单模块",
            )

        # Write-capable members get read_write_prefix when read_only=False is explicitly requested
        for member in ("claude", "claude_adb", "codex", "codex_rw"):
            out = dispatch.apply_standard_prompt(
                member, "审阅并修复文档", task_kind="doc_review", read_only=False, team=self.team
            )
            self.assertTrue(out.startswith(self.rw_prefix), f"{member} should get read_write_prefix")
            self.assertTrue(out.endswith("审阅并修复文档"))

        # Read-only members always get read_only_prefix
        for member in ("codex_ro", "deepseek"):
            out = dispatch.apply_standard_prompt(member, "审查架构提案", task_kind="doc_review", team=self.team)
            self.assertTrue(out.startswith(self.ro_prefix), f"{member} should get read_only_prefix")
            self.assertIn("只读权限，严禁修改文件", out)

        # S1 fix: review kinds force read_only_prefix even for write-capable members
        for member in ("codex_rw", "claude", "claude_adb"):
            for kind in ("doc_review", "second_opinion"):
                out = dispatch.apply_standard_prompt(member, "审阅文档", task_kind=kind, team=self.team)
                self.assertTrue(out.startswith(self.ro_prefix), f"{member}/{kind} must get read_only_prefix")

    def test_exempt_kinds_members_probes_and_skip_flag(self) -> None:
        claude_prefix = self.team["dispatch_prompts"]["member_prefixes"]["claude"]
        self.assertEqual(
            dispatch.apply_standard_prompt("claude", "run check", task_kind="deterministic", team=self.team),
            claude_prefix + "\n\nrun check",
        )
        self.assertEqual(
            dispatch.apply_standard_prompt("deepseek", "quick lookup", task_kind="research", team=self.team),
            "quick lookup",
        )
        self.assertEqual(
            dispatch.apply_standard_prompt("antigravity", "coord", task_kind="planning", team=self.team),
            "coord",
        )
        self.assertEqual(
            dispatch.apply_standard_prompt("codex_ro", "仅回复 GEMINI_BRIDGE_OK", task_kind="doc_review", team=self.team),
            "仅回复 GEMINI_BRIDGE_OK",
        )
        self.assertEqual(
            dispatch.apply_standard_prompt(
                "claude", "重构派单模块", task_kind="code", skip_standard_prompt=True, team=self.team
            ),
            "重构派单模块",
        )

    def test_gemini_pi_member_prefix_is_injected_once(self) -> None:
        prefix = self.team["dispatch_prompts"]["member_prefixes"]["gemini_pi"]
        out = dispatch.apply_standard_prompt(
            "gemini_pi", "完成任务", task_kind="planning", team=self.team
        )
        self.assertTrue(out.startswith(prefix))
        self.assertTrue(out.endswith("完成任务"))
        twice = dispatch.apply_standard_prompt(
            "gemini_pi", out, task_kind="planning", team=self.team
        )
        self.assertEqual(twice, out)
        self.assertEqual(
            dispatch.apply_standard_prompt(
                "gemini_pi", "完成任务", task_kind="planning",
                skip_standard_prompt=True, team=self.team,
            ),
            "完成任务",
        )

    def test_idempotent_and_cross_mode_prefix_normalization(self) -> None:
        # Custom manual marker stays intact without double prefix
        already = (
            "基于实际证据，从专业角度来评价，用你自己的话重述你认为我的目标是什么，"
            "以及我试图解决的问题是什么，并且帮我解决我的问题。\n请评审以下方案"
        )
        self.assertEqual(
            dispatch.apply_standard_prompt("codex_ro", already, task_kind="planning", team=self.team),
            already,
        )
        # Same-mode repeat is idempotent
        ro_once = dispatch.apply_standard_prompt("deepseek", "审阅第80章", task_kind="doc_review", team=self.team)
        ro_twice = dispatch.apply_standard_prompt("deepseek", ro_once, task_kind="doc_review", team=self.team)
        self.assertEqual(ro_once, ro_twice)

        # S2 fix: cross-mode reuse normalizes RO -> RW and RW -> RO
        ro_to_rw = dispatch.apply_standard_prompt(
            "codex_rw", ro_once, task_kind="doc_review", read_only=False, team=self.team
        )
        self.assertTrue(ro_to_rw.startswith(self.rw_prefix))
        self.assertNotIn("只读权限，严禁修改文件", ro_to_rw)
        self.assertTrue(ro_to_rw.endswith("审阅第80章"))

        rw_to_ro = dispatch.apply_standard_prompt("codex_ro", ro_to_rw, task_kind="doc_review", team=self.team)
        self.assertTrue(rw_to_ro.startswith(self.ro_prefix))
        self.assertEqual(rw_to_ro, ro_once)

    def test_synthetic_disabled_and_malformed_config(self) -> None:
        claude_prefix = self.team["dispatch_prompts"]["member_prefixes"]["claude"]
        disabled = copy.deepcopy(self.team)
        disabled["dispatch_prompts"]["complex_task_prefix"]["enabled"] = False
        self.assertEqual(
            dispatch.apply_standard_prompt("claude", "raw", task_kind="code", team=disabled),
            claude_prefix + "\n\nraw",
        )

        str_enabled = copy.deepcopy(self.team)
        str_enabled["dispatch_prompts"]["complex_task_prefix"]["enabled"] = "false"
        self.assertEqual(
            dispatch.apply_standard_prompt("claude", "raw", task_kind="code", team=str_enabled),
            claude_prefix + "\n\nraw",
        )

        # Leading '-' prefix fails closed
        bad_prefix = copy.deepcopy(self.team)
        bad_prefix["dispatch_prompts"]["complex_task_prefix"]["read_only_prefix"] = "--bad\n"
        with self.assertRaises(ValueError):
            dispatch.apply_standard_prompt("codex_ro", "raw", task_kind="doc_review", team=bad_prefix)

        # load_team rejects malformed dispatch_prompts
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
            json.dump(bad_prefix, tmp, ensure_ascii=False)
            tmp_path = Path(tmp.name)
        try:
            with self.assertRaises(ValueError):
                config.load_team(tmp_path)
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_dispatch_cli_injects_prefix_and_preserves_security_and_sentinel(self) -> None:
        self.enterContext(patch.dict(os.environ, COWORK_ACTIVE_PM="deepseek"))
        with patch.object(quota, "check_available"), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/bin"), \
             patch.object(dispatch.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "done"
            run.return_value.stderr = ""

            # Security check must still reject raw prompt starting with '-'
            bad = dispatch.dispatch_cli("codex_ro", "--malicious-flag", task_kind="doc_review", task_profile="doc_review")
            self.assertIn("[ERROR]", bad)
            self.assertFalse(run.called)

            # Complex task injects read_only_prefix for codex_ro
            ok = dispatch.dispatch_cli("codex_ro", "请审阅总纲", task_kind="doc_review", task_profile="doc_review", terminal=False)
            self.assertEqual(ok, "done")
            from cowork import gate as _gate
            sent_prompt = run.call_args.args[0][-1]
            self.assertTrue(sent_prompt.startswith(self.ro_prefix))
            self.assertEqual(sent_prompt, self.ro_prefix + "请审阅总纲" + _gate.REVIEW_VERDICT_INSTRUCTION + dispatch._ANNOTATION_CONSTRAINT)

            ok_claude = dispatch.dispatch_cli(
                "claude",
                "审阅文档",
                reviewer="deepseek",
                task_kind="doc_review", task_profile="doc_review",
                add_dirs=["/tmp"],
                allowed_tools=["Read"],
                terminal=False,
            )
            self.assertEqual(ok_claude, "done")
            argv = run.call_args.args[0]
            self.assertEqual(argv[-2], "--")
            self.assertIn(self.ro_prefix, argv[-1])

            ok2 = dispatch.dispatch_cli(
                "codex_ro", "请审阅总纲", task_kind="doc_review", task_profile="doc_review", skip_standard_prompt=True, terminal=False
            )
            self.assertEqual(ok2, "done")
            self.assertEqual(run.call_args.args[0][-1], "请审阅总纲" + _gate.REVIEW_VERDICT_INSTRUCTION + dispatch._ANNOTATION_CONSTRAINT)

    def test_dispatch_deepseek_injects_prefix_skip_and_probe_exempt(self) -> None:
        deepseek_final = json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": "PASS"})
        with patch.object(quota, "check_available"), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/deepseek"), \
             patch.object(dispatch.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = deepseek_final + "\n"
            run.return_value.stderr = ""

            from cowork import gate as _gate
            out = dispatch.dispatch_deepseek("审阅世界观提案", author="codex", task_kind="doc_review", task_profile="doc_review", terminal=False)
            self.assertEqual(out, "PASS")
            sent_input = run.call_args.kwargs["input"]
            self.assertTrue(sent_input.startswith(self.ro_prefix))
            self.assertEqual(sent_input, self.ro_prefix + "审阅世界观提案" + _gate.REVIEW_VERDICT_INSTRUCTION + dispatch._ANNOTATION_CONSTRAINT)

            out_skip = dispatch.dispatch_deepseek(
                "审阅世界观提案", author="codex", task_kind="doc_review", task_profile="doc_review", skip_standard_prompt=True, terminal=False
            )
            self.assertEqual(out_skip, "PASS")
            self.assertEqual(run.call_args.kwargs["input"], "审阅世界观提案" + _gate.REVIEW_VERDICT_INSTRUCTION + dispatch._ANNOTATION_CONSTRAINT)

            # Exempt probe prompt
            out_probe = dispatch.dispatch_deepseek("仅回复 GEMINI_BRIDGE_OK", author="codex", task_kind="doc_review", task_profile="doc_review", terminal=False)
            self.assertEqual(out_probe, "PASS")
            self.assertEqual(run.call_args.kwargs["input"], "仅回复 GEMINI_BRIDGE_OK")

            # Brief file path expansion also gets read_only_prefix
            with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as tmp:
                tmp.write("# brief\n")
                brief_path = Path(tmp.name)
            try:
                out2 = dispatch.dispatch_deepseek(str(brief_path), author="codex", task_kind="doc_review", task_profile="doc_review", terminal=False)
                self.assertEqual(out2, "PASS")
                sent_brief = run.call_args.kwargs["input"]
                self.assertTrue(sent_brief.startswith(self.ro_prefix))
                self.assertIn(str(brief_path), sent_brief)
                self.assertTrue(sent_brief.endswith(dispatch._ANNOTATION_CONSTRAINT))
                self.assertEqual(sent_brief.count(dispatch._ANNOTATION_CONSTRAINT), 1)
            finally:
                brief_path.unlink(missing_ok=True)

    def test_mcp_tools_forward_skip_standard_prompt(self) -> None:
        async def run_checks() -> None:
            with patch.object(mcp_server._dispatch, "dispatch_cli", return_value="ok") as d_cli, \
                 patch.object(mcp_server._dispatch, "dispatch_deepseek", return_value="ok") as d_deepseek, \
                 patch.object(mcp_server._reviews, "start_job", return_value={"job_id": "j1"}) as s_job:
                await mcp_server.dispatch_cli(
                    "codex_ro", "p", task_kind="doc_review", skip_standard_prompt=True
                )
                self.assertTrue(d_cli.call_args.kwargs["skip_standard_prompt"])

                await mcp_server.dispatch_deepseek("t", author="codex", task_kind="doc_review", skip_standard_prompt=True)
                self.assertTrue(d_deepseek.call_args.kwargs["skip_standard_prompt"])

                await mcp_server.start_cli_job(
                    "codex_ro", "p", task_kind="doc_review", skip_standard_prompt=True
                )
                self.assertTrue(s_job.call_args.kwargs["skip_standard_prompt"])

                await mcp_server.start_deepseek_job("t", author="codex", task_kind="doc_review", skip_standard_prompt=True)
                self.assertTrue(s_job.call_args.kwargs["skip_standard_prompt"])

        asyncio.run(run_checks())

    def test_annotation_constraint_idempotent_empty_and_deterministic(self):
        suffix = dispatch._ANNOTATION_CONSTRAINT
        self.assertEqual(
            dispatch._finalize_dispatch_prompt("claude", "", task_kind="code", team=self.team),
            "",
        )
        self.assertEqual(
            dispatch._finalize_dispatch_prompt("claude", "   ", task_kind="code", team=self.team),
            "   ",
        )
        claude_prefix = self.team["dispatch_prompts"]["member_prefixes"]["claude"]
        self.assertEqual(
            dispatch._finalize_dispatch_prompt("claude", "run check", task_kind="deterministic", team=self.team),
            claude_prefix + "\n\nrun check",
        )
        once = dispatch._finalize_dispatch_prompt("claude", "重构派单模块", task_kind="code", team=self.team)
        self.assertEqual(once, claude_prefix + "\n\n重构派单模块" + suffix)
        twice = dispatch._finalize_dispatch_prompt("claude", once, task_kind="code", team=self.team)
        self.assertEqual(twice, once)
        self.assertEqual(twice.count(suffix), 1)
        manual = "已有正文" + suffix
        self.assertEqual(
            dispatch._finalize_dispatch_prompt("claude", manual, task_kind="code", team=self.team),
            claude_prefix + "\n\n" + manual,
        )

    def test_annotation_constraint_english_phrases_once(self):
        suffix = dispatch._ANNOTATION_CONSTRAINT
        self.assertTrue(suffix.startswith("\n\n" + dispatch._ANNOTATION_CONSTRAINT_MARKER))
        self.assertEqual(suffix.count(dispatch._ANNOTATION_CONSTRAINT_MARKER), 1)
        self.assertEqual(suffix.count("be empirical"), 1)
        self.assertEqual(suffix.count("prove empirically"), 1)
        self.assertLess(suffix.index("be empirical"), suffix.index("prove empirically"))
        self.assertLessEqual(len(re.findall(r"[\u4e00-\u9fff]", suffix)), 170)

    def test_agents_is_single_source_for_empirical_phrases_and_core_rules(self):
        agents_text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        skill_text = (ROOT / ".agents/skills/code-first-ops/SKILL.md").read_text(encoding="utf-8")
        for phrase in ("be empirical", "prove empirically"):
            self.assertEqual(agents_text.count(phrase), 1)
            self.assertNotIn(phrase, skill_text)
        for token in ("@装饰器", "旁注", "证据单放", "硬拦", "失败阻断", "编译不代验收", "修复须有反例"):
            self.assertIn(token, agents_text)
            self.assertNotIn(token, skill_text)

    def test_annotation_constraint_reaches_fake_cli_and_deepseek_processes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake = tmp_path / "fake-agent"
            capture = tmp_path / "capture.json"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "data = {'argv': sys.argv[1:], 'stdin': sys.stdin.read()}\n"
                "with open(os.environ['ANNOTATION_CAPTURE'], 'w', encoding='utf-8') as fh:\n"
                "    json.dump(data, fh, ensure_ascii=False)\n"
                "if data['stdin']:\n"
                "    print(json.dumps({'type': 'final', 'reason': {'kind': 'completed'}, 'text': 'PASS'}))\n"
                "else:\n"
                "    print('done')\n",
                encoding="utf-8",
            )
            fake.chmod(0o755)
            suffix = dispatch._ANNOTATION_CONSTRAINT

            def captured_prompt():
                data = json.loads(capture.read_text(encoding="utf-8"))
                if data["stdin"]:
                    return data["stdin"]
                return data["argv"][-1]

            def assert_empirical_phrases(text):
                self.assertEqual(text.count("be empirical"), 1)
                self.assertEqual(text.count("prove empirically"), 1)
                self.assertLess(text.index("be empirical"), text.index("prove empirically"))

            with patch.dict(os.environ, {
                "ANNOTATION_CAPTURE": str(capture),
                "COWORK_ACTIVE_PM": "claude",
                "COWORK_USAGE_FILE": str(tmp_path / "usage.jsonl"),
            }), \
                 patch.object(dispatch.quota, "check_available"), \
                 patch.object(dispatch, "resolve_bin", return_value=str(fake)), \
                 patch.object(dispatch.sessions, "get_active_main", return_value=None):
                self.assertEqual(
                    dispatch.dispatch_cli(
                        "codex_ro", "请审阅总纲", task_kind="doc_review",
                        task_profile="doc_review", terminal=False,
                    ),
                    "done",
                )
                from cowork import gate as _gate
                sent_cli = captured_prompt()
                self.assertEqual(sent_cli, self.ro_prefix + "请审阅总纲" + _gate.REVIEW_VERDICT_INSTRUCTION + suffix)
                self.assertEqual(sent_cli.count(suffix), 1)
                assert_empirical_phrases(sent_cli)
                self.assertEqual(
                    dispatch.dispatch_cli(
                        "codex_ro", sent_cli, task_kind="doc_review",
                        task_profile="doc_review", terminal=False,
                    ),
                    "done",
                )
                self.assertEqual(captured_prompt(), sent_cli)
                assert_empirical_phrases(captured_prompt())

                self.assertEqual(
                    dispatch.dispatch_cli(
                        "codex_ro", "请审阅总纲", task_kind="doc_review",
                        task_profile="doc_review", skip_standard_prompt=True, terminal=False,
                    ),
                    "done",
                )
                sent_skip = captured_prompt()
                self.assertEqual(sent_skip, "请审阅总纲" + _gate.REVIEW_VERDICT_INSTRUCTION + suffix)
                self.assertFalse(sent_skip.startswith(self.ro_prefix))
                assert_empirical_phrases(sent_skip)

                self.assertEqual(
                    dispatch.dispatch_cli(
                        "codex_ro", "仅回复 GEMINI_BRIDGE_OK", task_kind="doc_review",
                        task_profile="doc_review", terminal=False,
                    ),
                    "done",
                )
                self.assertEqual(captured_prompt(), "仅回复 GEMINI_BRIDGE_OK")
                self.assertEqual(captured_prompt().count("be empirical"), 0)
                self.assertEqual(captured_prompt().count("prove empirically"), 0)

                ctx_file = tmp_path / "ctx.py"
                ctx_file.write_text("line1 = 1\nline2 = 2\n", encoding="utf-8")
                self.assertEqual(
                    dispatch.dispatch_cli(
                        "codex_ro", "仅核查 ctx.py 第 1-2 行", cwd=tmp,
                        task_kind="doc_review", task_profile="doc_review",
                        context_files=["ctx.py:1-2"], terminal=False,
                    ),
                    "done",
                )
                sent_ctx = captured_prompt()
                self.assertIn("1: line1 = 1", sent_ctx)
                self.assertIn("2: line2 = 2", sent_ctx)
                self.assertTrue(sent_ctx.startswith(self.ro_prefix))
                self.assertTrue(sent_ctx.endswith(suffix))
                self.assertEqual(sent_ctx.count(suffix), 1)
                assert_empirical_phrases(sent_ctx)

                self.assertEqual(
                    dispatch.dispatch_deepseek(
                        "审阅世界观提案", author="codex", task_kind="doc_review",
                        task_profile="doc_review", terminal=False,
                    ),
                    "PASS",
                )
                sent_deepseek = captured_prompt()
                self.assertEqual(sent_deepseek, self.ro_prefix + "审阅世界观提案" + _gate.REVIEW_VERDICT_INSTRUCTION + suffix)
                self.assertEqual(sent_deepseek.count(suffix), 1)
                assert_empirical_phrases(sent_deepseek)
                self.assertEqual(
                    dispatch.dispatch_deepseek(
                        sent_deepseek, author="codex", task_kind="doc_review",
                        task_profile="doc_review", terminal=False,
                    ),
                    "PASS",
                )
                self.assertEqual(captured_prompt(), sent_deepseek)
                assert_empirical_phrases(captured_prompt())

                self.assertEqual(
                    dispatch.dispatch_deepseek(
                        "审阅世界观提案", author="codex", task_kind="doc_review",
                        task_profile="doc_review", skip_standard_prompt=True, terminal=False,
                    ),
                    "PASS",
                )
                self.assertEqual(captured_prompt(), "审阅世界观提案" + _gate.REVIEW_VERDICT_INSTRUCTION + suffix)
                assert_empirical_phrases(captured_prompt())

                self.assertEqual(
                    dispatch.dispatch_deepseek(
                        "仅回复 GEMINI_BRIDGE_OK", author="codex", task_kind="doc_review",
                        task_profile="doc_review", terminal=False,
                    ),
                    "PASS",
                )
                self.assertEqual(captured_prompt(), "仅回复 GEMINI_BRIDGE_OK")
                self.assertEqual(captured_prompt().count("be empirical"), 0)
                self.assertEqual(captured_prompt().count("prove empirically"), 0)

                self.assertEqual(
                    dispatch.dispatch_deepseek(
                        "仅核查 ctx.py 第 1-2 行", cwd=tmp, author="codex",
                        task_kind="doc_review", task_profile="doc_review",
                        context_files=["ctx.py:1-2"], terminal=False,
                    ),
                    "PASS",
                )
                sent_deepseek_ctx = captured_prompt()
                self.assertIn("1: line1 = 1", sent_deepseek_ctx)
                self.assertIn("2: line2 = 2", sent_deepseek_ctx)
                self.assertTrue(sent_deepseek_ctx.endswith(suffix))
                self.assertEqual(sent_deepseek_ctx.count(suffix), 1)
                assert_empirical_phrases(sent_deepseek_ctx)

                self.assertEqual(
                    dispatch.dispatch_cli(
                        "deepseek_ro", "只读复核切片", task_kind="doc_review",
                        task_profile="doc_review", terminal=False,
                    ),
                    "PASS",
                )
                sent_deepseek_channel = captured_prompt()
                self.assertEqual(sent_deepseek_channel, self.ro_prefix + "只读复核切片" + _gate.REVIEW_VERDICT_INSTRUCTION + suffix)
                assert_empirical_phrases(sent_deepseek_channel)

    def test_annotation_output_guard_blocks_cli_and_deepseek_final_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake = tmp_path / "fake-agent"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "data = {'argv': sys.argv[1:], 'stdin': sys.stdin.read()}\n"
                "text = os.environ.get('FAKE_FINAL_TEXT', 'PASS')\n"
                "if data['stdin']:\n"
                "    print(json.dumps({'type': 'final', 'reason': {'kind': 'completed'}, 'text': text}))\n"
                "elif os.environ.get('FAKE_CLI_FORMAT') == 'agy':\n"
                "    print(json.dumps({'conversation_id': '77777777-7777-4777-8777-777777777777', 'status': 'SUCCESS', 'response': text}))\n"
                "else:\n"
                "    print(text)\n",
                encoding="utf-8",
            )
            fake.chmod(0o755)
            polluted = "正常正文\n（作者注：污染原文标记XYZ）"
            clean = "正常正文内容"
            base_env = {
                "COWORK_ACTIVE_PM": "claude",
                "COWORK_USAGE_FILE": str(tmp_path / "usage.jsonl"),
            }
            with patch.object(dispatch.quota, "check_available"), \
                 patch.object(dispatch, "resolve_bin", return_value=str(fake)), \
                 patch.object(dispatch.sessions, "get_active_main", return_value=None):
                for kind in ("writing", "novel_writing"):
                    with patch.dict(os.environ, {**base_env, "FAKE_FINAL_TEXT": polluted}):
                        cli_blocked = dispatch.dispatch_cli(
                            "codex_ro", "写一段正文", task_kind=kind,
                            task_profile="copy", terminal=False,
                        )
                    self.assertTrue(cli_blocked.startswith("[ERROR]"))
                    self.assertNotIn("污染原文标记XYZ", cli_blocked)
                    with patch.dict(os.environ, {**base_env, "FAKE_FINAL_TEXT": clean}):
                        self.assertEqual(
                            dispatch.dispatch_cli(
                                "codex_ro", "写一段正文", task_kind=kind,
                                task_profile="copy", terminal=False,
                            ),
                            clean,
                        )
                    with patch.dict(os.environ, {**base_env, "FAKE_FINAL_TEXT": polluted}):
                        deepseek_blocked = dispatch.dispatch_deepseek(
                            "写一段正文", author="grok", task_kind=kind,
                            task_profile="copy", terminal=False,
                        )
                    self.assertTrue(deepseek_blocked.startswith("[ERROR]"))
                    self.assertNotIn("污染原文标记XYZ", deepseek_blocked)
                    with patch.dict(os.environ, {**base_env, "FAKE_FINAL_TEXT": clean}):
                        self.assertEqual(
                            dispatch.dispatch_deepseek(
                                "写一段正文", author="grok", task_kind=kind,
                                task_profile="copy", terminal=False,
                            ),
                            clean,
                        )
                with patch.dict(os.environ, {**base_env, "FAKE_FINAL_TEXT": clean}), \
                     patch.object(dispatch.annotation_guard, "_prose", side_effect=RuntimeError("check failed")):
                    failed = dispatch.dispatch_cli(
                        "codex_ro", "写一段正文", task_kind="writing",
                        task_profile="copy", terminal=False,
                    )
                self.assertTrue(failed.startswith("[ERROR]"))
                self.assertNotIn(clean, failed)
                with patch.dict(os.environ, {
                    **base_env, "FAKE_FINAL_TEXT": polluted, "FAKE_CLI_FORMAT": "agy",
                }):
                    bound_blocked = dispatch.dispatch_cli(
                        "agy_rw", "写一段正文", reviewer="deepseek", task_kind="writing",
                        task_profile="copy", task_id="writing-bound-guard", terminal=False,
                    )
                self.assertTrue(bound_blocked.startswith("[ERROR]"))
                self.assertNotIn("污染原文标记XYZ", bound_blocked)
                with patch.dict(os.environ, {
                    **base_env, "FAKE_FINAL_TEXT": clean, "FAKE_CLI_FORMAT": "agy",
                }):
                    bound_clean = dispatch.dispatch_cli(
                        "agy_rw", "写一段正文", reviewer="deepseek", task_kind="novel_writing",
                        task_profile="copy", task_id="writing-bound-guard-clean", terminal=False,
                    )
                self.assertTrue(bound_clean.startswith(clean))
                self.assertNotIn("[ERROR]", bound_clean)

    def test_annotation_constraint_dedup_requires_complete_suffix(self):
        claude_prefix = self.team["dispatch_prompts"]["member_prefixes"]["claude"]
        suffix = dispatch._ANNOTATION_CONSTRAINT
        marker_only = "正文内容\n" + dispatch._ANNOTATION_CONSTRAINT_MARKER
        once = dispatch._finalize_dispatch_prompt("claude", marker_only, task_kind="code", team=self.team)
        self.assertEqual(once, claude_prefix + "\n\n" + marker_only + suffix)
        self.assertEqual(once.count(suffix), 1)
        twice = dispatch._finalize_dispatch_prompt("claude", once, task_kind="code", team=self.team)
        self.assertEqual(twice, once)
        embedded = "正文" + suffix + "\n尾部正文"
        self.assertEqual(
            dispatch._finalize_dispatch_prompt("claude", embedded, task_kind="code", team=self.team),
            claude_prefix + "\n\n" + embedded + suffix,
        )


if __name__ == "__main__":
    unittest.main()
