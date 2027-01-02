"""Local dashboard for the existing HTTP MCP server. No web imports in CLI paths."""

from __future__ import annotations

import asyncio
import copy
from functools import lru_cache
import json
import os
import re
import sys
import threading
import time
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path

from . import budget, cli, config, contract, monitor, pm, provider_quota, quota, router, sessions

_AGY_TRANSCRIPT_LOCK = threading.Lock()
# path_str -> (st_ino, st_mtime_ns, st_size, byte_offset, list[(timestamp_epoch, day_str, uncached_in, cached_in, out_tok)])
_AGY_TRANSCRIPT_CACHE: dict[
    str, tuple[int, int, int, int, list[tuple[float, str, int, int, int]]]
] = {}
_AGY_SIG_CACHE: tuple[float, tuple[int, int, int]] = (0.0, (0, 0, 0))


def _is_test_runner() -> bool:
    if quota._TEST_SUITE_ACTIVE or "pytest" in sys.modules:
        return True
    main_mod = sys.modules.get("__main__")
    if getattr(main_mod, "__package__", None) == "unittest":
        return True
    main_file = getattr(main_mod, "__file__", None)
    return isinstance(main_file, str) and Path(main_file).name.startswith("test_")


def _antigravity_brain_dir() -> Path | None:
    override = os.environ.get("COWORK_ANTIGRAVITY_BRAIN_DIR")
    if override is not None:
        cleaned = override.strip()
        return Path(cleaned) if cleaned else None
    if _is_test_runner():
        return None
    candidate = Path.home() / ".gemini" / "antigravity" / "brain"
    try:
        return candidate if candidate.is_dir() else None
    except OSError:
        return None


def _parse_antigravity_transcript_bytes(raw_bytes: bytes) -> list[tuple[float, str, int, int, int]]:
    rows: list[tuple[float, str, int, int, int]] = []
    if not raw_bytes:
        return rows
    text = raw_bytes.decode("utf-8", errors="ignore")
    for line in text.splitlines():
        if '"input_tokens"' not in line and '"output_tokens"' not in line:
            continue
        try:
            item = json.loads(line)
        except Exception:
            continue
        if not isinstance(item, dict):
            continue
        in_tok = item.get("input_tokens")
        out_tok = item.get("output_tokens")
        cache_tok = item.get("cache_read_tokens")
        if not isinstance(in_tok, (int, float)) and not isinstance(out_tok, (int, float)):
            continue
        ts_dt = _parse_timeline_timestamp(item.get("created_at"))
        if ts_dt is None:
            continue
        uncached = _timeline_token_int(in_tok)
        cached = _timeline_token_int(cache_tok)
        output = _timeline_token_int(out_tok)
        if uncached == 0 and cached == 0 and output == 0:
            continue
        rows.append((ts_dt.timestamp(), ts_dt.strftime("%Y-%m-%d"), uncached, cached, output))
    return rows


def _parse_antigravity_transcript_usage(
    path: Path,
    *,
    st: os.stat_result | None = None,
) -> list[tuple[float, str, int, int, int]]:
    try:
        stat_res = st if st is not None else path.stat()
    except OSError:
        return []
    key = str(path)
    with _AGY_TRANSCRIPT_LOCK:
        cached_entry = _AGY_TRANSCRIPT_CACHE.get(key)
    if (
        cached_entry is not None
        and len(cached_entry) == 5
        and cached_entry[0] == stat_res.st_ino
        and cached_entry[1] == stat_res.st_mtime_ns
        and cached_entry[2] == stat_res.st_size
    ):
        return list(cached_entry[4])

    base_offset = 0
    base_rows: list[tuple[float, str, int, int, int]] = []
    if (
        cached_entry is not None
        and len(cached_entry) == 5
        and cached_entry[0] == stat_res.st_ino
        and stat_res.st_size >= cached_entry[2]
        and stat_res.st_size > cached_entry[3]
    ):
        base_offset = cached_entry[3]
        base_rows = list(cached_entry[4])

    try:
        with path.open("rb") as handle:
            if base_offset > 0:
                handle.seek(base_offset)
            chunk = handle.read()
    except OSError:
        return list(base_rows)

    last_nl = chunk.rfind(b"\n")
    if last_nl == -1:
        new_offset = base_offset
        merged_rows = base_rows
    else:
        complete = chunk[: last_nl + 1]
        new_offset = base_offset + last_nl + 1
        added_rows = _parse_antigravity_transcript_bytes(complete)
        merged_rows = [*base_rows, *added_rows] if base_rows else added_rows

    with _AGY_TRANSCRIPT_LOCK:
        _AGY_TRANSCRIPT_CACHE[key] = (
            stat_res.st_ino,
            stat_res.st_mtime_ns,
            stat_res.st_size,
            new_offset,
            list(merged_rows),
        )
    return list(merged_rows)


def _antigravity_recent_usage_rows(*, now: datetime | None = None) -> list[tuple[float, str, int, int, int]]:
    """Read-only numeric usage rows from local Antigravity transcripts modified within 26h."""
    brain_dir = _antigravity_brain_dir()
    if brain_dir is None or not brain_dir.is_dir():
        return []
    local_now = (now if isinstance(now, datetime) else datetime.now()).astimezone()
    cutoff_ts = (local_now - timedelta(hours=26)).timestamp()
    rows: list[tuple[float, str, int, int, int]] = []
    seen_keys: set[str] = set()
    try:
        entries = list(brain_dir.iterdir())
    except OSError:
        return []
    for conv in entries:
        transcript = conv / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            st = transcript.stat()
        except OSError:
            continue
        if st.st_mtime < cutoff_ts:
            continue
        key = str(transcript)
        seen_keys.add(key)
        file_rows = _parse_antigravity_transcript_usage(transcript, st=st)
        if file_rows:
            rows.extend(file_rows)
    if seen_keys:
        with _AGY_TRANSCRIPT_LOCK:
            for stale_key in list(_AGY_TRANSCRIPT_CACHE):
                if stale_key not in seen_keys and len(_AGY_TRANSCRIPT_CACHE) > 256:
                    _AGY_TRANSCRIPT_CACHE.pop(stale_key, None)
    return rows


def _antigravity_transcript_signature() -> tuple[int, int, int]:
    global _AGY_SIG_CACHE
    mono = time.monotonic()
    if mono - _AGY_SIG_CACHE[0] < 5.0:
        return _AGY_SIG_CACHE[1]
    brain_dir = _antigravity_brain_dir()
    if brain_dir is None or not brain_dir.is_dir():
        _AGY_SIG_CACHE = (mono, (0, 0, 0))
        return (0, 0, 0)
    cutoff_ts = time.time() - 26 * 3600
    count = 0
    max_mtime = 0
    total_size = 0
    try:
        for conv in brain_dir.iterdir():
            transcript = conv / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                st = transcript.stat()
            except OSError:
                continue
            if st.st_mtime < cutoff_ts:
                continue
            count += 1
            if st.st_mtime_ns > max_mtime:
                max_mtime = st.st_mtime_ns
            total_size += st.st_size
    except OSError:
        pass
    sig = (count, max_mtime, total_size)
    _AGY_SIG_CACHE = (mono, sig)
    return sig


def _live_tail(lines: int) -> list[str]:
    if lines <= 0:
        return []
    path = monitor._check_path(monitor._monitor_dir() / "live.log")
    try:
        with path.open("rb") as stream:
            position = stream.seek(0, 2)
            chunks = []
            count = 0
            while position and count <= lines:
                size = min(8192, position)
                position -= size
                stream.seek(position)
                chunk = stream.read(size)
                chunks.append(chunk)
                count += chunk.count(b"\n")
    except FileNotFoundError:
        return []
    return b"".join(reversed(chunks)).decode("utf-8", "replace").splitlines()[-lines:]


def _member_today(stats: Mapping, acceptance: Mapping) -> dict:
    calls = int(stats.get("calls") or 0)
    input_tokens = int(stats.get("input_tokens") or 0)
    cached = int(stats.get("cached_input_tokens") or 0)
    uncached = int(stats.get("uncached_input_tokens") or 0)
    output = int(stats.get("output_tokens") or 0)
    cache_in = int(stats.get("cache_measured_input_tokens", input_tokens) or 0)
    cache_hit = int(stats.get("cache_measured_cached_tokens", cached) or 0)
    passed = int(acceptance.get("passed") or 0)
    failed = int(acceptance.get("failed") or 0)
    total = passed + failed
    return {
        "calls": calls,
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "uncached_input_tokens": uncached,
        "output_tokens": output,
        "cache_hit_ratio": round(cache_hit / cache_in, 4) if cache_in > 0 else None,
        "pass_rate": round(passed / total, 4) if total > 0 else None,
    }


def _member_quota(key: str, entry: Mapping, cooldown: object, limits: Mapping,
                  today: Mapping, low_quota: Mapping | None = None,
                  official_quota: Mapping | None = None,
                  *, paused: bool | None = None,
                  now: datetime | None = None) -> dict:
    empty_cd = {
        "cooldown_reset_at": None,
        "cooldown_recorded_at": None,
        "cooldown_reason": None,
    }
    is_paused = bool(entry.get("paused")) if paused is None else bool(paused)
    if is_paused:
        return {
            "state": "paused",
            "remaining_ratio": 0.0,
            "cap_dimension": None,
            "used": None,
            "cap": None,
            **empty_cd,
        }
    if isinstance(cooldown, dict):
        return {
            "state": "cooldown",
            "remaining_ratio": 0.0,
            "cap_dimension": "cooldown",
            "used": None,
            "cap": None,
            "cooldown_reset_at": cooldown.get("reset_at"),
            "cooldown_recorded_at": cooldown.get("recorded_at"),
            "cooldown_reason": cooldown.get("reason"),
        }
    is_low_marked = bool(low_quota) or entry.get("quota_status") == "low"
    if isinstance(official_quota, Mapping) and not provider_quota.is_entry_reset_passed(official_quota, now=now):
        raw_ratio = official_quota.get("remaining_ratio")
        if not isinstance(raw_ratio, bool) and isinstance(raw_ratio, (int, float)):
            ratio = max(0.0, min(1.0, float(raw_ratio)))
            soft_limit = False
            if provider_quota.is_entry_exhausted(official_quota, now=now):
                state = "exhausted"
                ratio = 0.0
            elif provider_quota.is_entry_soft_limit(official_quota, now=now):
                state = "low"
                ratio = 0.0
                soft_limit = True
            elif ratio <= 0.20:
                state = "low"
            elif ratio <= 0.45:
                state = "warn"
            else:
                state = "available"
            if is_low_marked and state in ("available", "warn"):
                state = "low"
            return {
                "state": state,
                "remaining_ratio": round(ratio, 4),
                "cap_dimension": "official_window",
                "used": None,
                "cap": None,
                "soft_limit": soft_limit,
                "source": official_quota.get("source") or "official_cli",
                "window_label": official_quota.get("window_label"),
                "reset_at": official_quota.get("reset_at"),
                "balance_amount": official_quota.get("balance_amount"),
                "balance_currency": official_quota.get("balance_currency"),
                "balance_cap": official_quota.get("balance_cap"),
                **empty_cd,
            }
    candidates: list[tuple[float, str, int, int]] = []
    for budget_key, dimension, used_key in (
        ("member_daily_calls", "calls", "calls"),
        ("member_daily_input_tokens", "input_tokens", "input_tokens"),
        ("member_daily_output_tokens", "output_tokens", "output_tokens"),
    ):
        table = limits.get(budget_key)
        if not isinstance(table, Mapping):
            continue
        cap = table.get(key)
        if type(cap) is not int or cap <= 0:
            continue
        used = int(today.get(used_key) or 0)
        ratio = max(0.0, min(1.0, (cap - used) / cap))
        candidates.append((ratio, dimension, used, cap))
    if not candidates:
        if is_low_marked:
            return {
                "state": "low",
                "remaining_ratio": 0.2,
                "cap_dimension": None,
                "used": None,
                "cap": None,
                **empty_cd,
            }
        return {
            "state": "available",
            "remaining_ratio": 1.0,
            "cap_dimension": None,
            "used": None,
            "cap": None,
            **empty_cd,
        }
    ratio, dimension, used, cap = min(candidates, key=lambda item: item[0])
    if ratio <= 0.0:
        state = "exhausted"
    elif ratio <= 0.20:
        state = "low"
    elif ratio <= 0.45:
        state = "warn"
    else:
        state = "available"
    if is_low_marked and state in ("available", "warn"):
        state = "low"
        ratio = min(ratio, 0.2)
    return {
        "state": state,
        "remaining_ratio": ratio,
        "cap_dimension": dimension,
        "used": used,
        "cap": cap,
        **empty_cd,
    }


_STATIC_LOCK = threading.Lock()
_STATIC_CACHE: tuple[tuple, dict] | None = None
_OVERVIEW_LOCK = threading.Lock()


def _static_aggregate(day: str | None, signature: tuple) -> dict:
    global _STATIC_CACHE
    target_day = day or budget.today()
    key = (target_day, signature)
    with _STATIC_LOCK:
        if _STATIC_CACHE is None or _STATIC_CACHE[0] != key:
            snapshot = budget.ledger_snapshot()
            _STATIC_CACHE = key, {
                "budget": budget.summarize(target_day, snapshot=snapshot),
                "board": pm.board(snapshot),
                "report": router.cost_efficiency_report(day=target_day, snapshot=snapshot),
                "token_timeline": _build_token_timeline(snapshot, extra_antigravity_rows=[]),
            }
        return _STATIC_CACHE[1]


def _execution_mode_fields(mode: str) -> dict[str, str]:
    return {"execution_mode": mode, "execution_mode_label": quota.EXECUTION_MODE_LABELS[mode]}


def _member_mode_fields(modes: quota.ExecutionModes, member: str) -> dict:
    mode, label, override, source = modes.resolve(member)
    return {"execution_mode_override": override, "effective_execution_mode": mode,
            "effective_execution_mode_label": label, "execution_mode_source": source}


def _save_execution_mode(body: object) -> dict:
    if not isinstance(body, dict) or "mode" not in body or body.keys() - {"member", "mode"}:
        raise ValueError("请求必须包含 mode，可选 member")
    mode = body["mode"]
    member = body.get("member")
    if member is None or member == "":
        team = config.load_team()
        quota.set_execution_mode(mode)
        modes = quota.execution_modes(team)
        return {**_execution_mode_fields(modes.mode), "member_modes": [
            {"id": key, **_member_mode_fields(modes, key)}
            for key, entry in team["members"].items() if not entry.get("hidden")
        ]}
    if not isinstance(mode, str):
        raise ValueError("mode 必须是字符串")
    quota.set_member_execution_mode(member, mode)
    modes = quota.execution_modes(config.load_team())
    return {"member": member, **_execution_mode_fields(modes.mode), **_member_mode_fields(modes, member)}


def build_overview_payload(*, day: str | None = None, runs_limit: int = 30, live_lines: int = 40,
                           view: str | None = None, _keys: tuple | None = None) -> dict:
    if view not in (None, "pill"):
        raise ValueError("invalid view")
    static_key, modes = _keys if _keys is not None else _overview_keys()
    aggregate = _static_aggregate(day, static_key)
    if _keys is None:
        aggregate = copy.deepcopy(aggregate)
    team = config.load_team() if _keys is None else _overview_team(_stamp(config.TEAM_FILE))
    active_pm = config.resolve_active_pm(team, required=False)
    quota_snap = quota.list_cooldowns(prune=False)
    cooldowns = quota_snap.get("active") if isinstance(quota_snap.get("active"), Mapping) else {}
    dynamic_low = quota_snap.get("low_quota") if isinstance(quota_snap.get("low_quota"), Mapping) else {}
    member_modes = quota_snap.get("member_modes") if isinstance(quota_snap.get("member_modes"), Mapping) else {}
    dynamic_paused = quota_snap.get("paused_members") if isinstance(quota_snap.get("paused_members"), Mapping) else {}
    paused_map = quota.effective_paused_members(team, dynamic_paused=dict(dynamic_paused))
    low_map = quota.effective_low_quota(team, dynamic_low=dict(dynamic_low))
    current_now = quota._now(None)
    official_quotas = provider_quota.get_cached_quotas()
    availability = quota.member_availability(
        team,
        now=current_now,
        cooldowns=dict(cooldowns),
        dynamic_low=dict(dynamic_low),
        dynamic_paused=dict(dynamic_paused),
        official_quotas=official_quotas,
    )
    summary = aggregate["budget"]
    by_member = summary.get("by_member") if isinstance(summary.get("by_member"), Mapping) else {}
    acceptance_by_member = (
        summary.get("acceptance", {}).get("by_member")
        if isinstance(summary.get("acceptance"), Mapping) else {}
    )
    if not isinstance(acceptance_by_member, Mapping):
        acceptance_by_member = {}
    limits = team.get("budget") if isinstance(team.get("budget"), Mapping) else {}
    target_day = day or budget.today()
    agy_rows = _antigravity_recent_usage_rows()
    agy_today_stats: dict[str, int] = {
        "calls": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "uncached_input_tokens": 0,
        "output_tokens": 0,
        "cache_measured_input_tokens": 0,
        "cache_measured_cached_tokens": 0,
    }
    for _ts, row_day, uncached, cached, output in agy_rows:
        if row_day == target_day:
            agy_today_stats["calls"] += 1
            agy_today_stats["uncached_input_tokens"] += uncached
            agy_today_stats["cached_input_tokens"] += cached
            agy_today_stats["input_tokens"] += uncached + cached
            agy_today_stats["output_tokens"] += output
            agy_today_stats["cache_measured_input_tokens"] += uncached + cached
            agy_today_stats["cache_measured_cached_tokens"] += cached
    members = []
    for key, entry in team["members"].items():
        if entry.get("hidden") is True:
            continue
        base_stats = dict(by_member.get(key) or {})
        if key == "antigravity" and agy_today_stats["calls"] > 0:
            for field, val in agy_today_stats.items():
                base_stats[field] = int(base_stats.get(field) or 0) + val
        member_today = _member_today(
            base_stats,
            acceptance_by_member.get(key) or {},
        )
        cooldown = cooldowns.get(key)
        member_avail = availability.get(key) or {}
        quota_src = config.resolve_quota_source(key, team)
        if (cooldown is None and quota_src is not None
                and member_avail.get("state") == "cooldown"
                and member_avail.get("source") == "shared_cooldown"):
            parent_cd = cooldowns[quota_src]
            cooldown = {
                "reset_at": member_avail.get("available_at"),
                "reason": member_avail.get("reason"),
                "recorded_at": parent_cd.get("recorded_at"),
            }
        low_info = low_map.get(key)
        mode_raw = member_modes.get(key)
        q_slot, pm_slot = (
            quota.extract_member_mode_slots(key, mode_raw)
            if isinstance(mode_raw, Mapping)
            else (None, None)
        )
        primary_slot = q_slot or pm_slot
        if primary_slot is not None:
            active_mode: dict[str, object] | None = {
                "mode": primary_slot.get("mode"),
                "reset_at": primary_slot.get("reset_at"),
                "fallback_mode": primary_slot.get(
                    "fallback_mode",
                    "pm_only" if primary_slot.get("mode") == "direct_author" else "cost_effective",
                ),
            }
            if q_slot is not None and pm_slot is not None:
                active_mode["pm_mode"] = {
                    "mode": pm_slot.get("mode"),
                    "reset_at": pm_slot.get("reset_at"),
                    "fallback_mode": pm_slot.get("fallback_mode", "pm_only"),
                }
        else:
            active_mode = None
        official_info = (official_quotas.get(key) or official_quotas.get(quota_src) or
                         (official_quotas.get("antigravity") if key == "agy_worker" else None))
        p_info = paused_map.get(key)
        is_paused = p_info is not None
        paused_reason = (p_info["reason"] or None) if p_info is not None else None
        pause_source = p_info["source"] if p_info is not None else None
        members.append({
            "id": key, "name": entry.get("name") or key, "family": entry.get("family"),
            "paused": is_paused, "paused_reason": paused_reason,
            "pause_source": pause_source, "hidden": bool(entry.get("hidden") is True),
            "cooldown": cooldown,
            "low_quota": low_info,
            "active_mode": active_mode,
            **_member_mode_fields(modes, key),
            "availability": availability.get(key),
            "is_pm": key == active_pm,
            "today": member_today,
            "quota": _member_quota(
                key, entry, cooldown, limits, member_today,
                low_quota=low_info, official_quota=official_info,
                paused=is_paused, now=current_now,
            ),
        })
    runs = monitor.list_runs(limit=runs_limit)
    for run in runs:
        if run.get("status") == "queued_for_lock":
            # The HUD consumes this payload and uses "running" for active runs.
            run["raw_status"] = "queued_for_lock"
            if run.get("pid_alive") is not False:
                run["status"] = "running"
        run["tokens"] = budget._normalize_usage(run.get("usage"))
    token_timeline = aggregate["token_timeline"]
    if agy_rows:
        token_timeline = _add_transcript_usage(copy.deepcopy(token_timeline), agy_rows)
    payload = {
        "ok": True, "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        **_execution_mode_fields(modes.mode),
        "active_pm": active_pm, "members": members, "runs": runs,
        **aggregate,
        "token_timeline": token_timeline,
        "live_tail": _live_tail(live_lines),
    }
    if view == "pill":
        return json.loads(_pill_bytes(payload, len(_json_bytes(payload))))
    payload["routing_summary"] = _routing_overview(payload["board"], team)
    return payload


_TIMELINE_TIMESTAMP_FIELDS = ("finished_at", "started_at", "recorded_at", "ts")


def _parse_timeline_timestamp(value: object) -> datetime | None:
    """Parse a ledger timestamp and normalize it into the local timezone."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value)).astimezone()
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    candidate = text
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        for fmt in (
            "%Y-%m-%dT%H:%M:%S%z",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%d %H:%M:%S%z",
            "%Y-%m-%d %H:%M:%S",
        ):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    try:
        return parsed.astimezone()
    except (OverflowError, OSError, ValueError):
        return None


def _attempt_timestamp(attempt: Mapping) -> datetime | None:
    for field in _TIMELINE_TIMESTAMP_FIELDS:
        parsed = _parse_timeline_timestamp(attempt.get(field))
        if parsed is not None:
            return parsed
    return None


def _timeline_canonical_member(raw: object, team: Mapping | None) -> str:
    member = str(raw).strip() if raw is not None else ""
    if not member:
        member = "unknown"
    if isinstance(team, Mapping):
        try:
            return config.resolve_member_id(member, dict(team))
        except ValueError:
            pass
    for suffix in ("_ro", "_rw"):
        if member.endswith(suffix) and len(member) > len(suffix):
            return member[: -len(suffix)]
    return member


def _empty_timeline_bucket(hour: datetime) -> dict:
    return {
        "hour": hour.strftime("%Y-%m-%dT%H:%M"),
        "label": hour.strftime("%H:%M"),
        "tokens": 0,
        "cached": 0,
        "uncached": 0,
        "output": 0,
        "calls": 0,
    }


def _timeline_token_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if value < 0 or value != value:
        return 0
    return int(value)


def _build_token_timeline(
    snapshot: Mapping,
    *,
    now: datetime | None = None,
    extra_antigravity_rows: list[tuple[float, str, int, int, int]] | None = None,
) -> dict:
    """Build a read-only 24-hour hourly token timeline from a ledger snapshot."""
    local_now = (now if isinstance(now, datetime) else datetime.now()).astimezone()
    current_hour = local_now.replace(minute=0, second=0, microsecond=0)
    window_start = current_hour - timedelta(hours=23)
    hours = [window_start + timedelta(hours=offset) for offset in range(24)]
    index_by_hour = {hour: index for index, hour in enumerate(hours)}
    buckets = [_empty_timeline_bucket(hour) for hour in hours]
    member_buckets: dict[str, list[dict]] = {}
    try:
        team = config.load_team()
    except (OSError, ValueError, TypeError):
        team = None
    attempts = snapshot.get("attempts") if isinstance(snapshot, Mapping) else None
    if not isinstance(attempts, list):
        attempts = []
    for attempt in attempts:
        if not isinstance(attempt, Mapping) or budget.is_placeholder_attempt(attempt):
            continue
        if attempt.get("outcome") == "running" and (
            attempt.get("estimated") or not (
                attempt.get("input_complete") is True
                or any(_timeline_token_int(attempt.get(key)) for key in budget._TOKEN_KEYS)
            )
        ):
            continue
        timestamp = _attempt_timestamp(attempt)
        if timestamp is None:
            continue
        hour = timestamp.replace(minute=0, second=0, microsecond=0)
        bucket_index = index_by_hour.get(hour)
        if bucket_index is None:
            continue
        member = _timeline_canonical_member(
            attempt.get("member") or attempt.get("worker"), team
        )
        input_tokens = _timeline_token_int(attempt.get("input_tokens"))
        output_tokens = _timeline_token_int(attempt.get("output_tokens"))
        cached = _timeline_token_int(attempt.get("cached_input_tokens"))
        uncached = _timeline_token_int(attempt.get("uncached_input_tokens"))
        tokens = input_tokens + output_tokens
        rows = member_buckets.get(member)
        if rows is None:
            rows = [_empty_timeline_bucket(hour_value) for hour_value in hours]
            member_buckets[member] = rows
        for target in (buckets[bucket_index], rows[bucket_index]):
            target["tokens"] += tokens
            target["cached"] += cached
            target["uncached"] += uncached
            target["output"] += output_tokens
            target["calls"] += 1
    agy_timeline_rows = (
        extra_antigravity_rows
        if extra_antigravity_rows is not None
        else _antigravity_recent_usage_rows(now=local_now)
    )
    by_member = {
        member: {
            "total_tokens": sum(bucket["tokens"] for bucket in member_hourly),
            "total_calls": sum(bucket["calls"] for bucket in member_hourly),
            "buckets": member_hourly,
        }
        for member, member_hourly in sorted(member_buckets.items())
    }
    timeline = {
        "bucket_minutes": 60,
        "window_hours": 24,
        "total_tokens": sum(bucket["tokens"] for bucket in buckets),
        "total_calls": sum(bucket["calls"] for bucket in buckets),
        "buckets": buckets,
        "by_member": by_member,
    }
    return _add_transcript_usage(timeline, agy_timeline_rows)


def _add_transcript_usage(timeline: dict, rows: list) -> dict:
    if not rows:
        return timeline
    buckets = timeline["buckets"]
    member = timeline["by_member"].setdefault("antigravity", {
        "total_tokens": 0, "total_calls": 0,
        "buckets": [dict(b, tokens=0, cached=0, uncached=0, output=0, calls=0) for b in buckets],
    })
    indices = {bucket["hour"]: i for i, bucket in enumerate(buckets)}
    for ts, _, uncached, cached, output in rows:
        index = indices.get(datetime.fromtimestamp(ts).strftime("%Y-%m-%dT%H:00"))
        if index is None:
            continue
        tokens = uncached + cached + output
        for target in (timeline, member):
            target["total_calls"] += 1
            target["total_tokens"] += tokens
            bucket = target["buckets"][index]
            bucket["tokens"] += tokens
            bucket["cached"] += cached
            bucket["uncached"] += uncached
            bucket["output"] += output
            bucket["calls"] += 1
    return timeline


def _task_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[\w-][\w.-]{0,159}", value):
        raise ValueError("任务编号无效")
    return value


_HISTORY_RANGE_MODES = frozenset({"today", "day", "7d", "30d", "all"})
_HISTORY_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _validate_history_day(value: object) -> str:
    if not isinstance(value, str) or not _HISTORY_DAY_RE.fullmatch(value):
        raise ValueError("日期格式无效，应为 YYYY-MM-DD")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise ValueError("日期格式无效，应为 YYYY-MM-DD") from None
    return value


def _history_row_day(row: Mapping) -> str | None:
    raw_day = row.get("day")
    if isinstance(raw_day, str) and _HISTORY_DAY_RE.fullmatch(raw_day):
        try:
            datetime.strptime(raw_day, "%Y-%m-%d")
            return raw_day
        except ValueError:
            pass
    ts = _attempt_timestamp(row)
    if ts is not None:
        return ts.strftime("%Y-%m-%d")
    return None


def _date_range_inclusive(start_str: str, end_str: str) -> list[str]:
    start_date = datetime.strptime(start_str, "%Y-%m-%d").date()
    end_date = datetime.strptime(end_str, "%Y-%m-%d").date()
    days = (end_date - start_date).days
    return [(start_date + timedelta(days=offset)).isoformat() for offset in range(days + 1)]


def build_history_payload(
    *,
    range_mode: str | None = None,
    day: str | None = None,
    today: str | None = None,
) -> dict:
    raw_range = range_mode.strip() if isinstance(range_mode, str) else range_mode
    raw_day = day.strip() if isinstance(day, str) else day
    has_range = raw_range is not None and raw_range != ""
    has_day = raw_day is not None and raw_day != ""
    if not has_range:
        mode = "day" if has_day else "today"
    else:
        mode = str(raw_range)
    if mode not in _HISTORY_RANGE_MODES:
        raise ValueError("不支持的时间范围")
    day_str = _validate_history_day(str(raw_day)) if has_day else None
    if mode == "day" and day_str is None:
        raise ValueError("按日查询必须提供 day 参数")
    if mode != "day" and day_str is not None:
        raise ValueError("仅 range=day 允许指定 day 参数")
    if today is not None and today != "":
        today_str = _validate_history_day(today)
    else:
        today_str = _validate_history_day(budget.today())

    snapshot = budget.ledger_snapshot()
    raw_attempts = snapshot.get("attempts") if isinstance(snapshot, Mapping) else None
    raw_acceptances = snapshot.get("acceptances") if isinstance(snapshot, Mapping) else None
    attempts_list = raw_attempts if isinstance(raw_attempts, list) else []
    acceptances_list = raw_acceptances if isinstance(raw_acceptances, list) else []

    attempts_by_day: dict[str, list[dict]] = {}
    acceptances_by_day: dict[str, list[dict]] = {}
    all_days_set: set[str] = set()

    for row in attempts_list:
        if not isinstance(row, Mapping):
            continue
        row_day = _history_row_day(row)
        if row_day is None:
            continue
        all_days_set.add(row_day)
        attempts_by_day.setdefault(row_day, []).append(dict(row, day=row_day))

    for row in acceptances_list:
        if not isinstance(row, Mapping):
            continue
        row_day = _history_row_day(row)
        if row_day is None:
            continue
        all_days_set.add(row_day)
        acceptances_by_day.setdefault(row_day, []).append(dict(row, day=row_day))

    available_days = sorted(all_days_set, reverse=True)
    available_day_stats = []
    for d in available_days:
        calls = 0
        total_tokens = 0
        for row in attempts_by_day.get(d, ()):
            if row.get("cached") or budget.is_placeholder_attempt(row):
                continue
            calls += 1
            total_tokens += _timeline_token_int(row.get("input_tokens")) + _timeline_token_int(
                row.get("output_tokens")
            )
        available_day_stats.append({
            "day": d,
            "calls": calls,
            "total_tokens": total_tokens,
        })

    today_date = datetime.strptime(today_str, "%Y-%m-%d").date()
    if mode == "today":
        selected_days = [today_str]
    elif mode == "day":
        assert day_str is not None
        selected_days = [day_str]
    elif mode == "7d":
        selected_days = [(today_date - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    elif mode == "30d":
        selected_days = [(today_date - timedelta(days=i)).isoformat() for i in range(29, -1, -1)]
    else:
        selected_days = sorted(available_days) if available_days else [today_str]
    selected_day_set = set(selected_days)

    if mode in ("7d", "30d"):
        daily_days = list(selected_days)
    elif mode == "all":
        if available_days:
            min_day = available_days[-1]
            max_day = available_days[0]
            span = (
                datetime.strptime(max_day, "%Y-%m-%d").date()
                - datetime.strptime(min_day, "%Y-%m-%d").date()
            ).days
            if span <= 31:
                daily_days = _date_range_inclusive(min_day, max_day)
            else:
                daily_days = sorted(available_days)
        else:
            daily_days = [today_str]
    else:
        target_day = today_str if mode == "today" else day_str
        assert target_day is not None
        recent_7 = {(today_date - timedelta(days=i)).isoformat() for i in range(6, -1, -1)}
        merged = sorted(recent_7 | all_days_set | {target_day})
        if len(merged) > 14:
            idx = merged.index(target_day)
            start = max(0, idx - 6)
            end = start + 14
            if end > len(merged):
                end = len(merged)
                start = max(0, end - 14)
            daily_days = merged[start:end]
        else:
            daily_days = merged

    attempt_index = router._attempt_index(snapshot)
    daily = []
    for d in daily_days:
        day_attempts = attempts_by_day.get(d, [])
        day_acceptances = acceptances_by_day.get(d, [])
        day_summary = budget._summarize_attempts(day_attempts, d)
        day_totals = day_summary["totals"]
        day_acc = budget._summarize_acceptances(day_acceptances, None)
        day_report = router.cost_efficiency_report(
            day=d,
            snapshot={"attempts": day_attempts, "acceptances": day_acceptances},
            attempt_index=attempt_index,
        )
        in_tok = int(day_totals.get("input_tokens") or 0)
        cached_tok = int(day_totals.get("cached_input_tokens") or 0)
        uncached_tok = int(day_totals.get("uncached_input_tokens") or 0)
        out_tok = int(day_totals.get("output_tokens") or 0)
        cache_in = int(day_totals.get("cache_measured_input_tokens") or 0)
        cache_hit = int(day_totals.get("cache_measured_cached_tokens") or 0)
        daily.append({
            "day": d,
            "calls": int(day_totals.get("calls") or 0),
            "estimated_calls": int(day_totals.get("estimated_calls") or 0),
            "input_tokens": in_tok,
            "uncached_input_tokens": uncached_tok,
            "cached_input_tokens": cached_tok,
            "output_tokens": out_tok,
            "total_tokens": in_tok + out_tok,
            "cache_hit_ratio": round(cache_hit / cache_in, 4) if cache_in > 0 else None,
            "total_tasks": day_report["total_tasks"],
            "passed_tasks": day_report["passed_tasks"],
            "first_pass_tasks": day_report["first_pass_tasks"],
            "first_pass_rate": day_report["first_pass_rate"],
            "avg_rework_rounds": day_report["avg_rework_rounds"],
            "acceptance_passed": day_acc["passed"],
            "acceptance_failed": day_acc["failed"],
            "pass_rate": day_acc["pass_rate"],
            "selected": True if mode == "all" else (d in selected_day_set),
        })

    scoped_attempts: list[dict] = []
    scoped_acceptances: list[dict] = []
    for d in selected_days:
        scoped_attempts.extend(attempts_by_day.get(d, ()))
        scoped_acceptances.extend(acceptances_by_day.get(d, ()))

    scope_day_key = (
        today_str
        if mode == "today"
        else (day_str if mode == "day" else f"{selected_days[0]}..{selected_days[-1]}")
    )
    summary = budget._summarize_attempts(scoped_attempts, scope_day_key)
    summary["acceptance"] = budget._summarize_acceptances(scoped_acceptances, None)
    report = router.cost_efficiency_report(
        day=selected_days[0] if mode in ("today", "day") else None,
        snapshot={"attempts": scoped_attempts, "acceptances": scoped_acceptances},
        attempt_index=attempt_index,
    )

    label_map = {
        "today": f"今日 ({today_str})",
        "day": f"单日 {day_str}",
        "7d": "近 7 天",
        "30d": "近 30 天",
        "all": "全部累计",
    }
    scope = {
        "mode": mode,
        "day": today_str if mode == "today" else (day_str if mode == "day" else None),
        "label": label_map[mode],
        "start_day": selected_days[0],
        "end_day": selected_days[-1],
        "day_count": len(selected_days),
        "is_today": (mode == "today") or (mode == "day" and day_str == today_str),
        "today": today_str,
    }
    return {
        "ok": True,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": scope,
        "available_days": available_days,
        "available_day_stats": available_day_stats,
        "daily": daily,
        "summary": summary,
        "report": report,
    }


def _routing_detail(task_id, team=None):
    folder = pm.ROOT / "tasks" / _task_id(task_id)
    data = contract.read(folder, team) or {}
    route = data.get("route") or {}
    history = data.get("handoff_history", [])
    summary = {k: route.get(k) for k in ("author", "reviewer", "mode", "reason_code")} if route else {}
    if summary:
        summary["handoffs"] = len(history)
        summary["score"] = ((route.get("score_breakdown") or {}).get("recommended") or {}).get("score")
    return dict(routing_summary=summary, score_breakdown=route.get("score_breakdown"), handoff_history=history)


def _routing_overview(board, team):
    summary = {}
    for row in board:
        task_id = row["task_id"]
        try:
            detail = _routing_detail(task_id, team)
        except (ValueError, OSError):
            summary[task_id] = dict(error="invalid contract")
            continue
        if detail["routing_summary"]:
            summary[task_id] = detail["routing_summary"]
    return summary


def build_task_detail_payload(task_id: str) -> dict:
    _task_id(task_id)
    snapshot = budget.ledger_snapshot(task_id=task_id)
    attempts = snapshot["attempts"]
    acceptances = snapshot["acceptances"]
    path = pm.ROOT / "tasks" / task_id / "brief.md"
    brief = thread = None
    if not any(p.is_symlink() for p in (path.parent.parent, path.parent, path)) and path.is_file():
        brief = path.read_text(encoding="utf-8")
        if brief:
            thread = pm.export_thread(task_id, snapshot)["content"]
    try:
        resume = cli.resume_task(task_id, dry_run=True)
    except (ValueError, OSError):
        resume = None
    return {
        "ok": True, "task_id": task_id, "brief": brief, "attempts": attempts,
        "acceptances": acceptances, "thread": thread, "resume": resume, **_routing_detail(task_id),
    }


_LOCAL = r"(?:127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?"


def validate_local_write_request(headers: Mapping[str, str]) -> None:
    fields = {}
    for key, value in headers.items():
        name = key.lower()
        if name in ("host", "origin", "sec-fetch-site"):
            if name in fields:
                raise PermissionError("请求来源不唯一")
            fields[name] = value
    for name, pattern in (("host", _LOCAL), ("origin", r"https?://" + _LOCAL)):
        if name == "origin" and name not in fields:
            continue
        match = re.fullmatch(pattern, fields.get(name, ""), re.ASCII | re.IGNORECASE)
        if not match or (match[1] and not 1 <= int(match[1]) <= 65535):
            raise PermissionError("仅接受本机请求")
    if fields.get("sec-fetch-site", "none") not in ("same-origin", "none"):
        raise PermissionError("拒绝跨站请求")


def _stamp(path: Path) -> tuple:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return path, None
    return path, stat.st_ino, stat.st_mtime_ns, stat.st_size


@lru_cache(maxsize=1)
def _overview_team(stamp: tuple) -> dict:
    return config.load_team()


def _overview_keys() -> tuple[tuple, quota.ExecutionModes]:
    team_stamp = _stamp(config.TEAM_FILE)
    team = _overview_team(team_stamp)
    now = datetime.now().astimezone()
    windows = tuple((key, window["window"]) for key, entry in team["members"].items()
                    if (window := quota.active_avoid_window(entry, now=now)))
    try:
        state = quota.list_cooldowns(prune=False, now=now)
    except (OSError, ValueError, TypeError):
        state = {}
    static = (
        _stamp(budget.ledger_path()), _stamp(quota._path(None)), team_stamp,
        _stamp(pm.ROOT / "tasks"), budget.today(),
        json.dumps(state, sort_keys=True), (provider_quota.cache_signature(), tuple(
            (name, row.get("balance_amount"), row.get("balance_currency"), row.get("balance_cap"), row.get("source"))
            for name, row in sorted(provider_quota.get_cached_quotas().items())
        )),
        (os.environ.get("COWORK_ACTIVE_PM"), sessions.get_active_main(), windows),
        now.strftime("%Y-%m-%dT%H"),
    )
    return static, quota.execution_modes(team, now=now, low_quota=state.get("low_quota", {}))


def _signature() -> tuple:
    runs = _stamp(monitor._monitor_dir() / "runs.json"), monitor.running_liveness_signature()
    static, modes = _overview_keys()
    return (*static, runs, _antigravity_transcript_signature(), modes)


def _json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _pick(row: Mapping, keys: str) -> dict:
    return {key: row[key] for key in keys.split() if row.get(key) is not None}


def _pill_bytes(payload: dict, full_size: int, *, stream: bool = False) -> bytes:
    limit = max(6144, (full_size - 1) // 10)
    view = {key: payload[key] for key in ("ok", "active_pm", "generated_at", "execution_mode", "execution_mode_label")}
    view["report"] = _pick(payload["report"], "ok cache_hit_ratio total_input_tokens total_cached_input_tokens "
                           "total_uncached_input_tokens first_pass_rate total_calls")
    usage = "input_tokens cached_input_tokens uncached_input_tokens output_tokens"
    budget_data = payload["budget"]
    view["budget"] = {"day": budget_data["day"], "totals": _pick(budget_data["totals"], "calls " + usage)}
    if stream:
        view.update(_pick(payload, "members token_timeline runs live_tail"))
        return _json_bytes(view)
    members = view["members"] = []
    for item in payload["members"]:
        row = _pick(item, "id name family paused paused_reason is_pm effective_execution_mode "
                          "effective_execution_mode_label execution_mode_source")
        row["execution_mode_override"] = item["execution_mode_override"]
        row["today"] = {k: v for k, v in item["today"].items() if v is not None}
        row["quota"] = _pick(item["quota"], "state remaining_ratio cap_dimension used cap soft_limit balance_amount "
                             "balance_currency balance_cap cooldown_reset_at cooldown_recorded_at cooldown_reason")
        if item.get("cooldown"):
            row["cooldown"] = _pick(item["cooldown"], "reset_at reason recorded_at")
        for part in (row, row["quota"], row.get("cooldown", {})):
            for key in ("paused_reason", "reason", "cooldown_reason"):
                if key in part:
                    part[key] = part[key][:100]
        members.append(row)
    timeline = view["token_timeline"] = dict(payload["token_timeline"])
    timeline["by_member"] = dict(timeline["by_member"])
    for key, series in timeline["by_member"].items():
        timeline["by_member"][key] = dict(series, buckets=[
            {k: v for k, v in b.items() if v and k not in ("hour", "label")} for b in series["buckets"]
        ])
    runs = view["runs"] = []
    recent = 0
    for item in payload["runs"]:
        if item.get("status") != "running":
            if recent >= 3:
                continue
            recent += 1
        row = _pick(item, "attempt_id session_id raw_status task_id member worker worker_member role mode model "
                    "effort status outcome pid pid_alive started_at started_ts updated_at updated_ts last_event "
                    "duration_ms error ended_at")
        for key in ("usage", "tokens"):
            if isinstance(item.get(key), Mapping):
                row[key] = _pick(item[key], usage)
        for key in ("last_event", "error"):
            if key in row:
                row[key] = row[key][:120]
        runs.append(row)
    view["live_tail"] = [line[-160:] for line in payload["live_tail"][-4:]]
    data = _json_bytes(view)
    if len(data) <= limit:
        return data
    timeline["buckets"] = [{k: v for k, v in b.items() if v and k != "hour"} for b in timeline["buckets"]]
    for member in members:
        member["today"] = {k: v for k, v in member["today"].items() if v}
    data = _json_bytes(view)
    if len(data) <= limit:
        return data
    for series in timeline["by_member"].values():
        series.pop("buckets")
    view["live_tail"] = view["live_tail"][-1:]
    view["runs"] = [_pick(r, "attempt_id member worker task_id role status pid_alive updated_ts tokens")
                    for r in runs if r.get("status") == "running"]
    data = _json_bytes(view)
    if len(data) <= limit:
        return data
    timeline["by_member"] = {}
    for member in members:
        member.pop("today")
        member.pop("paused_reason", None)
        member["quota"] = _pick(member["quota"], "state remaining_ratio")
    view["runs"] = [_pick(r, "attempt_id member status pid_alive") for r in view["runs"]]
    data = _json_bytes(view)
    if len(data) <= limit:
        return data
    for key in ("live_tail", "runs", "members"):
        while view[key] and len(data) > limit:
            view[key].pop()
            data = _json_bytes(view)
    if len(data) > limit:
        raise ValueError("pill summary exceeds size limit")
    return data


class _OverviewSnapshot:
    def __init__(self, signature: tuple, previous: _OverviewSnapshot | None = None):
        self.signature = signature
        modes = signature[-1]
        if previous is None:
            self.payload = build_overview_payload(_keys=(signature[:-3], modes), live_lines=0)
        else:
            self.payload = {**previous.payload, **_execution_mode_fields(modes.mode),
                            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                            "members": [{**m, **_member_mode_fields(modes, m["id"])} for m in previous.payload["members"]]}
        self.payload.pop("live_tail")
        self.routing_size = len(_json_bytes({"routing_summary": self.payload["routing_summary"]})) - 1
        self.prefix = _json_bytes(self.payload)[:-1] + b',"live_tail":'
        self.version = None

    def refresh(self, log_stamp: tuple) -> None:
        version = self.signature, log_stamp
        if self.version != version:
            tail = self.payload["live_tail"] = _live_tail(40)
            self.body = self.prefix + _json_bytes(tail) + b"}"
            self.event = "event: overview\ndata: " + self.body.decode() + "\n\n"
            self.pill = None
            self.pill_event = None
            self.version = version


_OVERVIEW_CACHE: _OverviewSnapshot | None = None


def _shared_overview(view: str | None = None):
    global _OVERVIEW_CACHE
    with _OVERVIEW_LOCK:
        signature = _signature()
        while _OVERVIEW_CACHE is None or _OVERVIEW_CACHE.signature != signature:
            if _OVERVIEW_CACHE is not None and _OVERVIEW_CACHE.signature[:-1] == signature[:-1]:
                _OVERVIEW_CACHE = _OverviewSnapshot(signature, _OVERVIEW_CACHE)
                break
            candidate = _OverviewSnapshot(signature)
            current = _signature()
            if current == signature:
                _OVERVIEW_CACHE = candidate
            signature = current
        snapshot = _OVERVIEW_CACHE
        snapshot.refresh(_stamp(monitor._monitor_dir() / "live.log"))
        if view == "stream":
            return snapshot.version, snapshot.event
        if view == "pill_stream":
            if snapshot.pill_event is None:
                body = _pill_bytes(snapshot.payload, len(snapshot.body) - snapshot.routing_size, stream=True)
                snapshot.pill_event = "event: overview\ndata: " + body.decode() + "\n\n"
            return snapshot.version, snapshot.pill_event
        if view == "pill":
            if snapshot.pill is None:
                snapshot.pill = _pill_bytes(snapshot.payload, len(snapshot.body) - snapshot.routing_size)
            return snapshot.pill
        return snapshot.body


async def _events(request, listeners: set[asyncio.Event], view: str = "stream"):
    previous = None
    last_sent = time.monotonic()
    changed = asyncio.Event()
    listeners.add(changed)
    try:
        while not await request.is_disconnected():
            changed.clear()
            version, event = await asyncio.to_thread(_shared_overview, view)
            if previous != version:
                previous = version
                last_sent = time.monotonic()
                yield event
            elif time.monotonic() - last_sent >= 15:
                last_sent = time.monotonic()
                yield ": ping\n\n"
            try:
                await asyncio.wait_for(changed.wait(), 1.0)
            except asyncio.TimeoutError:
                pass
    finally:
        listeners.discard(changed)


def register_routes(mcp_server, *, start_poller: bool = False) -> None:
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

    if start_poller:
        provider_quota.ensure_poller_started()
    no_store = {"Cache-Control": "no-store"}
    listeners: set[asyncio.Event] = set()

    @mcp_server.custom_route("/", methods=["GET"])
    async def home(request: Request):
        return RedirectResponse(url="/dashboard", status_code=302)

    @mcp_server.custom_route("/dashboard", methods=["GET"])
    async def dashboard(request: Request):
        path = Path(__file__).with_suffix(".html")
        return HTMLResponse(await asyncio.to_thread(path.read_text, encoding="utf-8"), headers={
            **no_store, "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; "
                                       "style-src 'unsafe-inline'; connect-src 'self'; img-src data:; "
                                       "frame-ancestors 'none'; base-uri 'none'",
        })

    @mcp_server.custom_route("/compendium", methods=["GET"])
    async def compendium(request: Request):
        path = config.ROOT / "reports" / "compendium-visualization.html"
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            return HTMLResponse("团队图谱尚未生成", status_code=404)
        return HTMLResponse(await asyncio.to_thread(path.read_text, encoding="utf-8"), headers=no_store)

    @mcp_server.custom_route("/api/overview", methods=["GET"])
    async def overview(request: Request):
        views = request.query_params.getlist("view")
        if views and views != ["pill"]:
            return JSONResponse({"ok": False, "reason": "invalid view"}, status_code=400, headers=no_store)
        body = await asyncio.to_thread(_shared_overview, "pill" if views else None)
        return Response(body, media_type="application/json", headers=no_store)

    @mcp_server.custom_route("/api/history", methods=["GET"])
    async def history(request: Request):
        range_mode = request.query_params.get("range") or None
        day = request.query_params.get("day") or None
        try:
            data = await asyncio.to_thread(
                build_history_payload, range_mode=range_mode, day=day
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "reason": str(exc)}, status_code=400, headers=no_store)
        return JSONResponse(data, headers=no_store)

    @mcp_server.custom_route("/api/tasks/{task_id:path}", methods=["GET"])
    async def detail(request: Request):
        try:
            data = await asyncio.to_thread(build_task_detail_payload, request.path_params["task_id"])
        except ValueError as exc:
            return JSONResponse({"ok": False, "reason": str(exc)}, status_code=400)
        return JSONResponse(data, headers=no_store)

    @mcp_server.custom_route("/api/stream", methods=["GET"])
    @mcp_server.custom_route("/api/pill/stream", methods=["GET"])
    async def stream(request: Request):
        view = "pill_stream" if request.url.path == "/api/pill/stream" else "stream"
        return StreamingResponse(_events(request, listeners, view), media_type="text/event-stream",
                                 headers={**no_store, "X-Accel-Buffering": "no"})

    @mcp_server.custom_route("/api/execution-mode", methods=["POST"])
    async def execution_mode(request: Request):
        try:
            validate_local_write_request(request.headers)
        except PermissionError as exc:
            return JSONResponse({"ok": False, "reason": str(exc)}, status_code=403, headers=no_store)
        try:
            fields = await asyncio.to_thread(_save_execution_mode, await request.json())
        except ValueError as exc:
            return JSONResponse({"ok": False, "reason": str(exc)}, status_code=400, headers=no_store)
        except OSError:
            return JSONResponse({"ok": False, "reason": "执行模式保存失败"}, status_code=500, headers=no_store)
        for listener in listeners:
            listener.set()
        return JSONResponse({"ok": True, **fields}, headers=no_store)

    @mcp_server.custom_route("/api/member-pause", methods=["POST"])
    async def member_pause(request: Request):
        try:
            validate_local_write_request(request.headers)
        except PermissionError as exc:
            return JSONResponse({"ok": False, "reason": str(exc)}, status_code=403, headers=no_store)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("请求必须是 JSON 对象")
            member = body.get("member")
            if not isinstance(member, str) or not member.strip():
                raise ValueError("member 必须是非空字符串")
            action_raw = body.get("action", "toggle")
            if not isinstance(action_raw, str) or (act := action_raw.strip().lower()) not in ("pause", "resume", "toggle"):
                raise ValueError("action 必须是 pause、resume 或 toggle")
            reason_raw = body.get("reason", "")
            if reason_raw is None:
                reason_str = ""
            elif isinstance(reason_raw, str):
                reason_str = reason_raw
            else:
                raise ValueError("reason 必须是字符串")
            force = body.get("force", False)
            if not isinstance(force, bool):
                raise ValueError("force 必须是布尔值")
            if act == "pause":
                data = await asyncio.to_thread(quota.pause_member, member, reason_str, force=force)
            elif act == "resume":
                data = await asyncio.to_thread(quota.resume_member, member)
            else:
                data = await asyncio.to_thread(quota.toggle_member, member, reason_str, force=force)
        except (ValueError, OSError, RuntimeError) as exc:
            return JSONResponse({"ok": False, "reason": str(exc)}, status_code=400, headers=no_store)
        return JSONResponse(data, headers=no_store)

    @mcp_server.custom_route("/api/resume", methods=["POST"])
    @mcp_server.custom_route("/api/watch", methods=["POST"])
    @mcp_server.custom_route("/api/cleanup", methods=["POST"])
    async def write(request: Request):
        try:
            validate_local_write_request(request.headers)
        except PermissionError as exc:
            return JSONResponse({"ok": False, "reason": str(exc)}, status_code=403)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("请求必须是 JSON 对象")
            cleanup = request.url.path.endswith("/cleanup")
            dry_run = body.get("dry_run", cleanup)
            if not isinstance(dry_run, bool):
                raise ValueError("dry_run 必须是布尔值")
            if cleanup:
                data = await asyncio.to_thread(cli.cleanup_state, stale_hours=body.get("stale_hours", 2.0),
                                               dry_run=dry_run)
            else:
                member = body.get("member")
                if member is not None and (not isinstance(member, str) or not member.strip()):
                    raise ValueError("成员名无效")
                attempt_id = body.get("attempt_id")
                if "attempt_id" in body and (not isinstance(attempt_id, str) or not attempt_id.strip()):
                    raise ValueError("attempt_id 必须是非空字符串")
                options = dict(member=member, attempt_id=attempt_id, dry_run=dry_run)
                if request.url.path.endswith("/watch"):
                    task_id = _task_id(body["task_id"]) if "task_id" in body else None
                    if not (task_id or attempt_id):
                        raise ValueError("请提供 task_id 或 attempt_id")
                    data = await asyncio.to_thread(cli.watch_run, task_id, **options)
                else:
                    stop_running = body.get("stop_running", False)
                    if not isinstance(stop_running, bool):
                        raise ValueError("stop_running 必须是布尔值")
                    data = await asyncio.to_thread(cli.resume_task, _task_id(body.get("task_id")),
                                                   stop_running=stop_running, **options)
        except (ValueError, OSError, RuntimeError) as exc:
            return JSONResponse({"ok": False, "reason": str(exc)}, status_code=400)
        return JSONResponse(data, headers=no_store)
