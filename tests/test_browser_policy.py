from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cowork import browser_policy, contract, dispatch, host_dispatch, verification


class BrowserPolicyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="ego policy ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.flag = self.root / "executed"

    def fixture(self, name):
        file = self.root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text('#!/bin/sh\nprintf reached > ' + shlex.quote(str(self.flag)) + '\n')
        file.chmod(0o700)
        return str(file)

    def run_worker(self, argv, member, **options):
        return dispatch._run_command(argv, cwd=str(self.root), env=dict(os.environ),
                                     terminal_label=member, timeout_sec=None, **options)

    def test_prevents_native_browser_exec_across_worker_paths(self):
        chrome = self.fixture("Google Chrome.app/Contents/MacOS/Google Chrome")
        alias = self.root / "browser-alias"
        alias.symlink_to(chrome)
        argv = ["/bin/sh", "-c", 'exec /usr/bin/env -i "$1"', "test", str(alias)]
        subprocess.run([*argv[:-1], self.fixture("ordinary-probe")], check=True)
        self.assertTrue(self.flag.is_file())
        self.flag.unlink()
        inherited = host_dispatch.protected_client()
        direct = subprocess.run(argv, capture_output=True, text=True)
        if inherited:
            self.assertNotEqual(direct.returncode, 0)
            self.assertIn("not permitted", direct.stderr)
            self.assertFalse(self.flag.exists())
        else:
            direct.check_returncode()
            self.assertTrue(self.flag.is_file())
            self.flag.unlink()
        for member in ("deepseek", "deepseek_ro", "deepseek_rw", "claude", "claude_adb", "gemini_pi",
                       "aws_quick", "agy_ro", "agy_rw", "grok_ro", "grok_rw", "other"):
            with self.subTest(member=member):
                result = self.run_worker(argv, member, on_stdout_line=lambda line: None)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.flag.exists())
                ordinary = self.run_worker(["/bin/echo", "Google Chrome"], member)
                self.assertEqual((ordinary.returncode, ordinary.stdout), (0, "Google Chrome\n"))

    def test_browser_names_and_ego_positive_control(self):
        for name in ("Google Chrome", "Google Chrome for Testing", "google-chrome-stable", "CHROMIUM",
                     "chrome", "Chromedriver", "chrome-headless-shell", "headless_shell", "Safari", "Firefox"):
            with self.subTest(name=name):
                result = self.run_worker([self.fixture(name)], "worker")
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.flag.exists())
        ego = self.fixture("ego-browser")
        with patch.object(dispatch, "resolve_bin", return_value=ego):
            result = dispatch.run_ego_browser(["nodejs"], cwd=str(self.root))
            self.assertFalse(result.startswith("[ERROR]"))
        self.assertEqual(self.flag.read_text(), "reached")

    def test_nested_script_and_terminal_takeover(self):
        path = self.fixture("chrome-headless-shell")
        script = self.root / "run.py"
        script.write_text("import subprocess,sys\nsubprocess.run([sys.argv[1]], check=True)\n")
        command = [sys.executable, "-I", "-B", str(script), path]
        raw = f"cd -- {shlex.quote(str(self.root))} && exec {shlex.join(command)}"
        guarded = browser_policy.resume(raw, "pi", str(self.root))
        result = subprocess.run(["/bin/sh", "-c", guarded], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("PermissionError", result.stderr)
        self.assertFalse(self.flag.exists())
        with self.assertRaises(PermissionError):
            browser_policy.resume("exec /bin/true", "pi", str(self.root))

    def test_verification_and_counterexamples_share_policy(self):
        argv = [self.fixture("chromedriver")]
        result = verification._run_verifier(self.root, "npm", argv)
        self.assertNotEqual(result["returncode"], 0)
        card = dict(cwd=str(self.root), counterexamples=[dict(name="browser", argv=argv)])
        with patch.object(contract, "read", return_value=card):
            result = contract.run_counterexamples(self.root, "post_write")
        self.assertFalse(result["ok"])
        self.assertFalse(self.flag.exists())

    def test_codex_permissions_preserved_in_fresh_resume_and_takeover(self):
        for member, mode, base in (("codex_ro", "read-only", ":read-only"),
                                   ("codex_rw", "workspace-write", ":workspace")):
            for flags in (["exec", "--sandbox", mode], ["exec", "resume", "-c", f'sandbox_mode="{mode}"'],
                          ["-s", mode, "resume"]):
                args = ["codex", *flags, "last arg"]
                with self.subTest(member=member, flags=flags), patch.object(browser_policy.shutil, "which", return_value="/bin/ego-browser-mcp"):
                    command = browser_policy.worker(args, member)
                    self.assertEqual(command[-1], "last arg")
                    self.assertIn('default_permissions="cowork_ego"', command)
                    self.assertIn(f'permissions.cowork_ego.extends="{base}"', command)
                    self.assertFalse(set(("-s", "--sandbox")) & set(command))
                    settings = dict(s.split("=", 1) for s in command if "=" in s)
                    policy = settings["permissions.cowork_ego.filesystem"]
                    for name in ("Google Chrome.app", "chrome", *browser_policy._BROWSERS):
                        self.assertIn(f'"/**/{name}"="deny"', policy)
                    for plugin in ("browser", "chrome", "unified-computer-use", "computer-use"):
                        self.assertEqual(settings[f"plugins.{plugin}@openai-bundled.enabled"], "false")
                    for server in ("computer-use", "node_repl", "cua_repl", "chrome-devtools", "playwright", "puppeteer"):
                        self.assertIn('enabled=false', settings[f"mcp_servers.{server}"])
                    self.assertIn("(deny appleevent-send)", browser_policy._PROFILE)
                    self.assertEqual(json.loads(settings["mcp_servers.cowork_ego.args"])[-1], "/bin/ego-browser-mcp")
                    self.assertIn("guard.cjs", settings["shell_environment_policy.set.NODE_OPTIONS"])

    def test_codex_python_subprocess_block_with_clean_child_environment(self):
        settings = browser_policy._codex_settings("workspace-write")
        key = "shell_environment_policy.set.PYTHONPATH="
        env = dict(os.environ, PYTHONPATH=json.loads(next(s[len(key):] for s in settings if s.startswith(key))))
        code = "import subprocess,sys;subprocess.run([sys.argv[1]],env={},check=True)"
        result = subprocess.run([sys.executable, "-B", "-c", code, self.fixture("Google Chrome")],
                                env=env, cwd=self.root, capture_output=True, text=True)
        self.assertIn("COWORK_EGO_ONLY", result.stderr)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.flag.exists())
        blocked = subprocess.run([sys.executable, "-B", "-c", "from playwright.sync_api import sync_playwright"],
                                 env=env, cwd=self.root, capture_output=True, text=True)
        self.assertIn("COWORK_EGO_ONLY", blocked.stderr)
        self.assertNotEqual(blocked.returncode, 0)

    def test_codex_mode_is_checked_before_launch_and_takeover(self):
        for raw in ('read-only', '[]', 'null', '"unknown"', '"workspace-write"'):
            with self.subTest(raw=raw), self.assertRaises(PermissionError):
                browser_policy.worker(["codex", "-c", "sandbox_mode=" + raw], "codex_ro")
        raw = "cd -- /tmp && exec codex -s workspace-write resume sample"
        for member in ("codex", "codex_ro"):
            with self.subTest(member=member), self.assertRaises(PermissionError):
                browser_policy.resume(raw, member, "/tmp")
        self.assertIn("codex_rw", browser_policy.resume(raw, "codex_rw", "/tmp"))

    def test_fail_closed_and_no_prompt_opt_out(self):
        for args in ([], ["--sandbox", "danger-full-access"], ["-s", "read-only", "-s", "workspace-write"],
                     ["--sandbox", "workspace-write"]):
            with self.assertRaises(PermissionError):
                browser_policy.worker(["codex", *args], "codex_ro")
        with patch.object(browser_policy, "_SANDBOX", str(self.root / "missing")):
            with self.assertRaises(PermissionError):
                self.run_worker([self.fixture("safe")], "deepseek")
            with self.assertRaises(PermissionError):
                browser_policy.worker(["codex", "-s", "read-only"], "codex_ro")
        with patch.object(browser_policy, "_RUNTIME", self.root):
            with self.assertRaises(PermissionError):
                browser_policy.worker(["codex", "-s", "read-only"], "codex_ro")
        self.assertFalse(self.flag.exists())
        for member in ("codex_rw", "claude", "gemini_pi", "deepseek"):
            prompt = dispatch._finalize_dispatch_prompt(member, "检查页面", task_kind="code", skip_standard_prompt=True)
            self.assertIn("ego-browser", prompt)
            self.assertIn("EGO MCP", prompt)
