from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from . import budget, cli as cowork_cli, config, contract, dispatch, gate, quota, reviews, routing_engine, sessions
from .adapters import base
from .config import resolve_member_id

MODES = ("auto", "economy", "quality")
RISKS = ("low", "high", "unknown")
VERIFIABILITIES = ("strong", "weak", "unknown")
AUTO_EXCLUDED_KINDS = frozenset({
    "deterministic", "image", "video", "doc_review", "second_opinion",
})
COUNCIL_REASONS = frozenset({
    "crisis", "high_risk_decision", "high_risk_or_critical_profile", "second_opinion", "explicit",
})
COUNCIL_PROFILES = ("decision", "architecture", "core_review", "breakthrough")
ROUTE_HEADING = "## 自动路由"
ROUTE_VERSION = 1
ROUTE_FIELDS = (
    "version", "channel", "author", "member", "reviewer", "pm",
    "task_kind", "task_profile", "mode", "requested_mode", "risk",
    "verifiability", "model", "effort", "member_mode", "fallback_to_preset",
    "reason_code", "reason", "cwd",
)
_CLAUDE_ALLOWED_TOOLS = (
    "Read", "Write", "Edit", "Glob", "Grep", "Bash(python3:*)", "Bash(pytest:*)",
)
_ROLE_LINE = re.compile(r"^PM\s+([\w-]+)\s*·\s*主写\s+([\w-]+)\s*·\s*复核\s+([\w-]+)$")
_TASK_ID = re.compile(r"[\w-][\w.-]{0,159}")


def resolve_mode(mode: str, risk: str, verifiability: str, task_kind: str, task_profile: str) -> str:
    if mode not in MODES:
        raise ValueError(f"无效 mode: {mode!r}（必须为 auto/economy/quality）")
    if risk not in RISKS:
        raise ValueError(f"无效 risk: {risk!r}")
    if verifiability not in VERIFIABILITIES:
        raise ValueError(f"无效 verifiability: {verifiability!r}")
    critical = (
        task_profile in quota.REVIEW_AND_CRITICAL_PROFILES
        or task_kind in ("planning", "doc_review", "second_opinion")
        or task_profile in (
            "technical_plan", "architecture", "cross_module", "requirements",
        )
    )
    if critical or risk == "high":
        return "quality"
    return quota.get_execution_mode() if mode == "auto" else mode


def council_spec(task_kind, task_profile, risk, *, crisis=False, min_seats=None):
    if min_seats is not None and (type(min_seats) is not int or min_seats < 2):
        raise ValueError("--min-council-seats 必须为至少 2 的整数")
    if crisis:
        reason = "crisis"
    elif risk == "high" and task_profile == "decision":
        reason = "high_risk_decision"
    elif risk == "high" or task_profile in COUNCIL_PROFILES:
        reason = "high_risk_or_critical_profile"
    elif task_kind == "second_opinion":
        reason = "second_opinion"
    elif min_seats is not None:
        return dict(required=True, min_seats=min_seats, reason="explicit")
    else:
        return None
    seats = 3 if reason in ("crisis", "high_risk_decision") else 2
    if min_seats is not None:
        seats = max(seats, min_seats)
    return dict(required=True, min_seats=seats, reason=reason)


def decide(task_kind, task_profile, risk, verifiability, *, isolated=False, delegate=False, crisis=False):
    team = config.load_team()
    identity = sessions.get_active_main()
    entry = identity[0] if identity else ""
    pm = config.resolve_active_pm(team, main_cli=entry)
    if task_kind not in gate.get_kinds() or task_profile not in team["task_profile_labels"]:
        raise ValueError("未知任务类型或档位")
    mode = resolve_mode("auto", risk, verifiability, task_kind, task_profile)
    if crisis:
        mode = "quality"
    direct = team["policies"].get("pm_direct_author_by_main_cli", {}).get(entry) == pm
    local = (not crisis and isolated and risk == "low" and verifiability == "strong"
             and task_kind in ("code", "script", "writing", "research")
             and task_profile in ("simple_fix", "script", "extract", "copy", "classify", "organize", "document", "development"))
    if (task_kind == "deterministic") != (task_profile == "local"):
        raise ValueError("local 仅限 deterministic")
    if task_kind == "deterministic":
        execution = "team" if crisis else "local_script"
    elif delegate or task_kind in AUTO_EXCLUDED_KINDS:
        execution = "team"
    elif direct:
        if not quota.member_availability(team)[pm]["available"]:
            raise ValueError("当前 PM 不可用，无法登记本会话主写")
        execution = "pm_author"
    elif entry == pm == "antigravity" and local and quota.member_availability(team)[pm]["available"]:
        execution = "solo"
    else:
        execution = "team"
    council = council_spec(task_kind, task_profile, risk, crisis=crisis)
    council_reason = None if council is None else council["reason"]
    min_council_seats = 0 if council is None else council["min_seats"]
    recommended = []
    if council_reason:
        availability = quota.member_availability(team)
        families = set()
        for member in team.get("review_candidates", []):
            if member == pm or not availability.get(member, {}).get("available"):
                continue
            family = team["members"][member]["family"]
            if family in families:
                continue
            families.add(family)
            recommended.append(member)
            if len(recommended) == min_council_seats:
                break
    return dict(entry=entry, pm=pm, execution=execution, mode=mode,
                author=pm if execution in ("solo", "pm_author") else None,
                requires_review=execution == "team" or (execution == "pm_author" and not local),
                requires_council=council_reason is not None, min_council_seats=min_council_seats,
                council_reason=council_reason, recommended_council_members=recommended)


def _normalize_cwd(cwd: str | Path | None, root: Path) -> str:
    target = Path(root) if cwd is None else Path(cwd).expanduser()
    if not str(cwd if cwd is not None else root).strip():
        raise ValueError("cwd 必须是非空目录路径")
    try:
        resolved = target.resolve()
        is_dir = resolved.is_dir()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"无法访问工作目录 {target!r}: {exc}") from exc
    if not is_dir:
        raise ValueError(f"工作目录不存在或不是目录: {target!r}")
    return str(resolved)


def _eligible_candidates(status, team_raw, team_applied, task_kind, task_profile, reviewer, pm):
    routing = (team_raw.get("channel_routing") or {}).get(task_kind)
    if not isinstance(routing, list):
        return []
    available_raw = ((status.get("live_routing") or {}).get(task_kind) or {}).get("available")
    available = set(available_raw) if isinstance(available_raw, list) else set()
    available.update(((status.get("live_routing") or {}).get(task_kind) or {}).get("low_quota", []))
    members = team_applied.get("members") if isinstance(team_applied.get("members"), dict) else {}
    result = []
    seen = set()
    for channel in routing:
        if not isinstance(channel, str) or channel not in available:
            continue
        if task_kind in ("code", "script") and sessions.worker_access(channel) == "read-only":
            continue
        try:
            member = resolve_member_id(channel, team_applied)
        except (ValueError, KeyError, TypeError):
            continue
        if not isinstance(member, str) or not member or member in seen or member == pm:
            continue
        if channel in dispatch.DEEPSEEK_CHANNELS:
            try:
                mode = dispatch._deepseek_channel_permission_mode(channel, team_raw)
                if mode == "workspace-write":
                    if task_kind not in dispatch._deepseek_write_task_kinds(team_raw):
                        continue
                elif task_kind in ("code", "script"):
                    continue
            except (ValueError, KeyError, TypeError):
                continue
        cli_cfg = (members.get(member) or {}).get("cli")
        if not isinstance(cli_cfg, dict):
            continue
        profiles = cli_cfg.get("task_profiles")
        recipe = profiles.get(task_profile) if isinstance(profiles, dict) else None
        if not isinstance(recipe, dict):
            continue
        if reviewer:
            try:
                gate.check_role(member, reviewer, team=team_applied)
            except (ValueError, KeyError, TypeError):
                continue
        seen.add(member)
        model, effort, _, _ = base.preset_route(
            cli_cfg, task_kind, member, members[member].get("_active_member_mode"), profile=task_profile,
        )
        result.append((channel, member, dict(recipe, model=model, effort=effort)))
    return result


def select_route(
    task_kind: str,
    task_profile: str,
    mode: str = "auto",
    risk: str = "unknown",
    verifiability: str = "unknown",
    reviewer: str | None = None,
    root: str | Path | None = None,
    cwd: str | Path | None = None,
    delegate: bool = False,
    *,
    author=None,
    excluded=None,
    failed_member=None,
    explain=False,
) -> dict[str, Any]:
    if not isinstance(task_kind, str) or task_kind not in gate.get_kinds():
        raise ValueError(f"未知 task_kind: {task_kind!r}")
    if task_kind in AUTO_EXCLUDED_KINDS and not (explain and task_kind in ("doc_review", "second_opinion")):
        raise ValueError(f"自动路由不支持任务类型: {task_kind!r}")
    if not isinstance(task_profile, str) or not task_profile.strip():
        raise ValueError("自动路由需要 --task-profile")
    profile = task_profile.strip()
    if profile == "local":
        raise ValueError("固定工作请使用本地脚本 local_script，不派模型")
    if reviewer is not None and (not isinstance(reviewer, str) or not reviewer.strip()):
        raise ValueError("自动路由需要指定复核人")
    resolved_mode = resolve_mode(mode, risk, verifiability, task_kind, profile)
    root_path = Path(root).expanduser().resolve() if root is not None else Path(config.ROOT)
    cwd_path = _normalize_cwd(cwd, root_path)
    team_raw = config.load_team()
    team_applied = quota.apply_member_modes(team_raw)
    labels = team_raw.get("task_profile_labels")
    if isinstance(labels, dict) and labels and profile not in labels:
        raise ValueError(f"未知 task_profile: {profile!r}")
    status = cowork_cli.status() or {}
    pm = status.get("pm")
    if not isinstance(pm, str) or not pm:
        raise ValueError("实时 PM 缺失或无法解析，无可用候选")
    reviewer_id = None
    if reviewer not in (None, "auto"):
        try:
            reviewer_id = resolve_member_id(reviewer, team_raw)
        except ValueError:
            raise ValueError(f"复核人未知或无法解析: {reviewer!r}") from None
        if reviewer_id == pm:
            raise ValueError("复核人不能是实时 PM 自身")
        state = status["members"].get(reviewer_id, {})
        if not state.get("available") and not explain:
            raise ValueError(f"复核人 {reviewer_id} 当前不可用（{state.get('state')}）")
    entry = config.resolve_main_cli(None, None)
    direct = not delegate and author in (None, pm) and team_raw["policies"].get("pm_direct_author_by_main_cli", {}).get(entry) == pm
    if direct:
        author = pm
        if reviewer_id:
            gate.check_role(pm, reviewer_id, team=team_applied)
    elif author == pm:
        raise ValueError("PM 不得自调")
    candidates = {m: (ch, recipe) for ch, m, recipe in _eligible_candidates(
        status, team_raw, team_applied, task_kind, profile, None, pm)}
    if direct:
        candidates[pm] = ("current_session", dict(model="current_session", effort=None))
    now = datetime.now().astimezone()
    scores = routing_engine.rank_pairs(
        team_applied, budget.ledger_snapshot(read_only=True), task_kind, profile, resolved_mode,
        now=now, windows=quota._read_cached_quota_windows(now=now), states=status["members"],
        pm=pm, reviewer=reviewer_id, author=author, channels=candidates, excluded=excluded, failed_member=failed_member,
        protected=risk == "high" or excluded is not None or task_kind in ("doc_review", "second_opinion"))
    for name, item in scores["reviewers"].items():
        item["channel"] = team_applied["members"][name]["capabilities"]["review_channel"]
    for name, item in scores["authors"].items():
        ch, recipe = candidates[name]
        item.update(channel=ch, model=recipe["model"], effort=recipe["effort"])
    best = scores["recommended"]
    if not best:
        message = "无可用候选：实时可用、能力底线、跨家族或配方过滤后为空"
        if explain:
            return dict(ok=False, reason=message, score_breakdown=scores)
        raise ValueError(message)
    member, reviewer_id = best["author"], best["reviewer"]
    gate.check_role(member, reviewer_id, team=team_applied)
    channel, recipe = candidates[member]
    if direct:
        return dict(version=ROUTE_VERSION, channel=channel, author=pm, member=pm,
                    reviewer=reviewer_id, pm=pm, task_kind=task_kind, task_profile=profile,
                    mode=resolved_mode, requested_mode=mode, risk=risk, verifiability=verifiability,
                    model="current_session", effort=None, member_mode=None, fallback_to_preset=False,
                    reason_code="pm_author", reason="当前主会话兼任主写，不启动第二个 CLI", cwd=cwd_path,
                    score_breakdown=scores)
    member_cfg = (team_applied.get("members") or {}).get(member) or {}
    return {
        "version": ROUTE_VERSION,
        "channel": channel,
        "author": member,
        "member": member,
        "reviewer": reviewer_id,
        "pm": pm,
        "task_kind": task_kind,
        "task_profile": profile,
        "mode": resolved_mode,
        "requested_mode": mode,
        "risk": risk,
        "verifiability": verifiability,
        "model": recipe.get("model"),
        "effort": recipe.get("effort"),
        "member_mode": member_cfg.get("_active_member_mode") or None,
        "fallback_to_preset": False,
        "reason_code": "roi_dynamic",
        "score_breakdown": scores,
        "reason": f"联合得分 {best['score']:.2f}，选择 {channel} 与 {reviewer_id}",
        "cwd": cwd_path,
    }


def render_route(route: dict[str, Any]) -> str:
    lines = [ROUTE_HEADING]
    for key in sorted(route):
        if key not in ROUTE_FIELDS and key not in ("scope_task_count", "score_breakdown"):
            continue
        lines.append(f"- {key}: {json.dumps(route.get(key), ensure_ascii=False)}")
    return "\n".join(lines)


def parse_route(text: str) -> dict[str, Any] | None:
    if not isinstance(text, str):
        return None
    lines = text.splitlines()
    start = next((idx for idx, line in enumerate(lines) if line.strip() == ROUTE_HEADING), None)
    if start is None:
        return None
    route: dict[str, Any] = {}
    for line in lines[start + 1:]:
        stripped = line.strip()
        if stripped.startswith("## "):
            break
        if not stripped.startswith("- ") or ": " not in stripped:
            continue
        key, raw = stripped[2:].split(": ", 1)
        try:
            route[key.strip()] = json.loads(raw)
        except json.JSONDecodeError:
            route[key.strip()] = raw.strip()
    return route


def parse_brief_header(text: str) -> tuple[str, dict[str, str]]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 3:
        raise ValueError("任务卡格式无效")
    match = _ROLE_LINE.match(lines[2])
    if match is None:
        raise ValueError("任务卡缺少 PM/主写/复核 记录")
    return lines[1], {
        "pm": match.group(1),
        "author": match.group(2),
        "reviewer": match.group(3),
    }


def _validate_route_record(route: dict[str, Any]) -> None:
    if not isinstance(route, dict) or route.get("version") != ROUTE_VERSION:
        raise ValueError("自动路由记录版本无效")
    for key in ROUTE_FIELDS:
        if key not in route:
            raise ValueError(f"自动路由记录缺少字段: {key}")
    for key in ("channel", "author", "reviewer", "pm", "task_kind", "task_profile",
                "mode", "risk", "verifiability", "cwd"):
        if not isinstance(route.get(key), str) or not route[key].strip():
            raise ValueError(f"自动路由记录字段无效: {key}")
    if route["author"] != route.get("member"):
        raise ValueError("自动路由记录作者不一致")
    if route["mode"] not in ("economy", "quality"):
        raise ValueError("自动路由记录 mode 无效")
    if route["risk"] not in RISKS or route["verifiability"] not in VERIFIABILITIES:
        raise ValueError("自动路由记录风险或可验证性无效")
    if not isinstance(route.get("model"), str) or not route["model"].strip():
        raise ValueError("自动路由记录缺少模型")
    if route.get("effort") is not None and not isinstance(route.get("effort"), str):
        raise ValueError("自动路由记录档位无效")
    if not isinstance(route.get("fallback_to_preset"), bool):
        raise ValueError("自动路由记录回退标记无效")


def rework_plan(task_id, snapshot, route, *, force_circuit=False):
    status = cowork_cli.status()
    now = datetime.now().astimezone()
    return routing_engine.plan_rework(
        task_id, snapshot, quota.apply_member_modes(config.load_team()), now=now, route=route,
        pm=status["pm"], states=status["members"], windows=quota._read_cached_quota_windows(now=now),
        force_circuit=force_circuit)


def _check_author_history(task_id, card, route, snapshot):
    rows = [row for row in snapshot.get("attempts", ()) if row.get("task_id") == task_id and not row.get("cached")]
    work = [row for row in rows if budget.infer_attempt_role(row) == "author"]
    history = (card or {}).get("handoff_history", [])
    pending = iter(history)
    transition = next(pending, None)
    expected = transition["from_roles"]["author"] if transition else route["author"]
    since = []
    for row in work:
        member = row.get("member")
        if member != expected:
            raise ValueError(f"任务已有主写 {member}，返修不得换人，请先 pm handoff")
        since.append(row)
        if not transition or row["attempt_id"] != transition["source_attempt_id"]:
            continue
        decisions = [e for e in snapshot.get("acceptances", ()) if e.get("task_id") == task_id
                     and e.get("source_attempt_id") == transition["source_attempt_id"]]
        if (len(decisions) != 1 or decisions[0].get("member") != member or decisions[0].get("outcome") != "failed"
                or routing_engine.rework_type(decisions[0]) != transition["rework_type"]):
            raise ValueError("交接记录与账本失败记录不符")
        scope = dict(attempts=since, acceptances=snapshot.get("acceptances", []))
        team = config.load_team()
        plan = routing_engine.plan_rework(task_id, scope, team, route=route,
                                          force_circuit=transition["rework_type"] == "reasoning")
        target = transition["to_roles"]
        if (not plan or plan["strategy"] != transition["strategy"]
                or plan["rework_type"] != transition["rework_type"]
                or target["author"] in plan["excluded"] or target["reviewer"] == member):
            raise ValueError("交接记录与账本失败记录不符")
        routing_engine.require_capability(team, target["reviewer"], route.get("task_kind"),
                                           route.get("task_profile"), reviewer=True)
        expected = target["author"]
        since = []
        transition = next(pending, None)
    if transition or expected != route["author"]:
        raise ValueError("交接记录缺少对应作者尝试")
    return since


def prepare_launch(
    task_id: str,
    prompt: str,
    *,
    cwd: str | Path | None = None,
    task_kind: str | None = None,
    reviewer: str | None = None,
    dry_run: bool = False,
    allow_health_override: bool = False,
    root: str | Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    if type(allow_health_override) is not bool:
        raise ValueError("allow_health_override 必须为布尔值")
    if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
        raise ValueError("任务编号只能包含文字、数字、点、下划线和连字符")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt 必须是非空字符串")
    root_path = Path(root).expanduser().resolve() if root is not None else Path(config.ROOT)
    tasks_dir = root_path / "tasks"
    folder = tasks_dir / task_id
    if tasks_dir.is_symlink() or folder.is_symlink() or not folder.is_dir():
        raise ValueError("任务卡不存在或路径为软链")
    brief = folder / "brief.md"
    if brief.is_symlink() or not brief.is_file():
        raise ValueError("缺少有效的 brief.md")
    card = contract.read(folder)
    if card:
        brief_kind, roles, route = card["task_kind"], card["roles"], card["route"]
    else:
        text = brief.read_text(encoding="utf-8")
        brief_kind, roles = parse_brief_header(text)
        route = parse_route(text)
    if route is None:
        raise ValueError("任务卡缺少自动路由记录")
    _validate_route_record(route)
    if brief_kind != route["task_kind"]:
        raise ValueError("任务卡任务类型与自动路由记录不一致")
    for key in ("pm", "author", "reviewer"):
        if roles[key] != route[key]:
            raise ValueError(f"任务卡{key}与自动路由记录不一致")
    if task_kind is not None:
        if not isinstance(task_kind, str) or task_kind not in gate.get_kinds():
            raise ValueError(f"未知 task_kind: {task_kind!r}")
        if task_kind != route["task_kind"]:
            raise ValueError("用户指定任务类型与任务卡不一致")
    kind = route["task_kind"]
    if kind in AUTO_EXCLUDED_KINDS:
        raise ValueError(f"自动路由不支持任务类型: {kind!r}")
    team_raw = config.load_team()
    team_applied = quota.apply_member_modes(team_raw)
    try:
        reviewer_id = resolve_member_id(route["reviewer"], team_raw)
    except (ValueError, KeyError, TypeError):
        raise ValueError(f"复核人未知或无法解析: {route['reviewer']!r}") from None
    if reviewer_id != route["reviewer"]:
        raise ValueError("自动路由记录复核人无效")
    if reviewer is not None and reviewer != "auto":
        if not isinstance(reviewer, str) or not reviewer.strip():
            raise ValueError("reviewer 必须是非空成员")
        try:
            requested_reviewer = resolve_member_id(reviewer, team_raw)
        except (ValueError, KeyError, TypeError):
            raise ValueError(f"复核人未知或无法解析: {reviewer!r}") from None
        if requested_reviewer != reviewer_id:
            raise ValueError("用户指定复核人与任务卡不一致")
    recorded_cwd = _normalize_cwd(route["cwd"], root_path)
    requested_cwd = _normalize_cwd(cwd, root_path) if cwd is not None else recorded_cwd
    if requested_cwd != recorded_cwd:
        raise ValueError("cwd 与任务卡自动路由记录不一致")
    status = cowork_cli.status() or {}
    current_pm = status.get("pm")
    if not isinstance(current_pm, str) or not current_pm:
        raise ValueError("当前未声明活动 PM，拒绝派单")
    if current_pm != route["pm"]:
        raise ValueError(f"PM 身份已变化（建卡 {route['pm']} -> 当前 {current_pm}），任务卡已过时")
    profile = route["task_profile"]
    if profile not in team_raw["routing_policy"]["profile_min_tier"]:
        raise ValueError("任务卡档位无效")
    if (status["members"][reviewer_id].get("health_circuit") or {}).get("state") == "open":
        raise ValueError("复核人健康熔断")
    routing_engine.require_capability(team_applied, reviewer_id, kind, profile, reviewer=True)
    if route["channel"] != "current_session":
        routing_engine.require_capability(team_applied, route["author"], kind, profile)
    snapshot = budget.ledger_snapshot(task_id=task_id, read_only=True)
    work_rows = _check_author_history(task_id, card, route, snapshot)
    if work_rows:
        plan = routing_engine.plan_rework(task_id, snapshot, team_applied, route=route, pm=current_pm,
                                          states=status["members"])
        if plan and plan["strategy"] in ("reroute_same_tier", "handoff_cross_family"):
            advice = plan.get("suggested_author") or "暂无可用成员"
            raise dispatch.ReworkCircuitOpen(
                f"rework_circuit_open: {task_id}/{route['author']} 请 PM 执行 pm handoff，建议接替 {advice}")
    if route["channel"] == "current_session":
        identity = sessions.get_active_main()
        if (not identity or route["author"] != current_pm
                or team_raw["policies"].get("pm_direct_author_by_main_cli", {}).get(identity[0]) != current_pm
                or route["task_profile"] not in team_raw["task_profile_labels"]
                or route["task_profile"] == "local" or route["model"] != "current_session"
                or route["effort"] is not None or route["reason_code"] != "pm_author"):
            raise ValueError("当前主会话不允许兼任主写")
        gate.check_role(current_pm, reviewer_id, team=team_applied)
        if not all(status["members"][m]["available"] for m in (current_pm, reviewer_id)):
            raise ValueError("主写或复核人不可用")
        dispatch._check_health(current_pm, allow_health_override)
        if not dry_run and card and card.get("counterexamples"):
            attempts = budget.ledger_snapshot(task_id=task_id, read_only=True)["attempts"]
            if not any(not row.get("cached") and budget.infer_attempt_role(row) == "author" for row in attempts):
                contract.require_counterexamples(folder, "pre_write")
        return route, {}, dict(author=current_pm, reviewer=reviewer_id, model="current_session",
                               effort=None, cwd=requested_cwd, session_id=identity[1])
    if route["author"] == current_pm:
        raise ValueError("PM 不得自调")
    if reviewer_id == current_pm:
        raise ValueError("复核人不能是 PM 自身")
    try:
        author = resolve_member_id(route["author"], team_applied)
    except (ValueError, KeyError, TypeError):
        raise ValueError(f"主写成员未知: {route['author']!r}") from None
    if author != route["author"] or author == current_pm:
        raise ValueError("主写成员身份或 PM 归属已变化")
    channel = route["channel"]
    readonly_channel = sessions.worker_access(channel) == "read-only"
    if readonly_channel and kind in ("code", "script"):
        raise ValueError("代码任务禁止只读渠道作为主写")
    try:
        channel_member = resolve_member_id(channel, team_applied)
    except (ValueError, KeyError, TypeError):
        raise ValueError(f"渠道未知: {channel!r}") from None
    if channel_member != author:
        raise ValueError("渠道与任务卡主写成员不一致")
    routing = (team_raw.get("channel_routing") or {}).get(kind)
    if not isinstance(routing, list) or channel not in routing:
        raise ValueError("渠道已不在该任务类型的路由配置中")
    if channel in dispatch.DEEPSEEK_CHANNELS:
        channel_mode = dispatch._deepseek_channel_permission_mode(channel, team_raw)
        if channel_mode == "workspace-write":
            if kind not in dispatch._deepseek_write_task_kinds(team_raw):
                raise ValueError(f"DeepSeek 写渠道不允许任务类型 {kind!r}")
        elif kind in ("code", "script"):
            raise ValueError("代码任务禁止 DeepSeek 只读渠道作为主写")
    member_cfg = (team_applied.get("members") or {}).get(author)
    cli_cfg = member_cfg.get("cli") if isinstance(member_cfg, dict) else None
    profiles = cli_cfg.get("task_profiles") if isinstance(cli_cfg, dict) else None
    recipe = profiles.get(route["task_profile"]) if isinstance(profiles, dict) else None
    if not isinstance(recipe, dict):
        raise ValueError("成员已无该任务配方，任务卡已过时")
    model, effort, _, _ = base.preset_route(
        cli_cfg, kind, author, member_cfg.get("_active_member_mode"), profile=route["task_profile"],
    )
    if model != route["model"] or effort != route["effort"]:
        raise ValueError(
            f"成员档位已变化（建卡 {route['model']}/{route['effort']} -> "
            f"当前 {model}/{effort}），拒绝派单"
        )
    if (member_cfg.get("_active_member_mode") or None) != (route.get("member_mode") or None):
        raise ValueError(
            f"成员档位已变化（模式 {route.get('member_mode')} -> "
            f"{member_cfg.get('_active_member_mode')}），拒绝派单"
        )
    live = (status.get("live_routing") or {}).get(kind) or {}
    available_channels = live.get("available") if isinstance(live, dict) else []
    author_state = (status.get("members") or {}).get(author) or {}
    if channel not in (available_channels or []) and channel not in live.get("low_quota", []):
        state = author_state.get("state") if isinstance(author_state, dict) else "unknown"
        reason = author_state.get("reason") if isinstance(author_state, dict) else None
        raise ValueError(f"渠道 {channel} 当前不可用（{state}）" + (f"：{reason}" if reason else ""))
    if (
        not isinstance(author_state, dict)
        or not author_state.get("available")
        or author_state.get("state") not in ("available", "low_quota")
    ):
        raise ValueError(f"主写成员 {author} 当前不可用或已禁用")
    reviewer_state = (status.get("members") or {}).get(reviewer_id) or {}
    if (
        not isinstance(reviewer_state, dict)
        or not reviewer_state.get("available")
        or reviewer_state.get("state") not in ("available", "low_quota")
    ):
        raise ValueError(f"复核人 {reviewer_id} 当前不可用或已禁用")
    gate.check_role(author, reviewer_id, team=team_applied)
    if any(row.get("outcome") == "running" and not row.get("cached") for row in snapshot["attempts"]):
        raise ValueError("任务存在运行中尝试，禁止重复派单或换人")
    allowed_tools = list(_CLAUDE_ALLOWED_TOOLS) if author == "claude" else None
    _team, _specs, _command, meta = dispatch.validate_cli_dispatch(
        channel, prompt, task_kind=kind, task_profile=route["task_profile"],
        reviewer=reviewer_id, task_id=task_id, terminal=False,
        allowed_tools=allowed_tools, allow_health_override=allow_health_override,
    )
    if not work_rows:
        actual_model = meta.get("model_id") or meta.get("model")
        actual_effort = meta.get("effective_effort")
        if actual_model != route["model"] or actual_effort != route["effort"]:
            raise ValueError(
                f"派单实际档位 {actual_model}/{actual_effort} 与建卡记录 "
                f"{route['model']}/{route['effort']} 不一致"
            )
        if not dry_run and card and card.get("counterexamples"):
            contract.require_counterexamples(folder, "pre_write")
    request: dict[str, Any] = {
        "member": channel,
        "role": "author",
        "prompt": prompt,
        "cwd": requested_cwd,
        "task_kind": kind,
        "task_profile": route["task_profile"],
        "reviewer": reviewer_id,
        "task_id": task_id,
    }
    if allowed_tools is not None:
        request["allowed_tools"] = allowed_tools
    if allow_health_override:
        request["allow_health_override"] = True
    return route, request, {
        "author": author,
        "reviewer": reviewer_id,
        "model": meta.get("model_id") or meta.get("model"),
        "effort": meta.get("effective_effort"),
        "cwd": requested_cwd,
    }


def launch_task(
    task_id: str,
    prompt: str,
    *,
    cwd: str | Path | None = None,
    task_kind: str | None = None,
    reviewer: str | None = None,
    dry_run: bool = False,
    allow_health_override: bool = False,
    root: str | Path | None = None,
) -> dict[str, Any]:
    route, request, resolved = prepare_launch(
        task_id, prompt, cwd=cwd, task_kind=task_kind, reviewer=reviewer, root=root, dry_run=dry_run,
        allow_health_override=allow_health_override,
    )
    base = {
        "ok": True,
        "task_id": task_id,
        "channel": route["channel"],
        "author": resolved["author"],
        "reviewer": resolved["reviewer"],
        "task_kind": route["task_kind"],
        "task_profile": route["task_profile"],
        "model": resolved["model"],
        "effort": resolved["effort"],
        "cwd": resolved["cwd"],
        "reason_code": route.get("reason_code"),
        "reason": route.get("reason"),
    }
    if route["channel"] == "current_session":
        result = dict(base, dry_run=dry_run, dispatched=False, execution="pm_author")
        if not dry_run:
            result["attempt_id"] = budget.begin_dispatch(
                member=route["author"], worker="current_session", task_id=task_id,
                task_kind=route["task_kind"], task_profile=route["task_profile"], role="author", access="workspace-write",
                prompt_chars=len(prompt), source="pm.current_session", session_id=resolved["session_id"])
        return result
    if dry_run:
        return {**base, "dry_run": True, "dispatched": False, "request": request}
    job = reviews.start_job("cli", **request)
    if not isinstance(job, dict) or job.get("error"):
        message = job.get("error") if isinstance(job, dict) else "启动后台任务失败"
        raise ValueError(str(message))
    return {
        **base,
        "dry_run": False,
        "dispatched": True,
        "job_id": job.get("job_id"),
        "job": job,
    }
