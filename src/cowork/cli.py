"""Unified Code-First CLI for The Co-Work Compendium."""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__, update_check
from . import browser_policy, budget, dispatch, gate, monitor, quota, router, sessions, terminal as terminal_io
from .pill import manager as pill_manager
from .config import (
    DEEPSEEK_PATCH_DIR,
    ROOT,
    STATE_DIR,
    TEAM_FILE,
    load_guide,
    load_team,
    resolve_active_pm,
    resolve_main_cli,
    resolve_member_id,
)
from .taxonomy import taxonomy_payload


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


_SYNTAX_CACHE: dict[tuple[str, int, int, int, int], str | None] = {}


_FINGERPRINT_UNTRACKED_PREFIXES = (b"src/", b"tests/", b"config/", b"tools/", b"scripts/", b".agents/skills/", b"skills/")
_FINGERPRINT_UNTRACKED_FILES = frozenset({b"manage.py"})


def workspace_fingerprint(root: Path = ROOT) -> dict[str, Any] | None:
    """Hash tracked worktree changes and untracked core source/config/test files without updating the git index."""
    env = dict(PATH=os.defpath, LC_ALL="C", GIT_OPTIONAL_LOCKS="0", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_NOSYSTEM="1", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_NO_REPLACE_OBJECTS="1")
    try:
        def git(*args: str) -> bytes:
            return subprocess.check_output(["git", "-C", str(root), "-c", "core.fsmonitor=false",
                                            "-c", "core.hooksPath=" + os.devnull, *args],
                                           env=env, stderr=subprocess.DEVNULL, timeout=30)
        output = git("status", "--porcelain=v2", "--branch", "--untracked-files=all", "-z")
        records = output.split(b"\0")
        head = "(initial)"
        paths: set[bytes] = set()
        i = 0
        while i < len(records):
            record = records[i]
            if not record:
                i += 1
                continue
            if record.startswith(b"# branch.oid "):
                head = record[len(b"# branch.oid "):].decode("ascii")
            elif record.startswith(b"1 "):
                # Ordinary records have eight fixed fields followed by the path.
                fields = record.split(b" ", 8)
                if len(fields) != 9:
                    raise ValueError("invalid porcelain v2 ordinary record")
                paths.add(fields[8])
            elif record.startswith(b"2 "):
                # Rename records have nine fixed fields followed by the new path;
                # the original path is the next NUL-separated field.
                fields = record.split(b" ", 9)
                if len(fields) != 10:
                    raise ValueError("invalid porcelain v2 rename record")
                paths.add(fields[9])
                i += 1
                if i >= len(records) or not records[i]:
                    raise ValueError("missing porcelain v2 original rename path")
                paths.add(records[i])
            elif record.startswith(b"u "):
                fields = record.split(b" ", 10)
                if len(fields) != 11:
                    raise ValueError("invalid porcelain v2 unmerged record")
                paths.add(fields[10])
            elif record.startswith(b"? "):
                untracked = record[2:]
                if (root != ROOT and not untracked.startswith((b"tasks/", b"state/"))
                        or untracked in _FINGERPRINT_UNTRACKED_FILES or untracked.startswith(_FINGERPRINT_UNTRACKED_PREFIXES)
                        or untracked.lower().endswith((b".py", b".sh", b".bash", b".zsh", b".js", b".ts", b".rb", b".swift"))):
                    paths.add(untracked)
            i += 1
        if head == "(initial)":
            try:
                head = git("rev-parse", "HEAD").strip().decode("ascii")
            except subprocess.CalledProcessError:
                pass
        digest = hashlib.sha256()
        for raw in sorted(paths):
            path = root / os.fsdecode(raw)
            if path.is_symlink():
                content = b"L" + os.fsencode(os.readlink(path))
            elif path.is_file():
                content = b"F" + path.read_bytes()
            elif path.is_dir():
                content = b"D"
            else:
                content = b"X"
            digest.update(len(raw).to_bytes(8, "big") + raw + len(content).to_bytes(8, "big") + content)
        return {"git_head": head, "dirty_sha256": digest.hexdigest(), "dirty_files": len(paths)}
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return None


def _format_low_quota_note(info: dict[str, Any]) -> str:
    reason = str(info.get("reason") or "").strip()
    reset_at = info.get("reset_at")
    if isinstance(reset_at, str) and reset_at.strip():
        if reason and reset_at not in reason:
            return f"{reason}（预计刷新：{reset_at}）"
        return reason or f"预计刷新：{reset_at}"
    return reason


def status(main_cli: str | None = None, main_session_id: str | None = None) -> dict[str, Any]:
    team = load_team()
    databases: dict[str, Any] = {}
    for name in team.get("databases", ()):
        path = STATE_DIR / name
        exists = path.is_file() and not path.is_symlink()
        databases[name] = {"exists": exists, "size_bytes": path.stat().st_size if exists else None}
    hidden_members = [
        ident for ident, cfg in team["members"].items()
        if cfg.get("hidden") is True
    ]
    quota_snap = quota.list_cooldowns(prune=False)
    active_cooldowns = quota_snap.get("active") if isinstance(quota_snap.get("active"), dict) else {}
    dynamic_low = quota_snap.get("low_quota") if isinstance(quota_snap.get("low_quota"), dict) else {}
    member_modes = quota_snap.get("member_modes") if isinstance(quota_snap.get("member_modes"), dict) else {}
    dynamic_paused = quota_snap.get("paused_members") if isinstance(quota_snap.get("paused_members"), dict) else {}
    speed_tiers = quota_snap.get("speed_tiers") if isinstance(quota_snap.get("speed_tiers"), dict) else {}
    entry = resolve_main_cli(main_cli, main_session_id)
    active_pm = resolve_active_pm(team, main_cli=entry, required=False)
    paused_map = quota.effective_paused_members(team, dynamic_paused=dynamic_paused, active_pm=active_pm)
    paused_members = {ident: info["reason"] for ident, info in paused_map.items()}
    low_map = quota.effective_low_quota(team, dynamic_low=dynamic_low)
    low_quota_members = {ident: _format_low_quota_note(info) for ident, info in low_map.items()}
    members_availability = quota.member_availability(
        team, active_pm=active_pm, cooldowns=active_cooldowns, dynamic_low=dynamic_low, dynamic_paused=dynamic_paused,
    )
    for ident, circuit in quota.health_circuits(members_availability).items():
        members_availability[ident]["health_circuit"] = circuit
    for ident, mode_info in member_modes.items():
        if ident in members_availability and isinstance(mode_info, dict):
            q_slot, pm_slot = quota.extract_member_mode_slots(ident, mode_info)
            primary = q_slot or pm_slot
            if primary is not None:
                active_entry: dict[str, Any] = {
                    "mode": primary.get("mode"),
                    "reset_at": primary.get("reset_at"),
                    "fallback_mode": primary.get(
                        "fallback_mode",
                        "pm_only" if primary.get("mode") == "direct_author" else "cost_effective",
                    ),
                }
                if q_slot is not None and pm_slot is not None:
                    active_entry["pm_mode"] = {
                        "mode": pm_slot.get("mode"),
                        "reset_at": pm_slot.get("reset_at"),
                        "fallback_mode": pm_slot.get("fallback_mode", "pm_only"),
                    }
                members_availability[ident]["active_mode"] = active_entry
    codex_speed_record = speed_tiers.get("codex") if isinstance(speed_tiers.get("codex"), dict) else None
    if isinstance(codex_speed_record, dict) and codex_speed_record.get("tier") == "priority":
        codex_speed_entry: dict[str, Any] = {
            "tier": "priority",
            "reset_at": codex_speed_record.get("reset_at"),
            "fallback_tier": codex_speed_record.get("fallback_tier", "default"),
        }
    else:
        codex_speed_entry = {"tier": "default", "reset_at": None, "fallback_tier": "default"}
    if "codex" in members_availability:
        members_availability["codex"]["speed_tier"] = codex_speed_entry
    routing_live = quota.live_routing(team, availability=members_availability)
    review_live = quota.live_review_candidates(team, availability=members_availability)
    _, pm_direct_mode = (
        quota.extract_member_mode_slots(active_pm, member_modes.get(active_pm))
        if active_pm
        else (None, None)
    )
    pm_direct_author_enabled = (
        bool(active_pm)
        and (
            team.get("policies", {}).get("pm_direct_author_by_main_cli", {}).get(entry) == active_pm
            or pm_direct_mode is not None
        )
    )
    avoid_window_members = {
        ident: info["avoid_window"]
        for ident, info in members_availability.items()
        if isinstance(info.get("avoid_window"), dict)
    }
    return {
        "ok": True,
        "schema_version": team.get("schema_version", 2),
        "config": str(TEAM_FILE),
        "member_count": len(team["members"]),
        "pm": active_pm,
        "pm_direct_author_enabled": pm_direct_author_enabled,
        "pm_direct_author_reset_at": pm_direct_mode.get("reset_at") if pm_direct_mode else None,
        "fix_on_error": bool(team.get("policies", {}).get("fix_on_error", True)),
        "skip_member_only_when": list(team.get("policies", {}).get("skip_member_only_when") or ["paused", "cooldown"]),
        "paused_members": paused_members,
        "hidden_members": hidden_members,
        "visible_member_count": len(team["members"]) - len(hidden_members),
        "low_quota_members": low_quota_members,
        "avoid_window_members": avoid_window_members,
        "members": members_availability,
        "live_routing": routing_live,
        "live_review_candidates": review_live,
        "databases": databases,
        "locks": {},
        "quota_cooldowns": active_cooldowns,
        "member_modes": member_modes,
        "speed_tiers": speed_tiers,
    }


def syntax_audit() -> dict[str, Any]:
    checked = 0
    errors: list[dict[str, str]] = []
    targets = (
        [ROOT / "manage.py"]
        + sorted((ROOT / "src" / "cowork").glob("*.py"))
        + sorted((ROOT / "tools").glob("*.py"))
        + sorted((ROOT / "tests").glob("*.py"))
    )
    for path in targets:
        if path.is_symlink() or not path.is_file():
            continue
        checked += 1
        try:
            resolved = path.resolve()
            stat = resolved.stat()
            key = (str(resolved), stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
            if key not in _SYNTAX_CACHE:
                try:
                    ast.parse(resolved.read_text(encoding="utf-8"), filename=str(path))
                except (SyntaxError, UnicodeDecodeError, OSError) as exc:
                    _SYNTAX_CACHE[key] = str(exc)
                else:
                    _SYNTAX_CACHE[key] = None
            error = _SYNTAX_CACHE[key]
            if error is not None:
                errors.append({"file": str(path), "error": error})
        except (SyntaxError, UnicodeDecodeError, OSError, RuntimeError) as exc:
            errors.append({"file": str(path), "error": str(exc)})
    return {"ok": not errors, "checked": checked, "errors": errors}


def _discover_test_targets() -> list[str]:
    targets: list[str] = []
    for folder in (ROOT / "tests", ROOT / "tools"):
        if folder.is_dir():
            for path in sorted(folder.glob("test_*.py")):
                targets.append(str(path))
    return targets


class _CheckBinding(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        groups = getattr(namespace, self.dest, None) or []
        if self.nargs == 2:
            groups.append((tuple(values), []))
        elif groups:
            groups[-1][1].append(values)
        else:
            raise argparse.ArgumentError(self, "--delivery-file must follow --bind TASK_ID ATTEMPT_ID")
        setattr(namespace, self.dest, groups)


_ORIGINAL_DISCOVER = unittest.TestLoader.discover


def check(workers: int | None = None) -> dict[str, Any]:
    started = time.perf_counter()
    result = status()
    syntax = syntax_audit()
    result["syntax"] = syntax
    test_files = _discover_test_targets()
    test_dirs = [ROOT / "tests", ROOT / "tools"]
    original_path = list(sys.path)
    original_cwd = Path.cwd()
    original_dont_write_bytecode = sys.dont_write_bytecode
    for folder in reversed([ROOT, ROOT / "src", *test_dirs]):
        if str(folder) not in sys.path:
            sys.path.insert(0, str(folder))
    sys.dont_write_bytecode = True
    prev_suite_flag = quota._TEST_SUITE_ACTIVE
    quota._TEST_SUITE_ACTIVE = True
    active_pm = os.environ.pop("COWORK_ACTIVE_PM", None)
    try:
        os.chdir(ROOT)
        from . import check_engine

        green = syntax["ok"] and all(item["exists"] for item in result["databases"].values())
        result["tests"] = check_engine.execute(ROOT, test_files, workers, _ORIGINAL_DISCOVER, green)
    finally:
        if active_pm is None:
            os.environ.pop("COWORK_ACTIVE_PM", None)
        else:
            os.environ["COWORK_ACTIVE_PM"] = active_pm
        quota._TEST_SUITE_ACTIVE = prev_suite_flag
        os.chdir(original_cwd)
        sys.dont_write_bytecode = original_dont_write_bytecode
        sys.path[:] = original_path
    result["ok"] = green and result["tests"]["returncode"] == 0
    result["workspace_fingerprint"] = workspace_fingerprint()
    result["duration_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return result


def _http_mcp_health() -> dict[str, Any]:
    offline = {"running": False, "pid": None, "ok": True, "stale": False}
    try:
        pid_file = Path(os.getenv("COWORK_MCP_PID_FILE") or STATE_DIR / "cowork_http_mcp.pid")
        raw = pid_file.read_text(encoding="ascii").strip()
        if not raw.isdecimal() or (pid := int(raw)) <= 0:
            return offline
    except (OSError, ValueError):
        return offline
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return {**offline, "pid": pid}
    except PermissionError:
        pass

    result = {"running": True, "pid": pid, "ok": False, "stale": False}
    try:
        from .mcp_server import probe_http_mcp
        host = os.getenv("COWORK_MCP_HOST") or "127.0.0.1"
        port = os.getenv("COWORK_MCP_PORT") or "8765"
        path = os.getenv("COWORK_MCP_PATH") or "/mcp"
        probe = probe_http_mcp(f"http://{host}:{port}/{path.lstrip('/')}", expected_pid=pid)
        stale = bool(probe.get("stale") or (probe.get("runtime") or {}).get("stale"))
        result.update(stale=stale, ok=probe.get("ok") is True and not stale,
                      errors=probe.get("errors", []))
    except Exception as exc:
        result["errors"] = [f"{type(exc).__name__}: {exc}"]
    return result


def _http_mcp_e2e(mcp_http: dict[str, Any]) -> dict[str, Any]:
    if not mcp_http.get("running"):
        return {
            "ok": False,
            "error": "HTTP MCP server is not running; start it with tools/restart_cowork_http_mcp.sh",
        }
    try:
        from .mcp_server import probe_http_mcp_e2e
        host = os.getenv("COWORK_MCP_HOST") or "127.0.0.1"
        port = os.getenv("COWORK_MCP_PORT") or "8765"
        path = os.getenv("COWORK_MCP_PATH") or "/mcp"
        url = f"http://{host}:{port}/{path.lstrip('/')}"
        return probe_http_mcp_e2e(url, expected_pid=mcp_http.get("pid"))
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


_AUTO_HIDDEN_PREFIX = "未检测到本机 CLI"
_NOT_IN_TEAM_REASON = "未加入团队（已从视图隐藏）"
_PM_FALLBACK_ORDER = (
    "antigravity", "claude", "codex", "gemini_pi", "deepseek",
    "doubao", "codebuddy", "aws_quick", "grok",
)
_CLI_RECOMMEND_NOTES: dict[str, str] = {
    "antigravity": "全局调度、规划与全栈实现",
    "agy_worker": "AGY 独立执行位（Flash-Lite/Flash/Pro/Ultra 四档精准路由）",
    "claude": "复杂架构设计与深度代码审查",
    "codex": "代码实现、调试与跨家族只读复核",
    "deepseek": "高性价比推理、代码实现与只读复核",
    "gemini_pi": "长文档写作、调研与开发",
    "aws_quick": "跨家族只读复核与方案规划",
    "doubao": "跨家族只读复核与轻量代码实现",
    "codebuddy": "轻量开发与多家族复核",
    "grok": "跨家族复核与快查分析",
}


def _member_cli_installed(ident: str, entry: dict[str, Any], probe: dict[str, Any]) -> tuple[bool, str | None]:
    """Check whether a member's backing CLI binary is installed on this host."""
    cli_cfg = entry.get("cli")
    binaries = probe.get("binaries") if isinstance(probe.get("binaries"), dict) else {}
    if isinstance(cli_cfg, dict):
        exe = cli_cfg.get("executable")
        path = binaries.get(exe) if isinstance(exe, str) else None
        return bool(path), path
    if isinstance(entry.get("web"), dict) or ident != "antigravity":
        # Non-CLI web media channels (google_flow / chatgpt_web) rely on ego-browser
        path = binaries.get("ego-browser")
        return bool(path), path
    # Desktop App PM (e.g. antigravity) has no CLI subprocess block; infer presence from agy companion CLI
    path = binaries.get("agy")
    return bool(path), path


def scan_local_clis(team: dict[str, Any] | None = None, team_path: Path | None = None) -> dict[str, Any]:
    """Read-only scan separating installed local CLIs from recommended CLIs to install."""
    data = load_team(team_path) if team is None else team
    probe = dispatch.probe_team(data)
    binaries = probe.get("binaries") if isinstance(probe.get("binaries"), dict) else {}
    installed_clis: list[dict[str, Any]] = []
    recommended_clis: list[dict[str, Any]] = []
    web_channels: list[dict[str, Any]] = []
    installed_families: set[str] = set()

    for ident, entry in data["members"].items():
        is_cli = isinstance(entry.get("cli"), dict)
        is_web = isinstance(entry.get("web"), dict) or (not is_cli and ident != "antigravity")
        installed, bin_path = _member_cli_installed(ident, entry, probe)
        if not is_cli:
            if is_web:
                web_channels.append({
                    "id": ident,
                    "name": entry.get("name") or ident,
                    "family": entry.get("family"),
                    "executable": "ego-browser",
                    "installed": installed,
                    "path": bin_path,
                    "in_team": entry.get("hidden") is not True,
                })
            continue
        item = {
            "id": ident,
            "name": entry.get("name") or ident,
            "family": entry.get("family"),
            "executable": entry["cli"]["executable"],
            "installed": installed,
            "path": bin_path,
            "in_team": entry.get("hidden") is not True,
            "paused": entry.get("paused") is True,
            "note": _CLI_RECOMMEND_NOTES.get(ident, "通用任务执行与复核"),
        }
        if installed:
            installed_clis.append(item)
            if isinstance(item["family"], str):
                installed_families.add(item["family"])
        else:
            recommended_clis.append(item)

    recommended_clis.sort(
        key=lambda item: (0 if item.get("family") not in installed_families else 1, item["id"])
    )
    for item in recommended_clis:
        item["cross_family_complement"] = item.get("family") not in installed_families

    return {
        "pm": resolve_active_pm(data, required=False),
        "installed_clis": installed_clis,
        "recommended_clis": recommended_clis,
        "web_channels": web_channels,
        "extras": {
            "swiftc": dispatch.resolve_bin("swiftc"),
            "ego-browser": binaries.get("ego-browser"),
            "adb": binaries.get("adb"),
        },
        "probe": probe,
    }


def _parse_member_tokens(raw_tokens: list[str] | None, team: dict[str, Any]) -> list[str]:
    resolved: list[str] = []
    for token in raw_tokens or []:
        for part in str(token).split(","):
            clean = part.strip()
            if not clean:
                continue
            mid = resolve_member_id(clean, team)
            if mid not in resolved:
                resolved.append(mid)
    return resolved


def _assert_no_symlink_path(path: Path) -> None:
    """Reject symlink target or symlinked parent components."""
    if path.is_symlink():
        raise ValueError(f"拒绝写入软链接配置文件: {path}")
    try:
        rel = path.relative_to(ROOT)
    except ValueError:
        if path.parent.is_symlink():
            raise ValueError(f"拒绝写入软链接父目录: {path.parent}")
        return
    cur = ROOT
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"拒绝写入包含软链接的路径: {cur}")


def _fsync_dir(directory: Path) -> None:
    try:
        dir_fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def init_workspace(
    *,
    pm: str | None = None,
    dry_run: bool = False,
    members: list[str] | None = None,
    add: list[str] | None = None,
    remove: list[str] | None = None,
    team_path: Path | None = None,
) -> dict[str, Any]:
    """Scan local CLIs and update config/team.json so only chosen team CLIs are visible."""
    target_path = Path(team_path) if team_path is not None else Path(TEAM_FILE)
    _assert_no_symlink_path(target_path)
    team = load_team(target_path)
    scan = scan_local_clis(team)
    probe = scan["probe"]

    explicit_members = _parse_member_tokens(members, team) if members is not None else None
    add_set = set(_parse_member_tokens(add, team))
    remove_set = set(_parse_member_tokens(remove, team))
    overlap = add_set & remove_set
    if overlap:
        raise ValueError(f"不能同时 --add 与 --remove 同一成员: {sorted(overlap)}")

    updated = json.loads(json.dumps(team, ensure_ascii=False))
    enabled: list[dict[str, Any]] = []
    hidden_out: list[dict[str, Any]] = []
    manually_paused: list[dict[str, Any]] = []
    detected_cli_ids = [item["id"] for item in scan["installed_clis"]]

    explicit_set = set(explicit_members) if explicit_members is not None else None
    if explicit_set is not None and (explicit_set & remove_set):
        raise ValueError(f"不能同时 --members 与 --remove 同一成员: {sorted(explicit_set & remove_set)}")
    if pm is not None:
        canonical_pm = resolve_member_id(pm, updated)
        if canonical_pm in remove_set:
            raise ValueError(f"不能同时 --pm 与 --remove 同一成员: {canonical_pm}")
        pm_entry = updated["members"].get(canonical_pm, {})
        if isinstance(pm_entry.get("web"), dict) or (
            not isinstance(pm_entry.get("cli"), dict) and canonical_pm != "antigravity"
        ):
            raise ValueError(f"--pm 必须指定 CLI 或桌面端主会话成员，不能是网页媒体渠道 {canonical_pm}")
        if explicit_set is not None:
            explicit_set.add(canonical_pm)
    else:
        canonical_pm = None

    for ident, entry in updated["members"].items():
        is_cli = isinstance(entry.get("cli"), dict)
        is_web = isinstance(entry.get("web"), dict) or (not is_cli and ident != "antigravity")
        exe_label = entry["cli"]["executable"] if is_cli else ("ego-browser" if is_web else "desktop-app")
        installed, bin_path = _member_cli_installed(ident, entry, probe)

        reason_str = str(entry.get("paused_reason") or "")
        was_auto_hidden = (
            reason_str.startswith(_AUTO_HIDDEN_PREFIX)
            or reason_str == _NOT_IN_TEAM_REASON
        )
        was_manually_paused = entry.get("paused") is True and not was_auto_hidden

        if ident in add_set or (canonical_pm is not None and ident == canonical_pm):
            entry.pop("paused", None)
            entry.pop("paused_reason", None)
            entry.pop("hidden", None)
        elif ident in remove_set:
            entry["paused"] = True
            entry["hidden"] = True
            if not was_manually_paused:
                entry["paused_reason"] = _NOT_IN_TEAM_REASON
        elif explicit_set is not None:
            if ident in explicit_set:
                entry.pop("paused", None)
                entry.pop("paused_reason", None)
                entry.pop("hidden", None)
            elif is_cli or not is_web:
                entry["paused"] = True
                entry["hidden"] = True
                if not was_manually_paused:
                    entry["paused_reason"] = (
                        _NOT_IN_TEAM_REASON if installed else f"{_AUTO_HIDDEN_PREFIX} ({exe_label})"
                    )
            elif not installed:
                entry["paused"] = True
                entry["hidden"] = True
                if not was_manually_paused:
                    entry["paused_reason"] = f"{_AUTO_HIDDEN_PREFIX} ({exe_label})"
        else:
            if not installed:
                entry["paused"] = True
                entry["hidden"] = True
                if not was_manually_paused:
                    entry["paused_reason"] = f"{_AUTO_HIDDEN_PREFIX} ({exe_label})"
            elif was_auto_hidden:
                entry.pop("paused", None)
                entry.pop("paused_reason", None)
                entry.pop("hidden", None)

        summary_item = {
            "id": ident,
            "name": entry.get("name") or ident,
            "family": entry.get("family"),
            "executable": exe_label,
            "path": bin_path,
            "installed": installed,
            "is_cli": is_cli,
        }
        if entry.get("hidden") is True:
            hidden_out.append(summary_item)
        elif entry.get("paused") is True:
            manually_paused.append({**summary_item, "reason": entry.get("paused_reason")})
        else:
            enabled.append(summary_item)

    enabled_cli_ids = [item["id"] for item in enabled if item["is_cli"]]
    if not enabled_cli_ids:
        if remove_set:
            raise ValueError("至少需要保留 1 个已启用的 CLI 成员，不能移除最后一个可用成员。")
        return {
            "ok": True,
            "dry_run": dry_run,
            "changed": False,
            "config": str(target_path),
            "pm": resolve_active_pm(team, required=False),
            "detected_cli_count": len(detected_cli_ids),
            "installed_clis": scan["installed_clis"],
            "recommended_clis": scan["recommended_clis"],
            "enabled": enabled,
            "manually_paused": manually_paused,
            "hidden": hidden_out,
            "extras": scan["extras"],
            "warning": "未检测到任何已安装的成员 CLI，已保持现有配置不变。请先安装至少一个 CLI 后重新运行 `python3 -B manage.py init`。",
        }

    # No static "pm" fallback in team.json; PM is always bound dynamically via sessions claim / COWORK_ACTIVE_PM.
    updated.pop("pm", None)
    chosen_pm = canonical_pm or resolve_active_pm(updated, required=False)
    if chosen_pm is None or updated["members"].get(str(chosen_pm), {}).get("hidden") is True or updated["members"].get(str(chosen_pm), {}).get("paused") is True:
        for candidate in _PM_FALLBACK_ORDER:
            if candidate in enabled_cli_ids:
                chosen_pm = candidate
                break
        else:
            chosen_pm = enabled_cli_ids[0]

    changed = updated != team
    if changed and not dry_run:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        _assert_no_symlink_path(target_path)
        fd, tmp_name = tempfile.mkstemp(prefix=".team.", suffix=".json", dir=str(target_path.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(updated, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            load_team(tmp_path)
            _assert_no_symlink_path(target_path)
            os.replace(tmp_path, target_path)
            _fsync_dir(target_path.parent)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    active_families = sorted({
        str(m["family"]) for m in enabled if m["is_cli"] and m.get("family")
    })
    warning = None
    if len(active_families) == 1:
        warning = f"当前团队仅有 1 个模型家族（{active_families[0]}），建议再安装并加入至少 1 个跨家族 CLI 以启用独立只读复核。"

    return {
        "ok": True,
        "dry_run": dry_run,
        "changed": changed,
        "config": str(target_path),
        "pm": chosen_pm,
        "detected_cli_count": len(detected_cli_ids),
        "installed_clis": scan["installed_clis"],
        "recommended_clis": scan["recommended_clis"],
        "enabled": enabled,
        "manually_paused": manually_paused,
        "hidden": hidden_out,
        "extras": scan["extras"],
        "warning": warning,
    }


def _render_scan_lists(scan: dict[str, Any]) -> str:
    installed = scan["installed_clis"]
    recommended = scan["recommended_clis"]
    lines = ["=== 本机 CLI 扫描结果 ==="]
    lines.append(f"\n【1. 本机已有 CLI 清单（共 {len(installed)} 个）】")
    if installed:
        for idx, item in enumerate(installed, start=1):
            lines.append(
                f"  [{idx}] {item['name']} ({item['id']} / {item['executable']}) "
                f"· 家族: {item['family']} · {item['note']}"
            )
    else:
        lines.append("  （暂未检测到已安装的成员 CLI）")

    lines.append(f"\n【2. 推荐加入的 CLI 清单（本机未安装，共 {len(recommended)} 个）】")
    if recommended:
        for item in recommended:
            tag = " [推荐跨家族互补]" if item.get("cross_family_complement") else ""
            lines.append(
                f"  - {item['name']} ({item['id']} / {item['executable']}) "
                f"· 家族: {item['family']}{tag} · {item['note']}"
            )
    else:
        lines.append("  （受支持的全部 CLI 均已安装）")

    swiftc_ok = "可用" if scan["extras"].get("swiftc") else "未检测到 swiftc（可使用 Web 控制台）"
    lines.append(f"\n环境附检：macOS 胶囊 HUD (swiftc): {swiftc_ok}")
    return "\n".join(lines)


def _parse_selection_input(
    raw: str,
    options: list[dict[str, Any]],
    *,
    team: dict[str, Any] | None = None,
) -> list[str]:
    text = raw.strip()
    if not text or text.lower() in ("all", "*"):
        return [item["id"] for item in options]
    by_id = {item["id"].lower(): item["id"] for item in options}
    by_exe = {str(item["executable"]).lower(): item["id"] for item in options}
    by_name = {str(item.get("name") or "").lower(): item["id"] for item in options if item.get("name")}
    chosen: list[str] = []
    for part in re.split(r"[\s,，]+", text):
        if not part:
            continue
        if part.isdigit():
            idx = int(part)
            if not 1 <= idx <= len(options):
                raise ValueError(f"无效编号: {part}（有效范围 1-{len(options)}）")
            mid = options[idx - 1]["id"]
        else:
            key = part.lower()
            mid = by_id.get(key) or by_exe.get(key) or by_name.get(key)
            if mid is None and team is not None:
                try:
                    resolved = resolve_member_id(part, team)
                except ValueError:
                    resolved = None
                if resolved in by_id.values():
                    mid = resolved
            if mid is None:
                raise ValueError(f"未在已安装清单中找到成员: {part}")
        if mid not in chosen:
            chosen.append(mid)
    if not chosen:
        raise ValueError("至少需要选择 1 个 CLI 加入团队")
    return chosen


def run_init_interactive(
    *,
    pm: str | None = None,
    dry_run: bool = False,
    team_path: Path | None = None,
    input_fn=input,
    print_fn=print,
) -> dict[str, Any]:
    """Interactive onboarding: scan -> show installed & recommended lists -> ask team & PM."""
    target_path = Path(team_path) if team_path is not None else Path(TEAM_FILE)
    team = load_team(target_path)
    scan = scan_local_clis(team)
    print_fn(_render_scan_lists(scan))

    installed = scan["installed_clis"]
    if not installed:
        return init_workspace(pm=pm, dry_run=dry_run, team_path=target_path)

    print_fn("")
    raw_members = input_fn(
        "请选择要加入团队的 CLI（输入编号如 1,2，或直接回车全选本机已有 CLI）: "
    )
    selected_ids = _parse_selection_input(raw_members, installed, team=team)
    selected_items = [item for item in installed if item["id"] in selected_ids]

    chosen_pm = pm
    if chosen_pm is None:
        if len(selected_items) == 1:
            chosen_pm = selected_items[0]["id"]
            print_fn(f"已自动指派唯一团队成员 {selected_items[0]['name']} ({chosen_pm}) 担任 PM。")
        else:
            print_fn("\n已选入团队的成员：")
            for idx, item in enumerate(selected_items, start=1):
                lines_mark = " (默认)" if idx == 1 else ""
                print_fn(f"  [{idx}] {item['name']} ({item['id']} · 家族: {item['family']}){lines_mark}")
            raw_pm = input_fn(
                f"请指派哪位成员担任默认 PM（输入编号 1-{len(selected_items)}，直接回车默认 [1] {selected_items[0]['name']}）: "
            ).strip()
            if not raw_pm:
                chosen_pm = selected_items[0]["id"]
            else:
                picked = _parse_selection_input(raw_pm, selected_items, team=team)
                chosen_pm = picked[0]

    return init_workspace(
        pm=chosen_pm,
        dry_run=dry_run,
        members=selected_ids,
        team_path=target_path,
    )


def _render_init_summary(result: dict[str, Any], *, include_scan: bool = True) -> str:
    prefix = "[dry-run] " if result.get("dry_run") else ""
    enabled_cli = [m for m in result["enabled"] if m["is_cli"]]
    hidden_cli = [m for m in result["hidden"] if m["is_cli"]]
    lines = [_render_scan_lists(result), ""] if include_scan else [""]
    lines.append(f"{prefix}团队配置结果：")
    if enabled_cli:
        names = ", ".join(f"{m['name']} ({m['executable']})" for m in enabled_cli)
        lines.append(f"  ✓ 已加入团队（胶囊/控制台显示）({len(enabled_cli)}): {names}")
    if result.get("manually_paused"):
        names = ", ".join(f"{m['name']} ({m['executable']})" for m in result["manually_paused"])
        lines.append(f"  ⏸ 团队内手动暂停 ({len(result['manually_paused'])}): {names}")
    if hidden_cli:
        names = ", ".join(f"{m['name']} ({m['executable']})" for m in hidden_cli)
        lines.append(f"  - 未加入/未安装已隐藏 ({len(hidden_cli)}): {names}")
    lines.append(f"  当前指派 PM: {result['pm']}")
    if result.get("warning"):
        lines.append(f"  ! {result['warning']}")
    if result.get("dry_run"):
        lines.append("  （预览模式未写入文件；运行 `python3 -B manage.py init` 交互选择，或传 `--members ... --pm ...` 直接应用）")
    elif result.get("changed"):
        lines.append("  已写入 config/team.json。运行 `python3 -B manage.py ui` 或 `python3 -B manage.py pill start` 启动工作台。")
    else:
        lines.append("  config/team.json 已是最新，无需改动。")
    return "\n".join(lines)


def _maybe_emit_doctor_update_notice(*, json_mode: bool, stream=None) -> None:
    target = sys.stderr if stream is None else stream
    if json_mode or not target.isatty():
        return
    info = update_check.check_for_update()
    if info:
        print(update_check.format_update_notice(info), file=target)


def doctor(*, e2e: bool = False) -> dict[str, Any]:
    team = load_team()
    probe = dispatch.probe_team(team)
    deepseek_member = team["members"].get("deepseek")
    deepseek_active = isinstance(deepseek_member, dict) and not quota.is_member_paused("deepseek", team)[0]
    deepseek_levels = (
        deepseek_member["cli"].get("effort_levels", [])
        if isinstance(deepseek_member, dict) and isinstance(deepseek_member.get("cli"), dict)
        else []
    )
    patches = {lvl: (DEEPSEEK_PATCH_DIR / f"{lvl}.yml").is_file() for lvl in deepseek_levels}
    st = status()
    active_pm = st["pm"]
    required: list[str] = []
    for name in ("claude", "codex"):
        entry = team["members"].get(name)
        if isinstance(entry, dict) and not quota.is_member_paused(name, team)[0] and isinstance(entry.get("cli"), dict):
            exe = entry["cli"]["executable"]
            if exe not in required:
                required.append(exe)
    has_active_web = any(
        isinstance(cfg, dict)
        and not isinstance(cfg.get("cli"), dict)
        and not quota.is_member_paused(ident, team)[0]
        for ident, cfg in team["members"].items()
    )
    if has_active_web:
        required.append("ego-browser")
    if deepseek_active:
        required.append("deepseek")
    pm_cli = team["members"][active_pm].get("cli") if active_pm in team["members"] else None
    if pm_cli and pm_cli["executable"] not in required:
        required.append(pm_cli["executable"])
    required_binaries = {k: probe["binaries"].get(k) for k in required}
    binaries_ok = all(required_binaries.values())
    patches_ok = (not deepseek_active) or all(patches.values())
    ok = binaries_ok and patches_ok and all(d["exists"] for d in st["databases"].values())
    mcp_http = _http_mcp_health()
    result: dict[str, Any] = {
        "ok": ok and mcp_http["ok"],
        "version": __version__,
        "mcp_http": mcp_http,
        "python": sys.version.split()[0],
        "config": str(TEAM_FILE),
        "deepseek_patches": patches,
        "binaries": probe["binaries"],
        "required_binaries": required_binaries,
        "databases": st["databases"],
    }
    if e2e:
        e2e_result = _http_mcp_e2e(mcp_http)
        result["e2e"] = e2e_result
        result["ok"] = result["ok"] and bool(e2e_result.get("ok"))
    return result


_CORE_PREFLIGHT_DIRS = frozenset({"src", "tests", "config", "tools"})
_CORE_PREFLIGHT_PREFIXES = ("src/", "tests/", "config/", "tools/")
_CORE_PREFLIGHT_FILES = frozenset({"manage.py"})
_IGNORED_NOISE_PARTS = frozenset({"__pycache__", ".venv", ".pytest_cache", ".mypy_cache", "node_modules"})
_IGNORED_NOISE_SUFFIXES = (".pyc", ".pyo")
_SECRET_MAX_BYTES = 512 * 1024
_SECRET_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("openai_like_key", re.compile(r"\bsk-(?:proj-|live-)?[A-Za-z0-9_-]{24,}\b")),
    ("github_pat", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
)


def _is_core_preflight_path(rel_path: str) -> bool:
    clean = rel_path.rstrip("/")
    if not clean:
        return False
    parts = clean.split("/")
    if any(part in _IGNORED_NOISE_PARTS for part in parts):
        return False
    if parts[-1] == ".DS_Store" or clean.endswith(_IGNORED_NOISE_SUFFIXES):
        return False
    return (
        clean in _CORE_PREFLIGHT_FILES
        or clean in _CORE_PREFLIGHT_DIRS
        or any(clean.startswith(prefix) for prefix in _CORE_PREFLIGHT_PREFIXES)
    )


def _scan_file_for_secrets(root: Path, rel_path: str) -> list[dict[str, Any]]:
    target = root / rel_path
    try:
        if target.is_symlink() or not target.is_file():
            return []
        if target.stat().st_size > _SECRET_MAX_BYTES:
            return []
        raw = target.read_bytes()
    except OSError:
        return []
    if b"\x00" in raw:
        return []
    text = raw.decode("utf-8", errors="replace")
    findings: list[dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for rule_name, pattern in _SECRET_RULES:
            if pattern.search(line):
                findings.append({"file": rel_path, "line": line_no, "rule": rule_name})
    return findings


def git_preflight(root: Path = ROOT) -> dict[str, Any]:
    """Read-only preflight check for ignored core files, untracked core files, and obvious secrets."""
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    try:
        output = subprocess.check_output(
            [
                "git", "-C", str(root),
                "status", "--porcelain=v2", "--ignored=matching", "--untracked-files=all", "-z",
            ],
            env=env,
            stderr=subprocess.PIPE,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False,
            "root": str(root),
            "error": f"git status failed: {exc}",
            "hint": "确认目标目录是有效 Git 仓库且本机 git 可执行。",
        }

    records = output.split(b"\0")
    ignored_core: set[str] = set()
    untracked_core: set[str] = set()
    scan_candidates: set[str] = set()
    i = 0
    while i < len(records):
        record = records[i]
        if not record:
            i += 1
            continue
        if record.startswith(b"1 "):
            fields = record.split(b" ", 8)
            if len(fields) == 9:
                scan_candidates.add(os.fsdecode(fields[8]))
        elif record.startswith(b"2 "):
            fields = record.split(b" ", 9)
            if len(fields) == 10:
                scan_candidates.add(os.fsdecode(fields[9]))
                i += 1
        elif record.startswith(b"u "):
            fields = record.split(b" ", 10)
            if len(fields) == 11:
                scan_candidates.add(os.fsdecode(fields[10]))
        elif record.startswith(b"? "):
            rel = os.fsdecode(record[2:])
            if _is_core_preflight_path(rel):
                untracked_core.add(rel)
                scan_candidates.add(rel)
        elif record.startswith(b"! "):
            rel = os.fsdecode(record[2:])
            if _is_core_preflight_path(rel):
                target = root / rel.rstrip("/")
                if not target.is_symlink():
                    ignored_core.add(rel)
        i += 1

    secret_findings: list[dict[str, Any]] = []
    for rel in sorted(scan_candidates):
        secret_findings.extend(_scan_file_for_secrets(root, rel))

    ignored_list = sorted(ignored_core)
    untracked_list = sorted(untracked_core)
    ok = not ignored_list and not secret_findings
    hints: list[str] = []
    if ignored_list:
        hints.append("发现核心路径文件被 .gitignore 或全局 gitignore 忽略，请运行 git check-ignore -v <路径> 排查后再决定是否调整规则或强制纳入。")
    if secret_findings:
        hints.append("检测到疑似明文密钥或私钥，请先脱敏移除再继续提交。")
    result: dict[str, Any] = {
        "ok": ok,
        "root": str(root),
        "ignored_core_files": ignored_list,
        "untracked_core_files": untracked_list,
        "secret_findings": secret_findings,
    }
    if hints:
        result["hint"] = " ".join(hints)
    return result


def _parse_file_slice(spec: str) -> tuple[str, int | None, int | None]:
    m = re.match(r"^(.*):(\d+)-(\d+)$", spec.strip())
    if m:
        path_str, start_s, end_s = m.group(1), int(m.group(2)), int(m.group(3))
        if start_s < 1 or end_s < start_s:
            raise ValueError(f"无效的行号切片: {spec!r}")
        return path_str, start_s, end_s
    return spec.strip(), None, None


def pack_context(
    *,
    goal: str = "",
    files: list[str] | tuple[str, ...] = (),
    include_diff: bool = False,
    max_chars: int = 28000,
    out: str | Path | None = None,
    root: Path = ROOT,
) -> dict[str, Any]:
    """Zero-token local context packer to prevent cold-start CLIs from scanning the whole repo."""
    if type(max_chars) is not int or max_chars < 500:
        raise ValueError("max_chars 须为 >= 500 的整数")
    root_resolved = Path(root).resolve()
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    header_sections: list[str] = ["# 精简派单上下文（pack-context）"]
    if goal.strip():
        header_sections.append(f"## 任务目标\n{goal.strip()}")

    file_sections: list[tuple[str, str]] = []
    for raw_spec in files:
        rel_str, start_line, end_line = _parse_file_slice(raw_spec)
        if not rel_str:
            raise ValueError("文件路径不能为空")
        candidate = (root_resolved / rel_str)
        if candidate.is_symlink():
            raise ValueError(f"禁止打包软链文件: {rel_str}")
        resolved = candidate.resolve()
        try:
            rel_norm = resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise ValueError(f"文件路径超出工作区范围: {rel_str}") from exc
        if not resolved.is_file():
            raise ValueError(f"文件不存在: {rel_str}")
        lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
        if start_line is not None and end_line is not None:
            selected = lines[start_line - 1 : end_line]
            header = f"{rel_norm}:{start_line}-{min(end_line, len(lines))}"
            body = "\n".join(f"{idx}: {line}" for idx, line in enumerate(selected, start=start_line))
        else:
            header = str(rel_norm)
            body = "\n".join(f"{idx}: {line}" for idx, line in enumerate(lines, start=1))
        file_sections.append((header, f"## 文件：{header}\n```\n{body}\n```"))

    git_sections: list[str] = []
    if include_diff or not files:
        try:
            st = subprocess.check_output(
                ["git", "-C", str(root_resolved), "status", "--short"],
                env=env, stderr=subprocess.DEVNULL, text=True,
            ).strip()
            diff_stat = subprocess.check_output(
                ["git", "-C", str(root_resolved), "diff", "--stat"],
                env=env, stderr=subprocess.DEVNULL, text=True,
            ).strip()
        except (OSError, subprocess.SubprocessError):
            st, diff_stat = "", ""
        if st:
            git_sections.append(f"## Git Status\n```\n{st}\n```")
        if diff_stat:
            git_sections.append(f"## Git Diff Stat\n```\n{diff_stat}\n```")
    if include_diff:
        try:
            raw_diff = subprocess.check_output(
                ["git", "-C", str(root_resolved), "diff"],
                env=env, stderr=subprocess.DEVNULL, text=True,
            ).strip()
        except (OSError, subprocess.SubprocessError):
            raw_diff = ""
        if raw_diff:
            diff_cap = max(1000, max_chars // 2)
            if len(raw_diff) > diff_cap:
                raw_diff = raw_diff[:diff_cap].rstrip() + f"\n... [diff 已截断，原始共 {len(raw_diff)} 字符]"
            git_sections.append(f"## Git Diff\n```diff\n{raw_diff}\n```")

    constraint = (
        "## 范围与控长约束\n"
        "仅基于上述切片作答，严禁全仓扫描无关文件；无缺陷首行输出 VERDICT: APPROVE，"
        "有缺陷/改动仅列「位置｜结论｜实测证据」且总长<=600字，禁复述背景。"
    )
    # Prioritize goal and requested target files before git status/diff sections.
    ordered_sections = header_sections + [sec for _, sec in file_sections] + git_sections + [constraint]
    full_text = "\n\n".join(ordered_sections) + "\n"
    truncated = False
    if len(full_text) > max_chars:
        truncated = True
        tail = "\n\n... [上下文已按 max_chars 截断]\n\n" + constraint + "\n"
        budget = max(200, max_chars - len(tail))
        full_text = full_text[:budget].rstrip() + tail

    packed_files: list[str] = []
    omitted_files: list[str] = []
    for header, _ in file_sections:
        if f"## 文件：{header}\n" in full_text:
            packed_files.append(header)
        else:
            omitted_files.append(header)

    out_str: str | None = None
    if out is not None:
        out_path = Path(out)
        if out_path.is_symlink():
            raise ValueError(f"输出路径不能是软链: {out_path}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(full_text, encoding="utf-8")
        out_str = str(out_path)

    return {
        "ok": True,
        "chars": len(full_text),
        "truncated": truncated,
        "files": packed_files,
        "omitted_files": omitted_files,
        "out": out_str,
        "content": full_text,
    }


def _gate_error_hint(cmd: str | None, reason: str) -> str:
    text = reason.lower()
    if "仅在担任当前 PM 时启用" in reason:
        return "桌面端只在担任 PM 时启用。独立 AGY 通过 agy_worker 调度。"
    if "is paused" in text or "已暂停" in text:
        return "该成员已暂停。可改派其他可用成员，或通过 `manage.py member on <member>` 恢复启用。"
    if "verification evidence" in text:
        return "代码交付请运行 manage.py check --json --bind TASK_ID ATTEMPT_ID --delivery-file FILE，以返回的 verify_evidence 路径传入 --verify-evidence，并匹配原任务、派单及完整文件组。"
    if "authentication or captcha" in text:
        return "停止派单并报告认证或验证码问题。"
    if "same-family" in text or "author and reviewer must differ" in text:
        return "更换为与主写者不同且跨家族的审者。"
    if "pm author" in text:
        return "改由非 PM 成员主写；确需降级时提供非空原因及证据文件。"
    if "web-first review" in text:
        return "提供匹配作者、任务 ID、冻结文件及其哈希的有效 Web JSON 回执。"
    if "does not permit fallback" in text:
        return "图片和视频仅允许直接选择 Google Flow 或 ChatGPT Web，禁止降级。"
    if "known members" in text or "unknown task kind" in text or "invalid choice" in text:
        return "核对成员名称及任务类型，并使用命令 --help 中列出的有效值。"
    return f"检查 {cmd or 'gate'} 的参数和证据文件，运行对应命令 --help 后重试。"


def _build_gate_parser() -> Parser:
    parser = Parser(prog="cowork gate", description="Check roles and evidence before dispatch, review, or delivery.")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=Parser)

    examples = sub.add_parser("check-counterexamples", help="Run contract counterexamples")
    examples.add_argument("--task-dir", required=True)
    examples.add_argument("--phase", required=True, choices=("pre_write", "post_write"))
    examples.add_argument("--json", action="store_true")
    pre = sub.add_parser("pre-review")
    pre.add_argument("--task-dir", required=True)
    pre.add_argument("--task-id")
    pre.add_argument("--author-log", help="Provide a separate, nonempty author log")
    pre.add_argument("--delivery-file", dest="delivery_files", action="append",
                     help="Repeat for each file. Required for code, scripts and writing")
    pre.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    for name in ("check-role", "check-delivery"):
        p = sub.add_parser(name)
        p.add_argument("--author", required=True)
        p.add_argument("--reviewer", required=True)
        p.add_argument("--pm")
        p.add_argument("--main-cli")
        p.add_argument("--main-session-id")
        p.add_argument("--fallback-reason")
        p.add_argument("--fallback-evidence")
        if name == "check-role":
            p.add_argument("--task-kind", choices=gate.KINDS)
            p.add_argument("--task-profile")
        if name == "check-delivery":
            for option in ("task-dir", "author-log", "review-file"):
                p.add_argument("--" + option, required=True)
            p.add_argument("--council-review", dest="council_reviews", action="append", metavar="MEMBER:PATH")
            p.add_argument("--platform", choices=gate.PLATFORMS, default="generic")
            p.add_argument("--task-kind", required=True, choices=gate.KINDS)
            p.add_argument("--web-receipt")
            p.add_argument("--web-evidence")
            p.add_argument("--delivery-file", dest="delivery_files", action="append", help="File to verify (repeat for each deliverable)")
            p.add_argument("--require-matching-fingerprint", action="store_true")
            p.add_argument("--task-id", help="Defaults to the task directory name unless attempt-id is supplied")
            p.add_argument("--reviewer-attempt-id")
            p.add_argument("--dry-run", action="store_true")
            p.add_argument("--attempt-id", help="Exact dispatch attempt for acceptance attribution")
            p.add_argument("--verify-evidence", help="Passing runtime verification JSON (nonempty file, not a symlink)")

    d = sub.add_parser("check-dispatch")
    d.add_argument("--platform", default="generic", choices=gate.PLATFORMS)
    d.add_argument("--task-kind", required=True, choices=gate.KINDS)
    d.add_argument("--channel", required=True, choices=gate.ALL_DISPATCH_CHANNELS)
    d.add_argument("--fallback-reason", choices=gate.FALLBACK_REASONS)
    d.add_argument("--web-evidence")
    d.add_argument("--context-file")
    d.add_argument("--require-context-if-exists")

    r = sub.add_parser("check-review")
    r.add_argument("--platform", default="generic", choices=gate.PLATFORMS)
    r.add_argument("--task-kind", required=True, choices=gate.KINDS)
    r.add_argument("--author-family", required=True)
    r.add_argument("--reviewer-family", required=True)
    r.add_argument("--web-receipt")
    r.add_argument("--web-evidence")
    r.add_argument("--fallback-reason")
    r.add_argument("--expected-task-id")
    r.add_argument("--expected-frozen-file")

    s = sub.add_parser("check-skip")
    s.add_argument("--member", required=True)

    f = sub.add_parser("check-frozen")
    f.add_argument("--allow", nargs="*", default=[])
    f.add_argument("--record-baseline", action="store_true")
    f.add_argument("--baseline-file", type=Path)
    f.add_argument("--json", action="store_true")

    return parser


def _build_quota_parser() -> Parser:
    parser = Parser(prog="cowork quota", description="Manage quota limits and member availability.")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=Parser)
    status_parser = sub.add_parser("status", help="Show current quota settings")
    status_parser.add_argument("--json", action="store_true")
    set_parser = sub.add_parser("set", help="Set a cooldown until the reset time")
    set_parser.add_argument("--member", required=True)
    set_parser.add_argument("--reset-at", required=True)
    set_parser.add_argument("--reason", default="")
    clear_parser = sub.add_parser("clear", help="Clear a cooldown")
    clear_parser.add_argument("--member", required=True)
    low_parser = sub.add_parser("low", help="Mark a member as low on quota")
    low_parser.add_argument("--member", required=True)
    low_parser.add_argument("--reason", default="")
    low_parser.add_argument("--reset-at", default=None)
    clear_low_parser = sub.add_parser("clear-low", help="Clear the low-quota flag")
    clear_low_parser.add_argument("--member", required=True)
    mode_parser = sub.add_parser("mode", help="Set quality or PM permissions")
    mode_parser.add_argument("--member", required=True, help="Member ID, or all to reset quality to cost_effective for everyone")
    mode_parser.add_argument("--mode", required=True, help="Quality (cost_effective, high_quality, or gpt_5_pro for codex) or PM permissions (pm_only or direct_author)")
    mode_parser.add_argument("--reset-at", default=None)
    mode_parser.add_argument("--duration", default=None)
    mode_parser.add_argument("--reason", default="")
    clear_mode_parser = sub.add_parser("clear-mode", help="Clear a mode override")
    clear_mode_parser.add_argument("--member", required=True, help="Member ID, or all to clear all quality overrides")
    speed_parser = sub.add_parser("speed", help="Set a service speed tier")
    speed_parser.add_argument("--member", required=True)
    speed_parser.add_argument("--tier", required=True, choices=quota.SPEED_TIERS)
    speed_parser.add_argument("--duration", default=None)
    speed_parser.add_argument("--reset-at", default=None)
    speed_parser.add_argument("--reason", default="")
    speed_parser.add_argument("--json", action="store_true")
    clear_speed_parser = sub.add_parser("clear-speed", help="Clear a service speed tier override")
    clear_speed_parser.add_argument("--member", required=True)
    clear_speed_parser.add_argument("--json", action="store_true")
    pause_parser = sub.add_parser("pause", help="Pause a member")
    pause_parser.add_argument("--member", required=True, help="Member ID, variant, alias, or display name")
    pause_parser.add_argument("--reason", default="", help="Reason for pausing the member")
    pause_parser.add_argument("--force", action="store_true", help="Allow pausing the active PM")
    resume_parser = sub.add_parser("resume", help="Resume a member")
    resume_parser.add_argument("--member", required=True, help="Member ID, variant, alias, or display name")
    toggle_parser = sub.add_parser("toggle", help="Toggle member availability")
    toggle_parser.add_argument("--member", required=True, help="Member ID, variant, alias, or display name")
    toggle_parser.add_argument("--reason", default="", help="Reason to record if the member is paused")
    toggle_parser.add_argument("--force", action="store_true", help="Allow pausing the active PM")
    return parser


_QUOTA_PARSER = _build_quota_parser()


def quota_main(argv: list[str] | None = None) -> int:
    try:
        args = vars(_QUOTA_PARSER.parse_args(argv))
        command = args.pop("command")
        args.pop("json", None)
        if command == "status":
            result = quota.list_cooldowns()
        elif command == "set":
            result = quota.set_cooldown(**args)
        elif command == "clear":
            result = quota.clear_cooldown(**args)
        elif command == "low":
            result = quota.set_low_quota(**args)
        elif command == "clear-low":
            result = quota.clear_low_quota(**args)
        elif command == "mode":
            result = quota.set_member_mode(**args)
        elif command == "speed":
            result = quota.set_member_speed_tier(**args)
        elif command == "clear-speed":
            result = quota.clear_member_speed_tier(**args)
        elif command == "pause":
            result = quota.pause_member(**args)
        elif command == "resume":
            result = quota.resume_member(**args)
        elif command == "toggle":
            result = quota.toggle_member(**args)
        else:
            result = quota.clear_member_mode(**args)
    except (ValueError, OSError, UnicodeError, TypeError, RuntimeError) as exc:
        result = {"ok": False, "reason": str(exc)}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


def _build_member_parser() -> Parser:
    parser = Parser(
        prog="cowork member",
        description="Manage member availability across sessions.",
    )
    parser.add_argument("--json", action="store_true", dest="top_json", help="Print JSON")
    sub = parser.add_subparsers(dest="action", required=True, parser_class=Parser)

    for act in ("off", "disable", "pause"):
        p = sub.add_parser(act, help="Pause a member")
        p.add_argument("member", help="Member ID, variant, alias, or display name")
        p.add_argument("--reason", default="", help="Reason for pausing the member")
        p.add_argument("--force", action="store_true", help="Allow pausing the active PM")
        p.add_argument("--json", action="store_true", help="Print JSON")

    for act in ("on", "enable", "resume"):
        p = sub.add_parser(act, help="Enable a member")
        p.add_argument("member", help="Member ID, variant, alias, or display name")
        p.add_argument("--json", action="store_true", help="Print JSON")

    t_p = sub.add_parser("toggle", help="Toggle member availability")
    t_p.add_argument("member", help="Member ID, variant, alias, or display name")
    t_p.add_argument("--reason", default="", help="Reason to record if the member is paused")
    t_p.add_argument("--force", action="store_true", help="Allow pausing the active PM")
    t_p.add_argument("--json", action="store_true", help="Print JSON")

    s_p = sub.add_parser("status", help="Show availability and reasons for all visible members")
    s_p.add_argument("--json", action="store_true", help="Print JSON")

    return parser


_MEMBER_PARSER = _build_member_parser()


def _format_member_switch_line(result: dict[str, Any]) -> str:
    name_label = f"{result.get('name') or result['member']} ({result['member']})"
    changed = result.get("changed", True)
    if result.get("paused"):
        reason = str(result.get("reason") or "").strip()
        reason_part = f" — 原因：{reason}" if reason else ""
        unchanged_part = "" if changed else "（已在停用态）"
        return f"⏸ 已停用 {name_label}{reason_part}{unchanged_part}"
    unchanged_part = "" if changed else "（已在启用态）"
    return f"🟢 已启用 {name_label}{unchanged_part}"


def member_main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    wants_json = "--json" in args_list
    action: str | None = None
    try:
        parsed = vars(_MEMBER_PARSER.parse_args(args_list))
        wants_json = bool(parsed.pop("json", False) or parsed.pop("top_json", False))
        action = parsed.pop("action")
        if action in ("off", "disable", "pause"):
            result = quota.pause_member(
                parsed["member"],
                parsed.get("reason", ""),
                force=bool(parsed.get("force", False)),
            )
        elif action in ("on", "enable", "resume"):
            result = quota.resume_member(parsed["member"])
        elif action == "toggle":
            result = quota.toggle_member(
                parsed["member"],
                parsed.get("reason", ""),
                force=bool(parsed.get("force", False)),
            )
        else:
            switches = quota.list_member_switches()
            paused_cnt = sum(1 for item in switches if item["paused"])
            result = {
                "ok": True,
                "members": switches,
                "paused_count": paused_cnt,
                "enabled_count": len(switches) - paused_cnt,
            }
    except (ValueError, OSError, UnicodeError, TypeError, RuntimeError) as exc:
        result = {"ok": False, "reason": str(exc)}

    if wants_json:
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1
    if not result.get("ok"):
        print(f"❌ {result.get('reason', '成员开关操作失败')}")
        return 1
    if action == "status":
        for item in result["members"]:
            icon = "⏸" if item["paused"] else "🟢"
            pm_tag = " [PM]" if item.get("is_pm") else ""
            state_label = "已停用" if item["paused"] else "已启用"
            reason_suffix = f"（原因：{item['reason']}）" if item["paused"] and item.get("reason") else ""
            print(f"{icon} {item['name']} ({item['member']} / {item.get('family') or '-'}){pm_tag} — {state_label}{reason_suffix}")
        return 0
    print(_format_member_switch_line(result))
    return 0


def gate_main(argv: list[str] | None = None) -> int:
    cmd = None
    try:
        parser = _build_gate_parser()
        args = vars(parser.parse_args(argv))
        cmd = args.pop("command")
        if cmd == "check-counterexamples":
            from . import contract
            result = contract.run_counterexamples(args["task_dir"], args["phase"])
        elif cmd == "pre-review":
            args.pop("json", None)
            result = gate.check_pre_review(**args)
        elif cmd == "check-role":
            result = gate.check_role(**args)
        elif cmd == "check-delivery":
            result = gate.check_delivery(**args)
        elif cmd == "check-dispatch":
            result = gate.check_dispatch(**args)
        elif cmd == "check-skip":
            result = gate.check_skip_member(**args)
        elif cmd == "check-frozen":
            from . import frozen_guard
            args.pop("json", None)
            baseline_file = args.pop("baseline_file", None)
            if args.pop("record_baseline", False):
                result = frozen_guard.record_ignored_baseline(ROOT, baseline_path=baseline_file)
            else:
                result = frozen_guard.check_frozen_paths(
                    ROOT, allow=args.get("allow") or (), baseline_path=baseline_file,
                )
                if not result["ok"]:
                    result["hint"] = "请先获得当次授权，再传入 --allow <路径> 或设置 COWORK_ALLOW_FROZEN"
        else:
            args["web_receipt_path"] = args.pop("web_receipt")
            result = gate.check_review(**args)
    except (ValueError, OSError, UnicodeError, TypeError, RuntimeError) as exc:
        result = {"ok": False, "severity": "S2", "reason": str(exc),
                  "hint": _gate_error_hint(cmd, str(exc))}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


def sessions_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sessions", description="Manage the active main session and its worker sessions.")
    sub = parser.add_subparsers(dest="command", required=True)
    claim = sub.add_parser("claim", help="Register the main session for subsequent dispatches")
    claim.add_argument("--main-cli", required=True)
    claim.add_argument("--session-id", required=True)
    claim.add_argument("--json", action="store_true")
    status_p = sub.add_parser("status", help="Show the active main session and its workers")
    status_p.add_argument("--json", action="store_true")
    usage_p = sub.add_parser("usage", help="Summarize token usage and cache hits by session")
    usage_p.add_argument("--json", action="store_true")
    tasks_p = sub.add_parser("tasks", help="List worker sessions and their resume status")
    tasks_p.add_argument("--task-id")
    tasks_p.add_argument("--search", help="Search by task ID or brief title")
    tasks_p.add_argument("--since", help="First update date to include (YYYY-MM-DD, Shanghai time)")
    tasks_p.add_argument("--until", help="Last update date to include (YYYY-MM-DD, Shanghai time)")
    tasks_p.add_argument("--limit", type=int, help="Maximum number of sessions to return")
    tasks_p.add_argument("--prune", action="store_true")
    tasks_p.add_argument("--ttl-days", type=int)
    tasks_p.add_argument("--delete-task", dest="delete_task")
    tasks_p.add_argument("--json", action="store_true")
    try:
        args = parser.parse_args(argv)
        if args.command == "claim":
            identity = sessions.normalize_main_identity(args.main_cli, args.session_id)
            active = sessions.set_active_main(identity)
            result = {"ok": True, "active_main": active}
        elif args.command == "usage":
            result = {"ok": True, "usage": sessions.usage_summary()}
        elif args.command == "tasks":
            pruned = sessions.prune_task_sessions(args.ttl_days) if args.prune else 0
            deleted = False
            if args.delete_task:
                deleted = sessions.delete_task_session(args.delete_task)
                if not deleted:
                    result = {"ok": False, "reason": f"未找到 task 会话: {args.delete_task}"}
                else:
                    result = {"ok": True, "deleted": args.delete_task}
            else:
                tasks = sessions.search_task_sessions(
                    task_id=args.task_id, search=args.search, since=args.since,
                    until=args.until, limit=args.limit,
                )
                if args.task_id is not None and not tasks:
                    result = {"ok": False, "reason": f"未找到 task 会话: {args.task_id}"}
                elif args.task_id is not None:
                    result = {"ok": True, "task": tasks[0], "tasks": tasks}
                else:
                    result = {"ok": True, "tasks": tasks}
            if args.prune:
                result["pruned"] = pruned
        else:
            result = {
                "ok": True,
                "active_main": sessions.active_main_info(),
                "bindings": sessions.list_bindings(),
            }
    except (ValueError, OSError, TypeError, RuntimeError) as exc:
        result = {"ok": False, "reason": str(exc), "hint": "运行 sessions status 核对活动主会话与绑定状态。"}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1
    if not result["ok"]:
        print(result["reason"])
        return 1
    if args.command == "claim":
        active = result["active_main"]
        print(f"active main: {active['main_cli']} / {active['main_session_id']}")
        return 0
    if args.command == "usage":
        for row in result["usage"]:
            print(
                f"- {row['main_cli']}/{row['main_session_id']} -> {row['worker']}@{row['project_root']} "
                f"turns={row['turns']} input={row['input_tokens']} cached={row['cached_input_tokens']} "
                f"output={row['output_tokens']} cache_hit={row['cache_hit_ratio']}"
            )
        if not result["usage"]:
            print("(no usage records)")
        return 0
    if args.command == "tasks":
        if result.get("pruned"):
            print(f"pruned={result['pruned']}")
        if result.get("deleted"):
            print(f"deleted={result['deleted']}")
            return 0
        rows = result["tasks"]
        for row in rows:
            print(
                f"- {row.get('task_id')} -> {row.get('member')}/{row.get('protocol')} "
                f"mode={row.get('mode')} root={row.get('project_root')} "
                f"session={row.get('session_id')} status={row.get('status')} "
                f"attempts={row.get('attempt_count', 0)} context={row.get('context_tokens')} "
                f"file={row.get('session_file')} updated={row.get('updated_at')} "
                f"title={row.get('task_title') or '-'}"
            )
        if not rows:
            print("(no task sessions)")
        return 0
    active = result["active_main"]
    print(f"active main: {active['main_cli']} / {active['main_session_id']}" if active else "active main: (none)")
    for record in result["bindings"]:
        print(
            f"- {record.get('main_cli')}/{record.get('main_session_id')} -> "
            f"{record.get('worker')}@{record.get('project_root')} "
            f"session={record.get('session_id')} turns={record.get('turns')}"
        )
    return 0


def _monitor_payload(args: argparse.Namespace) -> dict[str, Any]:
    if type(args.limit) is not int or args.limit < 1:
        raise ValueError("--limit 必须是正整数")
    if isinstance(args.interval, bool) or args.interval <= 0:
        raise ValueError("--interval 必须是正数")
    window = None
    if args.open or args.dry_run:
        window = monitor.open_monitor_window(
            interval=args.interval,
            dry_run=bool(args.dry_run),
        )
    runs = monitor.list_runs(active_only=bool(args.active), limit=args.limit)
    result: dict[str, Any] = {
        "ok": True,
        "runs": runs,
        "text": monitor.format_runs(runs),
    }
    if window is not None:
        result["window"] = window
        if window.get("ok") is False:
            result["ok"] = False
    return result


def _monitor_follow(args: argparse.Namespace) -> int:
    if type(args.limit) is not int or args.limit < 1:
        raise ValueError("--limit 必须是正整数")
    if isinstance(args.interval, bool) or args.interval <= 0:
        raise ValueError("--interval 必须是正数")
    window = None
    if args.open or args.dry_run:
        window = monitor.open_monitor_window(
            interval=args.interval,
            dry_run=bool(args.dry_run),
        )
        if not args.json:
            if window.get("dry_run"):
                print(
                    f"[dry-run] monitor window session={window.get('session')} "
                    f"command={window.get('command')}",
                    flush=True,
                )
            elif window.get("ok") is False:
                print(f"[ERROR] {window.get('error')}", flush=True)
    try:
        while True:
            runs = monitor.list_runs(active_only=bool(args.active), limit=args.limit)
            text = monitor.format_runs(runs)
            if args.json:
                payload: dict[str, Any] = {"ok": True, "runs": runs, "text": text}
                if window is not None:
                    payload["window"] = window
                print(json.dumps(payload, ensure_ascii=False), flush=True)
            else:
                print(text, flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


def _resume_executable(protocol: str, record: dict[str, Any], team: dict[str, Any]) -> str | None:
    if protocol == "deepseek":
        try:
            spec = dispatch._deepseek_spec(team)
            executable = dispatch.resolve_bin(spec["executable"], default_path=spec["default_path"])
            return executable or spec.get("default_path") or "deepseek"
        except Exception:
            return "deepseek"
    specs = dispatch._cli_specs(team)
    member = record.get("worker") or record.get("member")
    spec = specs.get(member) if isinstance(member, str) else None
    if spec is None:
        for key in (record.get("member"), record.get("worker_member"), record.get("worker")):
            if isinstance(key, str) and key in specs:
                spec = specs[key]
                break
    if spec is None:
        canonical = record.get("worker_member") or record.get("member")
        for candidate in specs.values():
            if candidate.get("member_id") == canonical:
                spec = candidate
                break
    if spec is not None:
        executable = dispatch.resolve_bin(spec["executable"], default_path=spec["default_path"])
        return executable or spec["executable"]
    return {
        "codex": "codex", "claude": "claude", "pi": "pi",
        "agy": "agy", "quick": "aws-quick", "grok": "grok",
        "doubao": "doubao", "codebuddy": "codebuddy",
    }.get(protocol)


def _record_matches_member(
    row: dict[str, Any],
    names: set[str],
    canonical: str | None,
    team: dict[str, Any],
) -> bool:
    for field in ("member", "worker", "worker_member"):
        value = row.get(field)
        if not isinstance(value, str):
            continue
        if value in names:
            return True
        if canonical:
            try:
                if resolve_member_id(value, team) == canonical:
                    return True
            except ValueError:
                pass
    return False


def _run_protocol(run: dict[str, Any], team: dict[str, Any]) -> str | None:
    if run.get("protocol"):
        return run["protocol"]
    for field in ("member", "worker", "worker_member"):
        name = run.get(field)
        if not name:
            continue
        try:
            canonical = resolve_member_id(name, team)
        except ValueError:
            continue
        if canonical == "deepseek":
            return "deepseek"
        cfg = team["members"][canonical].get("cli")
        if protocol := sessions.protocol_for({"cli_cfg": cfg}):
            return protocol
    return None


def _member_sessions(
    rows: list[dict[str, Any]], member: str | None, team: dict[str, Any],
) -> list[dict[str, Any]]:
    if not member:
        return rows
    try:
        canonical = resolve_member_id(member, team)
    except ValueError:
        canonical = None
    if member.endswith(("_ro", "_rw")):
        return [row for row in rows if member in (row.get("worker"), row.get("member"))]
    return [row for row in rows if _record_matches_member(row, {member}, canonical, team)]


def _resume_preview(
    normalized: str, record: dict[str, Any], team: dict[str, Any], *, running: bool, dry_run: bool,
) -> dict[str, Any]:
    target_member = None
    for candidate in (record.get("worker_member"), record.get("member"), record.get("worker")):
        if isinstance(candidate, str) and candidate.strip():
            try:
                target_member = resolve_member_id(candidate, team)
                break
            except ValueError:
                pass
    if target_member is None:
        protocol_fallback = {
            "codex": "codex", "deepseek": "deepseek", "claude": "claude",
            "pi": "gemini_pi", "agy": "agy_worker", "quick": "aws_quick",
            "grok": "grok", "doubao": "doubao", "codebuddy": "codebuddy",
        }.get(record.get("protocol"))
        if protocol_fallback:
            try:
                target_member = resolve_member_id(protocol_fallback, team)
            except ValueError:
                pass
    if target_member:
        paused, reason = quota.is_member_paused(target_member, team)
        if paused:
            suffix = f"（原因：{reason}）" if reason else ""
            raise ValueError(f"任务 {normalized} 对应的成员 {target_member} 已暂停使用，拒绝续接{suffix}")
    protocol = record.get("protocol")
    if protocol not in (
        "codex", "deepseek", "claude", "pi", "agy", "quick", "grok",
        "doubao", "codebuddy",
    ):
        raise ValueError(f"任务 {normalized} 的会话协议不支持交互接管: {protocol!r}")
    session_id = record.get("session_id")
    if record.get("status") == "invalid":
        raise ValueError(f"任务 {normalized} 的会话已失效: {record.get('last_error') or '无有效 ID'}")
    if protocol == "quick" and running:
        raise ValueError(f"任务 {normalized} 的 quick 会话不支持交互终端接管；请点击「围观 ↗」查看进度")
    if not sessions.is_valid_session_id(session_id):
        if running:
            raise ValueError(f"任务 {normalized} 仍在初始化会话中，尚未拿到原生 session_id；请先点击「围观 ↗」查看实时进度或稍后重试")
        raise ValueError(f"任务 {normalized} 的会话 ID 无效: {session_id!r}")
    if protocol == "quick":
        raise ValueError(
            f'任务 {normalized} 的 quick 会话不支持交互终端接管；'
            f'请直接使用 aws-quick --conversation-id {session_id} "..." '
            f'或通过 dispatch_cli("aws_quick", ..., task_id=...) 续接，也可点击「围观 ↗」'
        )
    cwd = record.get("cwd") or dispatch.DEFAULT_CWD
    if not isinstance(cwd, str) or not cwd:
        cwd = dispatch.DEFAULT_CWD
    resume_file = None
    try:
        if protocol == "pi":
            resume_file = dispatch._pi_resume_file(session_id, record, cwd)
        elif protocol == "agy":
            resume_file = dispatch._agy_resume_file(session_id)
        else:
            stored = record.get("session_file")
            if isinstance(stored, str) and stored:
                path = Path(stored)
                if not path.is_file():
                    raise ValueError(f"任务 {normalized} 的原生会话文件不存在: {stored}")
    except (ValueError, OSError) as exc:
        if isinstance(exc, ValueError):
            raise
        raise ValueError(f"任务 {normalized} 的原生会话校验失败: {exc}") from exc
    meta = {
        "model": record.get("model"),
        "effective_effort": record.get("effort"),
        "member": record.get("member") or record.get("worker"),
        "mode": record.get("mode"),
    }
    executable = _resume_executable(protocol, record, team)
    command = dispatch._interactive_command(
        protocol,
        executable=executable,
        meta=meta,
        cwd=cwd,
        session_id=session_id,
        resume=True,
        resume_file=resume_file,
    )
    return {
        "ok": True,
        "task_id": normalized,
        "member": record.get("member") or record.get("worker"),
        "protocol": protocol,
        "session_id": session_id,
        "cwd": cwd,
        "command": browser_policy.resume(command, protocol, cwd),
        "resume_file": str(resume_file) if resume_file is not None else record.get("session_file"),
        "dry_run": bool(dry_run),
    }


def _legacy_worker_matches(pid: int, protocol: str) -> bool:
    """A legacy pid may still be the launcher. Never match a prompt or an argument."""
    try:
        proc = subprocess.run(["ps", "-o", "command=", "-p", str(pid)],
                              text=True, capture_output=True, timeout=2)
        if proc.returncode:
            return False
        argv = proc.stdout.strip().split()
        if not argv:
            return False
        executable = Path(argv[0]).name
        if executable in ("node", "nodejs", "bun", "deno") and len(argv) > 1:
            argv = argv[1:]
            executable = Path(argv[0]).name.removesuffix(".js")
        expected = {
            "codex": {"codex"}, "agy": {"agy"}, "deepseek": {"deepseek"},
            "pi": {"pi", "gemini_pi"}, "claude": {"claude"}, "grok": {"grok"},
            "doubao": {"doubao"}, "codebuddy": {"codebuddy"},
        }
        return executable in expected.get(protocol, ()) and not any(
            token in ("mcp", "mcp-server", "mcp_server", "serve", "app-server") for token in argv[1:3]
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _queued(run: dict[str, Any]) -> bool:
    return "queued_for_lock" in (run.get("status"), run.get("raw_status"))


def _takeover_pid(run: dict[str, Any]) -> int | None:
    if _queued(run) or run.get("takeover_requested"):
        return None
    legacy = "child_pid" not in run
    pid = run.get("pid" if legacy else "child_pid")
    if (type(pid) is not int or pid <= 1 or pid in (os.getpid(), os.getppid(), run.get("launcher_pid"))
            or (run.get("pid") is not None and run["pid"] != pid)
            or not monitor._pid_alive(pid)):
        return None
    if legacy:
        return pid if _legacy_worker_matches(pid, run["protocol"]) else None
    if not monitor.worker_parent_matches(pid, run.get("launcher_pid")):
        return None
    return pid


def _stop_worker(pid: int, run: dict[str, Any]) -> None:
    try:
        for sig, duration in ((signal.SIGTERM, 4.0), (signal.SIGKILL, 1.0)):
            if not monitor._pid_alive(pid):
                return
            if _takeover_pid(run) != pid:
                raise ValueError(f"工作进程 PID={pid} 归属已变化，已中止接管")
            if os.getpgid(pid) == pid:
                os.killpg(pid, sig)
            else:
                os.kill(pid, sig)
            deadline = time.monotonic() + duration
            while monitor._pid_alive(pid):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.05, remaining))
            else:
                return
    except ProcessLookupError:
        if not monitor._pid_alive(pid):
            return
    raise ValueError(f"后台工作进程 PID={pid} 仍未退出，已中止接管以避免双进程冲突")


def _record_stopped_run(run: dict[str, Any], preview: dict[str, Any]) -> None:
    member = preview["member"]
    sid = preview["session_id"]
    rows = sessions.list_task_sessions(task_id=preview["task_id"], worker=member, role=run.get("role"))
    if any(row.get("session_id") == sid and row.get("status") == "stopped"
           and row.get("last_note") == "takeover_stopped" and not row.get("last_error") for row in rows):
        return
    sessions.record_task_session(
        preview["task_id"], member=member, worker_member=run.get("worker_member") or run.get("worker"),
        protocol=preview["protocol"], session_id=sid, session_file=preview["resume_file"],
        mode=run.get("mode"), model=run.get("model"), effort=run.get("effort"), role=run.get("role"),
        cwd=preview["cwd"], status="stopped", error=None, note="takeover_stopped",
    )


def _legacy_session_matches(run: dict[str, Any], row: dict[str, Any]) -> bool:
    # New dispatches publish resumed IDs before starting the worker. A missing ID
    # on these runs means the native session is still initializing.
    if "child_pid" in run or run.get("session_id"):
        return False
    if row.get("status") == "invalid" or not sessions.is_valid_session_id(row.get("session_id")):
        return False
    if any(run.get(key) and run[key] != row.get(key) for key in ("mode", "model", "effort")):
        return False
    if not run.get("cwd"):
        return True
    if not row.get("cwd"):
        return False
    try:
        return sessions._canonical_cwd(run["cwd"]) == sessions._canonical_cwd(row["cwd"])
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def _check_resume_ready(result: dict[str, Any], stopped_pid: int | None = None) -> None:
    task_id, member, sid = result["task_id"], result["member"], result["session_id"]
    # Only an explicit stop can leave a parent dispatch finishing its writes.
    deadline = time.monotonic() + 5.0 if stopped_pid is not None else None
    if stopped_pid is not None:
        time.sleep(0.05)
    while True:
        others = monitor.find_matching_runs(task_id=task_id, active_only=True)
        conflict = any(
            (other.get("member") or other.get("worker")) == member or other.get("session_id") == sid
            for other in others
        )
        if (not conflict and (stopped_pid is None or not monitor._pid_alive(stopped_pid))
                and not sessions.has_active_dispatch_lock(task_id=task_id, worker=member, session_id=sid)):
            return
        remaining = deadline - time.monotonic() if deadline is not None else 0
        if remaining <= 0:
            raise ValueError("任务仍有后台进程或派单锁，已中止接管，请先「围观 ↗」或稍后重试")
        time.sleep(min(0.05, remaining))


def resume_task(
    task_id: str, *, member: str | None = None, attempt_id: str | None = None,
    dry_run: bool = False, stop_running: bool = False,
) -> dict[str, Any]:
    normalized = sessions.normalize_task_id(task_id)
    if normalized is None:
        raise ValueError("--task-id 不能为空")
    if member is not None and (not isinstance(member, str) or not member.strip()):
        raise ValueError("成员名无效")
    if type(stop_running) is not bool:
        raise ValueError("stop_running 必须是布尔值")
    if attempt_id is not None and (not isinstance(attempt_id, str) or not attempt_id.strip()):
        raise ValueError("attempt_id 必须是非空字符串")
    selection = dict(task_id=normalized, member=member, attempt_id=attempt_id)
    active = monitor.find_matching_runs(**selection, active_only=True)
    if len(active) > 1 and stop_running and not dry_run:
        raise ValueError("匹配到多个运行中的派单，请用 --attempt-id 指定要停止的派单")
    team = load_team()
    rows = sessions.list_task_sessions(task_id=normalized)
    matches = _member_sessions(rows, member, team)
    # The task index is keyed by worker and scope, not attempt. Never use its
    # latest entry in place of an explicitly selected run.
    from_monitor = bool(active) or attempt_id is not None or not matches
    if from_monitor:
        if active:
            record = next((run for run in active if member and run.get("member") == member), active[0])
        else:
            history = monitor.find_matching_runs(**selection)
            record = next((run for run in history if sessions.is_valid_session_id(run.get("session_id"))), None)
            if record is None:
                if attempt_id:
                    raise ValueError(f"任务 {normalized} 未找到派单 {attempt_id} 的有效会话，请核对成员和读写模式")
                if rows and member:
                    raise ValueError(f"任务 {normalized} 未找到成员 {member} 的会话")
                raise ValueError(f"未找到任务会话: {normalized}")
        record["protocol"] = _run_protocol(record, team)
        if _queued(record) and stop_running and not dry_run:
            raise ValueError("任务正在排队等待会话锁，尚未启动工作进程，请先「围观 ↗」或稍后再接管")
        # Only adopt the original worker's session, never a sibling read/write variant.
        worker = record.get("member") or record.get("worker")
        if not worker:
            raise ValueError("运行记录缺少成员，无法安全接管，请先「围观 ↗」")
        if member and member.endswith(("_ro", "_rw")) and member != worker:
            raise ValueError(f"派单成员 {worker} 与指定成员 {member} 读写模式不符，拒绝接管")
        for row in _member_sessions(rows, worker, team):
            if record.get("role") and row.get("role") and row["role"] != record["role"]:
                continue
            if row.get("protocol") != record["protocol"]:
                continue
            if not sessions.is_valid_session_id(record.get("session_id")):
                if not _legacy_session_matches(record, row):
                    continue
                record["session_id"] = row["session_id"]
            if row.get("session_id") == record.get("session_id"):
                if row.get("status") == "invalid":
                    raise ValueError(f"任务 {normalized} 的会话已失效: {row.get('last_error') or '无有效 ID'}")
                for key in ("session_file", "cwd", "mode", "model", "effort"):
                    if not record.get(key):
                        record[key] = row.get(key)
                break
    else:
        record = matches[0]

    if member and member.endswith("_ro") and (
        str(record.get("member")).endswith("_rw") or record.get("mode") == "workspace-write"
    ):
        raise ValueError(f"任务 {normalized} 的成员 {member} 与读写模式冲突，拒绝接管")
    result = _resume_preview(normalized, record, team, running=bool(active), dry_run=dry_run)
    if from_monitor:
        result.update(source="monitor", attempt_id=record["attempt_id"], running=bool(active))
    if active:
        pid = _takeover_pid(record)
        result.update(pid=pid, can_stop_and_takeover=bool(pid))
        if dry_run:
            return result
        if not stop_running:
            raise ValueError(
                f"任务 {normalized} 仍在后台运行中（PID={pid or record.get('pid') or '未知'}），"
                "直接接管会引发双进程读写冲突，请传 --stop-running 或在胶囊确认「停并接管」"
            )
        if pid is None:
            raise ValueError("无法安全确认后台工作进程 PID，拒绝停止或接管，请先「围观 ↗」或稍后重试")
        aid = record["attempt_id"]
        marked = monitor.mark_run_takeover(aid, pid=pid)
        if not marked:
            raise ValueError("任务进程已变化或正在接管，请刷新后重试")
        try:
            if sessions.is_valid_session_id(marked.get("session_id")):
                if marked["session_id"] != result["session_id"]:
                    raise ValueError("运行中的原生会话已变化，请刷新后重试")
            else:
                # AGY health loses the conversation ID when its PID exits.
                monitor.record_run_session(aid, result["session_id"])
            _stop_worker(pid, record)
        except (OSError, ValueError):
            if monitor._pid_alive(pid):
                monitor.cancel_run_takeover(aid, pid)
            raise
        _check_resume_ready(result, stopped_pid=pid)
        if record["protocol"] in ("pi", "agy"):
            result.update(_resume_preview(normalized, record, team, running=True, dry_run=False))
        result.update(running=False, stopped_running=True, stopped_pid=pid, can_stop_and_takeover=False)
    if not dry_run:
        if active:
            _record_stopped_run(record, result)
        else:
            # A stale attempt ID must not bypass another active dispatch.
            _check_resume_ready(result)
        result["terminal"] = terminal_io.open_new_terminal(result["command"], activate=True)
    return result


def _watch_target(task_id: str | None, member: str | None, attempt_id: str | None) -> dict[str, Any]:
    task_id = sessions.normalize_task_id(task_id)
    if member is not None and (not isinstance(member, str) or not member.strip()):
        raise ValueError("成员名无效")
    if attempt_id is not None and (not isinstance(attempt_id, str) or not attempt_id.strip()):
        raise ValueError("attempt_id 必须是非空字符串")
    if not (task_id or attempt_id):
        raise ValueError("围观需要 --attempt-id 或 --task-id")
    for active_only in (True, False):
        runs = monitor.find_matching_runs(task_id=task_id, member=member, attempt_id=attempt_id,
                                          active_only=active_only, limit=50 if member else 1)
        if runs:
            return next((run for run in runs if member and run.get("member") == member), runs[0])
    raise ValueError(f"未找到可围观的运行记录: {attempt_id or task_id}")


def _watch_source(run: dict[str, Any], protocol: str | None) -> tuple[str, Path | None]:
    sid = run.get("session_id")
    try:
        if protocol == "codex" and sessions.is_valid_session_id(sid) and sid == sid.strip() and ".." not in sid:
            root = Path(os.environ.get("COWORK_CODEX_SESSIONS_DIR") or Path.home() / ".codex" / "sessions").expanduser().resolve()
            for path in root.rglob(f"rollout-*-{sid}.jsonl"):
                if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(root):
                    return "codex_rollout", path
        if protocol == "agy":
            path = (run.get("agy_health") or {}).get("log_path")
            if path and Path(path).is_file() and not Path(path).is_symlink():
                return "agy_log", Path(path)
    except (OSError, RuntimeError, ValueError):
        pass
    return "monitor_events", None


def watch_run(
    task_id: str | None = None, *, member: str | None = None, attempt_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    run = _watch_target(task_id, member, attempt_id)
    protocol = _run_protocol(run, load_team())
    source, _ = _watch_source(run, protocol)
    aid = run["attempt_id"]
    args = [sys.executable, "-B", str(ROOT / "manage.py"), "watch", "--stream", "--attempt-id", aid]
    command = f"cd -- {shlex.quote(str(ROOT))} && exec {shlex.join(args)}"
    result = {
        "ok": True, "attempt_id": aid, "task_id": run.get("task_id"),
        "member": run.get("member") or run.get("worker"), "protocol": protocol,
        "session_id": run.get("session_id"), "status": run.get("status"),
        "log_source": source, "command": command, "dry_run": dry_run,
    }
    if not dry_run:
        result["terminal"] = terminal_io.open_new_terminal(command, activate=True)
    return result


def _watch_text(value: Any) -> str:
    # Treat logs as untrusted terminal input, including OSC clipboard/title escapes.
    return " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(value)).split())


def _watch_line(stamp: Any, label: str, value: Any) -> str:
    try:
        clock = datetime.fromisoformat(str(stamp)).astimezone().strftime("%H:%M:%S")
    except (ValueError, OSError, OverflowError):
        clock = time.strftime("%H:%M:%S")
    text = _watch_text(f"[{clock}] {label} {value}")
    return text if len(text) <= 500 else text[:499] + "…"


def _codex_watch_line(event: dict[str, Any]) -> str | None:
    item = event.get("payload") or event.get("item") or event
    if not isinstance(item, dict):
        return None
    kind = item.get("type")
    stamp = event.get("timestamp") or event.get("ts")
    if kind in ("agent_message", "assistant") or item.get("role") == "assistant":
        text = monitor._extract_text(item)
        return _watch_line(stamp, "助手", text) if text else None
    if kind in ("reasoning", "agent_reasoning", "reasoning_summary_text"):
        summary = monitor._extract_text(item.get("summary") or item.get("text"))
        return _watch_line(stamp, "推理摘要", summary) if summary else None
    if kind in ("function_call", "custom_tool_call"):
        args = item.get("arguments") or item.get("input") or ""
        if isinstance(args, str):
            with contextlib.suppress(ValueError, RecursionError):
                args = json.loads(args)
        if isinstance(args, dict):
            args = args.get("cmd") or args.get("command") or args
        return _watch_line(stamp, f"工具 {item.get('name') or kind}", args)
    if kind in ("command_execution", "exec_command_begin", "exec_command_end"):
        command = item.get("command") or item.get("cmd") or ""
        if isinstance(command, list):
            command = shlex.join(map(str, command))
        output = item.get("aggregated_output") or item.get("output") or item.get("stdout") or item.get("stderr")
        return _watch_line(stamp, "命令", f"{command} → {output}" if output else command)
    if kind in ("function_call_output", "custom_tool_call_output", "tool_result"):
        output = item.get("output") or item.get("content") or item.get("result")
        return _watch_line(stamp, "输出", monitor._extract_text(output) or output)
    return None


def _format_watch_line(source: str, line: str, aid: str) -> str | None:
    if source == "agy_log":
        lower = line.lower()
        if (line.startswith(("E", "W")) or any(marker in lower for marker in
                (*monitor._AGY_PROGRESS, *monitor._AGY_ERRORS, "error", "progress", "created conversation"))):
            return _watch_line(None, "AGY", line)
        return None
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(event, dict):
        return None
    if source == "codex_rollout":
        return _codex_watch_line(event)
    if event.get("attempt_id") != aid:
        return None
    value = (event.get("summary") or event.get("error") or event.get("status")
             or event.get("session_id") or event.get("message") or "")
    return _watch_line(event.get("ts"), event.get("event", "进度"), value)


class _WatchTail:
    """Keep a byte offset, leaving partial UTF-8/JSON records for the next poll."""

    def __init__(self, source: str, path: Path):
        self.source = source
        self.path = path
        self.identity = None
        self.offset = 0
        self.recent: deque[str] = deque(maxlen=40)

    def read(self, aid: str, *, final: bool = False) -> list[str]:
        lines: list[str] = []
        try:
            if not self.path.is_file() or self.path.is_symlink():
                return []
            with self.path.open("rb") as stream:
                stat = os.fstat(stream.fileno())
                identity = (stat.st_dev, stat.st_ino)
                reset = identity != self.identity or stat.st_size < self.offset
                if reset:
                    self.identity = identity
                    cap = 32768 if self.source == "agy_log" else monitor.EVENTS_MAX_BYTES
                    self.offset = max(0, stat.st_size - cap) if self.source != "monitor_events" else 0
                stream.seek(self.offset)
                if reset and self.offset:
                    stream.readline()
                    self.offset = stream.tell()
                while raw := stream.readline():
                    if not raw.endswith(b"\n") and not final:
                        break
                    self.offset = stream.tell()
                    text = _format_watch_line(self.source, raw.decode("utf-8", "replace"), aid)
                    if text:
                        lines.append(text)
        except OSError:
            return []
        if reset:
            # monitor rotates by copying a suffix of the old events into the new file.
            lines = lines[-40:]
            previous = list(self.recent)
            for size in range(min(len(lines), len(previous)), 0, -1):
                if previous[-size:] == lines[:size]:
                    lines = lines[size:]
                    break
        self.recent.extend(lines)
        return lines


def stream_run_output(
    *, attempt_id: str | None = None, task_id: str | None = None, member: str | None = None,
    once: bool = False, poll_interval: float = 0.4, out=None,
) -> int:
    run = _watch_target(task_id, member, attempt_id)
    aid = run["attempt_id"]
    protocol = _run_protocol(run, load_team())
    source, path = _watch_source(run, protocol)
    events = _WatchTail("monitor_events", monitor._monitor_dir() / "events.jsonl")
    native = _WatchTail(source, path) if path else None

    def emit(line: str) -> None:
        print(_watch_text(line), file=out, flush=True)

    emit(f"实时围观 · {run.get('task_id') or '-'} · {run.get('member') or run.get('worker') or '-'} "
         f"· {run.get('model') or '-'} / {run.get('effort') or '-'} · {run.get('status')}")
    emit(f"工作目录 {run.get('cwd') or '-'} · PID={run.get('pid') or '-'} · session_id={run.get('session_id') or '-'}")
    emit(f"attempt_id={aid} · 日志源 {source} · Ctrl+C 退出围观")
    last_sid = run.get("session_id")
    draining = False
    next_scan = time.monotonic() + 2
    try:
        while True:
            active = run.get("status") in monitor.ACTIVE_RUN_STATUSES and run.get("pid_alive") is not False
            child = run.get("child_pid")
            done = not active and not (child and monitor._pid_alive(child))
            # The PID can die one poll before dispatch appends its final event.
            if done and not once and not draining and run.get("status") in monitor.ACTIVE_RUN_STATUSES:
                draining = True
                time.sleep(poll_interval)
                run = monitor.get_run(aid) or run
                continue
            sid = run.get("session_id") or last_sid
            if (sid != last_sid or (native is None and not once and (done or time.monotonic() >= next_scan))
                    or (native is not None and not native.path.is_file())):
                source, path = _watch_source(run, protocol)
                if not native or native.path != path:
                    native = _WatchTail(source, path) if path else None
                if sid != last_sid or native:
                    emit(f"日志源 {source} · session_id={sid or '-'}")
                last_sid, next_scan = sid, time.monotonic() + 2
            if source != "codex_rollout":
                for line in events.read(aid, final=once or done):
                    emit(line)
            if native:
                for line in native.read(aid, final=once or done):
                    emit(line)
            if once:
                return 0
            if done:
                status = "进程已退出" if run.get("pid_alive") is False else run.get("status")
                emit(f"围观结束 · {status}")
                if run.get("resume_command") and protocol != "quick":
                    emit(f"接管命令  {run['resume_command']} --attempt-id {shlex.quote(aid)}")
                return 0
            time.sleep(poll_interval)
            run = monitor.get_run(aid) or {**run, "status": "已移出监控"}
    except KeyboardInterrupt:
        emit("已退出围观，后台任务不受影响")
        return 0


_STRAY_ZERO_SQLITE_NAMES = frozenset({
    "budget.sqlite",
    "cowork.db",
    "cowork.sqlite3",
    "reviews.sqlite3",
    "task_board.sqlite3",
})
_TERMINAL_JOB_STATUSES = frozenset({"completed", "failed", "error", "stopped"})


def _cleanup_state_dir() -> Path:
    env_state = os.environ.get("COWORK_STATE_DIR")
    if env_state and env_state.strip():
        return Path(env_state).expanduser().resolve()
    mon_dir = monitor._monitor_dir()
    if mon_dir != (STATE_DIR / "monitor"):
        return mon_dir.parent
    ledger = budget.ledger_path()
    if ledger != (STATE_DIR / "usage" / "ledger.jsonl"):
        return ledger.parent.parent
    return STATE_DIR


def _cleanup_old_logs(state_dir: Path, cutoff: float, *, dry_run: bool) -> int:
    logs_dir = state_dir / "logs"
    if not logs_dir.is_dir() or logs_dir.is_symlink():
        return 0
    removed = 0
    for entry in sorted(logs_dir.iterdir()):
        if entry.is_symlink() or not entry.is_file():
            continue
        name = entry.name
        if name == "cowork_http_mcp.log":
            continue
        if not ((name.startswith("dispatch-") and name.endswith(".log")) or name.endswith(".log.1")):
            continue
        try:
            if entry.stat().st_mtime >= cutoff:
                continue
            if not dry_run:
                entry.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def _cleanup_old_jobs(state_dir: Path, cutoff: float, *, dry_run: bool) -> int:
    jobs_dir = state_dir / "jobs"
    if not jobs_dir.is_dir() or jobs_dir.is_symlink():
        return 0
    removed = 0
    for entry in sorted(jobs_dir.iterdir()):
        if entry.is_symlink() or not entry.is_file() or entry.suffix != ".json":
            continue
        try:
            if entry.stat().st_mtime >= cutoff:
                continue
            data = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("status") not in _TERMINAL_JOB_STATUSES:
            continue
        md_path = entry.with_suffix(".md")
        try:
            if not dry_run:
                entry.unlink()
            removed += 1
        except OSError:
            continue
        if not md_path.is_symlink() and md_path.is_file():
            try:
                if not dry_run:
                    md_path.unlink()
                removed += 1
            except OSError:
                continue
    return removed


def _cleanup_stray_entries(state_dir: Path, *, dry_run: bool) -> int:
    if not state_dir.is_dir() or state_dir.is_symlink():
        return 0
    removed = 0
    for entry in sorted(state_dir.iterdir()):
        if entry.is_symlink():
            continue
        name = entry.name
        try:
            if entry.is_dir() and (name.startswith("tmp") or name == "roi-v2-tests"):
                if not any(entry.iterdir()):
                    if not dry_run:
                        entry.rmdir()
                    removed += 1
            elif entry.is_file() and name in _STRAY_ZERO_SQLITE_NAMES and entry.stat().st_size == 0:
                if not dry_run:
                    entry.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def cleanup_state(*, stale_hours: float = 2.0, dry_run: bool = True, artifact_days: float = 7.0) -> dict[str, Any]:
    if (type(stale_hours) not in (float, int) or not 0 < stale_hours <= sys.float_info.max / 3600):
        raise ValueError("--stale-hours 必须是正数")
    if (type(artifact_days) not in (float, int) or not 0 < artifact_days <= sys.float_info.max / 86400):
        raise ValueError("--artifact-days 必须是正数")
    max_age_sec = stale_hours * 3600
    cutoff = time.time() - artifact_days * 86400
    state_dir = _cleanup_state_dir()
    return {
        "ok": True,
        "dry_run": dry_run,
        "stale_hours": stale_hours,
        "artifact_days": artifact_days,
        "stale_attempts": budget.reconcile_stale_attempts(max_age_sec=max_age_sec, dry_run=dry_run),
        "stale_runs": monitor.reconcile_dead_runs(max_age_sec=max_age_sec, dry_run=dry_run),
        "terminals_released": terminal_io.reap_stale_locks(dry_run=dry_run),
        "lock_files_removed": sessions.cleanup_stale_lock_files(dry_run=dry_run),
        "old_logs_removed": _cleanup_old_logs(state_dir, cutoff, dry_run=dry_run),
        "old_jobs_removed": _cleanup_old_jobs(state_dir, cutoff, dry_run=dry_run),
        "stray_entries_removed": _cleanup_stray_entries(state_dir, dry_run=dry_run),
    }


def _ui_payload(open_browser: bool) -> dict[str, Any]:
    host = os.getenv("COWORK_MCP_HOST") or "127.0.0.1"
    port = os.getenv("COWORK_MCP_PORT") or "8765"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    url = f"http://{host}:{port}/dashboard"
    health = _http_mcp_health()
    running = health["running"]
    opened = False
    if open_browser and running:
        script = (
            'const task = await createTaskSpace("共事录控制台 " + Date.now());'
            'const page = task.page("p1");'
            f'await page.goto({json.dumps(url)});'
            'await task.finish({keep: [page]});'
            'console.log("COWORK_DASHBOARD_OPENED");'
        )
        response = dispatch.run_ego_browser(["nodejs"], stdin_text=script)
        opened = not response.startswith("[ERROR]") and "COWORK_DASHBOARD_OPENED" in response.splitlines()
        if not opened:
            raise ValueError("EGO 无法打开控制台，请检查 ego-browser 连接")
    return {
        "ok": health["ok"] and (opened or not open_browser),
        "url": url, "running": running, "pid": health["pid"],
        "stale": health["stale"], "opened": opened,
    }


def guide_payload() -> dict[str, Any]:
    guide = load_guide()
    team = load_team()
    registry_path = (guide.get("projects") or {}).get("registry")
    registry_items: list[dict[str, Any]] = []
    registry_error: str | None = None
    if registry_path:
        try:
            raw = json.loads(Path(registry_path).read_text(encoding="utf-8"))
            for item in raw.get("projects", []):
                if isinstance(item, dict):
                    registry_items.append(
                        {
                            "slug": item.get("slug"),
                            "name": item.get("name"),
                            "kind": item.get("kind") or "personal",
                            "path": item.get("path"),
                            "managed": bool(item.get("managed", False)),
                        }
                    )
        except (OSError, ValueError, TypeError) as exc:
            registry_error = f"{type(exc).__name__}: {exc}"
    quota_snap = quota.list_cooldowns(prune=False)
    active_cooldowns = quota_snap.get("active") if isinstance(quota_snap.get("active"), dict) else {}
    dynamic_low = quota_snap.get("low_quota") if isinstance(quota_snap.get("low_quota"), dict) else {}
    dynamic_paused = quota_snap.get("paused_members") if isinstance(quota_snap.get("paused_members"), dict) else {}
    paused_map = quota.effective_paused_members(team, dynamic_paused=dynamic_paused)
    availability = quota.member_availability(
        team, cooldowns=active_cooldowns, dynamic_low=dynamic_low, dynamic_paused=dynamic_paused,
    )
    members = {
        ident: {
            "name": cfg.get("name"),
            "family": cfg.get("family"),
            "channel": cfg.get("channel"),
            "aliases": list(cfg.get("aliases", ())),
            "paused": ident in paused_map,
            "paused_reason": (paused_map[ident]["reason"] or None) if ident in paused_map else None,
            "quota_status": cfg.get("quota_status"),
            "quota_note": cfg.get("quota_note"),
            "cooldown": active_cooldowns.get(ident),
            "availability": availability.get(ident),
        }
        for ident, cfg in team["members"].items()
    }
    from . import frozen_guard

    return {
        "ok": True,
        "guide": guide,
        "frozen_paths": frozen_guard.frozen_paths(team),
        "team": {"pm": resolve_active_pm(team, required=False), "members": members},
        "project_registry": {
            "path": registry_path,
            "projects": registry_items,
            "error": registry_error,
        },
    }


def render_guide(payload: dict[str, Any]) -> str:
    guide = payload["guide"]
    team = payload["team"]
    lines = [f"# {guide.get('title', 'Agent Guide')}", ""]
    if guide.get("priority"):
        lines.extend(["## 规则优先级", " > ".join(guide["priority"]), ""])
    for section in guide["sections"]:
        lines.append(f"## {section['title']}")
        for item in section["items"]:
            lines.append(item if item[:1].isdigit() else f"- {item}")
        lines.append("")
    lines.append("## 成员与可用性（实时来自 config/team.json）")
    lines.append(f"- PM: {team['pm']}")
    for ident, member in team["members"].items():
        suffix = ""
        if member["aliases"]:
            suffix += f" aliases={','.join(member['aliases'])}"
        avail = member.get("availability") if isinstance(member.get("availability"), dict) else {}
        state = avail.get("state")
        if member["paused"] or state == "paused":
            suffix += f" [PAUSED: {member.get('paused_reason') or avail.get('reason') or ''}]"
        elif state == "cooldown":
            reset_at = avail.get("available_at") or ""
            reason = avail.get("reason") or ""
            detail = f"until {reset_at}" + (f" ({reason})" if reason else "")
            suffix += f" [COOLDOWN: {detail.strip()}]"
        elif state == "low_quota":
            reason = avail.get("reason") or ""
            reset_at = avail.get("available_at")
            detail = reason + (f" | reset_at={reset_at}" if reset_at else "")
            suffix += f" [LOW QUOTA: {detail.strip()}]"
        lines.append(
            f"- {ident} | {member['name']} | family={member['family']} | channel={member['channel']}{suffix}"
        )
    lines.append("")
    notes = guide.get("team_notes") or {}
    if notes.get("dispatch"):
        lines.extend(["## 派单备忘", *[f"- {item}" for item in notes["dispatch"]], ""])
    if notes.get("effort_routing"):
        lines.extend(["## 思考档路由", notes["effort_routing"], ""])
    commands = guide.get("commands") or []
    if commands:
        lines.extend(["## 命令速查", *[f"- {item}" for item in commands], ""])
    projects = guide.get("projects") or {}
    if projects:
        lines.append("## 项目索引")
        for note in projects.get("notes", []):
            lines.append(f"- {note}")
        if projects.get("registry"):
            lines.append(f"- 注册表：`{projects['registry']}`")
        registry = payload.get("project_registry") or {}
        if registry.get("error"):
            lines.append(f"- 项目清单读取失败：{registry['error']}")
        elif registry.get("projects"):
            for kind in ("personal", "work"):
                group = [item for item in registry["projects"] if item.get("kind") == kind]
                if not group:
                    continue
                lines.append(f"### {kind}")
                for item in group:
                    lines.append(
                        f"- `{item.get('slug')}` | {item.get('name')} | `{item.get('path')}`"
                        + ("" if item.get("managed") else " | 未接入 manage.py")
                    )
        for item in projects.get("commands", []):
            lines.append(f"- `{item}`")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


_COWORK_EPILOG = """Run cowork <command> --help for options and required arguments.

Setup and checks
  init --dry-run
  status --json
  doctor [--e2e]
  check --json [--workers N] [--bind <task> <attempt> --delivery-file <file>]
  git-preflight --json
  guide [--json]
  taxonomy [--json]

Tasks and verification
  run --task-id <id> --prompt <text> [--dry-run]
  status --task-id <id> [--json]
  accept --task-id <id> --run-check
  pm decide|start|run|finish|board|reject|export-thread
  pm export-thread --task-id <id> [--out <path>] [--json]
  queue status|drain [--json]
  gate check-counterexamples|pre-review|check-role|check-dispatch|check-review|check-delivery|check-skip
  pack-context --goal "Review changes" --files app.py:1-80 --include-diff

Team and usage
  quota status|set|clear|low|clear-low|mode|clear-mode|pause|resume|toggle
  member on|off|toggle <member> [--json]
  member status [--json]
  sessions claim --main-cli <cli> --session-id <id>
  sessions status|usage|tasks [--json]
  budget [--day YYYY-MM-DD] [--json]
  route --member <member> --task-kind <kind> [--effort <level>] [--json]
  route --report [--json]

Monitoring and maintenance
  monitor [--follow] [--open] [--active] [--limit 20] [--interval 1.0] [--dry-run] [--json]
  resume --task-id <id> [--member <member>] [--attempt-id <id>] [--stop-running] [--dry-run] [--json]
  watch (--task-id <id> | --attempt-id <id>) [--member <member>] [--stream] [--once] [--dry-run] [--json]
  cleanup --dry-run [--json]
  ui [--open] [--json]
  pill {start,stop,status,restart,build,autostart} [--json]
  pill start [--edge top|left|right] [--foreground] [--expanded] [--force]
  pill autostart [--enable|--disable|--status]"""


def _build_pill_parser() -> Parser:
    parser = Parser(prog="cowork pill", description="Control the macOS status pill and login settings.")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=Parser)
    for name in ("start", "stop", "status", "restart", "build", "autostart"):
        p = sub.add_parser(name)
        p.add_argument("--json", action="store_true")
        if name == "autostart":
            group = p.add_mutually_exclusive_group()
            group.add_argument("--enable", action="store_true", help="Start the pill at macOS login")
            group.add_argument("--disable", action="store_true", help="Remove the login LaunchAgent")
            group.add_argument("--status", action="store_true", help="Show login startup status (default)")
            p.add_argument("--server-url", default=pill_manager.DEFAULT_SERVER_URL,
                           help="Local Co-Work server URL to use at login")
            p.add_argument("--edge", default="top",
                           help="Dock at the top, left, or right edge at login")
        if name in ("start", "restart", "build"):
            p.add_argument("--force", action="store_true", help="Rebuild the pill binary")
        if name in ("start", "restart"):
            p.add_argument("--foreground", action="store_true",
                           help="Run in the foreground (Ctrl+C to quit)")
            p.add_argument("--server-url", default=pill_manager.DEFAULT_SERVER_URL,
                           help="Local Co-Work server URL (default: %(default)s)")
            p.add_argument("--expanded", action="store_true",
                           help="Expand the pill on launch")
            p.add_argument("--select-member", dest="selected_member", default=None,
                           help="Open the selected member’s details on launch")
            p.add_argument("--offset", default=None,
                           help="Shift the pill horizontally in pixels for this launch only")
            p.add_argument("--edge", default=None,
                           help="Dock at the top, left, or right edge")
            p.add_argument("--demo-fly", dest="demo_fly", default=None,
                           help="Preview a paper plane flying to this member while idle")
            p.add_argument("--demo-bubble", dest="demo_bubble", default=None,
                           help="Preview a speech bubble for this member while idle")
            p.add_argument("--demo-bot", dest="demo_bot", default=None,
                           help="Preview pixel pets for one member or all")
        if name == "stop":
            p.add_argument("--timeout", type=float, default=pill_manager.STOP_TIMEOUT_SEC,
                           help="Seconds to wait after SIGTERM (default: %(default)s)")
    return parser


_PILL_PARSER = _build_pill_parser()


def _render_pill_result(command: str | None, result: dict[str, Any]) -> str:
    if not result.get("ok"):
        return f"[ERROR] {result.get('reason', 'pill 操作失败')}"
    if command == "status":
        state = "running" if result.get("running") else "stopped"
        return (
            f"pill {state} pid={result.get('pid')} stale={result.get('stale')} "
            f"server_url={result.get('server_url')} binary={result.get('binary')}"
        )
    if command == "build":
        return (
            f"pill build built={result.get('built')} up_to_date={result.get('up_to_date')} "
            f"binary={result.get('binary')} source_sha256={result.get('source_sha256')}"
        )
    if command == "stop":
        return (
            f"pill stopped={result.get('stopped')} pid={result.get('pid')} "
            f"forced={result.get('forced')}"
        )
    if command == "autostart":
        return (
            f"pill autostart enabled={result.get('enabled')} label={result.get('label')} "
            f"plist={result.get('plist')}"
        )
    if command in ("start", "restart"):
        return (
            f"pill running={result.get('running')} pid={result.get('pid')} "
            f"started={result.get('started')} reused={result.get('reused')} "
            f"server_url={result.get('server_url')}"
        )
    return json.dumps(result, ensure_ascii=False)


def pill_main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    wants_json = "--json" in args_list
    command = None
    try:
        args = vars(_PILL_PARSER.parse_args(args_list))
        command = args.pop("command")
        wants_json = bool(args.get("json"))
        if command == "status":
            result = pill_manager.pill_status()
        elif command == "build":
            result = pill_manager.build_pill(force=args["force"])
        elif command == "start":
            start_kwargs: dict[str, Any] = {
                "server_url": args["server_url"],
                "force_rebuild": args["force"],
                "foreground": args["foreground"],
                "initially_expanded": args["expanded"],
            }
            if args.get("selected_member") is not None:
                start_kwargs["selected_member"] = args["selected_member"]
            if args.get("offset") is not None:
                start_kwargs["offset"] = args["offset"]
            if args.get("edge") is not None:
                start_kwargs["edge"] = args["edge"]
            if args.get("demo_fly") is not None:
                start_kwargs["demo_fly"] = args["demo_fly"]
            if args.get("demo_bubble") is not None:
                start_kwargs["demo_bubble"] = args["demo_bubble"]
            if args.get("demo_bot") is not None:
                start_kwargs["demo_bot"] = args["demo_bot"]
            result = pill_manager.start_pill(**start_kwargs)
        elif command == "stop":
            result = pill_manager.stop_pill(timeout_sec=args["timeout"])
        elif command == "autostart":
            if args.get("enable"):
                result = pill_manager.install_autostart(
                    server_url=args["server_url"],
                    edge=args["edge"],
                )
            elif args.get("disable"):
                result = pill_manager.uninstall_autostart()
            else:
                result = pill_manager.autostart_status()
        else:
            restart_kwargs: dict[str, Any] = {
                "server_url": args["server_url"],
                "force_rebuild": args["force"],
                "foreground": args["foreground"],
                "initially_expanded": args["expanded"],
            }
            if args.get("selected_member") is not None:
                restart_kwargs["selected_member"] = args["selected_member"]
            if args.get("offset") is not None:
                restart_kwargs["offset"] = args["offset"]
            if args.get("edge") is not None:
                restart_kwargs["edge"] = args["edge"]
            if args.get("demo_fly") is not None:
                restart_kwargs["demo_fly"] = args["demo_fly"]
            if args.get("demo_bubble") is not None:
                restart_kwargs["demo_bubble"] = args["demo_bubble"]
            if args.get("demo_bot") is not None:
                restart_kwargs["demo_bot"] = args["demo_bot"]
            result = pill_manager.restart_pill(**restart_kwargs)
    except (ValueError, OSError, UnicodeError, TypeError, RuntimeError) as exc:
        result = {
            "ok": False,
            "reason": str(exc),
            "hint": "检查 src/cowork/pill/CoWorkPill.swift、swiftc 与 state/bin 写权限后重试。",
        }
    if wants_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(_render_pill_result(command, result))
    return 0 if result.get("ok") else 1


def _accept_job_fields(job_id: str | None, job_flag: str, attempt: str | None, attempt_flag: str,
                       output: str | None, output_flag: str) -> tuple[str, str]:
    from .reviews import read_job_metadata

    meta = {}
    if job_id is not None and (attempt is None or output is None):
        meta = read_job_metadata(job_id)
        if not meta:
            raise ValueError(f"{job_flag} {job_id!r} 没有可读的后台任务元数据")
    fields = []
    for value, key, flag in ((attempt, "attempt_id", attempt_flag), (output, "output_file", output_flag)):
        if value is None:
            value = meta.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"缺少 {flag}，请直接提供或通过 {job_flag} 指定含 {key} 的任务")
        fields.append(value)
    return fields[0], fields[1]


def _accept(args):
    from . import contract, verification

    if not re.fullmatch(r"[\w-][\w.-]{0,159}", args.task_id):
        raise ValueError("无效的任务编号")
    folder = ROOT / "tasks" / args.task_id
    card = contract.read(folder)
    if not card:
        raise ValueError("accept 需要 contract.json")
    attempt_id, author_log = _accept_job_fields(
        args.author_job_id, "--author-job-id", args.attempt_id, "--attempt-id", args.author_log, "--author-log",
    )
    reviewer_attempt_id, review_file = _accept_job_fields(
        args.review_job_id, "--review-job-id", args.reviewer_attempt_id, "--reviewer-attempt-id",
        args.review_file, "--review-file",
    )
    proof = args.verify_evidence
    if args.run_check and not proof:
        result = verification.run([((args.task_id, attempt_id), args.delivery_files)])
        if not result["ok"]:
            return result
        proof = result["verify_evidence"]
        if not proof:
            raise ValueError("缺少绑定验证凭证")
    return gate.check_delivery(
        task_dir=folder, task_id=args.task_id, author=card["roles"]["author"],
        reviewer=card["roles"]["reviewer"], task_kind=card["task_kind"],
        author_log=author_log, review_file=review_file, delivery_files=args.delivery_files,
        attempt_id=attempt_id, reviewer_attempt_id=reviewer_attempt_id,
        verify_evidence=proof, dry_run=args.dry_run, council_reviews=getattr(args, "council_reviews", None),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="cowork",
        description="Coordinate AI agents and verify their work with The Co-Work Compendium.",
        epilog=_COWORK_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    from . import pm
    queue = sub.add_parser("queue", help="List queued jobs or start eligible jobs")
    queue.add_argument("action", choices=("status", "drain"))
    queue.add_argument("--json", action="store_true")
    pm.configure(sub.add_parser("pm", help="Plan tasks, dispatch work, and track attempts"))
    run = sub.add_parser("run", help="Run an existing task or create one with acceptance criteria")
    accept = sub.add_parser("accept", help="Verify a delivery against its contract")
    for command in (run, accept):
        command.add_argument("--task-id", required=True)
        command.add_argument("--json", action="store_true")
        command.add_argument("--dry-run", action="store_true")
    run.add_argument("--prompt", required=True)
    run.add_argument("--allow-health-override", action="store_true", help="Retry once after resolving a health circuit failure")
    run.add_argument("--task-kind", choices=gate.get_kinds())
    for option in ("task-profile", "goal", "scope", "deliverable", "verify", "stop", "reviewer", "cwd"):
        run.add_argument("--" + option)
    run.set_defaults(mode="auto", risk="unknown", verifiability="unknown")
    for option in ("attempt-id", "reviewer-attempt-id", "author-log", "review-file"):
        accept.add_argument("--" + option)
    accept.add_argument("--council-review", dest="council_reviews", action="append", metavar="MEMBER:PATH")
    accept.add_argument("--author-job-id", help="Read default author attempt_id and log path from background job")
    accept.add_argument("--review-job-id", help="Read default reviewer attempt_id and log path from background job")
    accept.add_argument("--delivery-file", action="append", dest="delivery_files", required=True)
    accept.add_argument("--verify-evidence")
    accept.add_argument("--run-check", action="store_true")
    for name, help_text in (
        ("init", "Detect installed CLIs and choose team members and a PM"),
        ("status", "Show team settings, the active PM, and local state"),
        ("check", "Check syntax and run the full test suite"),
        ("doctor", "Check local CLIs, reasoning settings, and MCP connectivity"),
        ("git-preflight", "Scan sensitive paths and check for exposed secrets"),
        ("guide", "Show collaboration rules, team availability, and project links"),
        ("taxonomy", "List roles, responsibilities, and task types"),
        ("budget", "Show daily dispatch usage and budget status"),
        ("route", "Recommend a reasoning level or report task costs"),
        ("ui", "Show the live dashboard URL"),
        ("cleanup", "Remove stale attempts and expired session locks"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--json", action="store_true")
        if name == "check":
            p.add_argument("--workers", type=int, help="Parallel test processes (use 1 for serial execution)")
            p.add_argument("--bind", nargs=2, metavar=("TASK_ID", "ATTEMPT_ID"), dest="bindings",
                           action=_CheckBinding, help="Bind files to a task and attempt (repeatable). Passing checks return verify_evidence valid for one hour. Set COWORK_NO_VERIFY_REUSE=1 to rerun checks")
            p.add_argument("--delivery-file", metavar="FILE", dest="bindings", action=_CheckBinding,
                           help="Add a workspace file to the current binding (repeatable)")
        if name == "init":
            p.add_argument("--dry-run", action="store_true", help="List detected and recommended CLIs without changing team settings")
            p.add_argument("--yes", "-y", action="store_true", help="Enable installed CLIs and hide missing ones without prompting")
            p.add_argument("--members", nargs="+", help="Include only these members (space- or comma-separated)")
            p.add_argument("--pm", help="Set the default PM")
            p.add_argument("--add", nargs="+", default=None, help="Add members to the current team")
            p.add_argument("--remove", nargs="+", default=None, help="Hide and pause members")
        if name == "status":
            p.add_argument("--task-id")
            p.add_argument("--main-cli")
            p.add_argument("--main-session-id")
        if name == "doctor":
            p.add_argument("--e2e", action="store_true", help="Test HTTP MCP concurrency and check for blocking calls")
        if name == "budget":
            p.add_argument("--day", help="Ledger date (YYYY-MM-DD, defaults to today)")
        if name == "route":
            from . import auto_route
            p.add_argument("--explain", action="store_true")
            p.add_argument("--task-profile")
            p.add_argument("--mode", choices=auto_route.MODES, default="auto")
            p.add_argument("--risk", choices=auto_route.RISKS, default="unknown")
            p.add_argument("--verifiability", choices=auto_route.VERIFIABILITIES, default="unknown")
            p.add_argument("--reviewer")
            p.add_argument("--report", action="store_true", help="Summarize costs and acceptance results by task")
            p.add_argument("--member")
            p.add_argument("--task-kind", choices=gate.KINDS)
            p.add_argument("--effort", help="Specify the reasoning level")
        if name == "ui":
            p.add_argument("--open", action="store_true", help="Open the dashboard in the macOS browser")
        if name == "cleanup":
            p.add_argument("--stale-hours", type=float, default=2.0,
                           help="Treat attempts running longer than this many hours as stale (default: 2)")
            p.add_argument("--artifact-days", type=float, default=7.0,
                           help="Retention days for stale logs and terminal jobs (default: 7)")
            p.add_argument("--dry-run", action="store_true", help="Count items without removing them")
    sub.add_parser("gate", add_help=False, help="Validate roles, dispatches, reviews, and deliveries")
    sub.add_parser("quota", add_help=False, help="Manage cooldowns, low quotas, modes, and availability")
    sub.add_parser("member", add_help=False, help="Enable or pause team members")
    sub.add_parser("sessions", add_help=False, help="Manage main and worker sessions")
    sub.add_parser("pill", add_help=False, help="Manage the native macOS status pill")
    monitor_p = sub.add_parser("monitor", help="Track runs, token usage, and cache hits")
    monitor_p.add_argument("--follow", action="store_true", help="Refresh continuously")
    monitor_p.add_argument("--open", action="store_true", help="Open or reuse the cowork-monitor window")
    monitor_p.add_argument("--active", action="store_true", help="Show only active runs")
    monitor_p.add_argument("--limit", type=int, default=20, help="Maximum runs to display (default: 20)")
    monitor_p.add_argument("--interval", type=float, default=1.0, help="Seconds between updates (default: 1.0)")
    monitor_p.add_argument("--dry-run", action="store_true", help="Preview the command without opening a window")
    monitor_p.add_argument("--json", action="store_true")
    resume_p = sub.add_parser("resume", help="Verify a task session and resume it in Terminal")
    resume_p.add_argument("--task-id", required=True)
    resume_p.add_argument("--member")
    resume_p.add_argument("--attempt-id", help="Select a specific dispatch attempt")
    resume_p.add_argument("--stop-running", action="store_true", help="Stop the background worker before taking over")
    resume_p.add_argument("--dry-run", action="store_true", help="Preview the command without opening Terminal")
    resume_p.add_argument("--json", action="store_true")
    watch_p = sub.add_parser("watch", help="Follow task logs without interrupting the worker")
    watch_p.add_argument("--task-id")
    watch_p.add_argument("--member")
    watch_p.add_argument("--attempt-id")
    watch_p.add_argument("--dry-run", action="store_true", help="Preview the log command")
    watch_p.add_argument("--stream", action="store_true", help="Stream logs in this terminal")
    watch_p.add_argument("--once", action="store_true", help="Print one snapshot and exit")
    watch_p.add_argument("--json", action="store_true")
    wait_p = sub.add_parser("wait", help="Wait for an async background job to reach a terminal state")
    wait_p.add_argument("--job-id", required=True)
    wait_p.add_argument("--poll-interval", type=float, default=0.5)
    wait_p.add_argument("--no-result", action="store_true")
    wait_p.add_argument("--json", action="store_true")
    pack_p = sub.add_parser("pack-context", help="Build a local brief from files and a Git diff")
    pack_p.add_argument("--goal", default="", help="Briefly describe the task")
    pack_p.add_argument("--files", nargs="*", default=[], help="Files or line ranges (path or path:start-end)")
    pack_p.add_argument("--include-diff", action="store_true", help="Include a truncated Git diff")
    pack_p.add_argument("--max-chars", type=int, default=28000, help="Maximum output length in characters (default: 28000)")
    pack_p.add_argument("--out", help="Write the brief to a file instead of stdout")
    pack_p.add_argument("--json", action="store_true", help="Print metadata as JSON")

    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list[:1] == ["accept"]:
        options = iter(args_list[1:])
        normalized = ["accept"]
        for arg in options:
            if arg == "--":
                normalized.extend((arg, *options))
                break
            previous = normalized[-1]
            if (previous in ("--author-job-id", "--review-job-id")
                    and re.fullmatch(r"-(?:[A-Za-z0-9_][A-Za-z0-9_-]*|-[A-Za-z0-9_-]{25})", arg)):
                normalized[-1] = f"{previous}={arg}"
            else:
                normalized.append(arg)
        args_list = normalized
    args, rest = parser.parse_known_args(args_list)
    if args.command == "gate":
        return gate_main(rest)
    if args.command == "quota":
        return quota_main(rest)
    if args.command == "member":
        return member_main(rest)
    if args.command == "sessions":
        return sessions_main(rest)
    if args.command == "pill":
        return pill_main(rest)
    if rest:
        parser.error("unrecognized arguments: " + " ".join(rest))

    try:
        if args.command == "queue":
            from . import queue_scheduler
            result = queue_scheduler.status() if args.action == "status" else queue_scheduler.drain()
        elif args.command == "run":
            result = pm.run_task(args)
        elif args.command == "accept":
            result = _accept(args)
        elif args.command == "pm":
            result = pm.run(args)
            if args.action == "export-thread" and not args.out and not args.json:
                print(result["content"], end="")
                return 0
        elif args.command == "init":
            interactive = (
                not args.yes
                and not args.dry_run
                and not args.json
                and not args.members
                and not args.add
                and not args.remove
                and sys.stdin.isatty()
            )
            if interactive:
                result = run_init_interactive(pm=args.pm, dry_run=False)
            else:
                result = init_workspace(
                    pm=args.pm,
                    dry_run=args.dry_run,
                    members=args.members,
                    add=args.add,
                    remove=args.remove,
                )
            if not args.json:
                print(_render_init_summary(result, include_scan=not interactive))
                return 0
        elif args.command == "status":
            result = status(args.main_cli, args.main_session_id)
            if args.task_id is not None:
                if not re.fullmatch(r"[\w-][\w.-]{0,159}", args.task_id):
                    raise ValueError("无效的任务编号")
                result.update(task_id=args.task_id, board=pm.board(budget.ledger_snapshot(task_id=args.task_id), args.task_id),
                              monitor=monitor.find_matching_runs(task_id=args.task_id, active_only=True))
        elif args.command == "doctor":
            result = doctor(e2e=args.e2e)
        elif args.command == "git-preflight":
            result = git_preflight()
        elif args.command == "guide":
            payload = guide_payload()
            if args.json:
                result = payload
            else:
                print(render_guide(payload), end="")
                return 0
        elif args.command == "taxonomy":
            payload = taxonomy_payload()
            if args.json:
                result = {"ok": True, **payload}
            else:
                for spec in payload["roles"]:
                    print(f"{spec['role']}: {spec['label']} — {spec['responsibility']}")
                print()
                for task in payload["tasks"]:
                    print(f"{task['kind']} ({task['group']}): {task['label']} — {task['responsibility']}")
                return 0
        elif args.command == "budget":
            result = budget.budget_status(day=args.day)
            if args.json:
                pass
            else:
                summary = result["summary"]
                totals = summary["totals"]
                print(f"day={result['day']} enforce={result['enforce']}")
                print(
                    f"totals: calls={totals['calls']} input_tokens={totals['input_tokens']} "
                    f"cached={totals['cached_input_tokens']} output_tokens={totals['output_tokens']}"
                )
                for member, row in sorted(summary["by_member"].items()):
                    print(
                        f"- {member}: calls={row['calls']} input={row['input_tokens']} "
                        f"output={row['output_tokens']} cached={row['cached_input_tokens']}"
                    )
                print(f"remaining: {json.dumps(result['remaining'], ensure_ascii=False)}")
                return 0
        elif args.command == "route" and args.explain:
            if args.report or args.member or args.effort or not args.task_kind or not args.task_profile:
                parser.error("--explain 需要 --task-kind 与 --task-profile，不能与 --member、--effort 或 --report 合用")
            from . import auto_route
            result = dict(ok=True)
            result.update(auto_route.select_route(args.task_kind, args.task_profile, args.mode, args.risk,
                                                  args.verifiability, args.reviewer, delegate=True, explain=True))
        elif args.command == "route" and args.report:
            if any((args.member, args.task_kind, args.effort)):
                parser.error("--report 不能与单项路由参数一起使用")
            result = router.cost_efficiency_report()
            if not args.json:
                for key, value in result.items():
                    if key == "quality_matrix":
                        for row in value:
                            print(" ".join(f"{k}={v}" for k, v in row.items()))
                    elif key != "ok":
                        print(f"{key}={value}")
                return 0
        elif args.command == "route":
            if not args.member or not args.task_kind:
                parser.error("route 需要 --member 和 --task-kind，或使用 --report")
            result = router.recommend_route(
                quota.apply_member_modes(load_team()), args.member, args.task_kind, explicit_effort=args.effort,
            )
            if not args.json:
                print(
                    f"{result['member']} {result['task_kind']} model={result['model']} "
                    f"effort={result['effort']} next={result['next_effort']} reason={result['reason']}"
                )
                print("ladder=" + ",".join(result["ladder"]))
                return 0
        elif args.command == "ui":
            result = _ui_payload(args.open)
            if not args.json:
                print(result["url"])
            if not result["running"] or result["stale"]:
                print("服务未运行或代码已更新，请先运行 bash tools/restart_cowork_http_mcp.sh", file=sys.stderr)
            if not args.json:
                return 0 if result["ok"] else 1
        elif args.command == "cleanup":
            result = cleanup_state(
                stale_hours=args.stale_hours,
                dry_run=args.dry_run,
                artifact_days=args.artifact_days,
            )
            if not args.json:
                prefix = "[dry-run] " if args.dry_run else ""
                print(prefix + " ".join(f"{key}={result[key]}" for key in (
                    "stale_attempts", "stale_runs", "terminals_released",
                    "lock_files_removed", "old_logs_removed", "old_jobs_removed",
                    "stray_entries_removed",
                )))
                return 0
        elif args.command == "monitor":
            if args.follow:
                return _monitor_follow(args)
            result = _monitor_payload(args)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(result["text"])
                window = result.get("window")
                if window is not None and window.get("dry_run"):
                    print(
                        f"[dry-run] monitor window session={window.get('session')} "
                        f"command={window.get('command')}"
                    )
                elif window is not None and window.get("ok") is False:
                    print(f"[ERROR] {window.get('error')}")
                elif window is not None:
                    print(
                        f"monitor window session={window.get('session')} "
                        f"reused={window.get('reused')} attached={window.get('attached')}"
                    )
            return 0 if result["ok"] else 1
        elif args.command in ("resume", "watch"):
            target = dict(task_id=args.task_id, member=args.member, attempt_id=args.attempt_id)
            if args.command == "resume":
                result = resume_task(**target, dry_run=args.dry_run, stop_running=args.stop_running)
            elif (args.stream or args.once) and not args.dry_run:
                return stream_run_output(**target, once=args.once)
            else:
                result = watch_run(**target, dry_run=args.dry_run)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(result["command"])
            return 0 if result["ok"] else 1
        elif args.command == "wait":
            from . import reviews
            state = reviews.wait_job(
                args.job_id,
                poll_interval=args.poll_interval,
                include_result=not args.no_result,
            )
            ok = state.get("status") == "completed"
            result = {"ok": ok, "job_id": args.job_id, **state}
            if not args.json and not args.no_result and isinstance(state.get("result"), str):
                print(state["result"])
                return 0 if ok else 1
        elif args.command == "pack-context":
            result = pack_context(
                goal=args.goal,
                files=args.files,
                include_diff=args.include_diff,
                max_chars=args.max_chars,
                out=args.out,
            )
            if not args.json and not args.out:
                print(result["content"], end="")
                return 0
            if args.out:
                result = {k: v for k, v in result.items() if k != "content"}
        elif args.bindings:
            from .verification import run
            result = run(args.bindings, workers=args.workers)
        else:
            result = check() if args.workers is None else check(args.workers)
    except (ValueError, OSError, UnicodeError, TypeError, RuntimeError) as exc:
        hints = {
            "queue": "检查队列文件与成员可用性。",
            "init": "检查 config/team.json 权限与本机 PATH 配置。",
            "pm": "检查任务编号、角色与验收记录",
            "run": "检查任务卡、实时 PM 与可用的跨家族复核人。",
            "accept": "核对契约、作者和复核尝试、文件及绑定凭证。",
            "status": "检查 config/team.json 的格式，以及 state 下配置的数据库是否可读。",
            "check": "先运行 status --json 排查配置和状态目录，再检查当前 Python 能否启动 unittest。",
            "doctor": "先运行 status --json 排查配置，再检查 PATH 和 config/deepseek_patches/。",
            "git-preflight": "确认当前目录是有效 Git 仓库且 git 命令可执行。",
            "guide": "检查 config/guide.json 与 config/team.json 的格式和可读性。",
            "taxonomy": "检查 src/cowork/taxonomy.py 的角色与任务枚举定义。",
            "budget": "检查 state/usage/ledger.jsonl 与 config/team.json 的 budget 配置。",
            "route": "核对成员、task_kind 与能力表/账本配置。",
            "ui": "请先运行 bash tools/restart_cowork_http_mcp.sh",
            "cleanup": "核对 --stale-hours 参数以及 state 下账本与会话锁目录的权限。",
            "monitor": "先运行 status --json 或检查 state/monitor/ 权限；--limit 须为正整数、--interval 须为正数。",
            "resume": "先运行 sessions tasks --task-id <id> --json 核对任务会话与原生会话文件，再重试。",
            "watch": "请用 monitor --json 核对任务或派单编号。",
            "wait": "请核对 --job-id 是否有效且任务产物可读。",
            "pack-context": "核对 --files 路径是否在工作区内且为非软链常规文件，--max-chars 须 >= 500。",
        }
        result = {"ok": False, "reason": str(exc), "hint": hints[args.command]}
    print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2))
    if args.command == "doctor":
        _maybe_emit_doctor_update_notice(json_mode=bool(args.json))
    return 0 if result["ok"] else 1
