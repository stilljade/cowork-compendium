import sys
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import decision_pilot
from cowork import cli as cowork_cli, config as cowork_config, provider_quota, quota as cowork_quota

try:
    import delivery_eval
except ImportError:
    delivery_eval = None

_LIVE_STATES = frozenset({"available", "low_quota", "ready", "ok", "active"})
_STALE_STATUSES = frozenset({"stale", "expired", "error", "unavailable"})
_PURE_REVIEW_KINDS = frozenset({"doc_review", "second_opinion"})
_READ_ONLY_MAIN_CHANNELS = frozenset({
    "codex_ro", "deepseek", "deepseek_ro", "agy_ro", "grok_ro", "doubao_ro", "codebuddy_ro",
})


def _resolve_id(name, team):
    if not isinstance(name, str) or not name:
        return None
    try:
        resolved = cowork_config.resolve_member_id(name, team)
    except (ValueError, KeyError, TypeError):
        return None
    return resolved if isinstance(resolved, str) and resolved else None


def _pm_remaining_ratio(pm_id, team):
    cached = provider_quota.get_cached_quotas() if pm_id else None
    if not pm_id or not isinstance(cached, dict):
        return None
    resolver = getattr(cowork_config, "resolve_quota_source", None)
    source = None
    if callable(resolver):
        try:
            source = resolver(pm_id, team)
        except TypeError:
            source = resolver(pm_id)
    entry = cached.get(source) if source and source in cached else cached.get(pm_id)
    if not isinstance(entry, dict) or entry.get("stale") is True or entry.get("is_stale") is True:
        return None
    if entry.get("fresh") is False or entry.get("is_fresh") is False:
        return None
    if str(entry.get("status") or "").lower() in _STALE_STATUSES:
        return None
    return entry.get("remaining_ratio")


def _recipe_matches(group, recipe):
    if not isinstance(recipe, dict):
        return False
    effort = group.get("effective_effort") or group.get("effort") or None
    return (group.get("model") or None) == (recipe.get("model") or None) and effort == (recipe.get("effort") or None)


def _fallback(advice, reason_code, reason):
    advice.update({
        "observation_only": True,
        "fallback_to_preset": True,
        "selected": None,
        "candidates": [],
        "reason_code": reason_code,
        "reason": reason,
    })
    return advice


def live_advice(
    report,
    task_kind,
    task_profile,
    mode,
    *,
    risk = "unknown",
    verifiability = "unknown",
    candidates = None,
    reviewer = None,
):
    dm = cowork_cli.status() or {}
    team = cowork_quota.apply_member_modes(cowork_config.load_team()) or {}
    members = team.get("members") if isinstance(team.get("members"), dict) else {}
    pm_id = _resolve_id(dm.get("pm"), team)
    target_rev = _resolve_id(reviewer, team) if reviewer is not None else None

    fallback_code = None
    fallback_reason = None
    if pm_id is None:
        fallback_code = "pm_missing"
        fallback_reason = "实时 PM 缺失或无法解析，保守回退：无候选，保留原预设路由。"
    elif task_kind in _PURE_REVIEW_KINDS:
        fallback_code = "review_only_task"
        fallback_reason = "纯审任务不参与主写候选推荐，保守回退：无候选，保留原预设路由。"
    elif reviewer is not None and target_rev == pm_id:
        fallback_code = "reviewer_is_pm"
        fallback_reason = "复核人不能是实时 PM 自身，保守回退：无候选，保留原预设路由。"
    elif reviewer is not None and target_rev is None:
        fallback_code = "unknown_reviewer"
        fallback_reason = "复核人未知或无法解析，不能扩大范围，保守回退：无候选，保留原预设路由。"

    reviewers = []
    eligible = []
    recipes = {}
    if fallback_code is None:
        for item in dm.get("live_review_candidates") or []:
            if not isinstance(item, dict) or item.get("available") is False:
                continue
            if str(item.get("state") or "").lower() not in _LIVE_STATES:
                continue
            rid = _resolve_id(item.get("id"), team)
            fam = item.get("family") or (members.get(rid) or {}).get("family") if rid else None
            if rid and rid != pm_id and fam and (reviewer is None or rid == target_rev):
                reviewers.append((rid, str(fam)))

        for ch in ((dm.get("live_routing") or {}).get(task_kind) or {}).get("available") or []:
            if not isinstance(ch, str):
                continue
            if task_kind != "research" and (
                ch.endswith("_ro") or ch in _READ_ONLY_MAIN_CHANNELS
            ):
                continue
            mid = _resolve_id(ch, team)
            fam = (members.get(mid) or {}).get("family") if mid else None
            if not mid or mid in eligible or mid == pm_id or mid.endswith("_ro") or not fam:
                continue
            if any(rid != mid and rfam != fam for rid, rfam in reviewers):
                eligible.append(mid)

        if candidates is not None:
            allowed = {_resolve_id(c, team) for c in candidates if c}
            allowed.discard(None)
            eligible = [mid for mid in eligible if mid in allowed]

        recipes = {
            mid: dict(prof)
            for mid in eligible
            if isinstance(prof := (members.get(mid) or {}).get("cli", {}).get("task_profiles", {}).get(task_profile), dict)
        }
        if not eligible:
            fallback_code = "no_live_candidates"
            fallback_reason = "实时可用性、配方与跨家族过滤后无候选，保守回退：无候选，保留原预设路由。"

    filtered = dict(report or {})
    filtered["groups"] = [
        g for g in (filtered.get("groups") or [])
        if isinstance(g, dict) and g.get("member") in recipes and _recipe_matches(g, recipes.get(g.get("member")))
    ]
    eval_mod = delivery_eval or __import__("delivery_eval")
    advice = dict(
        eval_mod.recommend(
            filtered, task_kind, task_profile, mode,
            risk=risk, verifiability=verifiability, candidates=eligible,
        )
    )
    if fallback_code is not None:
        advice = _fallback(advice, fallback_code, fallback_reason or "无可用实时候选，保留原预设路由。")
    advice.update(pm=pm_id, pm_remaining_ratio=_pm_remaining_ratio(pm_id, team), available_recipes=recipes)
    return advice
