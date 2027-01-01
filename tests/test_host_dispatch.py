from __future__ import annotations

import inspect
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cowork import browser_policy, dispatch, host_dispatch, mcp_server, reviews


class HostDispatchTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, COWORK_ACTIVE_PM="antigravity"))
        self.enterContext(patch.object(host_dispatch.sessions, "get_active_main", return_value=("antigravity","case-1")))

    def test_foreground_and_background_via_native_mcp(self):
        self.enterContext(patch.object(host_dispatch, "protected_client", return_value=True))
        local = self.enterContext(patch.object(dispatch, "_run_command"))
        job = self.enterContext(patch.object(reviews, "_spawn_job"))
        request = self.enterContext(patch.object(host_dispatch, "_request"))
        for member in ("codex_ro", "codex_rw"):
            for background in (False, True):
                label = "start_cli_job" if background else "dispatch_cli"
                expected = {"job_id": "test"} if background else "reply"
                request.return_value = expected
                values = dict(member=member, prompt="verify", cwd=str(Path.cwd()), task_kind="research",
                              task_profile="research", fresh_session=True, task_id="task1", reviewer="deepseek")
                result = reviews.start_job("cli", **values) if background else dispatch.dispatch_cli(**values)
                self.assertEqual(result, expected)
                actual, data = request.call_args.args
                self.assertEqual(actual, label)
                self.assertNotIn("timeout_sec", data)
                self.assertEqual((data["main_cli"], data["main_session_id"]), ("antigravity","case-1"))
                for key, value in values.items():
                    self.assertEqual(data[key], value)
                self.assertFalse(set(data) - set(inspect.signature(getattr(mcp_server,label)).parameters))
        self.assertEqual(request.call_count, 4)
        local.assert_not_called()
        job.assert_not_called()

    def test_readonly_author_rejected_before_host_forwarding(self):
        with patch.object(host_dispatch, "protected_client", return_value=True), patch.object(host_dispatch, "forward") as send:
            for kind in ("code", "script"):
                args = dict(member="codex_ro", prompt="implement", role="author", task_kind=kind)
                with self.assertRaisesRegex(ValueError, "workspace-write"):
                    dispatch.dispatch_cli(**args)
                with self.assertRaisesRegex(ValueError, "workspace-write"):
                    reviews.start_job("cli", **args)
            send.assert_not_called()

    def test_no_unprotected_fallback_or_implicit_retry(self):
        with patch.object(host_dispatch, "protected_client", return_value=True), \
                patch.object(host_dispatch, "_request", side_effect=OSError("offline")) as relay, \
                patch.object(dispatch, "_run_command") as local, patch.object(reviews, "_spawn_job") as job:
            message = dispatch.dispatch_cli("codex_ro", "probe", task_profile="research", task_kind="research")
            self.assertIn("[ERROR]", message)
            self.assertEqual(relay.call_count, 1)
            self.assertIn("error", reviews.start_job("cli", member="codex_rw", prompt="check"))
            self.assertEqual(relay.call_count, 2)
            local.assert_not_called()
            job.assert_not_called()

    def test_original_pm_and_permission_check(self):
        with patch.object(host_dispatch, "_request") as send:
            for extra in (dict(log_dir="/tmp/elsewhere"), dict(allow_self_cli=True),
                          dict(_budget_attempt_id="external"), dict(write_scopes=["."])):
                with self.assertRaises(ValueError):
                    host_dispatch.forward("dispatch_cli", dict(member="codex_ro", prompt="safe", **extra))
            with patch.dict(os.environ, COWORK_ACTIVE_PM="codex"):
                with self.assertRaises(ValueError):
                    host_dispatch.forward("dispatch_cli", dict(member="codex_rw", prompt="safe"))
            send.assert_not_called()

    def test_real_guard_is_required_and_incompatible_profiles_do_not_match(self):
        if sys.platform != "darwin":
            self.assertFalse(host_dispatch.protected_client())
            return
        with tempfile.TemporaryDirectory() as tmp:
            code = "from cowork import host_dispatch as h; print(h.protected_client())"
            env = dict(os.environ, COWORK_EGO_CLIENT="1", PYTHONPATH=str(Path(dispatch.__file__).parents[1]))
            cmd = [sys.executable, "-B", "-c", code]
            ok = subprocess.run(browser_policy.seatbelt(cmd), cwd=tmp, env=env, capture_output=True, text=True)
            self.assertEqual((ok.returncode, ok.stdout.strip()), (0, "True"))
            clean = dict(env)
            clean.pop("COWORK_EGO_CLIENT")
            unmarked = subprocess.run(browser_policy.seatbelt(cmd), cwd=tmp, env=clean, capture_output=True, text=True)
            self.assertEqual((unmarked.returncode, unmarked.stdout.strip()), (0, "True"))
            with patch.dict(os.environ, COWORK_EGO_CLIENT=""):
                inherited = host_dispatch.protected_client()
            direct = subprocess.run(cmd, cwd=tmp, env=env, capture_output=True, text=True)
            if inherited:
                self.assertEqual((direct.returncode, direct.stdout.strip()), (0, "True"))
            else:
                self.assertNotEqual(direct.returncode, 0)
                self.assertIn("PermissionError", direct.stderr)
            prefix = ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)(deny lsopen)(deny appleevent-send)"]
            r = subprocess.run(prefix + cmd, cwd=tmp, env=env, capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("sandbox_apply: Operation not permitted" if inherited else "PermissionError", r.stderr)
        with patch.dict(os.environ, COWORK_EGO_CLIENT=""):
            self.assertEqual(host_dispatch.protected_client(), inherited)

    def test_isolated_and_non_codex_jobs_use_local_reader(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(reviews,"STATE_DIR",Path(tmp)), \
                patch.dict(os.environ,COWORK_EGO_CLIENT="1"), patch.object(host_dispatch,"_request") as send:
            with reviews.database(cleanup=False) as db:
                db.execute("INSERT INTO reviews (id,status,result) VALUES ('deepseek-task','completed','local')")
            result = reviews.read_job("deepseek-task")
            self.assertEqual((result["status"],result["result"]), ("completed","local"))
            send.assert_not_called()

    def test_stale_or_wrong_endpoint_is_rejected_before_data(self):
        sent = []
        def rpc(opener,url,msg,**kwargs):
            sent.append(msg)
            if msg["method"]=="initialize":
                return {"id":1,"result":{}}, "session"
            if "id" not in msg:
                return {}, "session"
            return {"id":2,"result":{"structuredContent":{"ok":True,"mcp_runtime":{"pid":13,"stale":True}}}}, "session"
        with patch.object(host_dispatch,"_check_receiver",return_value=42), \
                patch.object(mcp_server,"_post_jsonrpc",side_effect=rpc),patch.object(mcp_server,"_close_mcp_session"):
            with self.assertRaises(PermissionError):
                host_dispatch._request("dispatch_cli",{"prompt":"not-sent"})
            self.assertNotIn("not-sent",str(sent))
            self.assertEqual(len(sent),3)
        with self.assertRaises(ValueError):
            host_dispatch._NoRedirect().redirect_request()
