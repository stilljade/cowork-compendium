from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from cowork import browser_policy, dispatch
from cowork.adapters.codex import headless_slim_flags


class BrowserPolicyTests(unittest.TestCase):
    def test_worker_preserves_native_argv(self):
        for member, name in (("grok_ro", "grok"), ("grok_rw", "grok"), ("deepseek", "deepseek"), ("agy", "agy"),
                             ("pi", "pi"), ("codebuddy", "codebuddy"), ("gemini_pi", "pi")):
            with self.subTest(member=member):
                command = [name, "--native-option"]
                actual = browser_policy.worker(command, member)
                self.assertEqual(actual, command)
                self.assertIsNot(actual, command)

    def test_codex_keeps_native_mode_and_connects_ego_directly(self):
        with patch.object(browser_policy, "_ego_mcp", return_value="/tmp/ego-browser-mcp"):
            for member, args in (
                ("codex_ro", ["exec", "resume", "-c", 'sandbox_mode="read-only"', "session"]),
                ("codex_rw", ["exec", "--sandbox", "workspace-write", "do work"]),
                ("codex", ["-s=workspace-write"]),
            ):
                with self.subTest(member=member):
                    command = browser_policy.worker(["/fake/codex", *args], member)
                    self.assertEqual(command[0], "/fake/codex")
                    self.assertEqual(command[-len(args):], args)
                    for plugin in browser_policy._CODEX_PLUGINS:
                        self.assertIn(f"plugins.{plugin}@openai-bundled.enabled=false", command)
                    for server in browser_policy._BROWSER_SERVERS:
                        self.assertIn(f'mcp_servers.{server}={{enabled=false,command="/usr/bin/false"}}', command)
                    self.assertIn('mcp_servers.cowork_ego.command="/tmp/ego-browser-mcp"', command)
                    self.assertIn("mcp_servers.cowork_ego.args=[]", command)
                    for text in ("NODE_OPTIONS", "PYTHONPATH", "default_permissions", "sandbox-exec"):
                        self.assertNotIn(text, " ".join(command))

    def test_codex_mode_rejects_ambiguous_or_conflicting_options(self):
        for args in ([], ["--sandbox", "workspace-write"], ["--sandbox=danger-full-access"],
                     ["-s", "read-only", "--sandbox=read-only"], ["-s", "read-only", "--yolo"],
                     ["-s", "read-only", "-c", 'default_permissions="cowork_ego"'],
                     ["--", "-s", "read-only"],
                     ["-s", "read-only", "-c", 'sandbox_mode="workspace-write"']):
            with self.subTest(args=args), self.assertRaises(PermissionError):
                browser_policy.worker(["codex", "exec", *args], "codex_ro")

    def test_codex_accepts_adapter_mcp_disable_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text('[mcp_servers.blender]\ncommand = "blender-mcp"\n', encoding="utf-8")
            flags = headless_slim_flags(config)

        self.assertIn("mcp_servers.blender.enabled=false", flags)
        for member, mode in (("codex_ro", "read-only"), ("codex_rw", "workspace-write")):
            with self.subTest(member=member):
                args = ["exec", "-s", mode, *flags, "task"]
                command = browser_policy.worker(["/fake/codex", *args], member)
                self.assertEqual(command[-len(args):], args)

    def test_codex_mcp_override_rejects_everything_except_disable(self):
        for setting in (
            "mcp_servers.playwright.enabled=true",
            'mcp_servers.playwright.command="/bin/sh"',
            'mcp_servers.playwright.enabled="false"',
            'mcp_servers.playwright={enabled=false,command="/bin/sh"}',
            'mcp_servers.blender.enabled=false\nmcp_servers.playwright.enabled=true',
        ):
            with self.subTest(setting=setting), self.assertRaises(PermissionError):
                browser_policy.worker(["codex", "exec", "-s", "read-only", "-c", setting, "task"], "codex_ro")

    def test_claude_disables_chrome(self):
        actual = browser_policy.worker(["claude", "-p", "task"], "claude")
        self.assertEqual(actual, ["claude", "--no-chrome", "-p", "task"])
        self.assertEqual(browser_policy.worker(actual, "claude"), actual)
        with self.assertRaises(PermissionError):
            browser_policy.worker(["claude", "--chrome"], "claude")

    def test_resume_is_direct_and_rejects_noncanonical_shell(self):
        prefix = "cd -- '/tmp/user project' && exec "
        command = prefix + "grok --sandbox read-only --resume sid"
        self.assertEqual(browser_policy.resume(command, "grok", "/tmp/user project"), command)
        with patch.object(browser_policy, "_ego_mcp", return_value=None):
            result = browser_policy.resume(prefix + "codex -s read-only resume sid", "codex", "/tmp/user project")
        self.assertEqual(shlex.split(result[len(prefix):])[0], "codex")
        self.assertIn("plugins.chrome@openai-bundled.enabled=false", result)
        for tail in ("grok --resume sid; echo extra", "grok --resume $(echo sid)", "codex -s danger-full-access"):
            with self.subTest(tail=tail), self.assertRaises(PermissionError):
                browser_policy.resume(prefix + tail, "codex" if tail.startswith("codex") else "grok", "/tmp/user project")

    def test_streaming_worker_runs_native_process(self):
        lines = []
        command = [sys.executable, "-B", "-c", "print('native output')"]
        result = dispatch._run_command(command, cwd=tempfile.gettempdir(), env=dict(os.environ), timeout_sec=None,
                                       terminal_label="grok_ro", on_stdout_line=lines.append)
        self.assertIsInstance(result, subprocess.CompletedProcess)
        self.assertEqual(result.args, command)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(lines, ["native output"])
