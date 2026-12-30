#!/usr/bin/env python3


import argparse
import copy
import json
import math
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import decision_pilot
from cowork import budget, router

TASK_STATES = ("passed", "failed", "pending", "abandoned", "escaped")
SETTLED_STATES = frozenset({"passed", "failed", "abandoned", "escaped"})
PENDING_OUTCOMES = frozenset({None, "", "running", "stopped"})

QUOTA_VALUES = ("low", "normal", "unknown")
VERIFIABILITY_VALUES = ("strong", "weak", "unknown")
RISK_VALUES = ("low", "high", "unknown")
RECOMMEND_MODES = ("economy", "quality")

THRESHOLDS = {
    "min_settled_tasks": 3,
    "min_measured_settled_tasks": 3,
    "economy_min_measured_qualified_tasks": 2,
    "max_escaped_tasks": 0,
    "quality_min_delivery_rate": 0.80,
    "economy_min_delivery_rate": 0.75,
    "quality_min_first_pass_rate": 0.60,
    "economy_min_first_pass_rate": 0.50,
    "max_known_human_intervention_rate": 0.50,
    "min_human_sample_for_gate": 2,
    "economy_required_verifiability": "strong",
    "economy_required_risk": "low",
}

THRESHOLD_REASONS = {
    "min_settled_tasks": (
        "至少 3 单已结案任务，抑制 1-2 单偶然通过的稀疏样本偏置；"
        "配合 >=0.75/0.80 交付率，3 单样本须 3/3 全独立合格。"
    ),
    "min_measured_settled_tasks": (
        "至少 3 单账本全部调用均完整实测的已结案任务，拒绝拿估算或残缺账本充当实扣成本。"
    ),
    "economy_min_measured_qualified_tasks": (
        "性价比模式至少 2 单完整实测独立合格交付，防止单样本极值扭曲每项合格交付净输入。"
    ),
    "max_escaped_tasks": (
        "对验收后漏放（错误放行）零容忍，一旦观测到漏放样本即回退原预设路由。"
    ),
    "quality_min_delivery_rate": (
        "质量模式要求初始模型档位独立合格交付率 >= 80%（他人补救或中途换模/换档不计入原档位独立成功）。"
    ),
    "economy_min_delivery_rate": (
        "性价比模式要求初始模型档位独立合格交付率 >= 75%，先达标再比成本。"
    ),
    "quality_min_first_pass_rate": (
        "质量模式要求独立合格任务首过率 >= 60%，排除依赖多轮打回返修才勉强通过的档位。"
    ),
    "economy_min_first_pass_rate": (
        "性价比模式要求独立合格任务首过率 >= 50%，避免单次便宜但反复返修增加审查与沟通负担。"
    ),
    "max_known_human_intervention_rate": (
        "当已知人工介入观察样本 >= 2 单且介入率 > 50% 时判定为高频人工兜底有害样本，回退原预设。"
    ),
    "economy_context_gate": (
        "性价比模式仅在强可验证（verifiability='strong'）且低风险（risk='low'）下启用；"
        "弱/未知验证或高/未知风险一律保留原预设。"
    ),
    "economy_require_complete_settled_cost": (
        "性价比模式要求全部已结案任务账本均完整实测，任一结案任务存在成本缺测即保留原预设。"
    ),
}


def _is_real_num(val):
    return (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(float(val))
    )


def _nonneg_num(val):
    if not _is_real_num(val) or val < 0:
        return None
    if isinstance(val, int):
        return val
    return round(float(val), 6)


def _nonneg_int(val):
    if isinstance(val, bool):
        return None
    if isinstance(val, int) and val >= 0:
        return val
    if isinstance(val, float) and math.isfinite(val) and val >= 0 and val.is_integer():
        return int(val)
    return None


def _opt_bool(val):
    return val if isinstance(val, bool) else None


def _opt_str(val):
    if not isinstance(val, str):
        return None
    cleaned = val.strip()
    return cleaned if cleaned else None


def _norm_enum(val, allowed):
    cleaned = _opt_str(val)
    return cleaned if cleaned in allowed else "unknown"


def _strict_enum(val, allowed, field_name):
    if val is None or (isinstance(val, str) and not val.strip()):
        return "unknown"
    if isinstance(val, str) and val.strip() in allowed:
        return val.strip()
    raise ValueError(f"无效 {field_name}: {val!r}（允许值: {list(allowed)}）")


def _normalize_signal(raw):
    src = raw if isinstance(raw, Mapping) else {}
    return {
        "self_correction": _opt_bool(src.get("self_correction")),
        "escaped": _opt_bool(src.get("escaped")),
        "human": _opt_bool(src.get("human")),
        "human_minutes": _nonneg_num(src.get("human_minutes")),
        "abandoned": _opt_bool(src.get("abandoned")),
        "quota": _norm_enum(src.get("quota"), QUOTA_VALUES),
        "verifiability": _norm_enum(src.get("verifiability"), VERIFIABILITY_VALUES),
        "risk": _norm_enum(src.get("risk"), RISK_VALUES),
        "pm_member": _opt_str(src.get("pm_member")),
        "pm_model": _opt_str(src.get("pm_model")),
        "pm_effort": _opt_str(src.get("pm_effort")),
        "pm_input": _nonneg_int(src.get("pm_input")),
        "pm_output": _nonneg_int(src.get("pm_output")),
        "quota_pct": _nonneg_num(src.get("quota_pct")),
        "api_usd": _nonneg_num(src.get("api_usd")),
        "evidence": _opt_str(src.get("evidence")),
    }


def _rate_metric(numerator, denominator, unknown = 0):
    clean_num = round(numerator, 4) if isinstance(numerator, float) else int(numerator)
    return {
        "numerator": clean_num,
        "denominator": int(denominator),
        "unknown": int(unknown),
        "rate": round(float(numerator) / denominator, 4) if denominator > 0 else None,
    }


def _classify_output_and_duration(
    row,
    raw_events,
):
    terminal = row.get("outcome") not in (None, "", "running")
    dur_raw = row.get("duration_ms")
    has_duration = bool(terminal and _is_real_num(dur_raw) and float(dur_raw) >= 0)
    duration_val = None
    if has_duration:
        duration_val = int(dur_raw) if isinstance(dur_raw, int) else round(float(dur_raw), 2)

    if not terminal or not raw_events:
        return False, 0, False, has_duration, duration_val

    finishes = [ev for ev in raw_events if isinstance(ev, Mapping) and ev.get("phase") == "finish"]
    has_start = any(isinstance(ev, Mapping) and ev.get("phase") == "start" for ev in raw_events)
    if has_start and not finishes:
        return False, 0, False, has_duration, duration_val

    target_ev = finishes[-1] if finishes else raw_events[-1]
    if not isinstance(target_ev, Mapping) or not _is_real_num(target_ev.get("output_tokens")):
        return False, 0, False, has_duration, duration_val
    out_tok = int(target_ev["output_tokens"])
    if out_tok < 0:
        return False, 0, False, has_duration, duration_val
    if bool(target_ev.get("estimated", False)):
        return False, 0, True, has_duration, duration_val
    return True, out_tok, False, has_duration, duration_val


def _extract_start_estimate(raw_events):
    if any(
        isinstance(ev, Mapping)
        and ev.get("phase") == "finish"
        and _is_real_num(ev.get("input_tokens"))
        for ev in raw_events
    ):
        return None
    starts = [
        int(ev["input_tokens"])
        for ev in raw_events
        if isinstance(ev, Mapping)
        and ev.get("phase") == "start"
        and bool(ev.get("estimated", False))
        and _is_real_num(ev.get("input_tokens"))
        and int(ev["input_tokens"]) > 0
    ]
    return starts[-1] if starts else None


def _is_active_call(call, raw_evs):
    outcome = call.get("outcome")
    if outcome in (None, "", "running"):
        return True
    if raw_evs:
        has_start = any(isinstance(ev, Mapping) and ev.get("phase") == "start" for ev in raw_evs)
        has_finish = any(isinstance(ev, Mapping) and ev.get("phase") == "finish" for ev in raw_evs)
        if has_start and not has_finish:
            return True
    return False


def _evaluate_single_task(
    task_id,
    task_calls,
    author_decisions,
    raw_by_attempt,
    sig,
):
    authors = [c for c in task_calls if budget.infer_attempt_role(c) == "author"]
    reviewers = [c for c in task_calls if budget.infer_attempt_role(c) == "reviewer"]

    initial_route = None
    final_route = None
    if authors:
        a0 = authors[0]
        alast = authors[-1]
        initial_route = {
            "task_kind": _opt_str(a0.get("task_kind")),
            "task_profile": _opt_str(a0.get("task_profile")),
            "member": _opt_str(a0.get("member")) or "unknown",
            "model": _opt_str(a0.get("model")),
            "effective_effort": _opt_str(a0.get("effective_effort")),
        }
        final_route = {
            "member": _opt_str(alast.get("member")) or "unknown",
            "model": _opt_str(alast.get("model")),
            "effective_effort": _opt_str(alast.get("effective_effort")),
        }

    author_members = {_opt_str(a.get("member")) or "unknown" for a in authors}
    multi_author = len(author_members) > 1
    model_changed = bool(
        authors and any(_opt_str(a.get("model")) != initial_route["model"] for a in authors[1:])
    )
    effort_changed = bool(
        authors
        and any(_opt_str(a.get("effective_effort")) != initial_route["effective_effort"] for a in authors[1:])
    )
    tier_changed = model_changed or effort_changed

    author_path = []
    task_decisions = []
    for a in authors:
        aid = str(a.get("attempt_id") or "")
        dec = author_decisions.get(aid)
        if dec is not None:
            task_decisions.append(dec)
        author_path.append({
            "attempt_id": aid or None,
            "member": _opt_str(a.get("member")) or "unknown",
            "model": _opt_str(a.get("model")),
            "effective_effort": _opt_str(a.get("effective_effort")),
            "outcome": a.get("outcome"),
            "decision": dec.get("outcome") if dec is not None else None,
            "category": dec.get("category") if dec is not None else None,
        })

    call_raw_pairs = []
    has_active_call = False
    for call in task_calls:
        aid = str(call.get("attempt_id") or "")
        raw_evs_seq = raw_by_attempt.get(aid, []) if isinstance(raw_by_attempt, Mapping) else []
        raw_evs = [dict(e) for e in raw_evs_seq if isinstance(e, Mapping)]
        if _is_active_call(call, raw_evs):
            has_active_call = True
        call_raw_pairs.append((call, raw_evs))

    if has_active_call:
        state = "pending"
    elif sig["abandoned"] is True:
        state = "abandoned"
    elif not authors:
        state = "pending"
    else:
        last_author = authors[-1]
        last_outcome = last_author.get("outcome")
        last_dec = author_decisions.get(str(last_author.get("attempt_id") or ""))
        if last_outcome in PENDING_OUTCOMES:
            state = "pending"
        elif last_dec is not None:
            if last_dec.get("outcome") == "failed":
                state = "failed"
            elif sig["escaped"] is True:
                state = "escaped"
            else:
                state = "passed"
        elif last_outcome == "ok":
            state = "pending"
        else:
            state = "failed"

    failed_decisions = [d for d in task_decisions if d.get("outcome") == "failed"]
    had_failed_decision = len(failed_decisions) > 0
    business_rework_events = sum(1 for d in failed_decisions if d.get("category") == "business")
    env_rework_events = sum(1 for d in failed_decisions if d.get("category") == "env")
    uncategorized_rework_events = sum(
        1 for d in failed_decisions if d.get("category") not in ("business", "env")
    )

    independent_passed = bool(state == "passed" and not multi_author and not tier_changed)
    assisted_passed = bool(state == "passed" and (multi_author or tier_changed))
    rescued_by_other_member = bool(state == "passed" and multi_author)
    tier_shifted_passed = bool(state == "passed" and not multi_author and tier_changed)
    first_pass = bool(state == "passed" and not had_failed_decision)
    independent_first_pass = bool(independent_passed and not had_failed_decision)

    measured_calls = 0
    estimated_calls = 0
    incomplete_calls = 0
    measured_net_total = 0
    measured_author_net = 0
    measured_reviewer_net = 0
    measured_cached_total = 0
    estimated_inp_list = []

    all_outputs_measured = len(task_calls) > 0
    measured_output_total = 0
    estimated_output_calls = 0

    all_durations_known = len(task_calls) > 0
    duration_total = 0.0
    duration_all_int = True

    for call, raw_evs in call_raw_pairs:
        kind = decision_pilot._classify_attempt(dict(call), raw_evs)
        role = budget.infer_attempt_role(call)
        if kind == "measured":
            measured_calls += 1
            net_val = int(call.get("uncached_input_tokens") or 0)
            measured_net_total += net_val
            if role == "reviewer":
                measured_reviewer_net += net_val
            else:
                measured_author_net += net_val
            measured_cached_total += int(call.get("cached_input_tokens") or 0)
        elif kind == "estimated":
            estimated_calls += 1
            estimated_inp_list.append(int(call.get("input_tokens") or 0))
        else:
            incomplete_calls += 1
            start_est = _extract_start_estimate(raw_evs)
            if start_est is not None:
                estimated_inp_list.append(start_est)

        has_out, out_tok, is_est_out, has_dur, dur_val = _classify_output_and_duration(call, raw_evs)
        if has_out:
            measured_output_total += out_tok
        else:
            all_outputs_measured = False
            if is_est_out:
                estimated_output_calls += 1

        if has_dur and dur_val is not None:
            if not isinstance(dur_val, int):
                duration_all_int = False
            duration_total += float(dur_val)
        else:
            all_durations_known = False

    if not task_calls:
        ledger_status = "missing"
    elif measured_calls == len(task_calls):
        ledger_status = "measured"
    elif incomplete_calls and measured_calls == 0 and not estimated_inp_list:
        ledger_status = "incomplete"
    elif estimated_calls == len(task_calls) and incomplete_calls == 0:
        ledger_status = "estimated_only"
    elif incomplete_calls and measured_calls == 0:
        ledger_status = "incomplete"
    else:
        ledger_status = "mixed"

    is_full_measured = ledger_status == "measured"
    clean_duration = None
    if all_durations_known:
        clean_duration = int(duration_total) if duration_all_int else round(duration_total, 2)

    return {
        "task_id": task_id,
        "state": state,
        "settled": state in SETTLED_STATES,
        "has_active_call": has_active_call,
        "initial_route": initial_route,
        "final_route": final_route,
        "author_path": author_path,
        "multi_author": multi_author,
        "tier_changed": tier_changed,
        "model_changed": model_changed,
        "effort_changed": effort_changed,
        "independent_passed": independent_passed,
        "assisted_passed": assisted_passed,
        "rescued_by_other_member": rescued_by_other_member,
        "tier_shifted_passed": tier_shifted_passed,
        "first_pass": first_pass,
        "independent_first_pass": independent_first_pass,
        "has_acceptance_decision": len(task_decisions) > 0,
        "had_failed_decision": had_failed_decision,
        "business_rework_events": business_rework_events,
        "env_rework_events": env_rework_events,
        "uncategorized_rework_events": uncategorized_rework_events,
        "ledger_status": ledger_status,
        "measured_uncached_input_tokens": measured_net_total if is_full_measured else None,
        "known_measured_uncached_input_tokens": measured_net_total if measured_calls > 0 else None,
        "measured_author_uncached_input_tokens": measured_author_net if is_full_measured else None,
        "measured_reviewer_uncached_input_tokens": measured_reviewer_net if is_full_measured else None,
        "cached_input_tokens": measured_cached_total if is_full_measured else None,
        "output_tokens": measured_output_total if all_outputs_measured else None,
        "estimated_output_calls": estimated_output_calls,
        "duration_ms": clean_duration,
        "estimated_input_tokens": sum(estimated_inp_list) if estimated_inp_list else None,
        "total_calls": len(task_calls),
        "author_calls": len(authors),
        "reviewer_calls": len(reviewers),
        "measured_calls": measured_calls,
        "estimated_calls": estimated_calls,
        "incomplete_calls": incomplete_calls,
        "signals": sig,
    }


def _optional_total(
    tasks,
    extractor,
    *,
    round_digits = None,
):
    vals = []
    for item in tasks:
        val = extractor(item)
        if val is not None:
            vals.append(val)
    known = len(vals)
    missing = len(tasks) - known
    if not vals:
        total = None
    elif round_digits is not None and any(isinstance(v, float) for v in vals):
        total = round(float(sum(vals)), round_digits)
    else:
        total = sum(vals)
    return {
        "total": total,
        "known_tasks": known,
        "missing_tasks": missing,
    }


def _context_slice(
    tasks,
    field,
    buckets,
    *,
    independent_only,
):
    out = {
        b: {
            "tasks": 0,
            "settled_tasks": 0,
            "qualified_tasks": 0,
            "failed_tasks": 0,
            "abandoned_tasks": 0,
            "escaped_tasks": 0,
            "pending_tasks": 0,
        }
        for b in buckets
    }
    for t in tasks:
        val = t["signals"].get(field, "unknown")
        bucket = out[val if val in out else "unknown"]
        st = t["state"]
        bucket["tasks"] += 1
        if st in SETTLED_STATES:
            bucket["settled_tasks"] += 1
        if (t["independent_passed"] if independent_only else (st == "passed")):
            bucket["qualified_tasks"] += 1
        if st == "failed":
            bucket["failed_tasks"] += 1
        elif st == "abandoned":
            bucket["abandoned_tasks"] += 1
        elif st == "escaped":
            bucket["escaped_tasks"] += 1
        elif st == "pending":
            bucket["pending_tasks"] += 1
    return out


def _aggregate_tasks(
    tasks,
    *,
    independent_only,
):
    total_tasks = len(tasks)
    state_counts = {st: 0 for st in TASK_STATES}
    for t in tasks:
        state_counts[t["state"]] += 1

    settled = [t for t in tasks if t["settled"]]
    pending = [t for t in tasks if t["state"] == "pending"]
    settled_count = len(settled)
    pending_count = len(pending)

    task_passed_count = state_counts["passed"]
    ind_qualified_count = sum(1 for t in tasks if t["independent_passed"])
    assisted_passed_count = sum(1 for t in tasks if t["assisted_passed"])
    rescued_other_count = sum(1 for t in tasks if t["rescued_by_other_member"])
    tier_shifted_passed_count = sum(1 for t in tasks if t["tier_shifted_passed"])

    first_pass_all = sum(1 for t in tasks if t["first_pass"])
    ind_first_pass = sum(1 for t in tasks if t["independent_first_pass"])

    qualified_count = ind_qualified_count if independent_only else task_passed_count
    qualified_first_pass = ind_first_pass if independent_only else first_pass_all

    delivery_rate = _rate_metric(qualified_count, settled_count, pending_count)
    first_pass_rate = _rate_metric(qualified_first_pass, qualified_count, pending_count)
    sc_known = [t for t in tasks if isinstance(t["signals"]["self_correction"], bool)]
    sc_true = sum(1 for t in sc_known if t["signals"]["self_correction"] is True)
    self_correction_rate = _rate_metric(sc_true, len(sc_known), total_tasks - len(sc_known))
    released_pool = [
        t for t in tasks
        if t["state"] in ("passed", "escaped") or t["signals"]["escaped"] is True
    ]
    esc_known = [t for t in released_pool if isinstance(t["signals"]["escaped"], bool)]
    esc_true = sum(1 for t in esc_known if t["signals"]["escaped"] is True)
    escape_rate = _rate_metric(esc_true, len(esc_known), len(released_pool) - len(esc_known))
    hum_known = [t for t in tasks if isinstance(t["signals"]["human"], bool)]
    hum_true = sum(1 for t in hum_known if t["signals"]["human"] is True)
    human_intervention_rate = _rate_metric(hum_true, len(hum_known), total_tasks - len(hum_known))
    hm_vals = [
        t["signals"]["human_minutes"]
        for t in tasks
        if t["signals"]["human_minutes"] is not None
    ]
    hm_sum = sum(hm_vals) if hm_vals else 0
    if isinstance(hm_sum, float):
        hm_sum = round(hm_sum, 4)
    human_time_rate = _rate_metric(hm_sum, len(hm_vals), total_tasks - len(hm_vals))
    decided_tasks = [t for t in tasks if t["has_acceptance_decision"]]
    biz_rework_tasks = sum(1 for t in decided_tasks if t["business_rework_events"] > 0)
    env_rework_tasks = sum(1 for t in decided_tasks if t["env_rework_events"] > 0)
    uncat_rework_tasks = sum(1 for t in decided_tasks if t["uncategorized_rework_events"] > 0)
    business_rework_rate = _rate_metric(
        biz_rework_tasks, len(decided_tasks), total_tasks - len(decided_tasks),
    )

    rates = {
        "delivery_rate": delivery_rate,
        "first_pass_rate": first_pass_rate,
        "self_correction_rate": self_correction_rate,
        "escape_rate": escape_rate,
        "human_intervention_rate": human_intervention_rate,
        "human_time_rate": human_time_rate,
        "business_rework_rate": business_rework_rate,
    }

    measured_settled = [t for t in settled if t["ledger_status"] == "measured"]
    measured_settled_count = len(measured_settled)
    measured_qualified = [
        t for t in measured_settled
        if (t["independent_passed"] if independent_only else (t["state"] == "passed"))
    ]
    measured_qualified_count = len(measured_qualified)
    measured_ind_qualified_count = sum(1 for t in measured_settled if t["independent_passed"])

    if measured_settled_count > 0:
        meas_net = sum(int(t["measured_uncached_input_tokens"] or 0) for t in measured_settled)
        meas_author_net = sum(
            int(t["measured_author_uncached_input_tokens"] or 0) for t in measured_settled
        )
        meas_reviewer_net = sum(
            int(t["measured_reviewer_uncached_input_tokens"] or 0) for t in measured_settled
        )
        qual_net = sum(int(t["measured_uncached_input_tokens"] or 0) for t in measured_qualified)
        meas_sunk_net = meas_net - qual_net
        net_per_measured_settled = round(meas_net / measured_settled_count, 2)
    else:
        meas_net = None
        meas_author_net = None
        meas_reviewer_net = None
        meas_sunk_net = None
        net_per_measured_settled = None

    net_per_qualified = (
        round(meas_net / measured_qualified_count, 2)
        if (meas_net is not None and measured_qualified_count > 0)
        else None
    )
    net_per_ind_qualified = (
        round(meas_net / measured_ind_qualified_count, 2)
        if (meas_net is not None and measured_ind_qualified_count > 0)
        else None
    )

    settled_non_measured_count = settled_count - measured_settled_count
    settled_with_known_measured = [
        t for t in settled if t.get("known_measured_uncached_input_tokens") is not None
    ]
    all_settled_known_meas_net = (
        sum(int(t["known_measured_uncached_input_tokens"]) for t in settled_with_known_measured)
        if settled_with_known_measured
        else None
    )
    all_settled_net_per_qualified_lower_bound = (
        round(all_settled_known_meas_net / qualified_count, 2)
        if (all_settled_known_meas_net is not None and qualified_count > 0)
        else None
    )
    all_settled_net_per_qualified_exact = (
        round(meas_net / qualified_count, 2)
        if (
            settled_count > 0
            and settled_non_measured_count == 0
            and meas_net is not None
            and qualified_count > 0
        )
        else None
    )

    pending_measured = [t for t in pending if t["ledger_status"] == "measured"]
    pending_meas_net = (
        sum(int(t["measured_uncached_input_tokens"] or 0) for t in pending_measured)
        if pending_measured
        else None
    )

    ledger_counts = {
        k: 0 for k in ("measured", "estimated_only", "incomplete", "mixed", "missing")
    }
    for t in tasks:
        ledger_counts[t["ledger_status"]] += 1

    est_tasks = [t for t in tasks if t["estimated_input_tokens"] is not None]
    est_total = sum(int(t["estimated_input_tokens"]) for t in est_tasks) if est_tasks else None
    inc_tasks_count = sum(1 for t in tasks if t["incomplete_calls"] > 0)

    out_summary = _optional_total(tasks, lambda t: t["output_tokens"])
    out_summary["estimated_calls"] = sum(t["estimated_output_calls"] for t in tasks)

    cost = {
        "measured_settled_tasks": measured_settled_count,
        "measured_qualified_tasks": measured_qualified_count,
        "measured_independent_qualified_tasks": measured_ind_qualified_count,
        "measured_settled_uncached_input_tokens": meas_net,
        "measured_settled_author_uncached_input_tokens": meas_author_net,
        "measured_settled_reviewer_uncached_input_tokens": meas_reviewer_net,
        "measured_sunk_uncached_input_tokens": meas_sunk_net,
        "net_input_per_qualified": net_per_qualified,
        "net_input_per_independent_qualified": net_per_ind_qualified,
        "net_input_per_measured_settled_task": net_per_measured_settled,
        "all_settled_known_measured_uncached_input_tokens": all_settled_known_meas_net,
        "all_settled_net_input_per_qualified_lower_bound": all_settled_net_per_qualified_lower_bound,
        "all_settled_net_input_per_qualified_exact": all_settled_net_per_qualified_exact,
        "pending_tasks": pending_count,
        "pending_measured_tasks": len(pending_measured),
        "pending_measured_uncached_input_tokens": pending_meas_net,
        "pending_calls": sum(t["total_calls"] for t in pending),
        "ledger_status_counts": ledger_counts,
        "non_measured_tasks": total_tasks - ledger_counts["measured"],
        "settled_non_measured_tasks": settled_count - measured_settled_count,
        "call_counts": {
            "total": sum(t["total_calls"] for t in tasks),
            "author": sum(t["author_calls"] for t in tasks),
            "reviewer": sum(t["reviewer_calls"] for t in tasks),
            "measured": sum(t["measured_calls"] for t in tasks),
            "estimated": sum(t["estimated_calls"] for t in tasks),
            "incomplete": sum(t["incomplete_calls"] for t in tasks),
        },
        "cached_input_tokens": _optional_total(tasks, lambda t: t["cached_input_tokens"]),
        "output_tokens": out_summary,
        "duration_ms": _optional_total(tasks, lambda t: t["duration_ms"], round_digits=2),
        "estimated_input_tokens": {
            "total": est_total,
            "tasks_with_estimate": len(est_tasks),
            "calls": sum(t["estimated_calls"] for t in tasks),
        },
        "incomplete_input": {
            "tasks_with_incomplete": inc_tasks_count,
            "ledger_missing_tasks": ledger_counts["missing"],
            "calls": sum(t["incomplete_calls"] for t in tasks),
        },
        "pm_input_tokens": _optional_total(tasks, lambda t: t["signals"]["pm_input"]),
        "pm_output_tokens": _optional_total(tasks, lambda t: t["signals"]["pm_output"]),
        "quota_pct": _optional_total(tasks, lambda t: t["signals"]["quota_pct"], round_digits=4),
        "api_usd": _optional_total(tasks, lambda t: t["signals"]["api_usd"], round_digits=6),
    }

    pm_observed = sum(
        1
        for t in tasks
        if any(
            t["signals"][k] is not None
            for k in ("pm_member", "pm_model", "pm_effort", "pm_input", "pm_output")
        )
    )
    context = {
        "by_quota": _context_slice(tasks, "quota", QUOTA_VALUES, independent_only=independent_only),
        "by_risk": _context_slice(tasks, "risk", RISK_VALUES, independent_only=independent_only),
        "by_verifiability": _context_slice(
            tasks, "verifiability", VERIFIABILITY_VALUES, independent_only=independent_only,
        ),
        "pm_observed_tasks": pm_observed,
        "pm_unknown_tasks": total_tasks - pm_observed,
    }

    return {
        "total_tasks": total_tasks,
        "settled_tasks": settled_count,
        "pending_tasks": pending_count,
        "qualified_tasks": qualified_count,
        "independent_qualified_tasks": ind_qualified_count,
        "task_passed_tasks": task_passed_count,
        "assisted_passed_tasks": assisted_passed_count,
        "rescued_by_other_member_tasks": rescued_other_count,
        "tier_shifted_passed_tasks": tier_shifted_passed_count,
        "first_pass_tasks": qualified_first_pass,
        "independent_first_pass_tasks": ind_first_pass,
        "multi_author_tasks": sum(1 for t in tasks if t["multi_author"]),
        "tier_changed_tasks": sum(1 for t in tasks if t["tier_changed"]),
        "model_changed_tasks": sum(1 for t in tasks if t["model_changed"]),
        "effort_changed_tasks": sum(1 for t in tasks if t["effort_changed"]),
        "state_counts": state_counts,
        "rates": rates,
        "delivery_rate": delivery_rate,
        "first_pass_rate": first_pass_rate,
        "self_correction_rate": self_correction_rate,
        "escape_rate": escape_rate,
        "human_intervention_rate": human_intervention_rate,
        "human_time_rate": human_time_rate,
        "business_rework_rate": business_rework_rate,
        "rework_breakdown": {
            "business_rework_tasks": biz_rework_tasks,
            "env_rework_tasks": env_rework_tasks,
            "uncategorized_rework_tasks": uncat_rework_tasks,
            "business_rework_events": sum(t["business_rework_events"] for t in tasks),
            "env_rework_events": sum(t["env_rework_events"] for t in tasks),
            "uncategorized_rework_events": sum(t["uncategorized_rework_events"] for t in tasks),
        },
        "cost": cost,
        "net_input_per_qualified": net_per_qualified,
        "context": context,
    }


def evaluate(
    attempts,
    acceptances,
    raw_by_attempt,
    signals = None,
):
    raw_attempts = [dict(a) for a in (attempts or []) if isinstance(a, Mapping)]
    raw_acceptances = [dict(a) for a in (acceptances or []) if isinstance(a, Mapping)]
    raw_events_map = (
        raw_by_attempt if isinstance(raw_by_attempt, Mapping) else {}
    )
    sig_input = signals if isinstance(signals, Mapping) else {}

    cached_calls = 0
    unscoped_calls = 0
    non_cached_scoped = []
    calls_by_task = {}

    for row in raw_attempts:
        if bool(row.get("cached", False)):
            cached_calls += 1
            continue
        raw_tid = row.get("task_id")
        if not isinstance(raw_tid, str) or not raw_tid.strip():
            unscoped_calls += 1
            continue
        clean_row = dict(row)
        non_cached_scoped.append(clean_row)
        calls_by_task.setdefault(raw_tid, []).append(clean_row)

    matched_decisions = list(
        router._decisions({"attempts": non_cached_scoped, "acceptances": raw_acceptances})
    )
    author_decisions = {}
    reviewer_bound_acceptances = 0
    for source, acc in matched_decisions:
        if budget.infer_attempt_role(source) != "author":
            reviewer_bound_acceptances += 1
            continue
        aid = str(source.get("attempt_id") or "")
        if aid:
            author_decisions[aid] = acc
    unmatched_acceptances = (
        len(raw_acceptances) - len(matched_decisions) + reviewer_bound_acceptances
    )

    review_only_task_ids = []
    review_only_calls = 0
    delivery_task_ids = set()

    for tid, rows in calls_by_task.items():
        has_author = any(budget.infer_attempt_role(r) == "author" for r in rows)
        if has_author:
            delivery_task_ids.add(tid)
        else:
            review_only_task_ids.append(tid)
            review_only_calls += len(rows)

    review_only_set = set(review_only_task_ids)
    normalized_signals = {}
    for raw_tid, val in sig_input.items():
        if isinstance(raw_tid, str) and raw_tid.strip():
            normalized_signals[raw_tid] = _normalize_signal(val)
            if raw_tid not in review_only_set:
                delivery_task_ids.add(raw_tid)

    evaluated_tasks = {}
    states = {}
    grouped_tasks = {}
    unassigned_task_ids = []

    for tid in sorted(delivery_task_ids):
        sig = normalized_signals.get(tid) or _normalize_signal(None)
        task_info = _evaluate_single_task(
            tid,
            calls_by_task.get(tid, []),
            author_decisions,
            raw_events_map,
            sig,
        )
        evaluated_tasks[tid] = task_info
        states[tid] = task_info["state"]
        init = task_info["initial_route"]
        if init is None:
            unassigned_task_ids.append(tid)
        else:
            gkey = (
                init["task_kind"],
                init["task_profile"],
                init["member"],
                init["model"],
                init["effective_effort"],
            )
            grouped_tasks.setdefault(gkey, []).append(task_info)

    all_task_list = [evaluated_tasks[tid] for tid in sorted(evaluated_tasks)]
    summary = _aggregate_tasks(all_task_list, independent_only=False)
    summary["assigned_tasks"] = len(all_task_list) - len(unassigned_task_ids)
    summary["unassigned_tasks"] = len(unassigned_task_ids)

    groups = []
    sorted_group_keys = sorted(
        grouped_tasks,
        key=lambda k: tuple("" if part is None else str(part) for part in k),
    )
    for gkey in sorted_group_keys:
        g_tasks = grouped_tasks[gkey]
        agg = _aggregate_tasks(g_tasks, independent_only=True)
        group_entry = {
            "task_kind": gkey[0],
            "task_profile": gkey[1],
            "member": gkey[2],
            "model": gkey[3],
            "effective_effort": gkey[4],
            **agg,
            "task_ids": [t["task_id"] for t in g_tasks],
        }
        groups.append(group_entry)

    return {
        "ok": True,
        "thresholds": copy.deepcopy(THRESHOLDS),
        "threshold_reasons": copy.deepcopy(THRESHOLD_REASONS),
        "states": states,
        "summary": summary,
        "groups": groups,
        "tasks": evaluated_tasks,
        "excluded": {
            "review_only_tasks": len(review_only_task_ids),
            "review_only_task_ids": sorted(review_only_task_ids),
            "review_only_calls": review_only_calls,
            "unassigned_task_ids": unassigned_task_ids,
            "cached_calls": cached_calls,
            "unscoped_calls": unscoped_calls,
            "reviewer_bound_acceptances": reviewer_bound_acceptances,
            "unmatched_acceptances": unmatched_acceptances,
        },
    }


def _assess_group_for_mode(
    group,
    mode,
    candidate_set,
):
    member = _opt_str(group.get("member")) or ""
    model = _opt_str(group.get("model"))
    effort = _opt_str(group.get("effective_effort"))
    in_candidates = member in candidate_set

    settled = int(group.get("settled_tasks") or 0)
    qualified = int(group.get("qualified_tasks") or 0)
    state_counts = group.get("state_counts") if isinstance(group.get("state_counts"), Mapping) else {}
    escaped = int(state_counts.get("escaped") or 0)

    cost = group.get("cost") if isinstance(group.get("cost"), Mapping) else {}
    meas_settled = int(cost.get("measured_settled_tasks") or 0)
    meas_qualified = int(cost.get("measured_qualified_tasks") or 0)
    settled_non_measured = (
        int(cost["settled_non_measured_tasks"])
        if cost.get("settled_non_measured_tasks") is not None
        else max(0, settled - meas_settled)
    )
    all_settled_known_meas = cost.get("all_settled_known_measured_uncached_input_tokens")
    all_settled_known_meas_val = (
        int(all_settled_known_meas) if _is_real_num(all_settled_known_meas) else None
    )
    cpq_lower_bound = cost.get("all_settled_net_input_per_qualified_lower_bound")
    cpq_lower_bound_val = float(cpq_lower_bound) if _is_real_num(cpq_lower_bound) else None
    cpq_exact = cost.get("all_settled_net_input_per_qualified_exact")
    cpq_exact_val = float(cpq_exact) if _is_real_num(cpq_exact) else None
    cpq = group.get("net_input_per_qualified")
    if not _is_real_num(cpq):
        cpq = cost.get("net_input_per_qualified")
    cpq_val = float(cpq) if _is_real_num(cpq) else None

    dr_obj = group.get("delivery_rate") if isinstance(group.get("delivery_rate"), Mapping) else {}
    fpr_obj = group.get("first_pass_rate") if isinstance(group.get("first_pass_rate"), Mapping) else {}
    esc_obj = group.get("escape_rate") if isinstance(group.get("escape_rate"), Mapping) else {}
    hum_obj = (
        group.get("human_intervention_rate")
        if isinstance(group.get("human_intervention_rate"), Mapping)
        else {}
    )
    escaped = max(escaped, int(esc_obj.get("numerator") or 0))
    esc_denom = int(esc_obj.get("denominator") or 0)
    esc_unknown = int(esc_obj.get("unknown") or 0)
    dr = float(dr_obj["rate"]) if _is_real_num(dr_obj.get("rate")) else None
    fpr = float(fpr_obj["rate"]) if _is_real_num(fpr_obj.get("rate")) else None
    hum_rate = float(hum_obj["rate"]) if _is_real_num(hum_obj.get("rate")) else None
    hum_denom = int(hum_obj.get("denominator") or 0)

    min_dr = (
        THRESHOLDS["quality_min_delivery_rate"]
        if mode == "quality"
        else THRESHOLDS["economy_min_delivery_rate"]
    )
    min_fpr = (
        THRESHOLDS["quality_min_first_pass_rate"]
        if mode == "quality"
        else THRESHOLDS["economy_min_first_pass_rate"]
    )

    blocked = []
    if not in_candidates:
        blocked.append("not_in_candidates")
    if settled < THRESHOLDS["min_settled_tasks"]:
        blocked.append("sparse_settled_sample")
    if meas_settled < THRESHOLDS["min_measured_settled_tasks"]:
        blocked.append("insufficient_measured_ledger")
    if mode == "economy" and settled_non_measured > 0:
        blocked.append("incomplete_settled_cost_ledger")
    if mode == "economy" and (
        meas_qualified < THRESHOLDS["economy_min_measured_qualified_tasks"] or cpq_val is None
    ):
        blocked.append("insufficient_measured_cost_basis")
    if escaped > THRESHOLDS["max_escaped_tasks"]:
        blocked.append("escaped_defect_observed")
    if dr is None or dr < min_dr:
        blocked.append("low_delivery_rate")
    if fpr is None or fpr < min_fpr:
        blocked.append("low_first_pass_rate")
    if (
        hum_rate is not None
        and hum_denom >= THRESHOLDS["min_human_sample_for_gate"]
        and hum_rate > THRESHOLDS["max_known_human_intervention_rate"]
    ):
        blocked.append("high_human_intervention")

    ctx = group.get("context") if isinstance(group.get("context"), Mapping) else {}
    by_quota = ctx.get("by_quota") if isinstance(ctx.get("by_quota"), Mapping) else {}

    return {
        "member": member or None,
        "model": model,
        "effective_effort": effort,
        "task_kind": group.get("task_kind"),
        "task_profile": group.get("task_profile"),
        "in_candidates": in_candidates,
        "eligible": len(blocked) == 0,
        "blocked_by": blocked,
        "settled_tasks": settled,
        "qualified_tasks": qualified,
        "measured_settled_tasks": meas_settled,
        "measured_qualified_tasks": meas_qualified,
        "settled_non_measured_tasks": settled_non_measured,
        "delivery_rate": dr,
        "first_pass_rate": fpr,
        "net_input_per_qualified": cpq_val,
        "all_settled_known_measured_uncached_input_tokens": all_settled_known_meas_val,
        "all_settled_net_input_per_qualified_lower_bound": cpq_lower_bound_val,
        "all_settled_net_input_per_qualified_exact": cpq_exact_val,
        "escaped_tasks": escaped,
        "escape_known_tasks": esc_denom,
        "escape_unknown_tasks": esc_unknown,
        "human_intervention_rate": hum_rate,
        "multi_author_tasks": int(group.get("multi_author_tasks") or 0),
        "tier_changed_tasks": int(group.get("tier_changed_tasks") or 0),
        "quota_tasks": {
            q: int((by_quota.get(q) or {}).get("tasks") or 0)
            for q in QUOTA_VALUES
        },
    }


def _sort_key_for_mode(obs, mode):
    dr = obs["delivery_rate"] if obs["delivery_rate"] is not None else -1.0
    fpr = obs["first_pass_rate"] if obs["first_pass_rate"] is not None else -1.0
    qual = int(obs["qualified_tasks"] or 0)
    cpq = obs["net_input_per_qualified"] if obs["net_input_per_qualified"] is not None else float("inf")
    tie = (
        str(obs.get("member") or ""),
        str(obs.get("model") or ""),
        str(obs.get("effective_effort") or ""),
    )
    if mode == "economy":
        return (cpq, -dr, -fpr, -qual, *tie)
    return (-dr, -fpr, -qual, cpq, *tie)


def recommend(
    report,
    task_kind,
    task_profile,
    mode,
    *,
    risk = "unknown",
    verifiability = "unknown",
    candidates = None,
):
    if mode not in RECOMMEND_MODES:
        raise ValueError(f"无效 mode: {mode!r}（必须为 'economy' 或 'quality'）")
    norm_risk = _strict_enum(risk, RISK_VALUES, "risk")
    norm_verif = _strict_enum(verifiability, VERIFIABILITY_VALUES, "verifiability")
    norm_kind = _opt_str(task_kind)
    norm_profile = _opt_str(task_profile)

    candidate_list = []
    if candidates is not None:
        if isinstance(candidates, (str, bytes)):
            raise ValueError("candidates 必须为成员 ID 序列或 None，不能是单个字符串")
        seen_cands = set()
        for item in candidates:
            cleaned = _opt_str(item)
            if cleaned and cleaned not in seen_cands:
                seen_cands.add(cleaned)
                candidate_list.append(cleaned)
    candidate_set = set(candidate_list)

    raw_groups = report.get("groups") if isinstance(report, Mapping) else None
    matching_groups = [
        g for g in (raw_groups if isinstance(raw_groups, Sequence) else [])
        if isinstance(g, Mapping)
        and _opt_str(g.get("task_kind")) == norm_kind
        and _opt_str(g.get("task_profile")) == norm_profile
    ]

    observations = [
        _assess_group_for_mode(g, mode, candidate_set)
        for g in matching_groups
    ]
    observations.sort(key=lambda o: (not o["eligible"], not o["in_candidates"], *_sort_key_for_mode(o, mode)))

    base = {
        "ok": True,
        "mode": mode,
        "task_kind": norm_kind,
        "task_profile": norm_profile,
        "risk": norm_risk,
        "verifiability": norm_verif,
        "candidates": candidate_list,
        "observations": observations,
        "thresholds": copy.deepcopy(THRESHOLDS),
    }

    if not candidate_list:
        return {
            **base,
            "observation_only": True,
            "fallback_to_preset": True,
            "selected": None,
            "reason_code": "candidates_empty",
            "reason": "候选成员列表为空或未提供，仅输出历史观测结果，保留原预设路由。",
        }

    if mode == "economy" and (
        norm_verif != THRESHOLDS["economy_required_verifiability"]
        or norm_risk != THRESHOLDS["economy_required_risk"]
    ):
        return {
            **base,
            "observation_only": True,
            "fallback_to_preset": True,
            "selected": None,
            "reason_code": "context_gate_blocked",
            "reason": (
                f"性价比模式要求强可验证（verifiability='strong'）且低风险（risk='low'），"
                f"当前为 verifiability={norm_verif!r}, risk={norm_risk!r}，保留原预设路由。"
            ),
        }

    if not norm_kind or not matching_groups:
        return {
            **base,
            "observation_only": False,
            "fallback_to_preset": True,
            "selected": None,
            "reason_code": "no_matching_groups",
            "reason": (
                f"任务类别 task_kind={norm_kind!r}, task_profile={norm_profile!r} 暂无历史分组样本，"
                "保留原预设路由。"
            ),
        }

    candidate_obs = [o for o in observations if o["in_candidates"]]
    if not candidate_obs:
        return {
            **base,
            "observation_only": False,
            "fallback_to_preset": True,
            "selected": None,
            "reason_code": "no_candidate_groups",
            "reason": (
                f"候选成员 {candidate_list} 在 task_kind={norm_kind!r}, task_profile={norm_profile!r} "
                "下无历史主写样本，保留原预设路由。"
            ),
        }

    eligible_obs = [o for o in candidate_obs if o["eligible"]]
    if not eligible_obs:
        detail_parts = [
            f"{o['member']}({o['model']}/{o['effective_effort']}): {','.join(o['blocked_by'])}"
            for o in candidate_obs
        ]
        return {
            **base,
            "observation_only": False,
            "fallback_to_preset": True,
            "selected": None,
            "reason_code": "insufficient_evidence_or_quality",
            "reason": (
                f"候选成员在 {mode} 模式下未达到保守质量/样本/实测数据阈值"
                f"（{'; '.join(detail_parts)}），保留原预设路由。"
            ),
        }

    best = eligible_obs[0]
    selected = {
        "member": best["member"],
        "model": best["model"],
        "effective_effort": best["effective_effort"],
        "task_kind": best["task_kind"],
        "task_profile": best["task_profile"],
        "mode": mode,
        "settled_tasks": best["settled_tasks"],
        "qualified_tasks": best["qualified_tasks"],
        "measured_settled_tasks": best["measured_settled_tasks"],
        "measured_qualified_tasks": best["measured_qualified_tasks"],
        "settled_non_measured_tasks": best["settled_non_measured_tasks"],
        "delivery_rate": best["delivery_rate"],
        "first_pass_rate": best["first_pass_rate"],
        "net_input_per_qualified": best["net_input_per_qualified"],
        "all_settled_known_measured_uncached_input_tokens": best["all_settled_known_measured_uncached_input_tokens"],
        "all_settled_net_input_per_qualified_lower_bound": best["all_settled_net_input_per_qualified_lower_bound"],
        "all_settled_net_input_per_qualified_exact": best["all_settled_net_input_per_qualified_exact"],
        "escaped_tasks": best["escaped_tasks"],
        "escape_known_tasks": best["escape_known_tasks"],
        "escape_unknown_tasks": best["escape_unknown_tasks"],
        "multi_author_tasks": best["multi_author_tasks"],
        "tier_changed_tasks": best["tier_changed_tasks"],
    }
    cpq_text = (
        f"{best['net_input_per_qualified']:.2f}"
        if best["net_input_per_qualified"] is not None
        else "未知"
    )
    subset_text = (
        f"完整可比子集（{best['measured_settled_tasks']}/{best['settled_tasks']}单完整实测，"
        f"合格{best['measured_qualified_tasks']}单）单均合格净输入 {cpq_text}"
    )
    if int(best.get("settled_non_measured_tasks") or 0) > 0:
        lb_val = best.get("all_settled_net_input_per_qualified_lower_bound")
        lb_text = f"{lb_val:.2f}" if lb_val is not None else "未知"
        subset_text += (
            f"（另有{best['settled_non_measured_tasks']}单缺测，全体准确值未知，已知实测下限 {lb_text}）"
        )
    esc_known = int(best.get("escape_known_tasks") or 0)
    esc_unknown = int(best.get("escape_unknown_tasks") or 0)
    if esc_known > 0:
        esc_text = f"{best['escaped_tasks']}（实测 {esc_known} 单，未知 {esc_unknown} 单）"
    else:
        esc_text = f"未知（实测 0 单，未知 {esc_unknown} 单）"
    return {
        **base,
        "observation_only": False,
        "fallback_to_preset": False,
        "selected": selected,
        "reason_code": "selected",
        "reason": (
            f"{mode} 模式观察候选：{best['member']}（model={best['model']!r}, "
            f"effort={best['effective_effort']!r}），独立合格 {best['qualified_tasks']}/{best['settled_tasks']} "
            f"（交付率 {best['delivery_rate']:.4f}，首过率 {best['first_pass_rate']:.4f}，"
            f"{subset_text}，漏放 {esc_text}）。"
        ),
    }


def main(argv = None):
    parser = argparse.ArgumentParser(description="只读交付质量与每项合格交付成本评估模块")
    parser.add_argument("--root", help="数据根目录（默认当前仓库，只读）")
    parser.add_argument("--signals-file", help="可选观察信号 JSON 文件路径（只读）")
    args = parser.parse_args(argv)
    try:
        root = decision_pilot._resolve_root(args.root)
        signals_data = None
        if args.signals_file:
            sig_path = budget._check_path(Path(args.signals_file).expanduser().resolve())
            signals_data = json.loads(sig_path.read_text(encoding="utf-8"))
        attempts, acceptances, raw_by_attempt = decision_pilot._load_ledger(root)
        result = evaluate(attempts, acceptances, raw_by_attempt, signals=signals_data)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
