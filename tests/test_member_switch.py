"""Comprehensive unit tests for dynamic member pause/resume/toggle switch."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import io
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from cowork import budget, cli, config, dashboard, dispatch, gate, mcp_server, monitor, pm, quota, sessions, terminal
from tests._helpers import patch_unpaused_team
from tools import render_compendium_html


async def _asgi_request(app, method: str, path: str, headers: dict[str, str], body: bytes):
    messages = []
    received = False
    route_path, raw_query = path.split("?", 1) if "?" in path else (path, "")

    async def receive():
        nonlocal received
        if received:
            return {"type": "http.disconnect"}
        received = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        messages.append(message)

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "method": method,
            "path": route_path,
            "scheme": "http",
            "http_version": "1.1",
            "query_string": raw_query.encode("utf-8"),
            "server": ("127.0.0.1", 8765),
            "client": ("127.0.0.1", 1234),
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        },
        receive,
        send,
    )
    start, *parts = messages
    return start["status"], dict(start["headers"]), b"".join(m["body"] for m in parts)


class MemberSwitchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._real_quota_file = quota._DEFAULT_COOLDOWN_FILE
        patch_unpaused_team(self, pm="antigravity")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.quota_path = self.root / "quota_cooldowns.json"
        self.now = datetime.fromisoformat("2026-12-28T10:00:00+08:00")
        p_cd = patch.object(quota, "COOLDOWN_FILE", self.quota_path)
        p_cd.start()
        self.addCleanup(p_cd.stop)
        p_now = patch.object(quota, "_now", side_effect=lambda value: value or self.now)
        p_now.start()
        self.addCleanup(p_now.stop)
        os.environ.pop("COWORK_QUOTA_FILE", None)
        os.environ.pop("COWORK_ACTIVE_PM", None)

    def tearDown(self) -> None:
        self.assertNotEqual(self.quota_path, self._real_quota_file)
        if self._real_quota_file.exists():
            real_text = self._real_quota_file.read_text(encoding="utf-8")
            for marker in ("订阅维护", "临时检修", "别名测试", "额度保留", "手动关闭", "MCP停用", "看板一键停用"):
                self.assertNotIn(
                    marker,
                    real_text,
                    "Real state/quota_cooldowns.json must never be mutated by unit tests",
                )

    def test_atomic_write_permissions_symlinks_and_four_key_coexistence(self) -> None:
        reset_iso = (self.now + timedelta(hours=3)).isoformat()
        quota.set_cooldown("codex", reset_iso, "cooldown-test", path=self.quota_path, now=self.now)
        quota.set_low_quota("grok", "low-test", reset_at=reset_iso, path=self.quota_path, now=self.now)
        quota.set_member_mode(
            "agy_worker", "high_quality", duration="2h", reason="hq", path=self.quota_path, now=self.now
        )
        quota.set_member_mode(
            "antigravity", "direct_author", duration="2h", reason="pm", path=self.quota_path, now=self.now
        )

        paused = quota.pause_member("claude", "订阅维护", path=self.quota_path, now=self.now)
        self.assertTrue(paused["ok"])
        self.assertEqual(paused["member"], "claude")
        self.assertEqual(paused["name"], "Claude")
        self.assertTrue(paused["paused"])
        self.assertFalse(paused["previous_paused"])
        self.assertTrue(paused["changed"])
        self.assertEqual(paused["reason"], "订阅维护")
        self.assertEqual(paused["source"], "dynamic")

        # Mode must be strict 0o600
        self.assertEqual(self.quota_path.stat().st_mode & 0o777, 0o600)

        # Mutate cooldowns / low_quota / member_modes / legacy _write / _write_state -> paused_members MUST survive
        quota.set_cooldown("doubao", reset_iso, "cd2", path=self.quota_path, now=self.now)
        quota.clear_cooldown("doubao", path=self.quota_path, now=self.now)
        quota.set_low_quota("aws_quick", "low2", path=self.quota_path, now=self.now)
        quota.clear_low_quota("aws_quick", path=self.quota_path, now=self.now)
        quota.set_member_mode("deepseek", "high_quality", duration="1h", path=self.quota_path, now=self.now)
        quota.clear_member_mode("deepseek", path=self.quota_path, now=self.now)
        quota._write(
            self.quota_path,
            {"codex": {"reset_at": reset_iso, "reason": "cooldown-test", "recorded_at": self.now.isoformat()}},
        )
        quota._write_state(
            self.quota_path,
            {"codex": {"reset_at": reset_iso, "reason": "cooldown-test", "recorded_at": self.now.isoformat()}},
            {"grok": {"reason": "low-test", "reset_at": reset_iso, "recorded_at": self.now.isoformat()}},
        )

        raw = json.loads(self.quota_path.read_text(encoding="utf-8"))
        self.assertIn("codex", raw["cooldowns"])
        self.assertIn("grok", raw["low_quota"])
        self.assertIn("agy_worker", raw["member_modes"])
        self.assertIn("antigravity", raw["member_modes"])
        self.assertEqual(
            raw["paused_members"]["claude"],
            {"paused": True, "reason": "订阅维护", "updated_at": self.now.isoformat()},
        )

        # Dirty paused_members entries are sanitized without breaking valid ones
        raw["paused_members"]["dirty_int"] = {"paused": 1, "reason": "bad"}
        raw["paused_members"]["dirty_str"] = {"paused": "true"}
        raw["paused_members"]["dirty_non_dict"] = "invalid"
        self.quota_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        snap = quota.list_cooldowns(path=self.quota_path, now=self.now, prune=True)
        self.assertEqual(set(snap["paused_members"]), {"claude"})

        # Symlink target, symlink parent, and symlink .lock are all rejected
        other = self.root / "other.json"
        other.write_text('{"cooldowns": {}}', encoding="utf-8")
        sym_file = self.root / "sym_quota.json"
        sym_file.symlink_to(other)
        with self.assertRaisesRegex(ValueError, "软链接"):
            quota.pause_member("claude", path=sym_file, now=self.now)

        real_dir = self.root / "real_dir"
        real_dir.mkdir()
        sym_dir = self.root / "sym_dir"
        sym_dir.symlink_to(real_dir, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "软链接"):
            quota.pause_member("claude", path=sym_dir / "q.json", now=self.now)

        lock_target = self.root / "lock_test.json"
        decoy_lock = self.root / "decoy.lock"
        decoy_lock.write_text("x", encoding="utf-8")
        Path(str(lock_target) + ".lock").symlink_to(decoy_lock)
        with self.assertRaisesRegex(ValueError, "软链接"):
            quota.pause_member("claude", path=lock_target, now=self.now)

    def test_static_override_clean_removal_and_hidden_rejection(self) -> None:
        team = copy.deepcopy(config.load_team())
        team["members"]["claude"]["paused"] = True
        team["members"]["claude"]["paused_reason"] = "静态默认停用"
        team["members"]["grok"]["paused"] = True
        team["members"]["grok"]["hidden"] = True
        team["members"]["grok"]["paused_reason"] = "未安装 CLI (grok)"

        # Initially claude & grok are paused via static config
        eff0 = quota.effective_paused_members(team, path=self.quota_path)
        self.assertEqual(eff0["claude"]["source"], "config")
        self.assertEqual(eff0["claude"]["reason"], "静态默认停用")
        self.assertEqual(eff0["grok"]["source"], "config")

        # Dynamic resume overrides static paused=True on non-hidden member
        resumed = quota.resume_member("claude", path=self.quota_path, now=self.now, team=team)
        self.assertFalse(resumed["paused"])
        self.assertTrue(resumed["previous_paused"])
        self.assertTrue(resumed["changed"])
        self.assertEqual(resumed["source"], "dynamic")
        self.assertEqual(quota.is_member_paused("claude", team, path=self.quota_path), (False, ""))
        raw1 = json.loads(self.quota_path.read_text(encoding="utf-8"))
        self.assertIs(raw1["paused_members"]["claude"]["paused"], False)

        # Pausing claude again matches static_paused=True -> removes redundant key from state file!
        repaused = quota.pause_member("claude", path=self.quota_path, now=self.now, team=team)
        self.assertTrue(repaused["paused"])
        self.assertFalse(repaused["previous_paused"])
        self.assertTrue(repaused["changed"])
        self.assertEqual(repaused["source"], "config")
        self.assertEqual(repaused["reason"], "静态默认停用")
        raw2 = json.loads(self.quota_path.read_text(encoding="utf-8"))
        self.assertNotIn("paused_members", raw2)

        # Dynamic pause then resume on static unpaused member also removes redundant key
        p_codex = quota.pause_member("codex", "临时检修", path=self.quota_path, now=self.now, team=team)
        self.assertEqual(p_codex["source"], "dynamic")
        r_codex = quota.resume_member("codex", path=self.quota_path, now=self.now, team=team)
        self.assertEqual(r_codex["source"], "config")
        self.assertNotIn("paused_members", json.loads(self.quota_path.read_text(encoding="utf-8")))

        # Hidden member cannot be dynamically resumed or toggled on
        for fn in (
            lambda: quota.resume_member("grok", path=self.quota_path, now=self.now, team=team),
            lambda: quota.set_member_paused("grok", False, path=self.quota_path, now=self.now, team=team),
            lambda: quota.toggle_member("grok", path=self.quota_path, now=self.now, team=team),
        ):
            with self.assertRaisesRegex(ValueError, "已由 init 隐藏"):
                fn()

        # Even if disk JSON has forged paused=False for hidden member, effective_paused_members stays paused
        self.quota_path.write_text(
            json.dumps({"cooldowns": {}, "paused_members": {"grok": {"paused": False, "reason": ""}}}),
            encoding="utf-8",
        )
        eff_forged = quota.effective_paused_members(team, path=self.quota_path)
        self.assertIn("grok", eff_forged)
        self.assertEqual(eff_forged["grok"]["source"], "config")
        switch_ids = [item["member"] for item in quota.list_member_switches(path=self.quota_path, team=team)]
        self.assertNotIn("grok", switch_ids)

    def test_active_pm_protection_and_display_name_alias_resolution(self) -> None:
        # Active PM is antigravity (claimed in setUp)
        with self.assertRaisesRegex(ValueError, "不能停用当前活跃主会话 PM（antigravity）"):
            quota.pause_member("Antigravity", path=self.quota_path, now=self.now)
        with self.assertRaisesRegex(ValueError, "不能停用当前活跃主会话 PM（antigravity）"):
            quota.toggle_member("antigravity", path=self.quota_path, now=self.now)

        # force=True allows pausing active PM
        forced = quota.pause_member("Antigravity", "紧急切换", force=True, path=self.quota_path, now=self.now)
        self.assertTrue(forced["paused"])
        self.assertEqual(forced["member"], "antigravity")
        self.assertIsNone(config.resolve_active_pm(required=False))
        with self.assertRaisesRegex(ValueError, "active PM antigravity is paused"):
            config.resolve_active_pm(required=True)
        quota.resume_member("antigravity", path=self.quota_path, now=self.now)
        self.assertEqual(config.resolve_active_pm(required=True), "antigravity")

        # Display names, short names, variants, aliases (case-insensitive)
        alias_cases = [
            ("Claude", "claude"),
            ("claude_code", "claude"),
            ("CLAUDE_ADB", "claude"),
            ("Codex", "codex"),
            ("CODEX_RO", "codex"),
            ("DeepSeek", "deepseek"),
            ("DEEPSEEK_RO", "deepseek"),
            ("Gemini Pi", "gemini_pi"),
            ("AWS Quick", "aws_quick"),
            ("QUICK", "aws_quick"),
            ("Doubao", "doubao"),
            ("doubao-cli", "doubao"),
            ("CodeBuddy", "codebuddy"),
            ("codebuddy-cli", "codebuddy"),
            ("agy", "agy_worker") if "agy" in config.load_team()["members"].get("agy_worker", {}).get("aliases", []) else ("AGY", "agy_worker"),
            ("Google Flow", "google_flow"),
            ("chatgpt web", "chatgpt_web"),
        ]
        for token, expected_id in alias_cases:
            with self.subTest(token=token):
                res = quota.toggle_member(token, "别名测试", path=self.quota_path, now=self.now)
                self.assertEqual(res["member"], expected_id)
                self.assertTrue(res["paused"])
                res_back = quota.toggle_member(token, path=self.quota_path, now=self.now)
                self.assertEqual(res_back["member"], expected_id)
                self.assertFalse(res_back["paused"])

        for bad in ("", "   ", "不存在的成员", "unknown_xyz"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                quota.pause_member(bad, path=self.quota_path, now=self.now)

    def test_full_chain_gates_routing_status_guide_and_doctor(self) -> None:
        # Baseline: claude is enabled and present in live_routing & live_review_candidates
        quota.check_available("claude")
        self.assertTrue(gate.check_role("claude", "deepseek")["ok"])
        with self.assertRaisesRegex(ValueError, "禁止跳过调度"):
            gate.check_skip_member("claude")
        st0 = cli.status()
        self.assertNotIn("claude", st0["paused_members"])
        self.assertIn("claude", st0["live_routing"]["code"]["available"])
        self.assertIn("claude", [c["id"] for c in st0["live_review_candidates"]])

        # Dynamically pause claude
        quota.pause_member("Claude", "额度保留", path=self.quota_path, now=self.now)

        with self.assertRaisesRegex(ValueError, "成员 claude 已暂停使用（原因：额度保留）"):
            quota.check_available("claude_adb")
        with self.assertRaisesRegex(ValueError, "member claude is paused: 额度保留"):
            gate.check_role("claude_adb", "deepseek")
        with self.assertRaisesRegex(ValueError, "member claude is paused: 额度保留"):
            gate.check_role("deepseek", "claude")
        skip_ok = gate.check_skip_member("claude")
        self.assertTrue(skip_ok["ok"])
        self.assertEqual(skip_ok["state"], "paused")
        self.assertEqual(skip_ok["reason"], "额度保留")

        with patch.dict(os.environ, {"COWORK_ACTIVE_PM": "claude"}):
            with self.assertRaisesRegex(ValueError, "active PM claude is paused"):
                config.resolve_active_pm(required=True)
            self.assertIsNone(config.resolve_active_pm(required=False))

        st1 = cli.status()
        self.assertEqual(st1["paused_members"]["claude"], "额度保留")
        self.assertEqual(st1["members"]["claude"]["state"], "paused")
        self.assertEqual(st1["members"]["claude"]["source"], "dynamic")
        self.assertIn("claude", st1["live_routing"]["code"]["unavailable"])
        self.assertNotIn("claude", st1["live_routing"]["code"]["available"])
        self.assertNotIn("claude", [c["id"] for c in st1["live_review_candidates"]])

        gp = cli.guide_payload()
        self.assertTrue(gp["team"]["members"]["claude"]["paused"])
        self.assertEqual(gp["team"]["members"]["claude"]["paused_reason"], "额度保留")
        self.assertIn("[PAUSED: 额度保留]", cli.render_guide(gp))

        # doctor() skips dynamically paused claude binary requirement
        def fake_bin(name: str, **_kw):
            return None if name == "claude" else f"/fake/{name}"

        with patch.object(dispatch, "resolve_bin", side_effect=fake_bin), \
             patch.object(cli, "_http_mcp_health", return_value={"ok": True, "running": False, "pid": None, "stale": False}):
            doc_paused = cli.doctor()
            self.assertNotIn("claude", doc_paused["required_binaries"])

            # Resume claude -> required_binaries includes claude again and detects missing binary
            quota.resume_member("claude", path=self.quota_path, now=self.now)
            doc_resumed = cli.doctor()
            self.assertIn("claude", doc_resumed["required_binaries"])
            self.assertFalse(doc_resumed["ok"])

        st2 = cli.status()
        self.assertNotIn("claude", st2["paused_members"])
        self.assertIn("claude", st2["live_routing"]["code"]["available"])
        self.assertIn("claude", [c["id"] for c in st2["live_review_candidates"]])

    def test_cli_member_and_quota_subcommands_and_mcp_tool(self) -> None:
        def run_cli(args: list[str]) -> tuple[int, str]:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(args)
            return rc, buf.getvalue().strip()

        # Human-friendly `member off` / `on` / `toggle` / `status` and aliases
        rc, out = run_cli(["member", "off", "Claude", "--reason", "手动关闭"])
        self.assertEqual(rc, 0)
        self.assertIn("已停用", out)
        self.assertIn("claude", out)
        self.assertIn("手动关闭", out)

        rc, out = run_cli(["member", "status"])
        self.assertEqual(rc, 0)
        self.assertIn("Claude (claude", out)
        self.assertIn("已停用（原因：手动关闭）", out)

        rc, out = run_cli(["member", "status", "--json"])
        self.assertEqual(rc, 0)
        status_json = json.loads(out)
        self.assertTrue(status_json["ok"])
        self.assertEqual(status_json["paused_count"], 1)

        rc, out = run_cli(["member", "enable", "claude_adb", "--json"])
        self.assertEqual(rc, 0)
        self.assertFalse(json.loads(out)["paused"])

        rc, out = run_cli(["member", "disable", "codex", "--reason", "别名停用", "--json"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["paused"])

        rc, out = run_cli(["member", "resume", "Codex"])
        self.assertEqual(rc, 0)
        self.assertIn("已启用", out)

        rc, out = run_cli(["member", "toggle", "deepseek", "--reason", "切换测试", "--json"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["paused"])
        rc, out = run_cli(["member", "toggle", "deepseek"])
        self.assertEqual(rc, 0)
        self.assertIn("已启用", out)

        # Active PM block via CLI returns exit code 1
        rc, out = run_cli(["member", "pause", "antigravity"])
        self.assertEqual(rc, 1)
        self.assertIn("不能停用当前活跃主会话 PM", out)
        rc, out = run_cli(["member", "pause", "antigravity", "--json"])
        self.assertEqual(rc, 1)
        self.assertFalse(json.loads(out)["ok"])

        # `quota pause / resume / toggle` compatibility subcommands
        rc, out = run_cli(["quota", "pause", "--member", "claude", "--reason", "quota子命令"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["paused"])
        rc, out = run_cli(["quota", "toggle", "--member", "claude"])
        self.assertEqual(rc, 0)
        self.assertFalse(json.loads(out)["paused"])
        rc, out = run_cli(["quota", "resume", "--member", "claude"])
        self.assertEqual(rc, 0)
        self.assertFalse(json.loads(out)["changed"])

        # MCP `quota` tool actions: pause / resume / toggle / status
        tools_before = mcp_server._registered_tool_names()
        self.assertIn("quota", tools_before)
        self.assertFalse(mcp_server.quota("pause")["ok"])
        mcp_p = mcp_server.quota("pause", member="Claude", reason="MCP停用")
        self.assertTrue(mcp_p["ok"])
        self.assertTrue(mcp_p["paused"])
        self.assertIn("claude", mcp_server.quota("status")["paused_members"])
        mcp_pm_err = mcp_server.quota("pause", member="antigravity")
        self.assertFalse(mcp_pm_err["ok"])
        self.assertEqual(mcp_pm_err["severity"], "S2")
        mcp_t = mcp_server.quota("toggle", member="claude")
        self.assertTrue(mcp_t["ok"])
        self.assertFalse(mcp_t["paused"])
        mcp_r = mcp_server.quota("resume", member="claude")
        self.assertTrue(mcp_r["ok"])
        self.assertFalse(mcp_r["paused"])

    def test_dashboard_overview_signature_http_api_and_compendium_sync(self) -> None:
        mon_dir = self.root / "monitor"
        mon_dir.mkdir(exist_ok=True)

        with patch.dict(
            os.environ,
            {
                "COWORK_USAGE_FILE": str(self.root / "ledger.jsonl"),
                "COWORK_MONITOR_DIR": str(mon_dir),
                "COWORK_QUOTA_FILE": str(self.quota_path),
                "COWORK_SESSIONS_FILE": str(self.root / "sessions.json"),
                "COWORK_TASK_SESSIONS_FILE": str(self.root / "task_sessions.json"),
                "COWORK_MCP_PID_FILE": str(self.root / "offline.pid"),
                "COWORK_ANTIGRAVITY_BRAIN_DIR": str(self.root / "empty-brain"),
            },
        ), patch.object(pm, "ROOT", self.root), patch.object(
            dashboard.provider_quota, "get_cached_quotas", return_value={}
        ), patch.object(
            terminal, "open_new_terminal", side_effect=AssertionError("unexpected Terminal")
        ):
            sessions.set_active_main(("antigravity", "dash-main-session"))
            sig0 = dashboard._signature()
            self.assertEqual(len(sig0), 12)

            app = mcp_server.mcp.streamable_http_app()

            def post_pause(body_obj, expected=200, raw_bytes: bytes | None = None, **extra_headers):
                payload = raw_bytes if raw_bytes is not None else json.dumps(body_obj).encode("utf-8")
                headers = {"host": "127.0.0.1:8765", "content-type": "application/json", **extra_headers}
                code, _, resp_body = asyncio.run(
                    _asgi_request(app, "POST", "/api/member-pause", headers, payload)
                )
                self.assertEqual(code, expected, resp_body)
                return json.loads(resp_body)

            # 1. Pause claude via HTTP API
            res_p = post_pause({"member": "claude", "action": "pause", "reason": "看板一键停用"})
            self.assertTrue(res_p["ok"])
            self.assertTrue(res_p["paused"])
            self.assertEqual(res_p["reason"], "看板一键停用")

            sig1 = dashboard._signature()
            self.assertEqual(len(sig1), 12)
            self.assertNotEqual(sig0, sig1)

            ov1 = dashboard.build_overview_payload()
            by_id1 = {m["id"]: m for m in ov1["members"]}
            self.assertTrue(by_id1["claude"]["paused"])
            self.assertEqual(by_id1["claude"]["paused_reason"], "看板一键停用")
            self.assertEqual(by_id1["claude"]["pause_source"], "dynamic")
            self.assertFalse(by_id1["claude"]["hidden"])
            self.assertEqual(by_id1["claude"]["quota"]["state"], "paused")

            # Compendium reflects dynamic pause
            comp1 = render_compendium_html.render_html(config.load_team(), config.load_guide(), {})
            claude_card1 = comp1.split('id="card-claude"', 1)[1].split("</button>", 1)[0]
            self.assertIn(">已暂停</span>", claude_card1)
            self.assertIn("看板一键停用", comp1)

            # 2. Toggle claude back on via HTTP API (default action='toggle')
            res_t = post_pause({"member": "claude"})
            self.assertTrue(res_t["ok"])
            self.assertFalse(res_t["paused"])
            sig2 = dashboard._signature()
            self.assertNotEqual(sig1, sig2)

            ov2 = dashboard.build_overview_payload()
            by_id2 = {m["id"]: m for m in ov2["members"]}
            self.assertFalse(by_id2["claude"]["paused"])
            self.assertIsNone(by_id2["claude"]["paused_reason"])
            self.assertIsNone(by_id2["claude"]["pause_source"])
            self.assertEqual(by_id2["claude"]["quota"]["state"], "available")

            comp2 = render_compendium_html.render_html(config.load_team(), config.load_guide(), {})
            claude_card2 = comp2.split('id="card-claude"', 1)[1].split("</button>", 1)[0]
            self.assertIn(">已启用</span>", claude_card2)

            # 3. 400 validation errors (bad JSON, non-dict, missing member, bad action, non-bool force, active PM without force)
            post_pause(None, expected=400, raw_bytes=b"{bad json")
            post_pause(["not-a-dict"], expected=400)
            post_pause({"member": ""}, expected=400)
            post_pause({"member": "claude", "action": "destroy"}, expected=400)
            post_pause({"member": "claude", "action": "pause", "force": 1}, expected=400)
            post_pause({"member": "claude", "action": "pause", "reason": 123}, expected=400)
            post_pause({"member": "unknown_bot", "action": "pause"}, expected=400)
            pm_block = post_pause({"member": "antigravity", "action": "pause"}, expected=400)
            self.assertIn("不能停用当前活跃主会话 PM", pm_block["reason"])

            # 4. 403 cross-origin / invalid host protection
            post_pause({"member": "claude"}, expected=403, origin="https://evil.example")
            post_pause({"member": "claude"}, expected=403, **{"sec-fetch-site": "cross-site"})
            post_pause({"member": "claude"}, expected=403, host="evil.example")

        # Verify dashboard.html CSP & switch column markers
        html_text = (ROOT / "src" / "cowork" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("<th>开关</th>", html_text)
        self.assertIn("api('member-pause'", html_text)
        self.assertIn("当前活跃 PM 不可直接停用", html_text)
        self.assertNotIn("innerHTML", html_text)
        self.assertNotIn("onclick=", html_text.lower().replace(".onclick=", ""))

    def test_resume_task_blocks_paused_member_allows_cooldown(self) -> None:
        session_file = self.root / "claude-session.jsonl"
        session_file.write_text("{}\n", encoding="utf-8")
        record = {
            "task_id": "resume-pause-1",
            "worker": "claude_adb",
            "protocol": "claude",
            "session_id": "11111111-2222-3333-4444-555555555555",
            "session_file": str(session_file),
            "cwd": str(self.root),
            "status": "stopped",
        }
        quota.pause_member("claude", "订阅维护", path=self.quota_path, now=self.now)
        with patch.object(sessions, "list_task_sessions", return_value=[record]), \
             patch.object(terminal, "open_new_terminal", side_effect=AssertionError("should not open terminal")):
            with self.assertRaisesRegex(ValueError, "成员 claude 已暂停使用"):
                cli.resume_task("resume-pause-1", dry_run=True)
            with self.assertRaisesRegex(ValueError, "成员 claude 已暂停使用"):
                cli.resume_task("resume-pause-1", dry_run=False)

        # Legacy record with only protocol (no member/worker) is also blocked
        legacy_record = {
            "task_id": "resume-pause-legacy",
            "protocol": "claude",
            "session_id": "11111111-2222-3333-4444-555555555555",
            "session_file": str(session_file),
            "cwd": str(self.root),
            "status": "stopped",
        }
        with patch.object(sessions, "list_task_sessions", return_value=[legacy_record]), \
             patch.object(terminal, "open_new_terminal", side_effect=AssertionError("should not open terminal")):
            with self.assertRaisesRegex(ValueError, "成员 claude 已暂停使用"):
                cli.resume_task("resume-pause-legacy", dry_run=True)

        # Resuming and placing in cooldown still permits manual native session resume
        quota.resume_member("claude", path=self.quota_path, now=self.now)
        reset_iso = (self.now + timedelta(hours=2)).isoformat()
        quota.set_cooldown("claude", reset_iso, "cooldown-only", path=self.quota_path, now=self.now)
        with patch.object(sessions, "list_task_sessions", return_value=[record]), \
             patch.object(dispatch, "resolve_bin", return_value="/fake/claude"):
            res = cli.resume_task("resume-pause-1", dry_run=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["protocol"], "claude")
