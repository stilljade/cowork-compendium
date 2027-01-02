"""Dispatch usage ledger with optional budget enforcement.

Dispatches record start and finish events under the same attempt id. Summaries
merge the pair for call and token accounting. When budget enforcement is
enabled, a start event also reserves the call against the daily budget.
"""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import logging
import math
import os
import stat
import sys
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from .config import ROOT, STATE_DIR, resolve_member_id

logger = logging.getLogger("cowork.budget")

USAGE_DIR = STATE_DIR / "usage"
LEDGER_FILE = USAGE_DIR / "ledger.jsonl"
_DEFAULT_LEDGER_FILE = LEDGER_FILE.resolve()
CHARS_PER_TOKEN = 4
_CUMULATIVE_USAGE_MEMBERS = frozenset({"codex", "agy_worker"})

_GLOBAL_CAP_KEYS = ("daily_calls", "daily_input_tokens", "daily_output_tokens")
_MEMBER_CAP_KEYS = frozenset({
    "member_daily_calls",
    "member_daily_input_tokens",
    "member_daily_output_tokens",
})
_BUDGET_KEYS = frozenset({"enforce", *_GLOBAL_CAP_KEYS, *_MEMBER_CAP_KEYS})


def _now() -> float:
    return time.time()


def _iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(_now() if ts is None else ts))


def today() -> str:
    return time.strftime("%Y-%m-%d", time.localtime())


def estimate_tokens(chars: int = 0, *, text: str | None = None) -> int:
    if isinstance(text, str) and text:
        non_ascii = sum(1 for ch in text if ord(ch) > 127)
        ascii_chars = len(text) - non_ascii
        estimated = math.ceil((non_ascii * 2) / 3 + ascii_chars / CHARS_PER_TOKEN)
        extra = (
            chars - len(text)
            if isinstance(chars, int) and not isinstance(chars, bool) and chars > len(text)
            else 0
        )
        return estimated + ((extra + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN if extra > 0 else 0)
    if not isinstance(chars, int) or isinstance(chars, bool) or chars <= 0:
        return 0
    return (chars + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


def _is_test_runner_unisolated(target: Path) -> bool:
    if target.resolve() != _DEFAULT_LEDGER_FILE:
        return False
    from . import quota

    if quota._TEST_SUITE_ACTIVE:
        return True
    if os.environ.get("COWORK_IN_CHECK_WORKER") == "1":
        return True
    if os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules:
        return True
    main_mod = sys.modules.get("__main__")
    if getattr(main_mod, "__package__", None) == "unittest":
        return True
    main_file = getattr(main_mod, "__file__", None)
    if isinstance(main_file, str) and Path(main_file).name.startswith("test_"):
        return True
    argv0 = sys.argv[0] if sys.argv else ""
    if argv0 and ("pytest" in argv0 or Path(argv0).name.startswith("test_")):
        return True
    return False


def is_placeholder_attempt(row: Mapping[str, Any]) -> bool:
    return (
        isinstance(row, Mapping)
        and row.get("source") == "pm.current_session"
        and bool(row.get("estimated"))
        and int(row.get("output_tokens") or 0) == 0
        and row.get("duration_ms") is None
    )


def _is_cache_measured(row: Mapping[str, Any]) -> bool:
    return (
        not row.get("estimated")
        and row.get("input_measured", True) is not False
        and int(row.get("input_tokens") or 0) > 0
        and (bool(row.get("input_complete")) or int(row.get("cached_input_tokens") or 0) > 0)
    )


def _is_monotonic_cum(cur: tuple[int, int, int], prev: tuple[int, int, int]) -> bool:
    return (
        cur[0] >= prev[0] and cur[1] >= prev[1] and cur[2] >= prev[2]
        and cur[0] - cur[1] >= prev[0] - prev[1]
    )


def _usage_counts(row: Mapping[str, Any]) -> tuple[int, int, int]:
    return (
        int(row.get("input_tokens") or 0),
        int(row.get("cached_input_tokens") or 0),
        int(row.get("output_tokens") or 0),
    )


_TOKEN_KEYS = ("input_tokens", "cached_input_tokens", "uncached_input_tokens", "output_tokens")


def _token_counts(counts: tuple[int, int, int]) -> dict[str, int]:
    inputs, cached, outputs = counts
    return dict(input_tokens=inputs, cached_input_tokens=cached,
                uncached_input_tokens=inputs - cached, output_tokens=outputs)


def ledger_path() -> Path:
    override = os.environ.get("COWORK_USAGE_FILE")
    if override:
        return Path(override).expanduser().absolute()
    return Path(LEDGER_FILE)


def _check_path(path: Path) -> Path:
    cursor = Path(path.anchor)
    for part in path.parts[1:]:
        cursor = cursor / part
        try:
            mode = cursor.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode) and cursor not in (Path("/var"), Path("/tmp")):
            raise ValueError(f"拒绝软链接用量路径: {cursor}")
    return path


@contextmanager
def _ledger_lock() -> Iterator[Path]:
    target = _check_path(ledger_path())
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = _check_path(target.with_suffix(target.suffix + ".lock"))
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield target
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _parse_event_line(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, (bytes, bytearray)):
        try:
            text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            return None
    elif isinstance(raw, str):
        text = raw
    else:
        return None
    text = text.strip()
    if not text:
        return None
    try:
        event = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None
    return event if isinstance(event, dict) else None


def _parse_events_data(data: bytes | str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    if isinstance(data, str):
        segments = data.split("\n")
        trailing_newline = data.endswith("\n")
    else:
        segments = data.split(b"\n")
        trailing_newline = data.endswith(b"\n")
    lines = segments[:-1] if segments else []
    trailing = None if trailing_newline else (segments[-1] if segments else None)
    for raw_line in lines:
        event = _parse_event_line(raw_line)
        if event is not None:
            events.append(event)
    if trailing is not None:
        # Keep a valid JSON object without a trailing newline (test fixtures),
        # but safely ignore truncated UTF-8/JSON half lines.
        event = _parse_event_line(trailing)
        if event is not None:
            events.append(event)
    return events


def _read_events(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    try:
        with path.open("rb") as handle:
            if isinstance(handle, io.TextIOBase):
                # Tolerate test doubles that return a text wrapper regardless of
                # the requested binary mode, while skipping undecodable tails.
                while True:
                    try:
                        line = handle.readline()
                    except UnicodeError:
                        break
                    except OSError as exc:
                        logger.warning("usage ledger read failed path=%s err=%s", path, exc)
                        break
                    if not line:
                        break
                    event = _parse_event_line(line)
                    if event is not None:
                        events.append(event)
                return events
            data = handle.read()
            if isinstance(data, (bytes, bytearray, str)):
                return _parse_events_data(data)
            return []
    except (OSError, UnicodeError) as exc:
        logger.warning("usage ledger read failed path=%s err=%s", path, exc)
    return events


_REAL_READ_EVENTS = _read_events
_LEDGER_CACHE_LOCK = threading.Lock()
_LedgerRows = dict[str, list[dict[str, Any]]]
_LEDGER_CACHE: dict[tuple[str, str], tuple[tuple[int, int, int], _LedgerRows, dict[str, set[str]]]] = {}


def _ledger_stat_key(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _invalidate_ledger_cache(path: Path) -> None:
    prefix = str(path)
    with _LEDGER_CACHE_LOCK:
        for key in [k for k in _LEDGER_CACHE if k[0] == prefix]:
            _LEDGER_CACHE.pop(key, None)


def _append_event(path: Path, event: dict[str, Any]) -> None:
    if _is_test_runner_unisolated(path):
        raise ValueError("测试不得写入中台实际用量账本")
    line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    _invalidate_ledger_cache(path)


INPUT_TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "uncached_input_tokens")
_INPUT_KEYS = ("input_tokens", "inputTokens", "prompt_tokens", "input")


def _normalize_usage(usage: Any) -> dict[str, int]:
    if not isinstance(usage, dict):
        return {}

    def pick(keys: tuple[str, ...]) -> int | None:
        for key in keys:
            value = usage.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                return int(value)
        return None

    def pick_details(details: dict[str, Any]) -> int | None:
        for key in ("cached_tokens", "cache_read_tokens"):
            value = details.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                return int(value)
        return None

    result: dict[str, int] = {}
    input_tokens = pick(_INPUT_KEYS)
    cached = pick((
        "cached_input_tokens", "cache_read_input_tokens", "cache_read_tokens",
        "cacheRead", "cacheReadTokens", "cached_tokens",
    ))
    if cached is None:
        details = usage.get("input_tokens_details")
        if isinstance(details, dict):
            cached = pick_details(details)
    output_tokens = pick(("output_tokens", "outputTokens", "completion_tokens", "output"))
    net_semantics = (
        any(key in usage for key in (
            "cacheRead", "cacheReadTokens", "cache_read_input_tokens", "cache_read_tokens",
        ))
        or usage.get("_input_excludes_cache") is True
        or (
            input_tokens is not None
            and cached is not None
            and cached > input_tokens
        )
        or (input_tokens is None and cached is not None)
    )
    if input_tokens is not None or cached is not None:
        raw_input = input_tokens if input_tokens is not None else 0
        if net_semantics:
            # Pi/DeepSeek/Claude report uncached input separately from cache reads.
            result["input_tokens"] = raw_input + (cached or 0)
            result["uncached_input_tokens"] = raw_input
        else:
            # Codex/OpenAI already include cached tokens inside input_tokens.
            result["input_tokens"] = raw_input
            result["uncached_input_tokens"] = max(0, raw_input - (cached or 0))
    if cached is not None:
        result["cached_input_tokens"] = cached
    if output_tokens is not None:
        result["output_tokens"] = output_tokens
    return result


def delivery_digest(files: Sequence[str | Path] | None) -> str | None:
    if not files:
        return None
    if isinstance(files, (str, Path)):
        files = [files]
    hashes = {}
    for item in files:
        path = Path(item).expanduser()
        key = Path(os.path.relpath(path.resolve(strict=True), ROOT)).as_posix()
        if path.is_symlink() or not path.is_file() or key in hashes:
            raise ValueError("invalid or duplicate delivery file")
        hashes[key] = hashlib.sha256(path.read_bytes()).hexdigest()
    encoded = json.dumps(sorted(hashes.items()), separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def infer_attempt_role(row: dict[str, Any]) -> str:
    """Classify ledger rows as author work or reviewer/audit work."""
    if not isinstance(row, dict):
        return "author"
    role = row.get("role")
    if role in ("author", "reviewer"):
        return role
    if (
        row.get("worker") in ("codex_ro", "deepseek_ro")
        or row.get("task_kind") in ("doc_review", "second_opinion")
        or row.get("source") in ("dispatch_deepseek", "codex_review")
    ):
        return "reviewer"
    return "author"


def _merge_attempts(events: list[dict[str, Any]], day: str | None = None) -> list[dict[str, Any]]:
    attempts: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for index, event in enumerate(events):
        if not isinstance(event, dict):
            continue
        if event.get("kind") == "acceptance" or event.get("phase") == "acceptance":
            continue
        attempt_id = event.get("attempt_id")
        if not isinstance(attempt_id, str) or not attempt_id:
            attempt_id = f"_anon_{index}"
        current = attempts.get(attempt_id)
        if current is None:
            current = {
                "attempt_id": attempt_id,
                "ts": event.get("ts"),
                "start_seq": index,
                "finish_seq": index if event.get("phase") == "finish" or event.get("outcome") == "ok" else None,
                "finish_ts": event.get("ts") if event.get("phase") == "finish" else None,
                "day": event.get("day"),
                "member": event.get("member") or "unknown",
                "worker": event.get("worker"),
                "model": event.get("model"),
                "task_kind": event.get("task_kind"),
                "task_profile": event.get("task_profile"),
                "task_id": event.get("task_id"),
                "session_id": event.get("session_id"),
                "source": event.get("source"),
                "role": event.get("role"),
                "access": event.get("access"),
                "reviewed_attempt_id": event.get("reviewed_attempt_id"),
                "reviewed_files_sha256": event.get("reviewed_files_sha256"),
                "input_measured": event.get("input_measured", event.get("input_tokens") is not None),
                "input_complete": all(event.get(k) is not None for k in INPUT_TOKEN_FIELDS),
                "pid": event.get("pid"),
                "requested_effort": event.get("requested_effort"),
                "effective_effort": event.get("effective_effort"),
                "effort_clamped": event.get("effort_clamped"),
                "route_reason": event.get("route_reason"),
                "prompt_chars": int(event.get("prompt_chars") or 0),
                "output_chars": int(event.get("output_chars") or 0),
                "input_tokens": int(event.get("input_tokens") or 0),
                "cached_input_tokens": int(event.get("cached_input_tokens") or 0),
                "uncached_input_tokens": int(event.get("uncached_input_tokens") or 0),
                "output_tokens": int(event.get("output_tokens") or 0),
                "estimated": bool(event.get("estimated", False)),
                "cached": bool(event.get("cached", False)),
                "usage_delta": bool(event.get("usage_delta", False)),
                "cumulative_usage": event.get("cumulative_usage") if isinstance(event.get("cumulative_usage"), dict) else None,
                "outcome": event.get("outcome") or "running",
                "duration_ms": event.get("duration_ms"),
                "error": event.get("error"),
            }
            attempts[attempt_id] = current
            order.append(attempt_id)
            continue
        if event.get("phase") == "finish":
            current["finish_seq"] = index
            current["finish_ts"] = event.get("ts")
            for key in (
                "output_chars", "output_tokens", "duration_ms",
                "outcome", "error", "cached", "effort_clamped", "input_measured",
            ):
                if event.get(key) is not None:
                    current[key] = event[key]
            if event.get("input_tokens") is not None:
                current["input_tokens"] = int(event["input_tokens"])
                current["input_complete"] = all(event.get(k) is not None for k in INPUT_TOKEN_FIELDS)
                if "estimated" in event:
                    current["estimated"] = bool(event["estimated"])
            if event.get("cached_input_tokens") is not None:
                current["cached_input_tokens"] = int(event["cached_input_tokens"])
            if event.get("uncached_input_tokens") is not None:
                current["uncached_input_tokens"] = int(event["uncached_input_tokens"])
            if isinstance(event.get("session_id"), str) and event["session_id"].strip():
                current["session_id"] = event["session_id"].strip()
            if "usage_delta" in event:
                current["usage_delta"] = bool(event.get("usage_delta"))
            if isinstance(event.get("cumulative_usage"), dict):
                current["cumulative_usage"] = dict(event["cumulative_usage"])
            if event.get("role") in ("author", "reviewer") and current.get("role") is None:
                current["role"] = event["role"]
        else:
            # Older/flat event without phases: last event wins for outcome fields.
            for key in ("outcome", "output_chars", "output_tokens", "duration_ms", "error"):
                if event.get(key) is not None:
                    current[key] = event[key]
            if event.get("role") in ("author", "reviewer") and current.get("role") is None:
                current["role"] = event["role"]
    rows = [attempts[attempt_id] for attempt_id in order]
    _deduplicate_cumulative_usage(rows)
    if day is not None:
        rows = [row for row in rows if row.get("day") == day]
    for row in rows:
        if row["cached_input_tokens"] > row["input_tokens"]:
            row["cached_input_tokens"] = row["input_tokens"]
            row["input_complete"] = False
        net = _net_input(row)
        if row["uncached_input_tokens"] != net:
            row["input_complete"] = False
            row["uncached_input_tokens"] = net
    return rows


def _deduplicate_cumulative_usage(rows: list[dict[str, Any]]) -> None:
    watermarks: dict[tuple[Any, ...], tuple[int, int, int]] = {}
    previous_sidless: dict[tuple[Any, ...], tuple[int, int, int]] = {}
    for row in rows:
        member = row["member"]
        if not isinstance(member, str) or member not in _CUMULATIVE_USAGE_MEMBERS:
            continue
        if row["outcome"] == "running" or row["cached"]:
            continue
        raw_task = row["task_id"]
        task = raw_task.strip() if isinstance(raw_task, str) else ""
        role = infer_attempt_role(row)
        task_key = ("task", member, task, role)
        adjacent = previous_sidless.pop(task_key, None) if task else None
        if row["estimated"] or row["input_measured"] is False:
            continue
        stored = row["cumulative_usage"]
        if row["usage_delta"] and stored is None:
            continue
        cur = _usage_counts(stored if stored is not None else row)
        if cur[0] < cur[1]:
            continue
        sid = row["session_id"]
        prev = None
        if isinstance(sid, str) and sid.strip():
            key = ("sid", member, sid.strip())
            prev = watermarks.get(key)
            watermarks[key] = cur
            if (
                prev is None and adjacent is not None
                and all(a > b for a, b in zip(cur, adjacent))
                and cur[0] - cur[1] > adjacent[0] - adjacent[1]
            ):
                prev = adjacent
        elif task:
            previous_sidless[task_key] = cur
            if role != "reviewer" and cur != adjacent:
                prev = adjacent
        if prev is not None and _is_monotonic_cum(cur, prev):
            row.update(_token_counts((cur[0] - prev[0], cur[1] - prev[1], cur[2] - prev[2])))
            row["cumulative_usage"] = _token_counts(cur)
            row["usage_delta"] = True
        elif stored is not None:
            row.update(_token_counts(cur))
            row["cumulative_usage"] = None
            row["usage_delta"] = False


def _net_input(row: dict[str, Any]) -> int:
    return max(0, int(row.get("input_tokens") or 0) - int(row.get("cached_input_tokens") or 0))


def _zero_totals() -> dict[str, int]:
    return {
        "calls": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "uncached_input_tokens": 0,
        "output_tokens": 0,
        "cache_measured_input_tokens": 0,
        "cache_measured_cached_tokens": 0,
        "estimated_calls": 0,
    }


def _summarize_attempts(rows: list[dict[str, Any]], day: str) -> dict[str, Any]:
    totals = _zero_totals()
    totals["cache_hits"] = 0
    by_member: dict[str, dict[str, int]] = {}
    by_task_kind: dict[str, int] = {}
    by_model: dict[str, int] = {}
    by_outcome: dict[str, int] = {}

    def bucket(table: dict[str, dict[str, int]], key: str) -> dict[str, int]:
        if key not in table:
            table[key] = {
                "calls": 0, "cache_hits": 0,
                "input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0,
                "uncached_input_tokens": 0,
                "cache_measured_input_tokens": 0, "cache_measured_cached_tokens": 0,
            }
        return table[key]

    for row in rows:
        if is_placeholder_attempt(row):
            continue
        member_row = bucket(by_member, str(row.get("member") or "unknown"))
        if row.get("cached"):
            totals["cache_hits"] += 1
            member_row["cache_hits"] += 1
            outcome = str(row.get("outcome") or "cache_hit")
            by_outcome[outcome] = by_outcome.get(outcome, 0) + 1
            continue
        totals["calls"] += 1
        totals["input_tokens"] += int(row.get("input_tokens") or 0)
        totals["cached_input_tokens"] += int(row.get("cached_input_tokens") or 0)
        totals["uncached_input_tokens"] += _net_input(row)
        totals["output_tokens"] += int(row.get("output_tokens") or 0)
        if row.get("estimated"):
            totals["estimated_calls"] += 1
        member_row["calls"] += 1
        member_row["input_tokens"] += int(row.get("input_tokens") or 0)
        member_row["output_tokens"] += int(row.get("output_tokens") or 0)
        member_row["cached_input_tokens"] += int(row.get("cached_input_tokens") or 0)
        member_row["uncached_input_tokens"] += _net_input(row)
        if _is_cache_measured(row):
            in_tok = int(row.get("input_tokens") or 0)
            cached_tok = int(row.get("cached_input_tokens") or 0)
            totals["cache_measured_input_tokens"] += in_tok
            totals["cache_measured_cached_tokens"] += cached_tok
            member_row["cache_measured_input_tokens"] += in_tok
            member_row["cache_measured_cached_tokens"] += cached_tok
        kind = str(row.get("task_kind") or "unknown")
        by_task_kind[kind] = by_task_kind.get(kind, 0) + 1
        model = str(row.get("model") or "unknown")
        by_model[model] = by_model.get(model, 0) + 1
        outcome = str(row.get("outcome") or "running")
        by_outcome[outcome] = by_outcome.get(outcome, 0) + 1
    return {
        "day": day,
        "totals": totals,
        "by_member": by_member,
        "by_task_kind": by_task_kind,
        "by_model": by_model,
        "by_outcome": by_outcome,
    }


def _summarize_acceptances(events: list[dict[str, Any]], day: str | None) -> dict[str, Any]:
    from .routing_engine import is_env

    passed = failed = env_failed = 0
    by_member: dict[str, dict[str, int]] = {}
    by_task_kind: dict[str, dict[str, int]] = {}
    rows = [
        event for event in events
        if isinstance(event, dict)
        and (event.get("kind") == "acceptance" or event.get("phase") == "acceptance")
        and (day is None or event.get("day") == day)
    ]
    for event in rows:
        outcome = event.get("outcome")
        if outcome == "passed":
            passed += 1
            bucket = "passed"
        elif outcome == "failed":
            if is_env(event):
                env_failed += 1
                bucket = "env_failed"
            else:
                failed += 1
                bucket = "failed"
        else:
            continue
        for table, key in ((by_member, str(event.get("member") or "unknown")),
                           (by_task_kind, str(event.get("task_kind") or "unknown"))):
            row = table.setdefault(key, {"passed": 0, "failed": 0, "env_failed": 0})
            row[bucket] += 1
    total = passed + failed
    return {
        "passed": passed,
        "failed": failed,
        "env_failed": env_failed,
        "pass_rate": round(passed / total, 4) if total else None,
        "by_member": by_member,
        "by_task_kind": by_task_kind,
    }


def summarize(
    day: str | None = None,
    snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    target_day = day or today()
    if snapshot is None:
        scoped = ledger_snapshot(target_day)
        attempts = scoped.get("attempts") if isinstance(scoped, Mapping) else []
        acceptances = scoped.get("acceptances") if isinstance(scoped, Mapping) else []
    else:
        raw_attempts = snapshot.get("attempts") if isinstance(snapshot, Mapping) else None
        raw_acceptances = snapshot.get("acceptances") if isinstance(snapshot, Mapping) else None
        attempts = [
            row for row in (raw_attempts if isinstance(raw_attempts, list) else [])
            if isinstance(row, Mapping) and row.get("day") == target_day
        ]
        acceptances = [
            event for event in (raw_acceptances if isinstance(raw_acceptances, list) else [])
            if isinstance(event, Mapping) and event.get("day") == target_day
        ]
    summary = _summarize_attempts(attempts, target_day)
    summary["acceptance"] = _summarize_acceptances(acceptances, target_day)
    return summary


def _canonical_member(member: str, team: dict[str, Any] | None) -> str:
    if isinstance(member, str) and team is not None:
        try:
            return resolve_member_id(member, team)
        except ValueError:
            return member
    return member if isinstance(member, str) else "unknown"


def _load_team_for(team: dict[str, Any] | None) -> dict[str, Any]:
    if team is not None:
        return team
    from .config import load_team
    return load_team()


def _has_active_budget_limits(team: dict[str, Any]) -> bool:
    limits = team.get("budget")
    if not isinstance(limits, dict) or limits.get("enforce") is False:
        return False
    return any(isinstance(limits.get(key), int) for key in _GLOBAL_CAP_KEYS) or any(
        limits.get(key) for key in _MEMBER_CAP_KEYS
    )


def _enforce_limits(
    member: str,
    event: dict[str, Any],
    events: list[dict[str, Any]],
    team: dict[str, Any],
) -> None:
    limits = team.get("budget")
    if not isinstance(limits, dict) or limits.get("enforce") is False:
        return
    day = event["day"]
    rows = _merge_attempts(events, day)
    pending = dict(event)
    pending["attempt_id"] = "__pending__"
    pending["outcome"] = "running"
    summary = _summarize_attempts([*rows, pending], day)
    totals = summary["totals"]
    member_totals = summary["by_member"].get(member, {
        "calls": 0, "input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0,
    })

    def fail(dimension: str, used: int, cap: int, scope: str = "") -> None:
        prefix = f"{scope} " if scope else ""
        raise ValueError(
            f"预算超限：{prefix}{dimension} 已用/预计 {used}，上限 {cap}（{day}，成员 {member}）；"
            "拒绝派单，调整 config/team.json 的 budget 或等待次日重置"
        )

    for scope, table, calls_cap, input_cap, output_cap in (
        (
            "全局",
            totals,
            limits.get("daily_calls"),
            limits.get("daily_input_tokens"),
            limits.get("daily_output_tokens"),
        ),
        (
            f"成员 {member}",
            member_totals,
            (limits.get("member_daily_calls") or {}).get(member),
            (limits.get("member_daily_input_tokens") or {}).get(member),
            (limits.get("member_daily_output_tokens") or {}).get(member),
        ),
    ):
        if isinstance(calls_cap, int) and table["calls"] > calls_cap:
            fail("调用次数", table["calls"], calls_cap, scope)
        if isinstance(input_cap, int) and table["input_tokens"] > input_cap:
            fail("输入 token", table["input_tokens"], input_cap, scope)
        if isinstance(output_cap, int) and table["output_tokens"] >= output_cap:
            fail("输出 token", table["output_tokens"], output_cap, scope)


def begin_dispatch(
    *,
    member: str,
    prompt_chars: int = 0,
    team: dict[str, Any] | None = None,
    model: str | None = None,
    requested_effort: str | None = None,
    effective_effort: str | None = None,
    effort_clamped: str | None = None,
    route_reason: str | None = None,
    task_kind: str | None = None,
    task_profile: str | None = None,
    source: str = "dispatch",
    worker: str | None = None,
    task_id: str | None = None,
    session_id: str | None = None,
    role: str | None = None,
    access: str | None = None,
    reviewed_attempt_id: str | None = None,
    reviewed_files: Sequence[str | Path] | None = None,
    reviewed_files_sha256: str | None = None,
    prompt_text: str | None = None,
    extra_chars: int = 0,
) -> str:
    from .sessions import worker_access

    if access is None:
        access = worker_access(worker or member)
    if access not in ("read-only", "workspace-write"):
        raise ValueError("invalid access")
    if reviewed_attempt_id is not None and (not isinstance(reviewed_attempt_id, str) or not reviewed_attempt_id.strip()):
        raise ValueError("invalid reviewed_attempt_id")
    if reviewed_files is not None:
        reviewed_files_sha256 = delivery_digest(reviewed_files)
        if not reviewed_files_sha256:
            raise ValueError("empty reviewed_files")
    data = _load_team_for(team)
    canonical = _canonical_member(member, data)
    raw_chars = int(prompt_chars or 0)
    if raw_chars == 0 and isinstance(prompt_text, str):
        raw_chars = len(prompt_text)
    extra_chars = int(extra_chars or 0)
    prompt_chars = raw_chars + extra_chars
    estimate_chars = len(prompt_text) + extra_chars if isinstance(prompt_text, str) else prompt_chars
    if role not in (None, "author", "reviewer"):
        raise ValueError("role 必须是 'author'、'reviewer' 或 None")
    event = {
        "ts": _iso(),
        "day": today(),
        "attempt_id": uuid.uuid4().hex,
        "phase": "start",
        "member": canonical,
        "worker": worker or member,
        "model": model,
        "requested_effort": requested_effort,
        "effective_effort": effective_effort,
        "effort_clamped": effort_clamped,
        "route_reason": route_reason,
        "task_kind": task_kind,
        "task_profile": task_profile,
        "task_id": task_id,
        "session_id": session_id,
        "source": source,
        "role": role,
        "access": access,
        "reviewed_attempt_id": reviewed_attempt_id,
        "reviewed_files_sha256": reviewed_files_sha256,
        "pid": os.getpid(),
        "prompt_chars": prompt_chars,
        "input_tokens": estimate_tokens(estimate_chars, text=prompt_text),
        "output_chars": 0,
        "output_tokens": 0,
        "estimated": True,
        "outcome": "running",
        "cached": False,
    }
    with _ledger_lock() as path:
        if source != "pm.current_session" and not _has_active_budget_limits(data):
            _append_event(path, event)
            return event["attempt_id"]
        events = _read_events(path)
        if source == "pm.current_session":
            attempts = [row for row in _merge_attempts(events) if row.get("task_id") == task_id and not row.get("cached")]
            if any(row.get("outcome") == "running" for row in attempts):
                raise ValueError("任务已有进行中的执行记录")
            authors = [row for row in attempts if infer_attempt_role(row) == "author"]
            if authors:
                latest = authors[-1]
                if latest.get("member") != canonical:
                    raise ValueError("返修不得更换主写")
                verdict = next((e.get("outcome") for e in reversed(events)
                                if e.get("source_attempt_id") == latest["attempt_id"]), None)
                if latest.get("outcome") == "ok" and verdict != "failed":
                    raise ValueError("已有待验收或已通过的主写记录")
        _enforce_limits(canonical, event, events, data)
        _append_event(path, event)
    return event["attempt_id"]


def finish_dispatch(
    attempt_id: str,
    *,
    outcome: str = "ok",
    output_chars: int = 0,
    output_text: str | None = None,
    usage: dict[str, Any] | None = None,
    duration_ms: float | None = None,
    error: str | None = None,
    cached: bool = False,
    session_id: str | None = None,
) -> None:
    normalized = _normalize_usage(usage)
    raw_out_chars = int(output_chars or 0)
    if raw_out_chars == 0 and isinstance(output_text, str):
        raw_out_chars = len(output_text)
    event: dict[str, Any] = {
        "ts": _iso(),
        "day": today(),
        "attempt_id": attempt_id,
        "phase": "finish",
        "outcome": outcome,
        "output_chars": raw_out_chars,
        "duration_ms": round(duration_ms, 2) if duration_ms is not None else None,
        "cached": bool(cached),
    }
    if isinstance(session_id, str) and session_id.strip():
        event["session_id"] = session_id.strip()
    if error:
        event["error"] = error
    if "input_tokens" in normalized:
        event["input_tokens"] = normalized["input_tokens"]
        event["input_measured"] = any(
            isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0
            for value in ((usage or {}).get(key) for key in _INPUT_KEYS)
        )
    if "cached_input_tokens" in normalized:
        event["cached_input_tokens"] = normalized["cached_input_tokens"]
    if "uncached_input_tokens" in normalized:
        event["uncached_input_tokens"] = normalized["uncached_input_tokens"]
    if "output_tokens" in normalized:
        event["output_tokens"] = normalized["output_tokens"]
        event["estimated"] = False
    else:
        event["output_tokens"] = estimate_tokens(raw_out_chars, text=output_text)
        event["estimated"] = True
    with _ledger_lock() as path:
        events = _read_events(path)
        if _is_open(events, attempt_id):
            start = next(e for e in reversed(events) if e.get("attempt_id") == attempt_id and e.get("phase") == "start")
            if start.get("member") in _CUMULATIVE_USAGE_MEMBERS:
                if "session_id" not in event and start.get("session_id"):
                    event["session_id"] = start["session_id"]
                if not event["estimated"] and not cached and outcome != "running" and "input_tokens" in event:
                    merged = _merge_attempts([*events, event])
                    row = next(r for r in merged if r["attempt_id"] == attempt_id)
                    if row["usage_delta"]:
                        event.update({key: row[key] for key in (*_TOKEN_KEYS, "usage_delta", "cumulative_usage")})
            _append_event(path, event)


def record_cache_hit(
    *,
    member: str,
    team: dict[str, Any] | None = None,
    model: str | None = None,
    effective_effort: str | None = None,
    task_kind: str | None = None,
    task_profile: str | None = None,
    task_id: str | None = None,
    prompt_chars: int = 0,
    source: str = "dispatch_cli",
) -> str:
    data = _load_team_for(team)
    canonical = _canonical_member(member, data)
    event = {
        "ts": _iso(),
        "day": today(),
        "attempt_id": uuid.uuid4().hex,
        "phase": "finish",
        "kind": "dispatch",
        "member": canonical,
        "worker": member,
        "model": model,
        "task_id": task_id,
        "task_kind": task_kind,
        "task_profile": task_profile,
        "source": source,
        "prompt_chars": int(prompt_chars or 0),
        "input_tokens": 0,
        "output_chars": 0,
        "output_tokens": 0,
        "estimated": False,
        "outcome": "cache_hit",
        "cached": True,
    }
    with _ledger_lock() as path:
        _append_event(path, event)
    return event["attempt_id"]


def consumed_review_ids(events: list[dict[str, Any]]) -> set[str]:
    consumed: set[str] = set()
    for event in events:
        if event.get("outcome") != "passed":
            continue
        reviewer_attempt_id = event.get("reviewer_attempt_id")
        if isinstance(reviewer_attempt_id, str) and reviewer_attempt_id:
            consumed.add(reviewer_attempt_id)
        extra = event.get("council_reviewer_attempt_ids")
        if isinstance(extra, list):
            consumed.update(item for item in extra if isinstance(item, str) and item)
    return consumed


REWORK_TYPES = ("local_fix", "missing_evidence", "reasoning", "env")


def record_acceptance(
    *,
    member: str,
    task_kind: str,
    outcome: str,
    team: dict[str, Any] | None = None,
    reviewer: str | None = None,
    reason: str | None = None,
    category: str | None = None,
    rework_type: str | None = None,
    source: str = "check_delivery",
    model: str | None = None,
    effective_effort: str | None = None,
    task_profile: str | None = None,
    task_id: str | None = None,
    attempt_id: str | None = None,
    reviewer_attempt_id: str | None = None,
    delivery_sha256: str | None = None,
    require_match: bool = False,
    council_reviewer_attempt_ids: Sequence[str] | None = None,
) -> None:
    if outcome not in ("passed", "failed"):
        raise ValueError("acceptance outcome must be passed or failed")
    if category is not None and category not in ("business", "env"):
        raise ValueError("acceptance category must be business or env")
    if rework_type is not None and rework_type not in REWORK_TYPES:
        raise ValueError("invalid rework_type")
    if category == "env" and rework_type is None:
        rework_type = "env"
    council_ids = council_reviewer_attempt_ids
    if council_ids is not None:
        if isinstance(council_ids, (str, bytes)) or not isinstance(council_ids, Sequence):
            raise ValueError("invalid council_reviewer_attempt_ids")
        normalized: list[str] = []
        seen: set[str] = set()
        for item in council_ids:
            if not isinstance(item, str) or not item or item in seen:
                raise ValueError("invalid council_reviewer_attempt_ids")
            seen.add(item)
            normalized.append(item)
        if reviewer_attempt_id and reviewer_attempt_id in seen:
            raise ValueError("invalid council_reviewer_attempt_ids")
        council_ids = normalized or None
    data = _load_team_for(team)
    canonical = _canonical_member(member, data)
    with _ledger_lock() as path:
        events = _read_events(path)
        if outcome == "passed":
            consumed = consumed_review_ids(events)
            if reviewer_attempt_id and reviewer_attempt_id in consumed:
                raise ValueError("reviewer_attempt_id already accepted")
            if council_ids and any(item in consumed for item in council_ids):
                raise ValueError("council reviewer_attempt_id already accepted")
        rows = _merge_attempts(events)
        used = {
            event.get("source_attempt_id")
            for event in events
            if isinstance(event, dict) and isinstance(event.get("source_attempt_id"), str)
        }
        candidates = [
            row for row in reversed(rows)
            if row.get("member") == canonical
            and row.get("task_kind") == task_kind
            and not row.get("cached")
            and (outcome != "passed" or infer_attempt_role(row) == "author")
            and row.get("attempt_id") not in used
            and (attempt_id is None or row.get("attempt_id") == attempt_id)
            and (task_id is None or row.get("task_id") == task_id)
            and row.get("outcome") not in (None, "running")
            and (outcome != "passed" or row.get("outcome") == "ok")
        ]
        # Legacy unscoped calls must never guess between different eligible attempts.
        ambiguous = attempt_id is None and task_id is None and len(candidates) > 1
        match = candidates[0] if candidates and not ambiguous else None
        if require_match and match is None:
            raise ValueError("派单不存在、已验收或与任务不符")
        event = {
            "ts": _iso(),
            "day": today(),
            "attempt_id": uuid.uuid4().hex,
            "phase": "acceptance",
            "kind": "acceptance",
            "member": canonical,
            "task_kind": task_kind,
            "outcome": outcome,
            "reviewer": reviewer,
            "reason": reason[:500] if isinstance(reason, str) and reason else None,
            "category": category,
            "rework_type": rework_type,
            "source": source,
            "model": model or (match.get("model") if match else None),
            "effective_effort": effective_effort or (match.get("effective_effort") if match else None),
            "task_profile": task_profile or (match.get("task_profile") if match else None),
            "task_id": task_id or (match.get("task_id") if match else None),
            "reviewer_attempt_id": reviewer_attempt_id,
            "council_reviewer_attempt_ids": council_ids,
            "delivery_sha256": delivery_sha256,
            "source_attempt_id": match.get("attempt_id") if match else None,
        }
        _append_event(path, event)


def _parse_event_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.timestamp()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S"):
        try:
            return time.mktime(time.strptime(text, fmt))
        except ValueError:
            continue
    return None


def _pid_is_alive(pid: Any) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except OverflowError:
        return False
    except OSError:
        # Unknown error: conservatively treat the process as still alive.
        return True
    return True


def reconcile_stale_attempts(max_age_sec: float = 7200, dry_run: bool = False) -> int:
    """Append aborted finish events for orphaned running attempts (append-only)."""
    if (
        isinstance(max_age_sec, bool)
        or not isinstance(max_age_sec, (int, float))
        or max_age_sec < 0
    ):
        raise ValueError("max_age_sec 必须是非负数")
    from . import sessions as session_store

    now = _now()
    reconciled = 0
    with _ledger_lock() as path:
        events = _read_events(path)
        rows = _merge_attempts(events)
        for row in rows:
            if row.get("outcome") != "running":
                continue
            started_ts = _parse_event_ts(row.get("ts"))
            if started_ts is None or now - started_ts <= max_age_sec:
                continue
            pid = row.get("pid")
            has_pid = isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
            if has_pid and _pid_is_alive(pid):
                continue
            try:
                active_lock = session_store.has_active_dispatch_lock(
                    task_id=row.get("task_id"),
                    worker=row.get("worker"),
                    session_id=row.get("session_id"),
                )
            except Exception as exc:
                logger.warning(
                    "reconcile active lock probe failed attempt=%s err=%s",
                    row.get("attempt_id"), exc,
                )
                continue
            if active_lock:
                continue
            if not has_pid and max_age_sec < 300:
                # Legacy rows without a pid cannot be confirmed orphaned quickly.
                continue
            attempt_id = row.get("attempt_id")
            if not isinstance(attempt_id, str) or not attempt_id:
                continue
            reconciled += 1
            if dry_run:
                continue
            _append_event(path, {
                "ts": _iso(),
                "day": row.get("day") or today(),
                "attempt_id": attempt_id,
                "phase": "finish",
                "outcome": "aborted",
                "error": "stale_running_reconciled",
            })
    return reconciled


def attempt_is_open(attempt_id: str) -> bool:
    """Return True when a dispatch attempt has a start event but no finish event yet."""
    if not isinstance(attempt_id, str) or not attempt_id:
        return False
    with _ledger_lock() as path:
        events = _read_events(path)
    return _is_open(events, attempt_id)


def _is_open(events, attempt_id: str) -> bool:
    started = False
    for event in events:
        if not isinstance(event, dict) or event.get("attempt_id") != attempt_id:
            continue
        if event.get("phase") == "start":
            started = True
        elif event.get("phase") == "finish":
            return False
    return started


def _fallback_ledger_snapshot(
    path: Path,
    day: str | None,
    *,
    read_only: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    if read_only:
        events = _read_events(_check_path(path))
    else:
        try:
            with _ledger_lock() as locked:
                events = _read_events(locked)
        except OSError:
            events = _read_events(path)
    acceptances = [
        event for event in events
        if isinstance(event, dict)
        and (event.get("kind") == "acceptance" or event.get("phase") == "acceptance")
        and (day is None or event.get("day") == day)
    ]
    return {
        "attempts": _merge_attempts(events, day),
        "acceptances": acceptances,
    }


def _filter_snapshot_by_task(
    snapshot: dict[str, list[dict[str, Any]]],
    task_id: str,
) -> dict[str, list[dict[str, Any]]]:
    attempts = [a for a in snapshot["attempts"] if a.get("task_id") == task_id]
    ids = {a["attempt_id"] for a in attempts if a.get("attempt_id")}
    acceptances = [
        a for a in snapshot["acceptances"]
        if a.get("task_id") == task_id
        or (not a.get("task_id") and a.get("source_attempt_id") in ids)
    ]
    return {"attempts": attempts, "acceptances": acceptances}


def _copy_field(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _copy_field(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_copy_field(v) for v in value]
    return value


def _copy_snapshot(snapshot: _LedgerRows, nested: dict[str, set[str]]) -> _LedgerRows:
    result = {}
    for name, rows in snapshot.items():
        copies = [row.copy() for row in rows]
        for key in nested[name]:
            for row in copies:
                value = row.get(key)
                if isinstance(value, (dict, list)):
                    row[key] = _copy_field(value)
        result[name] = copies
    return result


def ledger_snapshot(
    day: str | None = None,
    *,
    task_id: str | None = None,
    read_only: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    path = ledger_path()
    cache_key = (str(path), day or "")
    use_cache = _read_events is _REAL_READ_EVENTS
    stat_key = _ledger_stat_key(path) if use_cache else None
    if use_cache and stat_key is not None:
        with _LEDGER_CACHE_LOCK:
            cached = _LEDGER_CACHE.get(cache_key)
        if cached is not None and cached[0] == stat_key:
            snap = cached[1] if task_id is None else _filter_snapshot_by_task(cached[1], task_id)
            return _copy_snapshot(snap, cached[2])
    snap = _fallback_ledger_snapshot(path, day, read_only=read_only)
    if use_cache and stat_key is not None:
        post_stat = _ledger_stat_key(path)
        if post_stat is not None and post_stat == stat_key:
            nested = {
                name: {k for row in rows for k, v in row.items() if isinstance(v, (dict, list))}
                for name, rows in snap.items()
            }
            isolated = _copy_snapshot(snap, nested)
            with _LEDGER_CACHE_LOCK:
                if len(_LEDGER_CACHE) > 32:
                    _LEDGER_CACHE.clear()
                _LEDGER_CACHE[cache_key] = (post_stat, isolated, nested)
    return _filter_snapshot_by_task(snap, task_id) if task_id is not None else snap


def budget_status(team: dict[str, Any] | None = None, day: str | None = None) -> dict[str, Any]:
    data = _load_team_for(team)
    target_day = day or today()
    limits = data.get("budget") if isinstance(data.get("budget"), dict) else {}
    summary = summarize(target_day)
    totals = summary["totals"]
    remaining: dict[str, int] = {}
    for key, used_key in (
        ("daily_calls", "calls"),
        ("daily_input_tokens", "input_tokens"),
        ("daily_output_tokens", "output_tokens"),
    ):
        cap = limits.get(key)
        if isinstance(cap, int):
            remaining[used_key] = max(0, cap - totals[used_key])
    return {
        "ok": True,
        "day": target_day,
        "enforce": bool(limits.get("enforce", False)),
        "limits": limits,
        "summary": summary,
        "remaining": remaining,
    }


def validate_budget_config(budget: Any, members: dict[str, Any]) -> None:
    if budget is None:
        return
    if not isinstance(budget, dict):
        raise ValueError("budget must be an object")
    unknown = set(budget) - _BUDGET_KEYS
    if unknown:
        raise ValueError(f"budget: unknown keys {sorted(unknown)}")
    if "enforce" in budget and not isinstance(budget["enforce"], bool):
        raise ValueError("budget.enforce must be a boolean")
    for key in _GLOBAL_CAP_KEYS:
        if key in budget:
            value = budget[key]
            if value is not None and (type(value) is not int or value <= 0):
                raise ValueError(f"budget.{key} must be a positive integer or null")
    for key in _MEMBER_CAP_KEYS:
        if key not in budget:
            continue
        table = budget[key]
        if not isinstance(table, dict):
            raise ValueError(f"budget.{key} must be an object")
        for member, cap in table.items():
            if member not in members:
                raise ValueError(f"budget.{key}: unknown member {member!r}")
            if type(cap) is not int or cap <= 0:
                raise ValueError(f"budget.{key}.{member} must be a positive integer")
