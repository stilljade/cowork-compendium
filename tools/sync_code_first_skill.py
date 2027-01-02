#!/usr/bin/env python3
"""Sync team routing metadata from config/team.json into code-first-ops SKILL.md."""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

START_MARKER = "<!-- AUTO-GENERATED:TEAM_ROUTING:START -->"
END_MARKER = "<!-- AUTO-GENERATED:TEAM_ROUTING:END -->"

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TEAM_PATH = REPO_ROOT / "config" / "team.json"
DEFAULT_SKILL_PATH = REPO_ROOT / ".agents" / "skills" / "code-first-ops" / "SKILL.md"


def _team_routing_snapshot(team: dict[str, Any]) -> dict[str, Any]:
    members = team.get("members", {})
    policies = team.get("policies", {})
    member_snap: dict[str, Any] = {}
    for member, info in sorted(members.items()):
        if not isinstance(info, dict):
            continue
        item: dict[str, Any] = {}
        for field in ("tier", "paused", "paused_reason", "quota_status", "quota_note", "quota_source"):
            if field in info:
                item[field] = info[field]
        web = info.get("web")
        if isinstance(web, dict):
            item["web"] = {
                "default_model": web.get("default_model"),
                "default_effort": web.get("default_effort"),
            }
        member_snap[member] = item
    policy_keys = (
        "pm_direct_author_by_main_cli",
        "visual_channel_scripts",
        "forbid_builtin_visual_subagent",
        "forbid_caller_timeout_sec",
        "skip_member_only_when",
        "fix_on_error",
        "frozen_paths",
    )
    policy_snap = {k: policies.get(k) for k in policy_keys if k in policies}
    return {
        "members": member_snap,
        "review_candidates": list(team.get("review_candidates", [])),
        "channel_routing": team.get("channel_routing", {}),
        "policies": policy_snap,
    }


def _team_routing_digest(team: dict[str, Any]) -> str:
    payload = json.dumps(_team_routing_snapshot(team), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def render_team_routing_block(team: dict[str, Any]) -> str:
    digest = _team_routing_digest(team)
    return "\n".join([
        START_MARKER,
        f"team.json 指纹 {digest} · 实时路由/成员/视觉/冻结区查 `manage.py guide --json`",
        END_MARKER,
    ])


def _locate_block(skill_text: str) -> tuple[int, int] | str:
    start_count = skill_text.count(START_MARKER)
    end_count = skill_text.count(END_MARKER)
    if start_count != 1 or end_count != 1:
        return (
            f"ERROR: Expected exactly 1 {START_MARKER} and 1 {END_MARKER}, "
            f"found start={start_count}, end={end_count}."
        )
    start_idx = skill_text.index(START_MARKER)
    end_idx = skill_text.index(END_MARKER)
    if start_idx >= end_idx:
        return "ERROR: TEAM_ROUTING start marker appears after end marker."
    return (start_idx, end_idx + len(END_MARKER))


def _changed_keys(base: dict[str, Any], target: dict[str, Any]) -> list[str]:
    changed: list[str] = []
    for key in ("review_candidates", "channel_routing"):
        if base.get(key) != target.get(key):
            changed.append(key)
    for section in ("members", "policies"):
        b_map = base.get(section) or {}
        t_map = target.get(section) or {}
        for subkey in sorted(set(b_map) | set(t_map)):
            if b_map.get(subkey) != t_map.get(subkey):
                changed.append(f"{section}.{subkey}")
    return changed


def check_skill_sync(skill_text: str, team: dict[str, Any]) -> tuple[bool, str]:
    """Verify that SKILL.md's TEAM_ROUTING block matches config/team.json."""
    located = _locate_block(skill_text)
    if isinstance(located, str):
        return (False, located)

    start_idx, end_idx = located
    current_block = skill_text[start_idx:end_idx]
    expected_block = render_team_routing_block(team)
    if current_block == expected_block:
        return (True, "OK: TEAM_ROUTING block is in sync with config/team.json.")

    diff = "".join(
        difflib.unified_diff(
            current_block.splitlines(keepends=True),
            expected_block.splitlines(keepends=True),
            fromfile="SKILL.md (current)",
            tofile="config/team.json (expected)",
        )
    )
    hint = ""
    try:
        base_team = load_team_config(DEFAULT_TEAM_PATH)
        if current_block == render_team_routing_block(base_team):
            keys = _changed_keys(_team_routing_snapshot(base_team), _team_routing_snapshot(team))
            if keys:
                hint = "\nchanged_keys: " + ", ".join(keys)
    except Exception:
        pass
    return (False, diff + hint)


def sync_skill_text(skill_text: str, team: dict[str, Any]) -> str:
    """Return skill_text with the TEAM_ROUTING block replaced by rendered output."""
    located = _locate_block(skill_text)
    if isinstance(located, str):
        raise ValueError(located)
    start_idx, end_idx = located
    expected_block = render_team_routing_block(team)
    return skill_text[:start_idx] + expected_block + skill_text[end_idx:]


def check_all_skills_sync(
    repo_root: Path = REPO_ROOT,
    team: dict[str, Any] | None = None,
) -> tuple[bool, list[str]]:
    errors: list[str] = []
    team_path = repo_root / "config" / "team.json"
    skill_path = repo_root / ".agents" / "skills" / "code-first-ops" / "SKILL.md"
    guide_path = repo_root / "config" / "guide.json"
    resolved_team = team if team is not None else load_team_config(team_path)
    if not skill_path.is_file():
        errors.append(f"缺少技能文件: {skill_path}")
    else:
        ok, detail = check_skill_sync(skill_path.read_text(encoding="utf-8"), resolved_team)
        if not ok:
            errors.append(f"SKILL.md 与 config/team.json 漂移:\n{detail}")
    if guide_path.is_file():
        guide_text = guide_path.read_text(encoding="utf-8")
        if "无缺陷仅回 `APPROVE`" in guide_text or "无缺陷仅回 APPROVE" in guide_text:
            errors.append("config/guide.json 含冲突的裸「无缺陷仅回 `APPROVE`」，应与 VERDICT: APPROVE 同源")
    return (not errors, errors)


def load_team_config(path: Path = DEFAULT_TEAM_PATH) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    if "routing_policy" in data:
        sys.path.insert(0, str(REPO_ROOT / "src"))
        from cowork.config import load_team

        return load_team(path)
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync or check TEAM_ROUTING block in code-first-ops SKILL.md against config/team.json."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Read-only check; exit 0 if in sync, print diff and exit 1 if drifted.",
    )
    parser.add_argument(
        "--team",
        type=Path,
        default=DEFAULT_TEAM_PATH,
        help="Path to config/team.json",
    )
    parser.add_argument(
        "--skill",
        type=Path,
        default=DEFAULT_SKILL_PATH,
        help="Path to .agents/skills/code-first-ops/SKILL.md",
    )
    args = parser.parse_args(argv)

    team = load_team_config(args.team)
    skill_text = args.skill.read_text(encoding="utf-8")

    updated_text = sync_skill_text(skill_text, team)
    if len((REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")) + len(updated_text) > 850:
        raise ValueError("AGENTS.md + SKILL.md 必须 <= 850 字符")
    if args.check:
        ok, detail = check_skill_sync(skill_text, team)
        print(detail)
        return 0 if ok else 1

    if updated_text != skill_text:
        args.skill.write_text(updated_text, encoding="utf-8")
        print(f"UPDATED: {args.skill}")
    else:
        print(f"UNCHANGED: {args.skill} is already in sync.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
