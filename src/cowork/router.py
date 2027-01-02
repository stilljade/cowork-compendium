"""Read-only route diagnostics and task-level cost and acceptance reports."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import budget, quota
from .adapters import base
from .config import load_team, resolve_member_id
from .taxonomy import (
    EFFORT_ORDER,
    effort_rank,
    get_model_capability,
)


def _member_config(team: dict[str, Any], member: str) -> tuple[str, dict[str, Any]]:
    try:
        canonical = resolve_member_id(member, team)
    except ValueError:
        raise ValueError(f"未知成员: {member!r}") from None
    cli = ((team.get("members") or {}).get(canonical) or {}).get("cli")
    if not isinstance(cli, dict):
        raise ValueError(f"成员 {member!r} 没有 CLI 路由配置")
    return canonical, cli


def effort_ladder(team: dict[str, Any], member: str, task_kind: str, model: str | None = None) -> list[str]:
    canonical, cli = _member_config(team, member)
    if model:
        return base.effort_levels(cli, get_model_capability(model), False)
    return base.preset_route(cli, task_kind, canonical, team["members"][canonical].get("_active_member_mode"))[3]


def quality_matrix(
    team: dict[str, Any] | None = None,
    *,
    member: str | None = None,
    task_kind: str | None = None,
    day: str | None = None,
) -> list[dict[str, Any]]:
    data = quota.apply_member_modes(load_team()) if team is None else team
    target_member = None
    if member is not None:
        try:
            target_member = resolve_member_id(member, data)
        except ValueError:
            target_member = member
    snapshot = budget.ledger_snapshot()
    scoped = _scope_snapshot(snapshot, day)
    return _quality_rows(
        scoped, target_member, task_kind,
        decisions=_decisions(scoped, _attempt_index(snapshot)),
    )


def _quality_rows(snapshot, target_member=None, task_kind=None, *, by_effort=True, decisions=None):
    from .routing_engine import is_env
    def group(row):
        effort = (row.get("effective_effort") or "") if by_effort else ""
        return row.get("member"), row.get("task_kind"), effort

    rows: dict[tuple[Any, Any, str], dict[str, Any]] = {}

    def ensure(key: tuple[Any, Any, str]) -> dict[str, Any]:
        if key not in rows:
            rows[key] = {
                "member": key[0],
                "task_kind": key[1],
                "effective_effort": key[2] or None,
                "attempts": 0,
                "ok": 0,
                "error": 0,
                "timeout": 0,
                "acceptance_passed": 0,
                "acceptance_failed": 0,
            }
        return rows[key]

    for attempt in snapshot["attempts"]:
        if attempt.get("cached") or budget.is_placeholder_attempt(attempt):
            continue
        row = ensure(group(attempt))
        row["attempts"] += 1
        outcome = attempt.get("outcome") or "unknown"
        if outcome == "ok":
            row["ok"] += 1
        elif outcome == "timeout":
            row["timeout"] += 1
        elif outcome in ("error", "failed", "spawn_error"):
            row["error"] += 1

    if decisions is None:
        decisions = _decisions(snapshot)
    for source, acceptance in decisions:
        if acceptance["outcome"] == "failed" and is_env(acceptance):
            continue
        row = ensure(group(source))
        if acceptance.get("outcome") == "passed":
            row["acceptance_passed"] += 1
        elif acceptance.get("outcome") == "failed":
            row["acceptance_failed"] += 1

    result = []
    for row in rows.values():
        total = row["acceptance_passed"] + row["acceptance_failed"]
        row["acceptance_rate"] = round(row["acceptance_passed"] / total, 4) if total else None
        if target_member is not None and row["member"] != target_member:
            continue
        if task_kind is not None and row["task_kind"] != task_kind:
            continue
        if not by_effort:
            del row["effective_effort"]
        result.append(row)
    result.sort(key=lambda row: (
        str(row["member"]),
        str(row["task_kind"]),
        effort_rank(row["effective_effort"]) if row.get("effective_effort") in EFFORT_ORDER else 99,
    ))
    return result


def recommend_route(
    team: dict[str, Any] | None = None,
    member: str = "",
    task_kind: str = "",
    *,
    explicit_effort: str | None = None,
    allow_adaptive: bool = False,
) -> dict[str, Any]:
    data = quota.apply_member_modes(load_team()) if team is None else team
    canonical, cli = _member_config(data, member)
    if not isinstance(task_kind, str) or not task_kind.strip():
        raise ValueError("task_kind 必须是非空字符串")
    model, effort, clamp, ladder = base.preset_route(
        cli, task_kind, canonical, data["members"][canonical].get("_active_member_mode"), effort=explicit_effort,
    )
    clamped_from = clamp["requested"] if clamp else None
    reason = "explicit" if explicit_effort is not None else "preset"
    if not get_model_capability(model).reasoning:
        reason = "non_reasoning"
    elif clamped_from:
        reason = f"clamped:{clamped_from}->{effort}"

    history = quality_matrix(data, member=canonical, task_kind=task_kind)
    # allow_adaptive is retained for callers. History never changes the preset.
    index = ladder.index(effort) if effort in ladder else -1
    next_effort = ladder[index + 1] if 0 <= index < len(ladder) - 1 else None
    return {
        "ok": True,
        "member": canonical,
        "model": model,
        "task_kind": task_kind,
        "effort": effort,
        "clamped_from": clamped_from,
        "ladder": ladder,
        "next_effort": next_effort,
        "reason": reason,
        "history": history,
    }


def _attempt_index(snapshot):
    if not isinstance(snapshot, Mapping):
        return {}
    attempts = snapshot.get("attempts")
    return {a["attempt_id"]: a for a in (attempts if isinstance(attempts, list) else ())
            if isinstance(a, Mapping) and a.get("attempt_id") and not a.get("cached")}


def _scope_snapshot(snapshot, day):
    if not isinstance(snapshot, Mapping):
        return {"attempts": [], "acceptances": []}
    scoped = {}
    for key in ("attempts", "acceptances"):
        rows = snapshot.get(key)
        scoped[key] = [
            row for row in (rows if isinstance(rows, list) else ())
            if isinstance(row, Mapping) and (day is None or row.get("day") == day)
        ]
    return scoped


def _decisions(snapshot, attempt_index=None):
    attempt_meta = _attempt_index(snapshot) if attempt_index is None else attempt_index
    seen = set()
    for acceptance in snapshot["acceptances"]:
        aid = acceptance.get("source_attempt_id")
        source = attempt_meta.get(aid)
        if not source or aid in seen or acceptance.get("outcome") not in ("passed", "failed"):
            continue
        if (
            acceptance.get("outcome") == "failed"
            and budget.infer_attempt_role(source) == "reviewer"
        ):
            # Reviewer audits finding bugs must never penalize the author's route.
            continue
        if any(acceptance.get(k) is not None and acceptance[k] != source.get(k)
               for k in ("member", "task_kind", "task_id")):
            continue
        if source.get("outcome") in ("running", "stopped", "timeout"):
            continue
        if acceptance.get("outcome") == "passed" and source.get("outcome") != "ok":
            continue
        seen.add(aid)
        yield source, acceptance


def _activity_matrices(calls, decisions):
    from .routing_engine import is_env

    profiles, reviewers, review_calls, by_attempt = {}, {}, {}, {}

    def profile_key(a):
        return tuple(a.get(field) for field in ("member", "task_profile", "model", "effective_effort"))

    def profile(a):
        key = profile_key(a)
        return profiles.setdefault(key, dict(
            member=key[0], task_profile=key[1], model=key[2], effective_effort=key[3],
            attempts=0, author_attempts=0, acceptance_passed=0, acceptance_failed=0,
            net=0, duration=0,
        ))

    for a in calls:
        key = profile_key(a)
        row = profile(a)
        row["attempts"] += 1
        row["net"] += a.get("uncached_input_tokens") or 0
        row["duration"] += a.get("duration_ms") or 0
        if budget.infer_attempt_role(a) != "reviewer":
            row["author_attempts"] += 1
            continue
        rkey = key[0], key[2], key[3]
        review = reviewers.setdefault(rkey, dict(
            reviewer=key[0], model=key[2], effective_effort=key[3],
            reviews=0, ok=0, error=0, rejects_triggered=0, passes_triggered=0,
            output=0, duration=0,
        ))
        review["reviews"] += 1
        review["output"] += a.get("output_tokens") or 0
        review["duration"] += a.get("duration_ms") or 0
        if a.get("outcome") == "ok":
            review["ok"] += 1
            if a.get("attempt_id"):
                by_attempt[(a["task_id"], a["attempt_id"])] = review
            for name in {a.get("member"), a.get("worker")} - {None, ""}:
                review_calls.setdefault((a["task_id"], name), []).append((a.get("ts") or "", review))
        elif a.get("outcome") in ("error", "failed", "timeout", "spawn_error"):
            review["error"] += 1

    for a, decision in decisions:
        if budget.infer_attempt_role(a) == "reviewer" or (decision["outcome"] == "failed" and is_env(decision)):
            continue
        profile(a)["acceptance_" + decision["outcome"]] += 1
        field = "passes_triggered" if decision["outcome"] == "passed" else "rejects_triggered"
        if decision.get("reviewer_attempt_id"):
            review = by_attempt.get((a["task_id"], decision["reviewer_attempt_id"]))
            if review is not None:
                review[field] += 1
            continue
        candidates = review_calls.get((a["task_id"], decision.get("reviewer")), ())
        for ts, review in reversed(candidates):
            if not decision.get("ts") or ts <= decision["ts"]:
                review[field] += 1
                break

    for row in profiles.values():
        n = row["acceptance_passed"] + row["acceptance_failed"]
        row["acceptance_rate"] = round(row["acceptance_passed"] / n, 4) if n else None
        net, duration = row.pop("net"), row.pop("duration")
        row["avg_uncached_input_tokens"] = round(net / row["attempts"], 2) if row["attempts"] else None
        row["avg_duration_ms"] = round(duration / row["attempts"], 2) if row["attempts"] else None
    for row in reviewers.values():
        n = row["rejects_triggered"] + row["passes_triggered"]
        # Share of attributed decisions that rejected work, not a missed-defect rate.
        row["reject_rate"] = round(row["rejects_triggered"] / n, 4) if n else None
        row["avg_output_tokens"] = round(row.pop("output") / row["reviews"], 2)
        row["avg_duration_ms"] = round(row.pop("duration") / row["reviews"], 2)
    return list(profiles.values()), list(reviewers.values())


def _version_metrics(calls, decisions):
    from .routing_engine import is_env

    accepted, incomplete = set(), set()
    rework = {name: set() for name in ("business", "env", "unclassified")}
    passed = bound = 0
    for row, event in decisions:
        if budget.infer_attempt_role(row) != "author":
            continue
        task = row["task_id"]
        if event["outcome"] == "passed":
            accepted.add(task)
            passed += 1
            bound += bool(event.get("reviewer_attempt_id"))
        else:
            category = "env" if is_env(event) else event.get("category")
            rework[category if category in ("business", "env") else "unclassified"].add(task)
    net = {}
    for row in calls:
        task = row["task_id"]
        if task not in accepted:
            continue
        values = [row.get(k) for k in budget.INPUT_TOKEN_FIELDS]
        if (row.get("estimated") or row.get("input_measured") is False or row.get("input_complete") is False
                or any(type(v) is not int or v < 0 for v in values) or values[0] != values[1] + values[2]):
            incomplete.add(task)
        else:
            net[task] = net.get(task, 0) + values[2]
    complete = set(net) - incomplete
    incomplete = accepted - complete
    count = len(accepted)
    first_pass = len(accepted - rework["business"] - rework["unclassified"])
    business = len(accepted & rework["business"])
    return dict(
        accepted_tasks=count, first_pass_tasks=first_pass,
        first_pass_rate=round(first_pass / count, 4) if count else None,
        business_rework_tasks=business, env_rework_tasks=len(accepted & rework["env"]),
        unclassified_rework_tasks=len(accepted & rework["unclassified"]),
        business_rework_rate=round(business / count, 4) if count else None,
        total_passed_acceptances=passed, reviewer_bound_acceptances=bound,
        reviewer_binding_rate=round(bound / passed, 4) if passed else None,
        complete_measured_passed_tasks=len(complete), incomplete_or_estimated_tasks=len(incomplete),
        complete_net_input_per_passed_task=(
            round(sum(net[t] for t in complete) / len(complete), 2) if complete else None),
    )


def cost_efficiency_report(
    day: str | None = None,
    snapshot: Mapping[str, Any] | None = None,
    *,
    attempt_index: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    from .routing_engine import is_env

    if snapshot is None:
        snapshot = budget.ledger_snapshot()
    scoped = _scope_snapshot(snapshot, day)
    attempts = [a for a in scoped["attempts"] if a.get("task_id") and not a.get("cached")]
    calls = [a for a in attempts if not budget.is_placeholder_attempt(a)]
    tasks = {a["task_id"] for a in attempts}
    passed, failed = set(), set()
    rework = 0
    env_failed_count = 0
    if attempt_index is None:
        attempt_index = _attempt_index(snapshot)
    decisions = [(a, d) for a, d in _decisions(scoped, attempt_index) if a.get("task_id")]
    tasks.update(a["task_id"] for a, _ in decisions)
    profiles, reviewers = _activity_matrices(calls, decisions)
    for attempt, decision in decisions:
        if decision["outcome"] == "passed":
            passed.add(attempt["task_id"])
        elif is_env(decision):
            env_failed_count += 1
        else:
            failed.add(attempt["task_id"])
            rework += 1

    def total(field):
        return sum(a.get(field) or 0 for a in calls)

    passed_rework = sum(
        a["task_id"] in passed and d["outcome"] == "failed" and not is_env(d)
        for a, d in decisions
    )
    first = len(passed - failed)
    inputs = total("input_tokens")
    cached = total("cached_input_tokens")
    net = total("uncached_input_tokens")
    cache_measured_rows = [a for a in calls if budget._is_cache_measured(a)]
    cache_measured_input = sum(int(a.get("input_tokens") or 0) for a in cache_measured_rows)
    cache_measured_cached = sum(int(a.get("cached_input_tokens") or 0) for a in cache_measured_rows)
    return {
        "ok": True,
        "day": day,
        "version_metrics": _version_metrics(calls, decisions),
        "total_tasks": len(tasks),
        "passed_tasks": len(passed),
        "first_pass_tasks": first,
        "first_pass_rate": round(first / len(passed), 4) if passed else 0,
        "avg_rework_per_passed_task": round(passed_rework / len(passed), 4) if passed else 0,
        "overall_completion_rate": round(len(passed) / len(tasks), 4) if tasks else 0,
        "profile_quality_matrix": profiles,
        "reviewer_activity_matrix": reviewers,
        "avg_rework_rounds": round(rework / len(tasks), 4) if tasks else 0,
        "env_failed_count": env_failed_count,
        "total_calls": len(calls),
        "estimated_calls": sum(bool(a.get("estimated")) for a in calls),
        "incomplete_input_calls": sum(
            (a.get("input_tokens") or 0) != (a.get("cached_input_tokens") or 0) + (a.get("uncached_input_tokens") or 0)
            for a in calls
        ),
        "total_input_tokens": inputs,
        "total_uncached_input_tokens": net,
        "total_cached_input_tokens": cached,
        "total_output_tokens": total("output_tokens"),
        "cache_measured_input_tokens": cache_measured_input,
        "cache_measured_cached_tokens": cache_measured_cached,
        "avg_uncached_input_per_passed_task": round(net / len(passed), 2) if passed else 0,
        "cache_hit_ratio": round(cache_measured_cached / cache_measured_input, 4) if cache_measured_input else None,
        "quality_matrix": _quality_rows({"attempts": calls}, by_effort=False, decisions=decisions),
    }
