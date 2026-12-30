#!/usr/bin/env python3


import argparse
import fcntl
import json
import math
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import decision_pilot
import delivery_eval
import delivery_live

budget = decision_pilot.budget
REPO_ROOT = decision_pilot.REPO_ROOT
_validate_task_id = decision_pilot._validate_task_id

MAX_PILOT_TASKS = 10
NEW_TASK_ID_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})-(personal|work)-[A-Za-z0-9][A-Za-z0-9._-]*$")
OFFSET_RE = re.compile(r"([+-])(\d{2}):?(\d{2})$")
REDACT_ID_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}-(?:personal|work)-[A-Za-z0-9._-]+")
ALL_STATES = ("passed", "failed", "pending", "abandoned", "escaped")
TERMINAL_STATES = frozenset({"passed", "abandoned", "escaped"})
SIGNAL_BOOL_FIELDS = ("self_correction", "escaped", "human", "abandoned")
SIGNAL_NUM_FIELDS = ("human_minutes", "pm_input", "pm_output", "quota_pct", "api_usd")
SIGNAL_ENUM_FIELDS = {
    "quota": ("low", "normal", "unknown"),
    "verifiability": ("strong", "weak", "unknown"),
    "risk": ("low", "high", "unknown"),
}
SIGNAL_STR_FIELDS = ("pm_member", "pm_model", "pm_effort", "evidence")
ALL_SIGNAL_FIELDS = (*SIGNAL_BOOL_FIELDS, *SIGNAL_NUM_FIELDS, *SIGNAL_ENUM_FIELDS, *SIGNAL_STR_FIELDS)
NUMBER_SPECS = {
    "human_minutes": (False, 0.0, None), "pm_input": (True, 0.0, None),
    "pm_output": (True, 0.0, None), "quota_pct": (False, 0.0, 100.0),
    "api_usd": (False, 0.0, None),
}
AUTO_EXCLUDED_ID_TOKENS = frozenset({
    "unittest", "selftest", "drill", "rehearsal",
    "replay", "pilot", "mock", "fixture", "smoke", "dryrun", "tryout",
    "synthetic", "probe", "试点",
})
AUTO_EXCLUDED_ID_SUBSTRINGS = (
    "delivery-pilot", "decision-pilot", "delivery-eval", "decision-eval",
    "delivery_eval", "decision_eval", "dry-run", "dry_run",
    "test-case", "synthetic-case",
)
SENSITIVE_KEYS = frozenset({
    "task_id", "task_ids", "attempt_id", "attempt_ids", "evidence", "reason",
    "note", "prompt", "session_id", "source_attempt_id", "error", "path", "brief",
})
IDENTIFYING_KEYS = frozenset({"task_id", "task_ids", "attempt_id", "attempt_ids"})

def _is_new_task_id(task_id):
    if not isinstance(task_id, str) or any(c in task_id for c in ("..", "/", "\\")):
        return False
    match = NEW_TASK_ID_RE.match(task_id)
    try:
        return bool(match) and bool(datetime.strptime("-".join(match.groups()[:3]), "%Y-%m-%d"))
    except ValueError:
        return False

def _is_auto_excluded_id(task_id):
    lower = task_id.lower()
    if any(token in lower for token in AUTO_EXCLUDED_ID_SUBSTRINGS):
        return True
    return any(token in AUTO_EXCLUDED_ID_TOKENS for token in re.split(r"[-_.]+", lower) if token)

def _resolve_root(root_arg):
    root = Path(root_arg).expanduser().resolve() if root_arg else REPO_ROOT
    if not root.is_dir():
        raise ValueError(f"根目录不存在: {root}")
    return root

def _now_iso():
    return datetime.now().astimezone().replace(microsecond=0).isoformat()

def _parse_aware_ts(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    elif match := OFFSET_RE.search(text):
        text = f"{text[:match.start()]}{match.group(1)}{match.group(2)}:{match.group(3)}"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None and parsed.tzinfo.utcoffset(parsed) else None

def _parse_before_arg(value):
    if value is None:
        return None
    parsed = _parse_aware_ts(value)
    if parsed is None:
        raise ValueError("--before 必须是含时区的 ISO 时间，例如 2026-12-30T00:00:00+08:00")
    return parsed

def _short_text(raw, limit = 500):
    return re.sub(r"\s+", " ", raw).strip()[:limit] if isinstance(raw, str) else ""

def _default_store():
    return {
        "version": 1, "limit": MAX_PILOT_TASKS, "started_at": None,
        "baseline_task_ids": [], "baseline_task_count": 0, "stopped": False,
        "manual_stopped": False, "auto_stopped": False, "stop_reason": None,
        "stop_events": [], "tasks": {},
    }

def _pilot_dir(root, create = False):
    tasks_dir = budget._check_path(root / "tasks")
    pilot_dir = budget._check_path(tasks_dir / "delivery-pilot")
    if create:
        for path in (tasks_dir, pilot_dir):
            if path.exists() and not path.is_dir():
                raise ValueError(f"路径不是目录: {path}")
            path.mkdir(parents=True, exist_ok=True, mode=0o755)
    return pilot_dir

def _load_store(records_path):
    if not records_path.exists():
        return _default_store()
    raw = records_path.read_text(encoding="utf-8")
    if not raw.strip():
        return _default_store()
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), dict):
        raise ValueError(f"试点记录格式无效: {records_path}")
    missing_manual = "manual_stopped" not in data
    for key, value in _default_store().items():
        data.setdefault(key, value)
    if missing_manual and data.get("stopped"):
        data["manual_stopped"] = bool(
            not data.get("auto_stopped") and data.get("stop_reason") != "enrolled_limit_reached"
        )
    data["limit"] = MAX_PILOT_TASKS
    return data

def _locked_store(root):
    pilot_dir = _pilot_dir(root, create=True)
    records_path = budget._check_path(pilot_dir / "records.json")
    lock_path = budget._check_path(pilot_dir / "records.json.lock")
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        data = _load_store(records_path)
        yield data
        payload = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".records.", suffix=".tmp", dir=str(pilot_dir))
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, records_path)
        except Exception:
            Path(tmp_name).unlink(missing_ok=True)
            raise
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

def _active_ids(data):
    return sorted(
        tid for tid, entry in data.get("tasks", {}).items()
        if isinstance(entry, dict) and not entry.get("excluded")
    )

def _refresh_stop_flags(data):
    active_count, manual = len(_active_ids(data)), bool(data.get("manual_stopped"))
    if active_count >= MAX_PILOT_TASKS:
        data["auto_stopped"], data["stopped"] = True, True
        if not manual:
            data["stop_reason"] = "enrolled_limit_reached"
    elif manual:
        data["auto_stopped"], data["stopped"] = False, True
    else:
        data["auto_stopped"], data["stopped"] = False, False
        if data.get("stop_reason") == "enrolled_limit_reached":
            data["stop_reason"] = None

def _status(data, active):
    manual = bool(data.get("manual_stopped") or (
        data.get("stopped") and not data.get("auto_stopped")
        and data.get("stop_reason") != "enrolled_limit_reached"
    ))
    limit_reached = len(active) >= MAX_PILOT_TASKS
    return {
        "enrolled_count": len(active), "registered_count": len(data["tasks"]),
        "limit": MAX_PILOT_TASKS, "limit_reached": limit_reached,
        "stopped": manual or limit_reached, "manual_stopped": manual,
        "auto_stopped": bool(data.get("auto_stopped") or limit_reached),
        "accepting_new_tasks": (not manual) and not limit_reached,
    }

def _pick_attr(row, raw_events, key):
    return next((s.get(key) for s in (row, *raw_events) if s.get(key) not in (None, "")), None)

def _attempt_task_ids(row, raw_events):
    return {tid for s in (row, *raw_events) if isinstance(tid := s.get("task_id"), str) and tid}

def _is_reviewer_attempt(row, raw_events):
    role = _pick_attr(row, raw_events, "role")
    if role in ("author", "reviewer"):
        return role == "reviewer"
    worker = _pick_attr(row, raw_events, "worker")
    return (isinstance(worker, str) and worker.endswith("_ro")) or (
        budget.infer_attempt_role({**row, "worker": worker}) == "reviewer"
    )

def _attempt_ts(row, raw_events):
    values = [row.get("ts"), *(e.get("ts") for e in raw_events)]
    parsed = [ts for value in values if (ts := _parse_aware_ts(value)) is not None]
    return min(parsed) if parsed else None

def _main_write_info(attempts, raw_by_attempt):
    info = {}
    for row in attempts:
        aid = str(row.get("attempt_id") or "") if isinstance(row, dict) else ""
        raw_events = raw_by_attempt.get(aid, [])
        if not isinstance(row, dict) or row.get("cached") or _is_reviewer_attempt(row, raw_events):
            continue
        ts = _attempt_ts(row, raw_events)
        if ts is None:
            continue
        for tid in _attempt_task_ids(row, raw_events):
            if tid not in info:
                info[tid] = {"ts": ts, "attempt": row, "attempt_id": aid}
    return info

def _main_meta(info, raw_by_attempt):
    row, raw = info["attempt"], raw_by_attempt.get(info["attempt_id"], [])
    return {
        "task_kind": _pick_attr(row, raw, "task_kind"),
        "task_profile": _pick_attr(row, raw, "task_profile"),
        "member": _pick_attr(row, raw, "member") or _pick_attr(row, raw, "worker"),
    }

def _truncate_ledger(acceptances, raw_by_attempt, cutoff):
    def keep(event):
        return isinstance(event, dict) and (ts := _parse_aware_ts(event.get("ts"))) is not None and ts <= cutoff

    filtered = {
        aid: kept for aid, events in raw_by_attempt.items()
        if (kept := [event for event in events if keep(event)])
    }
    flat = [event for events in filtered.values() for event in events]
    return budget._merge_attempts(flat), [event for event in acceptances if keep(event)], filtered

def _scope_ledger(attempts, acceptances, raw_by_attempt, allowed):
    kept, kept_raw, kept_ids = [], {}, set()
    for row in attempts:
        if not isinstance(row, dict):
            continue
        aid = str(row.get("attempt_id") or "")
        raw_events = raw_by_attempt.get(aid, [])
        matched = _attempt_task_ids(row, raw_events) & allowed
        if not matched:
            continue
        kept.append(row if row.get("task_id") in allowed else {**row, "task_id": min(matched)})
        if aid:
            kept_ids.add(aid)
            if aid in raw_by_attempt:
                kept_raw[aid] = raw_events
    accepted = [
        e for e in acceptances if isinstance(e, dict) and (
            e.get("task_id") in allowed
            or (not e.get("task_id") and e.get("source_attempt_id") in kept_ids)
        )
    ]
    return kept, accepted, kept_raw

def _split_filter_values(values):
    return {part.strip() for value in values or [] for part in re.split(r"[,\s]+", value) if part.strip()}

def _signals_for_tasks(data, task_ids, cutoff=None):
    signals = {}
    for tid in sorted(task_ids):
        entry = data.get("tasks", {}).get(tid)
        entry = entry if isinstance(entry, dict) else {}
        if cutoff is None:
            stored = entry.get("signals") if isinstance(entry.get("signals"), dict) else {}
            signals[tid] = {f: stored[f] for f in ALL_SIGNAL_FIELDS if stored.get(f) is not None}
            continue
        clean = {}
        observations = entry.get("observations")
        if isinstance(observations, list) and observations:
            for obs in observations:
                ts = _parse_aware_ts(obs.get("ts")) if isinstance(obs, dict) else None
                changes = obs.get("changes") if isinstance(obs, dict) else None
                if ts is None or ts > cutoff or not isinstance(changes, dict):
                    continue
                for field, value in changes.items():
                    if field in ALL_SIGNAL_FIELDS:
                        if value == "unknown" or value is None:
                            clean.pop(field, None)
                        else:
                            clean[field] = value
            signals[tid] = clean
        else:
            stored = entry.get("signals") if isinstance(entry.get("signals"), dict) else {}
            updated = _parse_aware_ts(entry.get("updated_at"))
            signals[tid] = (
                {f: stored[f] for f in ALL_SIGNAL_FIELDS if stored.get(f) is not None}
                if updated is not None and updated <= cutoff else {}
            )
    return signals

def _state_counts(states):
    counts = {state: 0 for state in ALL_STATES}
    if isinstance(states, dict):
        for value in states.values():
            counts[value if value in counts else "pending"] += 1
    return counts

def _sanitize_value(value, *, top_level = False):
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if key in SENSITIVE_KEYS or key in IDENTIFYING_KEYS:
                continue
            if isinstance(key, str) and key.endswith("_ids"):
                continue
            if top_level and key == "tasks":
                continue
            if key == "states" and isinstance(item, dict):
                cleaned["state_counts"] = _state_counts(item)
            else:
                cleaned[key] = _sanitize_value(item)
        return cleaned
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    return "[redacted]" if isinstance(value, str) and (
        REDACT_ID_RE.search(value) or "\n" in value or "\r" in value
    ) else value

def _scan_baseline(root, attempts, acceptances, raw_by_attempt):
    ids = set()
    tasks_dir = budget._check_path(root / "tasks")
    if tasks_dir.is_dir():
        try:
            ids.update(
                entry.name for entry in os.scandir(tasks_dir)
                if entry.name not in ("delivery-pilot", "decision-pilot")
                and not entry.name.startswith(".")
            )
        except OSError as exc:
            raise ValueError(f"无法扫描历史任务目录: {exc}") from exc
    for source in [*attempts, *acceptances, *(e for events in raw_by_attempt.values() for e in events)]:
        if isinstance(source, dict) and isinstance(tid := source.get("task_id"), str) and tid:
            ids.add(tid)
    return sorted(ids)

def _cmd_start(args):
    root = _resolve_root(args.root)
    with contextmanager(_locked_store)(root) as data:
        active = _active_ids(data)
        baseline = list(data.get("baseline_task_ids", []))
        base = {
            "ok": True, "limit": MAX_PILOT_TASKS,
            "baseline_task_count": data.get("baseline_task_count", len(baseline)),
            "baseline_task_ids": baseline, "excluded_count": len(data["tasks"]) - len(active),
            **_status(data, active),
        }
        if data.get("started_at"):
            return {**base, "action": "already_started", "started_at": data["started_at"]}
        attempts, acceptances, raw_by_attempt = decision_pilot._load_ledger(root)
        baseline = _scan_baseline(root, attempts, acceptances, raw_by_attempt)
        now = _now_iso()
        data.update({
            "version": 1, "limit": MAX_PILOT_TASKS, "started_at": now,
            "baseline_task_ids": baseline, "baseline_task_count": len(baseline),
            "stopped": False, "manual_stopped": False, "auto_stopped": False,
            "stop_reason": None, "stop_events": [],
        })
        return {
            **base, "action": "started", "started_at": now,
            "baseline_task_count": len(baseline), "baseline_task_ids": baseline,
            "enrolled_count": 0, "excluded_count": 0, "stopped": False,
            "manual_stopped": False, "auto_stopped": False,
            "limit_reached": False, "accepting_new_tasks": True,
        }

def _cmd_sync(args):
    root = _resolve_root(args.root)
    with contextmanager(_locked_store)(root) as data:
        started_at = _parse_aware_ts(data.get("started_at"))
        if started_at is None:
            raise ValueError("试点尚未 start：请先冻结历史基线与开始时间")
        status = _status(data, _active_ids(data))
        base = {"ok": True, "action": "sync", "added": [], "added_count": 0, **status}
        if status["manual_stopped"]:
            return {**base, "blocked_reason": "stopped"}
        if status["limit_reached"]:
            _refresh_stop_flags(data)
            return {**base, "blocked_reason": "limit_reached"}
        attempts, acceptances, raw_by_attempt = decision_pilot._load_ledger(root)
        baseline, candidates = set(data.get("baseline_task_ids") or []), []
        for tid, info in _main_write_info(attempts, raw_by_attempt).items():
            if info["ts"] < started_at or tid in baseline or tid in data["tasks"]:
                continue
            if not _is_new_task_id(tid) or _is_auto_excluded_id(tid):
                continue
            meta = _main_meta(info, raw_by_attempt)
            if meta["task_kind"] in ("doc_review", "second_opinion"):
                continue
            try:
                brief = budget._check_path(root / "tasks" / tid / "brief.md")
            except ValueError:
                continue
            if brief.is_file() and not brief.is_symlink():
                if decision_pilot.is_pilot_setup(brief.read_text(encoding="utf-8")):
                    continue
                candidates.append((info["ts"], tid, info, meta))
        candidates.sort(key=lambda item: (item[0], item[1]))
        remaining, added, now = MAX_PILOT_TASKS - len(_active_ids(data)), [], _now_iso()
        for ts, tid, info, meta in candidates[:remaining]:
            row, raw = info["attempt"], raw_by_attempt.get(info["attempt_id"], [])
            data["tasks"][tid] = {
                "task_id": tid, "registered_at": now, "source": "sync",
                "first_main_write_at": ts.isoformat(),
                "main_writer": _pick_attr(row, raw, "member"),
                "main_writer_worker": _pick_attr(row, raw, "worker"),
                "task_kind": meta["task_kind"], "task_profile": meta["task_profile"],
                "excluded": False, "excluded_at": None, "exclude_reason": None,
                "exclude_evidence": None, "signals": {}, "observations": [], "updated_at": now,
            }
            added.append(tid)
        _refresh_stop_flags(data)
        return {
            **base, "added": added, "added_count": len(added),
            "eligible_count": len(candidates), "blocked_reason": None,
            **_status(data, _active_ids(data)),
        }

def _collect_record_changes(args):
    if args.evidence is not None and not _short_text(args.evidence, 500):
        raise ValueError("--evidence 不能为空")
    updates, removed = {}, set()
    unknown = ("unknown", "null", "none", "")
    bools = {"true": True, "1": True, "yes": True, "y": True, "on": True,
             "false": False, "0": False, "no": False, "n": False, "off": False}
    for field in ALL_SIGNAL_FIELDS:
        raw = getattr(args, field, None)
        if raw is None:
            continue
        text = str(raw).strip().lower()
        if field in SIGNAL_BOOL_FIELDS:
            if text in unknown:
                value = None
            elif text in bools:
                value = bools[text]
            else:
                raise ValueError(f"{field} 取值无效（true/false/unknown）: {raw!r}")
        elif field in SIGNAL_NUM_FIELDS:
            integer, minimum, maximum = NUMBER_SPECS[field]
            if text in unknown:
                value = None
            else:
                value = float(raw)
                if not math.isfinite(value) or value < minimum or (maximum is not None and value > maximum):
                    raise ValueError(f"{field} 超出有效范围: {raw!r}")
                if integer:
                    if not value.is_integer():
                        raise ValueError(f"{field} 必须是整数: {raw!r}")
                    value = int(value)
        elif field in SIGNAL_ENUM_FIELDS:
            if text in unknown:
                value = None
            elif text not in SIGNAL_ENUM_FIELDS[field]:
                raise ValueError(f"{field} 取值无效（{'/'.join(SIGNAL_ENUM_FIELDS[field])}）: {raw!r}")
            else:
                value = text
        else:
            value = _short_text(raw, 500 if field == "evidence" else 120)
            value = None if not value or value.lower() in ("unknown", "null", "none") else value
        if value is None:
            removed.add(field)
        else:
            updates[field] = value
    if not updates and not removed:
        raise ValueError("record 至少需要一个观察字段或 --evidence")
    if any(field != "evidence" for field in updates) and not updates.get("evidence"):
        raise ValueError("record 已知观察必须同次提供非空 --evidence")
    return updates, removed

def _cmd_record(args):
    root, task_id = _resolve_root(args.root), _validate_task_id(args.task_id)
    updates, removed = _collect_record_changes(args)
    with contextmanager(_locked_store)(root) as data:
        entry = data["tasks"].get(task_id)
        if not isinstance(entry, dict):
            raise ValueError(f"task_id 尚未登记，不能 record: {task_id}")
        if entry.get("excluded"):
            raise ValueError(f"task_id 已 exclude，不再记录局部观察: {task_id}")
        signals = entry.setdefault("signals", {})
        changes = {}
        for field in sorted(removed):
            if field in signals:
                signals.pop(field, None)
                changes[field] = "unknown"
        signals.update(updates)
        changes.update(updates)
        now = _now_iso()
        entry["updated_at"] = now
        observations = entry.setdefault("observations", [])
        observations.append({"ts": now, "changes": changes, "evidence": updates.get("evidence")})
        return {
            "ok": True, "action": "recorded", "task_id": task_id,
            "enrolled_count": len(_active_ids(data)), "signals": dict(signals),
            "changed_fields": sorted(changes), "observation_count": len(observations),
        }

def _cmd_exclude(args):
    task_id = _validate_task_id(args.task_id)
    reason, evidence = _short_text(args.reason, 500), _short_text(args.evidence, 500)
    if not reason or not evidence:
        raise ValueError("exclude 必须提供 --reason 与 --evidence（有据留痕）")
    with contextmanager(_locked_store)(_resolve_root(args.root)) as data:
        entry = data["tasks"].get(task_id)
        if not isinstance(entry, dict):
            raise ValueError(f"task_id 尚未登记，不能 exclude: {task_id}")
        already, now = bool(entry.get("excluded")), _now_iso()
        entry.update({
            "excluded": True, "excluded_at": entry.get("excluded_at") or now,
            "exclude_reason": reason, "exclude_evidence": evidence, "updated_at": now,
        })
        entry.setdefault("observations", []).append(
            {"ts": now, "action": "exclude", "reason": reason, "evidence": evidence}
        )
        _refresh_stop_flags(data)
        active = _active_ids(data)
        return {
            "ok": True, "action": "already_excluded" if already else "excluded",
            "task_id": task_id, "excluded_count": len(data["tasks"]) - len(active),
            **_status(data, active),
        }

def _cmd_stop(args):
    task_id = _validate_task_id(args.task_id) if getattr(args, "task_id", None) else None
    reason = _short_text(args.reason, 500)
    if not reason:
        raise ValueError("stop 必须提供 --reason")
    triggers = [key for key in ("unauthorized", "unverified_misjudgment") if getattr(args, key, False)]
    evidence = _short_text(getattr(args, "evidence", None), 500) or None
    with contextmanager(_locked_store)(_resolve_root(args.root)) as data:
        now = _now_iso()
        data.update({"manual_stopped": True, "stop_reason": reason})
        data["stop_events"].append({
            "ts": now, "task_id": task_id, "triggers": sorted(set(triggers)),
            "reason": reason, **({"evidence": evidence} if evidence else {}),
        })
        _refresh_stop_flags(data)
        return {
            "ok": True, "action": "stopped", "stop_reason": reason,
            "stop_event_count": len(data["stop_events"]),
            **_status(data, _active_ids(data)), "stopped": True,
            "manual_stopped": True, "accepting_new_tasks": False,
        }

def _cmd_report(args):
    root = _resolve_root(args.root)
    data = _load_store(budget._check_path(_pilot_dir(root) / "records.json"))
    active = _active_ids(data)
    attempts, acceptances, raw = decision_pilot._load_ledger(root)
    raw_report = delivery_eval.evaluate(
        *_scope_ledger(attempts, acceptances, raw, set(active)),
        signals=_signals_for_tasks(data, active),
    )
    raw_states = raw_report.get("states") if isinstance(raw_report.get("states"), dict) else {}
    states = {tid: raw_states[tid] if raw_states.get(tid) in ALL_STATES else "pending" for tid in active}
    status = _status(data, active)
    ready = bool(
        not status["manual_stopped"]
        and len(active) >= MAX_PILOT_TASKS
        and all(states[tid] in TERMINAL_STATES for tid in active)
    )
    excluded = sorted(tid for tid, entry in data["tasks"].items() if entry.get("excluded"))
    tasks = [
        {key: data["tasks"][tid].get(key) for key in (
            "registered_at", "first_main_write_at", "task_kind", "task_profile", "updated_at"
        )} | {"task_id": tid, "state": states[tid], "signals": dict(data["tasks"][tid].get("signals") or {})}
        for tid in active
    ]
    return {
        "ok": True, "started_at": data.get("started_at"),
        "baseline_task_count": data.get("baseline_task_count", len(data.get("baseline_task_ids", []))),
        **status, "excluded_count": len(excluded),
        "remaining_slots": max(0, MAX_PILOT_TASKS - len(active)),
        "stop_kind": "manual" if status["manual_stopped"] else ("limit" if status["limit_reached"] else "none"),
        "stop_reason": data.get("stop_reason"), "stop_events": data.get("stop_events", []),
        "ready": ready, "review_ready": ready, "states": states,
        "state_counts": _state_counts(states),
        "terminal_count": sum(1 for tid in active if states[tid] in TERMINAL_STATES),
        "pending_tasks": sorted(tid for tid in active if states[tid] == "pending"),
        "failed_tasks": sorted(tid for tid in active if states[tid] == "failed"),
        "excluded_tasks": [
            {"task_id": tid, "reason": data["tasks"][tid].get("exclude_reason"),
             "evidence": data["tasks"][tid].get("exclude_evidence"),
             "excluded_at": data["tasks"][tid].get("excluded_at")} for tid in excluded
        ],
        "summary": raw_report.get("summary") if isinstance(raw_report.get("summary"), dict) else {},
        "groups": raw_report.get("groups") if isinstance(raw_report.get("groups"), list) else [],
        "tasks": tasks,
    }

def _format_summary_lines(summary, indent = ""):
    lines = []
    for key in sorted(summary):
        value = summary[key]
        if isinstance(value, dict) and "rate" in value and "denominator" in value:
            if value.get("rate") is None:
                unknown = value.get("unknown", 0)
                text = "未知（空分母）" if not unknown else f"未知（空分母，未知 {unknown}）"
            else:
                unknown = value.get("unknown", 0)
                text = (
                    f"{value.get('numerator')}/{value.get('denominator')}"
                    f" = {value.get('rate')}（未知 {unknown}）"
                )
        elif value is None:
            text = "未知（空分母）"
        elif isinstance(value, (dict, list)):
            continue
        else:
            text = str(value)
        lines.append(f"{indent}{key}: {text}")
    return lines

def _format_report_text(report):
    yn = lambda value: "是" if value else "否"
    counts = report["state_counts"]
    lines = [
        f"交付试点进度：{report['enrolled_count']}/{report['limit']} 单"
        f"（可新录：{yn(report['accepting_new_tasks'])}｜已停止：{yn(report['stopped'])}"
        f"｜ready：{yn(report['ready'])}）",
        f"基线：{report['baseline_task_count']} 单｜排除：{report['excluded_count']} 单"
        f"｜停止类型：{report['stop_kind']}",
        "任务状态：" + "｜".join(f"{state} {counts[state]}" for state in ALL_STATES),
    ]
    if report["failed_tasks"]:
        lines.append("打回待修：" + "、".join(report["failed_tasks"]))
    if report["pending_tasks"]:
        lines.append("待终局：" + "、".join(report["pending_tasks"]))
    if report.get("summary"):
        lines.extend(["评估汇总：", *_format_summary_lines(report["summary"], "  ")])
    return "\n".join(lines)

def _cmd_replay(args):
    root = _resolve_root(args.root)
    cutoff = _parse_before_arg(args.before)
    attempts, acceptances, raw = decision_pilot._load_ledger(root)
    if cutoff is not None:
        attempts, acceptances, raw = _truncate_ledger(acceptances, raw, cutoff)
    filters = {
        field: _split_filter_values(getattr(args, field))
        for field in ("task_kind", "task_profile", "member")
    }
    selected = set()
    for tid, info in _main_write_info(attempts, raw).items():
        meta = _main_meta(info, raw)
        if all(not filters[field] or meta[field] in filters[field] for field in filters):
            selected.add(tid)
    raw_report = delivery_eval.evaluate(*_scope_ledger(attempts, acceptances, raw, selected), signals=None)
    sanitized = _sanitize_value(raw_report, top_level=True)
    result = {"ok": True, "scope": {
        "before": cutoff.isoformat() if cutoff is not None else None,
        "filters": {key: sorted(value) for key, value in filters.items()},
        "task_count": len(selected),
    }}
    if isinstance(sanitized, dict):
        result.update({key: value for key, value in sanitized.items() if key not in result})
    result["state_counts"] = _state_counts(raw_report.get("states"))
    return result

def _format_replay_text(report):
    scope, counts = report["scope"], report["state_counts"]
    lines = [
        f"历史回放（只读）：{scope['task_count']} 单｜截止：{scope['before'] or '无'}"
        f"｜筛选：{json.dumps(scope['filters'], ensure_ascii=False, sort_keys=True)}",
        "状态计数：" + "｜".join(f"{state} {counts.get(state, 0)}" for state in ALL_STATES),
    ]
    if isinstance(report.get("summary"), dict) and report["summary"]:
        lines.extend(["关键指标：", *_format_summary_lines(report["summary"], "  ")])
    return "\n".join(lines)

def _parse_candidates(raw_values):
    if raw_values is None:
        return None
    ordered = []
    for raw in raw_values:
        for part in re.split(r"[,\s]+", raw or ""):
            if part.strip() and part.strip() not in ordered:
                ordered.append(part.strip())
    return ordered

def _load_root_roster(root):
    try:
        path = budget._check_path(root / "config" / "team.json")
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError, json.JSONDecodeError):
        return None
    members = data.get("members") if isinstance(data, dict) else None
    return {str(member) for member in members} if isinstance(members, dict) else None

def _resolve_candidates(raw_values, root, offline):
    parsed = _parse_candidates(raw_values)
    if not offline:
        return parsed, [], False
    roster = _load_root_roster(root)
    if roster is None:
        return [], [], False
    parsed_list = parsed or []
    rejected = [m for m in parsed_list if m not in roster]
    return [m for m in parsed_list if m in roster], rejected, True

def _build_recommend_scope(root, data, cutoff):
    full_attempts, full_acceptances, full_raw = decision_pilot._load_ledger(root)
    full_main = _main_write_info(full_attempts, full_raw)
    excluded_at = {}
    for tid, entry in data.get("tasks", {}).items():
        if isinstance(entry, dict) and entry.get("excluded"):
            excluded_at[tid] = _parse_aware_ts(entry.get("excluded_at"))

    def excluded_by_cutoff(tid):
        if tid not in excluded_at:
            return False
        if cutoff is None:
            return True
        ts = excluded_at[tid]
        return ts is None or ts <= cutoff

    pilot_set = set()
    for tid, entry in data.get("tasks", {}).items():
        if not isinstance(entry, dict):
            continue
        if _is_auto_excluded_id(tid) or excluded_by_cutoff(tid):
            continue
        if cutoff is not None:
            ts = (
                _parse_aware_ts(entry.get("first_main_write_at"))
                or (full_main[tid]["ts"] if tid in full_main else None)
                or _parse_aware_ts(entry.get("registered_at"))
            )
            if ts is None or ts > cutoff:
                continue
        pilot_set.add(tid)
    if cutoff is not None:
        hist_attempts, hist_acceptances, hist_raw = _truncate_ledger(full_acceptances, full_raw, cutoff)
        hist_main = _main_write_info(hist_attempts, hist_raw)
    else:
        hist_attempts, hist_acceptances, hist_raw = full_attempts, full_acceptances, full_raw
        hist_main = full_main
    excluded_scope = {tid for tid in excluded_at if excluded_by_cutoff(tid)}
    hist_ids = {
        tid for tid in hist_main
        if tid not in excluded_scope and not _is_auto_excluded_id(tid)
    } - pilot_set
    scope_ids = hist_ids | pilot_set
    attempts, acceptances, raw = _scope_ledger(hist_attempts, hist_acceptances, hist_raw, scope_ids)
    signals = _signals_for_tasks(data, sorted(pilot_set), cutoff)
    return attempts, acceptances, raw, signals, {
        "scope_source": "combined" if pilot_set and hist_ids else ("pilot" if pilot_set else "history"),
        "scope_task_count": len(scope_ids),
        "before": cutoff.isoformat() if cutoff is not None else None,
        "history_task_count": len(hist_ids), "pilot_task_count": len(pilot_set),
        "excluded_pilot_count": len(excluded_scope), "include_history": True,
    }

def _cmd_recommend(args):
    root = _resolve_root(args.root)
    data = _load_store(budget._check_path(_pilot_dir(root) / "records.json"))
    cutoff = _parse_before_arg(args.before)
    attempts, acceptances, raw, signals, meta = _build_recommend_scope(root, data, cutoff)
    report = delivery_eval.evaluate(attempts, acceptances, raw, signals=signals)
    offline = root.resolve() != REPO_ROOT.resolve()
    candidates, rejected, roster_loaded = _resolve_candidates(args.candidates, root, offline)
    if offline:
        advice = delivery_eval.recommend(
            report, args.task_kind, args.task_profile, args.mode,
            risk=args.risk, verifiability=args.verifiability,
            candidates=candidates,
        )
    else:
        advice = delivery_live.live_advice(
            report, args.task_kind, args.task_profile, args.mode,
            risk=args.risk, verifiability=args.verifiability,
            candidates=candidates, reviewer=args.reviewer,
        )
    if not isinstance(advice, dict):
        raise ValueError("recommend 必须返回 dict")
    result = {
        "ok": True, "advisory": True, "offline": offline,
        "task_kind": args.task_kind, "task_profile": args.task_profile,
        "mode": args.mode, "risk": args.risk, "verifiability": args.verifiability,
        "reviewer": args.reviewer, "candidates_requested": args.candidates,
        "candidates": candidates, "candidates_rejected": rejected,
        "roster_loaded": roster_loaded, "scope": meta,
    }
    result.update(advice)
    result.update({"ok": True, "advisory": True, "offline": offline})
    result.setdefault("selected", None)
    result.setdefault("reason", "")
    return result

def _format_recommend_text(report):
    selected = report.get("selected")
    detail = json.dumps(selected, ensure_ascii=False, sort_keys=True) if isinstance(selected, dict) else "无（仅观测）"
    env = "离线隔离（不读取宿主额度与配置）" if report.get("offline") else "在线实时门禁"
    return "\n".join([
        f"建议（仅供参考，不触发派单）：{report['task_kind']}/{report['task_profile']}"
        f"｜模式：{report['mode']}｜风险：{report['risk']}｜可验证性：{report['verifiability']}",
        f"环境：{env}｜复核：{report.get('reviewer') or '默认'}",
        f"候选：{report.get('candidates')}｜选择：{detail}",
        f"理由：{report.get('reason', '')}",
    ])

def _subparser(sub, name, help_text):
    parser = sub.add_parser(name, help=help_text)
    parser.add_argument("--root", default=argparse.SUPPRESS, help="数据根目录（默认当前仓库）")
    parser.add_argument("--format", choices=("json", "text"), default=argparse.SUPPRESS, help="输出格式（json/text）")
    return parser

def _build_parser():
    parser = argparse.ArgumentParser(description="交付成本与可验证性试点 CLI")
    parser.add_argument("--root", default=None, help="数据根目录（默认当前仓库）")
    parser.add_argument("--format", choices=("json", "text"), default="json", help="输出格式")
    sub = parser.add_subparsers(dest="command", required=True)
    replay = _subparser(sub, "replay", "只读历史回放（脱敏统计）")
    replay.add_argument("--before", help="含时区 ISO 截止时间")
    replay.add_argument("--task-kind", action="append", help="按 task kind 筛选，可重复或逗号分隔")
    replay.add_argument("--task-profile", action="append", help="按 task profile 筛选")
    replay.add_argument("--member", action="append", help="按首个主写 member 筛选")
    _subparser(sub, "start", "冻结历史基线与开始时间；重复不重置")
    _subparser(sub, "sync", "按账本首主写时间登记随后真实任务（最多 10 单）")
    record = _subparser(sub, "record", "记录任务级局部观察（正/反/未知，已知值须同次证据）")
    record.add_argument("--task-id", required=True)
    for field in SIGNAL_BOOL_FIELDS:
        flag = "--" + field.replace("_", "-")
        record.add_argument(flag, dest=field, nargs="?", const="true", default=None, metavar="true|false|unknown")
        record.add_argument("--no-" + field.replace("_", "-"), dest=field, action="store_const", const="false", default=argparse.SUPPRESS)
    for flag, dest, metavar in (
        ("--human-minutes", "human_minutes", "N|unknown"), ("--pm-input", "pm_input", "N|unknown"),
        ("--pm-output", "pm_output", "N|unknown"), ("--quota-pct", "quota_pct", "0..100|unknown"),
        ("--api-usd", "api_usd", "N|unknown"), ("--quota", "quota", "low|normal|unknown"),
        ("--verifiability", "verifiability", "strong|weak|unknown"), ("--risk", "risk", "low|high|unknown"),
        ("--pm-member", "pm_member", None), ("--pm-model", "pm_model", None), ("--pm-effort", "pm_effort", None),
    ):
        record.add_argument(flag, dest=dest, default=None, metavar=metavar)
    record.add_argument("--evidence", dest="evidence", default=None, help="短脱敏依据（最长 500 字）")
    _subparser(sub, "report", "只读进度与 evaluate/ready 状态")
    stop = _subparser(sub, "stop", "停止试点登记（保留历史与已登记记录）")
    stop.add_argument("--reason", required=True)
    stop.add_argument("--task-id")
    stop.add_argument("--evidence")
    stop.add_argument("--unauthorized", action="store_true")
    stop.add_argument("--unverified-misjudgment", action="store_true")
    exclude = _subparser(sub, "exclude", "有据排除误入任务并释放名额")
    exclude.add_argument("--task-id", required=True)
    exclude.add_argument("--reason", required=True)
    exclude.add_argument("--evidence", required=True)
    recommend = _subparser(sub, "recommend", "按两种模式给出主写建议（始终仅建议）")
    recommend.add_argument("--task-kind", required=True)
    recommend.add_argument("--task-profile", required=True)
    recommend.add_argument("--mode", choices=("economy", "quality"), required=True)
    recommend.add_argument("--risk", choices=("low", "high", "unknown"), default="unknown")
    recommend.add_argument("--verifiability", choices=("strong", "weak", "unknown"), default="unknown")
    recommend.add_argument("--candidates", action="append", help="候选主写 member ID，逗号分隔或重复")
    recommend.add_argument("--reviewer", help="复核 member ID（交给实时门禁校验）")
    recommend.add_argument("--before", help="历史证据含时区截止时间")
    recommend.add_argument("--include-history", action="store_true", help="兼容保留：默认已合并历史与试点")
    return parser

def main(argv = None):
    args = _build_parser().parse_args(argv)
    handlers = {
        "start": _cmd_start, "sync": _cmd_sync, "record": _cmd_record,
        "exclude": _cmd_exclude, "stop": _cmd_stop, "report": _cmd_report,
        "replay": _cmd_replay, "recommend": _cmd_recommend,
    }
    try:
        result = handlers[args.command](args)
    except (ValueError, OSError, json.JSONDecodeError, ImportError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    formatter = {"report": _format_report_text, "replay": _format_replay_text, "recommend": _format_recommend_text}.get(args.command)
    if getattr(args, "format", "json") == "text" and formatter is not None:
        print(formatter(result))
        return 0
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
