from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from statistics import mean

from . import budget, quota, router
from .adapters import base

TIERS = ("C", "B", "A", "S")


def default_profile_for_kind(kind: str | None) -> str | None:
    return {
        "code": "development", "script": "script", "research": "research", "planning": "technical_plan",
        "writing": "document", "novel_writing": "document", "doc_review": "doc_review", "second_opinion": "doc_review",
    }.get(kind)


def is_env(event):
    if event.get("rework_type") == "env" or event.get("category") == "env":
        return True
    return event.get("category") is None and (event.get("reason") or "").strip().lower().startswith(
        ("verification evidence must ", "spawn_error", "timeout>", "[env]"))


def rework_type(event):
    return "env" if is_env(event) else event.get("rework_type") or "reasoning"


def _observations(snapshot, now, days):
    seen = set()
    samples = defaultdict(list)
    reviews = defaultdict(list)
    review_calls = defaultdict(list)
    consumed = set()
    for row in snapshot.get("attempts", ()):
        if row.get("cached"):
            continue
        if budget.infer_attempt_role(row) == "reviewer" and row.get("outcome") == "ok":
            review_calls[row.get("task_id"), row.get("member")].append(row)
    for row, event in router._decisions(snapshot):
        if budget.infer_attempt_role(row) != "author" or is_env(event) or row.get("outcome") != "ok":
            continue
        when = budget._parse_event_ts(event.get("ts") or event.get("day") or row.get("ts"))
        if when is None or when > now.timestamp():
            continue
        key = row["member"], row.get("task_id") or row["attempt_id"]
        first = key not in seen
        seen.add(key)
        if now.timestamp() - when > days * 86400:
            continue
        passed = event["outcome"] == "passed"
        if first:
            samples[row["member"]].append((passed, row))
        reviewer = event.get("reviewer")
        for review in reversed(review_calls.get((row.get("task_id"), reviewer), ())):
            aid = review["attempt_id"]
            if (aid in consumed or event.get("reviewer_attempt_id") not in (None, aid)
                    or review.get("reviewed_attempt_id") not in (None, row["attempt_id"])):
                continue
            ts = budget._parse_event_ts(review.get("finish_ts") or review.get("ts"))
            start = budget._parse_event_ts(row.get("finish_ts") or row.get("ts"))
            if ts is not None and start is not None and start <= ts <= when:
                reviews[reviewer].append(not passed)
                consumed.add(aid)
                break
    return samples, reviews


def quota_metrics(member, entry, windows, now):
    sources = [member, entry.get("quota_source")]
    if member == "agy_worker":
        sources.append("antigravity")
    observed = [(key, w) for key in dict.fromkeys(sources) if key for w in windows.get(key, ())
                if (reset := quota._reset(w, now)) is None or reset > now]
    if not observed:
        return dict(quota_source="unprobed_prior", quota_score=50, remaining_ratio=None, reset_bonus=0,
                    low_water=False)
    source, limiting = min(observed, key=lambda item: item[1]["remaining_ratio"])
    ratio = limiting["remaining_ratio"]
    low = any(w["remaining_ratio"] < .25 and not quota._within_reset_grace(w, now) for _, w in observed)
    bonus = 15 if not low and any(w["remaining_ratio"] >= .35 and quota._within_reset_grace(w, now)
                                 for _, w in observed) else 0
    score = 0 if ratio < .05 else ratio * 20 if low else min(100, 35 + 50 * ratio + bonus)
    return dict(quota_source=source, quota_score=score, remaining_ratio=ratio, reset_bonus=bonus, low_water=low)


def score_candidate(member, entry, policy, profile, mode, samples, reviews, state, metrics, *,
                    baseline_pass_rate, kind, reviewer=False, protected=False):
    cap = entry["capabilities"]
    priors = cap["prior_scores"]
    if reviewer:
        prior = priors.get("review", priors["default"])
    else:
        prior = priors.get(profile, priors.get(kind, priors["default"]))
    k = policy["bayesian_prior_k"]
    n = len(samples)
    passed = sum(ok for ok, _ in samples)
    p = (k * baseline_pass_rate + passed) / (k + n) if n else baseline_pass_rate
    multiplier = 1 + (policy["rework_cost_multiplier"] - 1) * (1 - p)
    measured = [r for _, r in samples if not r.get("estimated") and r.get("input_complete") is not False]
    inputs = [r["uncached_input_tokens"] if r.get("uncached_input_tokens") is not None else
              max(0, r["input_tokens"] - (r.get("cached_input_tokens") or 0)) for r in measured
              if r.get("uncached_input_tokens") is not None or r.get("input_tokens") is not None]
    ratios = [(r.get("cached_input_tokens") or 0) / r["input_tokens"] for r in measured if r.get("input_tokens")]
    elapsed = [r["duration_ms"] for _, r in samples if r.get("duration_ms") is not None]
    net = mean(inputs) if inputs else None
    cache = mean(ratios) if ratios else None
    wall = mean(elapsed) if elapsed else None
    base_cost = policy["base_cost"][cap["cost_class"]]
    token_factor = 1 if net is None else .5 + net / (net + 10000)
    time_factor = 1 if wall is None else .5 + wall / (wall + 60000)
    unit = base_cost * (.55 * token_factor + .35 * time_factor + .1 * (1 - (cache or 0)))
    expected = unit * multiplier
    roi = 100 * p / (p + expected)
    probe = bool(entry.get("supports_ro_bash_probe"))
    tools = 100 if probe else 60
    quality = prior if reviewer else min(100.0, max(0.0, prior + 25.0 * (p - baseline_pass_rate)))
    avoid = state.get("avoid_recommended") or state.get("source") == "avoid_window"
    low = state.get("state") == "low_quota" and state.get("source") != "avoid_window"
    failures = (state.get("health_circuit") or {}).get("consecutive_failures", 0)
    penalty = -20 * bool(avoid) - 25 * low - 10 * failures
    weights = policy["weights"][mode]
    protected = protected or profile in quota.REVIEW_AND_CRITICAL_PROFILES
    if reviewer or protected:
        weights = dict(quality=1, roi=0, quota=0, tools=0)
    probe_bonus = 5 if probe and (reviewer or protected) else 0
    defect_bonus = 10 * sum(reviews) / (k + len(reviews)) if reviewer else 0
    quota_exemption = 25 if low and (reviewer or protected) else 0
    score = (quality * weights["quality"] + roi * weights["roi"] + metrics["quota_score"] * weights["quota"]
             + tools * weights["tools"] + penalty + probe_bonus + defect_bonus + quota_exemption)
    return dict(member=member, max_tier=cap["max_tier"], score=score, weights=weights, quality_score=quality,
                prior=prior, bayesian_prior_k=k, baseline_pass_rate=baseline_pass_rate, smoothed_pass_rate=p,
                empirical_rate=passed / n if n else None, sample_size=n,
                rework_multiplier=multiplier, cost_class=cap["cost_class"], base_cost=base_cost, unit_cost=unit,
                avg_net_input=net, cache_rate=cache, avg_duration_ms=wall, expected_e2e_cost=expected,
                roi_score=roi, health_penalty=penalty, quota_exemption=quota_exemption, tools_score=tools,
                supports_ro_bash_probe=probe, token_factor=token_factor, time_factor=time_factor,
                probe_bonus=probe_bonus, defects=sum(reviews), reviews=len(reviews), defect_bonus=defect_bonus,
                **metrics)


def capability_error(entry, policy, kind, profile, reviewer=False):
    cap = entry["capabilities"]
    floors = policy["profile_min_tier"]
    if profile is not None and (not isinstance(profile, str) or profile not in floors):
        profiles = entry.get("cli", {}).get("task_profiles", floors)
        return f"必须显式传入有效的 task_profile，收到 {profile!r}。该成员支持的 task_profiles: {', '.join(profiles)}"
    if reviewer:
        if not cap["can_review"]:
            return "can_review=false"
        if cap["max_tier"] not in ("S", "A"):
            return f"max_tier {cap['max_tier']} < A"
        return None
    if profile is None:
        return "missing task_profile"
    floor = floors[profile]
    if TIERS.index(cap["max_tier"]) < TIERS.index(floor):
        return f"max_tier {cap['max_tier']} < {floor}"
    if kind in ("code", "script") and not cap["can_write_workspace"]:
        return "can_write_workspace=false"
    if kind and kind not in cap["task_kinds"]:
        return "unsupported task_kind"
    if "cli" in entry and profile not in entry["cli"].get("task_profiles", {}):
        return "missing recipe"
    return None


def require_capability(team, member, kind, profile, *, reviewer=False):
    entry = team["members"].get(member)
    if not entry:
        raise ValueError(f"unknown member: {member}")
    if "routing_policy" not in team and "capabilities" not in entry:
        return
    if "routing_policy" not in team or "capabilities" not in entry:
        raise ValueError(f"{member} 缺少能力配置")
    error = capability_error(entry, team["routing_policy"], kind, profile, reviewer)
    if error:
        role = "reviewer" if reviewer else "author"
        raise ValueError(f"{role} {member} 能力门禁: {error}")


def rank_pairs(team, snapshot, kind, profile, mode, *, now, windows, states, pm, reviewer=None,
               author=None, protected=False, excluded=None, channels=None, failed_member=None):
    protected = protected or profile in quota.REVIEW_AND_CRITICAL_PROFILES
    if protected:
        mode = "quality"
    policy = team["routing_policy"]
    members = team["members"]
    samples, reviews = _observations(snapshot, now, policy["window_days"])
    total_samples = sum(len(samples[m]) for m in members)
    total_passed = sum(passed for m in members for passed, _ in samples[m])
    baseline = min(.85, max(.45, total_passed / total_samples)) if total_samples else .65
    authors, reviewers, rejected, pairs = {}, {}, [], []
    for role, table, fixed in (("author", authors, author), ("reviewer", reviewers, reviewer)):
        review = role == "reviewer"
        for name, entry in members.items():
            state = states.get(name, {})
            reason = capability_error(entry, policy, kind, profile, review)
            if not state.get("available") or entry.get("retired"):
                reason = state.get("state") or "unavailable"
            elif (state.get("health_circuit") or {}).get("state") == "open":
                reason = "health_circuit_open"
            elif name == pm and (review or author != pm):
                reason = "pm_self_dispatch"
            elif name == failed_member:
                reason = "failed member"
            elif fixed and name != fixed:
                reason = f"fixed {role}"
            elif not review and excluded and name in excluded:
                reason = "handoff restriction"
            elif not review and channels is not None and name not in channels and not reason:
                reason = "channel unavailable"
            if reason:
                rejected.append(dict(role=role, member=name, reason=reason))
                continue
            table[name] = score_candidate(name, entry, policy, profile, mode, samples[name], reviews[name],
                                          state, quota_metrics(name, entry, windows, now),
                                          baseline_pass_rate=baseline, kind=kind, reviewer=review, protected=protected)
    for a, writer in authors.items():
        for r, guard in reviewers.items():
            family = members[r]["family"]
            if members[a]["family"] == family or family not in members[a]["reviewer_families"]:
                rejected.append(dict(author=a, reviewer=r, reason="same-family or forbidden family"))
                continue
            pairs.append(dict(author=a, reviewer=r, score=writer["score"] + guard["score"]))
    pairs.sort(key=lambda row: -row["score"])
    return dict(authors=authors, reviewers=reviewers, eliminated=rejected, pairs=pairs,
                recommended=pairs[0] if pairs else None, mode=mode, as_of=now.isoformat(),
                baseline_pass_rate=baseline, total_samples=total_samples, total_passed=total_passed,
                window_days=policy["window_days"], min_tier=policy["profile_min_tier"][profile])


def plan_rework(task_id, snapshot, team, *, now=None, states=None, windows=None, pm=None, route=None,
                force_circuit=False):
    route = route or {}
    rows = [r for r in snapshot.get("attempts", ()) if r.get("task_id") == task_id
            and not r.get("cached") and budget.infer_attempt_role(r) == "author"]
    events = {e["source_attempt_id"]: e for e in snapshot.get("acceptances", ())
              if e.get("task_id") == task_id and e.get("source_attempt_id")}
    if not rows:
        return None
    last = rows[-1]
    member = last["member"]
    failed = []
    for row in reversed(rows):
        event = events.get(row["attempt_id"])
        if (row.get("member") != member or not event or event.get("member") != member
                or event.get("outcome") != "failed"):
            break
        failed.append(rework_type(event))
    if not failed:
        return None
    latest = failed[0]
    count = len(failed) - failed.count("env")
    circuit = force_circuit or count >= 2
    result = dict(member=member, source_attempt_id=last["attempt_id"], rework_type=latest,
                  business_failures=count, circuit=circuit)
    if latest in ("missing_evidence", "local_fix") and not circuit:
        return dict(result, strategy="warm_same_tier", suggested_author=member)
    members = team["members"]
    current = members[member]
    kind = route.get("task_kind") or last.get("task_kind") or "code"
    profile = route.get("task_profile") or last.get("task_profile") or "development"
    cfg = current.get("cli", {})
    if latest == "reasoning" and not circuit and cfg:
        preset = cfg.get("task_profiles", {}).get(profile, {})
        model = last.get("model") or preset.get("model")
        effort = last.get("effective_effort") or preset.get("effort")
        ladder = [step for step in cfg.get("escalation_ladder", ())
                  if step["effort"] not in base._TOP_EFFORTS or step["effort"] == effort]
        step = base._next_ladder_step(ladder, model, effort, kind)
        if step != (model, effort):
            return dict(result, strategy="escalate_tier", suggested_author=member,
                        next_model=step[0], next_effort=step[1])
    env = latest == "env" and not circuit
    tier = current["capabilities"]["max_tier"]
    required = tier if env else "S"
    excluded = [m for m, entry in members.items() if entry["family"] == current["family"]
                or entry["capabilities"]["max_tier"] != required]
    if states is None:
        states = {m: dict(available=not v.get("paused")) for m, v in members.items()}
    if now is None:
        timestamp = max((budget._parse_event_ts(e.get("ts")) or 0 for e in events.values()), default=0)
        now = datetime.fromtimestamp(timestamp, timezone.utc)
    scores = rank_pairs(team, snapshot, kind, profile, "quality", now=now, states=states,
                        windows=windows or {}, pm=pm, protected=True, excluded=excluded, failed_member=member)
    best = scores["recommended"] or {}
    if env and not best:
        member_state = states.get(member, {})
        if (member_state.get("available") and not current.get("retired")
                and (member_state.get("health_circuit") or {}).get("state") != "open"):
            retry_scores = rank_pairs(team, snapshot, kind, profile, "quality", now=now, states=states,
                                      windows=windows or {}, pm=pm, protected=True, author=member)
            if retry_scores["recommended"]:
                best_self = retry_scores["recommended"]
                return dict(result, strategy="retry_same_author_env",
                            suggested_author=best_self.get("author"), suggested_reviewer=best_self.get("reviewer"),
                            excluded=excluded, score_breakdown=retry_scores)
        for next_tier in TIERS[TIERS.index(tier) + 1:]:
            next_excluded = [m for m, entry in members.items() if entry["family"] == current["family"]
                             or entry["capabilities"]["max_tier"] != next_tier]
            next_scores = rank_pairs(team, snapshot, kind, profile, "quality", now=now, states=states,
                                     windows=windows or {}, pm=pm, protected=True, excluded=next_excluded,
                                     failed_member=member)
            if next_scores["recommended"]:
                best_next = next_scores["recommended"]
                return dict(result, strategy="escalate_tier_env",
                            suggested_author=best_next.get("author"), suggested_reviewer=best_next.get("reviewer"),
                            excluded=next_excluded, score_breakdown=next_scores)
    return dict(result, strategy="reroute_same_tier" if env else "handoff_cross_family",
                suggested_author=best.get("author"), suggested_reviewer=best.get("reviewer"),
                excluded=excluded, score_breakdown=scores)
