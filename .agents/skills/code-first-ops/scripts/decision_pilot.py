#!/usr/bin/env python3
"""Lightweight, non-mandatory tracker for the next 10 hub decision pilot tasks."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from cowork import budget  # noqa: E402

MAX_PILOT_TASKS = 10
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SIGNAL_LABELS = {
    "confirmed": "明确确认", "intent_corrected": "原意纠正",
    "new_requirement": "新增需求", "necessary_auth": "必要授权",
}
INTENT_LABELS = {
    "unknown": "原意认可未知", "confirmed": "明确确认",
    "intent_corrected": "原意纠正", "confirmed_and_corrected": "确认与纠偏并存",
}
LEDGER_LABELS = {
    "missing": "缺失", "incomplete": "数据不全", "estimated_only": "仅估算",
    "measured": "完整实测", "mixed": "部分实测（含估算或不全）", "acceptances_only": "仅验收记录",
}
OFFSET_RE = re.compile(r"([+-])(\d{2}):?(\d{2})$")
REVIEW_KINDS = frozenset({"doc_review", "second_opinion"})
REVIEW_PROFILES = frozenset({"doc_review", "second_opinion", "code_review", "core_review"})
REFRAME_PROFILES = frozenset({"cross_module", "architecture", "decision", "breakthrough", "technical_plan", "requirements"})
AUTO_EXCLUDED_ID_TOKENS = frozenset({
    "unittest", "selftest", "test", "tests", "testing", "testcase",
    "drill", "rehearsal", "replay", "pilot", "mock", "fixture",
    "smoke", "dryrun", "tryout", "synthetic", "probe", "试点", "回放", "测试",
})
AUTO_EXCLUDED_ID_SUBSTRINGS = (
    "decision-pilot", "delivery-pilot", "decision-eval", "delivery-eval",
    "decision_eval", "delivery_eval", "decision-replay", "pilot-setup",
    "pilot-build", "test-case", "synthetic-case", "dry-run", "dry_run",
    "pure-review", "review-only", "second-opinion",
)
REFRAME_KEYWORDS = (
    "跨模块", "跨子系统", "架构", "决策", "取舍", "原意分歧", "歧义",
    "复述", "重述", "新机制", "边界调整", "冲突", "技术方案",
    "cross-module", "architecture", "decision", "reframe",
)
REFRAME_NEGATIONS = ("不涉及", "无需", "不含", "不包括", "不改为", "非", "无歧义", "排除")


def _validate_task_id(task_id: str) -> str:
    cleaned = task_id.strip() if isinstance(task_id, str) else ""
    if not cleaned or not TASK_ID_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(f"无效 task_id: {task_id!r}")
    return cleaned


def _resolve_root(root_arg: str | None) -> Path:
    root = Path(root_arg).expanduser().resolve() if root_arg else REPO_ROOT
    if not root.is_dir():
        raise ValueError(f"根目录不存在: {root}")
    return root


def _load_store(records_path: Path) -> dict[str, Any]:
    default = {"limit": MAX_PILOT_TASKS, "stopped": False, "stop_events": [], "tasks": {}}
    if not records_path.exists() or not records_path.read_text(encoding="utf-8").strip():
        return default
    data = json.loads(records_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), dict):
        raise ValueError(f"试点记录格式无效: {records_path}")
    for key, val in default.items():
        data.setdefault(key, val)
    return data


@contextmanager
def _locked_store(root: Path) -> Iterator[tuple[Path, dict[str, Any]]]:
    pilot_dir = budget._check_path(root / "tasks" / "decision-pilot")
    records_path = budget._check_path(pilot_dir / "records.json")
    lock_path = budget._check_path(pilot_dir / "records.json.lock")
    pilot_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        data = _load_store(records_path)
        yield root / "tasks", data
        payload = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".records.", suffix=".tmp", dir=str(pilot_dir))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, records_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _intent_status(signals: list[str]) -> str:
    conf, corr = "confirmed" in signals, "intent_corrected" in signals
    if conf and corr:
        return "confirmed_and_corrected"
    return "confirmed" if conf else ("intent_corrected" if corr else "unknown")


def _record_stop(data: dict[str, Any], reason: str | None, task_id: str | None, triggers: list[str]) -> None:
    data["stopped"] = True
    clean_reason = (reason.strip()[:500] if isinstance(reason, str) and reason.strip() else None)
    fallback = f"trigger:{','.join(triggers)}" if triggers else "manual_stop"
    data["stop_events"].append({
        "ts": budget._iso(), "task_id": task_id,
        "triggers": sorted(set(triggers)), "reason": clean_reason or fallback,
    })


def _parse_aware_ts(value: Any) -> datetime | None:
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


def _is_auto_excluded_id(task_id: str) -> bool:
    lower = task_id.lower()
    if any(part in lower for part in AUTO_EXCLUDED_ID_SUBSTRINGS):
        return True
    return any(token in AUTO_EXCLUDED_ID_TOKENS for token in re.split(r"[-_.]+", lower) if token)


def _pick_attr(row: dict[str, Any], raw_events: list[dict[str, Any]], key: str) -> Any:
    return next((source.get(key) for source in (row, *raw_events) if isinstance(source, dict) and source.get(key) not in (None, "")), None)


def _attempt_task_ids(row: dict[str, Any], raw_events: list[dict[str, Any]]) -> set[str]:
    return {
        tid for source in (row, *raw_events)
        if isinstance(source, dict) and isinstance(tid := source.get("task_id"), str) and tid
    }


def _attempt_ts(row: dict[str, Any], raw_events: list[dict[str, Any]]) -> datetime | None:
    values = [row.get("ts"), *(event.get("ts") for event in raw_events if isinstance(event, dict))]
    parsed = [ts for value in values if (ts := _parse_aware_ts(value)) is not None]
    return min(parsed) if parsed else None


def _is_reviewer_attempt(row: dict[str, Any], raw_events: list[dict[str, Any]]) -> bool:
    role = _pick_attr(row, raw_events, "role")
    if role in ("author", "reviewer"):
        return role == "reviewer"
    worker = _pick_attr(row, raw_events, "worker")
    if isinstance(worker, str) and worker.endswith("_ro"):
        return True
    return budget.infer_attempt_role({**row, "worker": worker}) == "reviewer"


def _main_write_info(
    attempts: list[dict[str, Any]],
    raw_by_attempt: dict[str, list[dict[str, Any]]],
) -> dict[str, dict[str, Any]]:
    info: dict[str, dict[str, Any]] = {}
    for row in attempts:
        if not isinstance(row, dict) or row.get("cached"):
            continue
        attempt_id = str(row.get("attempt_id") or "")
        raw_events = raw_by_attempt.get(attempt_id, [])
        if _is_reviewer_attempt(row, raw_events):
            continue
        ts = _attempt_ts(row, raw_events)
        if ts is None:
            continue
        meta = {
            "task_kind": _pick_attr(row, raw_events, "task_kind"),
            "task_profile": _pick_attr(row, raw_events, "task_profile"),
        }
        for tid in _attempt_task_ids(row, raw_events):
            current = info.get(tid)
            if current is None or ts < current["ts"] or (ts == current["ts"] and attempt_id < current["attempt_id"]):
                info[tid] = {"ts": ts, "attempt_id": attempt_id, "meta": meta}
    return info


def _brief_text(root: Path, task_id: str) -> str | None:
    try:
        clean_id = _validate_task_id(task_id)
        brief = budget._check_path(root / "tasks" / clean_id / "brief.md")
        if brief.is_symlink() or not brief.is_file():
            return None
        return brief.read_text(encoding="utf-8")
    except (ValueError, OSError):
        return None


def _brief_triggers_reframe(text: str) -> bool:
    for line in text.splitlines():
        lower = line.lower()
        if not any(keyword in line or keyword in lower for keyword in REFRAME_KEYWORDS):
            continue
        if any(negation in line for negation in REFRAME_NEGATIONS):
            continue
        return True
    return False


def _task_requires_reframe(meta: dict[str, Any], brief_text: str) -> bool:
    kind = str(meta.get("task_kind") or "").strip().lower()
    profile = str(meta.get("task_profile") or "").strip().lower()
    if kind in REVIEW_KINDS or profile in REVIEW_PROFILES or is_pilot_setup(brief_text):
        return False
    return profile in REFRAME_PROFILES or _brief_triggers_reframe(brief_text)


def is_pilot_setup(brief_text: str) -> bool:
    return bool(re.search(r"^## 数据用途\n试点搭建$", brief_text, re.MULTILINE))


def _status(data: dict[str, Any]) -> dict[str, Any]:
    enrolled, stopped = len(data["tasks"]), bool(data["stopped"])
    return {
        "limit": MAX_PILOT_TASKS,
        "enrolled_count": enrolled,
        "stopped": stopped,
        "accepting_new_tasks": (not stopped) and enrolled < MAX_PILOT_TASKS,
    }


def sync_tasks(root_arg: str | Path | None, started_at: str) -> dict[str, Any]:
    root = _resolve_root(str(root_arg) if root_arg is not None else None)
    started = _parse_aware_ts(started_at)
    if started is None:
        raise ValueError("--started-at 必须是含时区的 ISO 时间")
    all_attempts, _acceptances, raw_by_attempt = _load_ledger(root)
    candidates: list[tuple[datetime, str, dict[str, Any]]] = []
    for tid, info in _main_write_info(all_attempts, raw_by_attempt).items():
        if info["ts"] < started or _is_auto_excluded_id(tid):
            continue
        brief_text = _brief_text(root, tid)
        if brief_text is None or not _task_requires_reframe(info["meta"], brief_text):
            continue
        candidates.append((info["ts"], tid, info["meta"]))
    candidates.sort(key=lambda item: (item[0], item[1]))

    with _locked_store(root) as (_tasks_dir, data):
        status = _status(data)
        base = {
            "ok": True, "action": "sync", "started_at": started.isoformat(),
            "added": [], "added_count": 0, "eligible_count": len(candidates),
            **status, "blocked_reason": None,
        }
        if status["stopped"]:
            return {**base, "blocked_reason": "stopped"}
        remaining = MAX_PILOT_TASKS - len(data["tasks"])
        if remaining <= 0:
            return {**base, "blocked_reason": "limit_reached"}
        added: list[str] = []
        now = budget._iso()
        for ts, tid, meta in candidates:
            if len(added) >= remaining:
                break
            if tid in data["tasks"]:
                continue
            data["tasks"][tid] = {
                "task_id": tid,
                "registered_at": now,
                "signals": [],
                "stop_triggers": [],
                "source": "sync",
                "first_main_write_at": ts.isoformat(),
                "task_kind": meta.get("task_kind"),
                "task_profile": meta.get("task_profile"),
            }
            added.append(tid)
        return {
            **base,
            "added": added,
            "added_count": len(added),
            **_status(data),
        }


def _mutate_task(args: argparse.Namespace, *, allow_create: bool) -> dict[str, Any]:
    if allow_create and getattr(args, "replay", False):
        raise ValueError("历史回放任务不纳入前瞻 10 单试点")
    root, task_id, now = _resolve_root(args.root), _validate_task_id(args.task_id), budget._iso()

    with _locked_store(root) as (tasks_dir, data):
        tasks = data["tasks"]
        created = task_id not in tasks
        if created:
            if not allow_create:
                raise ValueError(f"task_id 尚未登记，不能 update: {task_id}")
            brief_path = budget._check_path(tasks_dir / task_id / "brief.md")
            if not brief_path.is_file():
                raise ValueError(f"缺少已有任务卡 brief.md: {brief_path}")
            if data["stopped"]:
                raise ValueError("试点已停止新任务录入；已登记任务仍可 update")
            if len(tasks) >= MAX_PILOT_TASKS:
                raise ValueError(f"试点已满 {MAX_PILOT_TASKS} 单，不再新录任务；已登记任务仍可 update")
            tasks[task_id] = {"task_id": task_id, "registered_at": now, "signals": [], "stop_triggers": []}

        entry = tasks[task_id]
        sigs = sorted(set(entry.get("signals") or []) | {s for s in SIGNAL_LABELS if getattr(args, s, False)})
        entry["signals"] = sigs
        entry["intent_status"] = _intent_status(sigs)
        for field in ("evidence", "risk", "note"):
            raw = getattr(args, field, None)
            if isinstance(raw, str) and raw.strip():
                entry[field] = raw.strip()[:500]

        triggers = [k for k in ("unauthorized", "unverified_misjudgment") if getattr(args, k, False)]
        if triggers:
            entry["stop_triggers"] = sorted(set(entry.get("stop_triggers") or []) | set(triggers))
            _record_stop(data, getattr(args, "stop_reason", None), task_id, triggers)
        entry["updated_at"] = now
        return {
            "ok": True, "action": "registered" if created else "updated",
            "enrolled_count": len(tasks), "stopped": bool(data["stopped"]), "entry": entry,
        }


def _is_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _classify_attempt(row: dict[str, Any], raw_events: list[dict[str, Any]]) -> str:
    if row.get("outcome") in (None, "", "running") or not raw_events:
        return "incomplete"
    finishes = [ev for ev in raw_events if ev.get("phase") == "finish"]
    finish_inputs = [ev for ev in finishes if _is_num(ev.get("input_tokens"))]
    if any(ev.get("phase") == "start" for ev in raw_events) and not finish_inputs:
        return "incomplete"
    token_ev = finish_inputs[-1] if finish_inputs else raw_events[0]
    inp = int(row.get("input_tokens") or 0)
    if not _is_num(token_ev.get("input_tokens")) or inp <= 0:
        return "incomplete"
    if token_ev.get("input_measured") is False:
        return "incomplete"
    if token_ev.get("input_measured") is not True and bool(token_ev.get("estimated", False)):
        return "estimated"
    net_sources = finishes if finishes else raw_events[:1]
    has_net = any(_is_num(ev.get("uncached_input_tokens")) or _is_num(ev.get("cached_input_tokens")) for ev in net_sources)
    cached, uncached = int(row.get("cached_input_tokens") or 0), int(row.get("uncached_input_tokens") or 0)
    return "measured" if (has_net and cached >= 0 and uncached >= 0 and inp == cached + uncached) else "incomplete"


def _load_ledger(root: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    override = os.environ.get("COWORK_USAGE_FILE", "").strip()
    target = Path(override).expanduser().absolute() if override else (root / "state" / "usage" / "ledger.jsonl")
    ledger_file = budget._check_path(target)
    if not ledger_file.is_file():
        return [], [], {}
    events = budget._read_events(ledger_file)
    raw_by_attempt: dict[str, list[dict[str, Any]]] = {}
    acceptances: list[dict[str, Any]] = []
    for idx, ev in enumerate(events):
        if not isinstance(ev, dict):
            continue
        if ev.get("kind") == "acceptance" or ev.get("phase") == "acceptance":
            acceptances.append(ev)
        else:
            aid = ev.get("attempt_id")
            raw_by_attempt.setdefault(aid if isinstance(aid, str) and aid else f"_anon_{idx}", []).append(ev)
    return budget._merge_attempts(events), acceptances, raw_by_attempt


def _task_metrics(
    task_id: str,
    all_attempts: list[dict[str, Any]],
    all_acceptances: list[dict[str, Any]],
    raw_by_attempt: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    scoped = budget._filter_snapshot_by_task({"attempts": all_attempts, "acceptances": all_acceptances}, task_id)
    attempts = [a for a in scoped["attempts"] if not a.get("cached")]
    acceptances = scoped["acceptances"]
    if not attempts and not acceptances:
        return {
            "ledger_status": "missing", "incomplete_input_calls": None,
            "measured_uncached_input_tokens": None, "estimated_input_tokens": None,
            "rework_business_count": None, "rework_env_count": None,
        }

    measured_net, estimated_inp, incomplete = [], [], 0
    for row in attempts:
        raw = raw_by_attempt.get(str(row.get("attempt_id") or ""), [])
        kind = _classify_attempt(row, raw)
        if kind == "measured":
            measured_net.append(int(row.get("uncached_input_tokens") or 0))
        elif kind == "estimated":
            estimated_inp.append(int(row.get("input_tokens") or 0))
        else:
            incomplete += 1
            if not any(ev.get("phase") == "finish" and _is_num(ev.get("input_tokens")) for ev in raw):
                starts = [
                    int(ev["input_tokens"]) for ev in raw
                    if ev.get("phase") == "start" and bool(ev.get("estimated", False))
                    and _is_num(ev.get("input_tokens")) and int(ev["input_tokens"]) > 0
                ]
                if starts:
                    estimated_inp.append(starts[-1])

    failed = [a for a in acceptances if a.get("outcome") == "failed"]
    if not attempts:
        status = "acceptances_only"
    elif measured_net and not estimated_inp and not incomplete:
        status = "measured"
    elif incomplete and not measured_net:
        status = "incomplete"
    elif estimated_inp and not measured_net:
        status = "estimated_only"
    else:
        status = "mixed"
    return {
        "ledger_status": status, "incomplete_input_calls": incomplete,
        "measured_uncached_input_tokens": sum(measured_net) if measured_net else None,
        "estimated_input_tokens": sum(estimated_inp) if estimated_inp else None,
        "rework_business_count": sum(1 for a in failed if a.get("category") == "business"),
        "rework_env_count": sum(1 for a in failed if a.get("category") == "env"),
    }


def _cmd_report(args: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(args.root)
    data = _load_store(budget._check_path(root / "tasks" / "decision-pilot" / "records.json"))
    all_attempts, all_acceptances, raw_by_attempt = _load_ledger(root)

    signal_counts = {sig: 0 for sig in SIGNAL_LABELS}
    rows: list[dict[str, Any]] = []
    for task_id in sorted(data["tasks"]):
        entry = data["tasks"][task_id]
        sigs = sorted(s for s in (entry.get("signals") or []) if s in SIGNAL_LABELS)
        for sig in sigs:
            signal_counts[sig] += 1
        rows.append({
            "task_id": task_id, "intent_status": _intent_status(sigs), "signals": sigs,
            "stop_triggers": entry.get("stop_triggers") or [],
            "evidence": entry.get("evidence"), "note": entry.get("note"),
            "ledger": _task_metrics(task_id, all_attempts, all_acceptances, raw_by_attempt),
        })

    enrolled, stopped = len(rows), bool(data["stopped"])
    intent_unknown = sum(1 for r in rows if r["intent_status"] == "unknown")
    ledgers = [r["ledger"] for r in rows]
    sum_opt = lambda key: sum(vals) if (vals := [m[key] for m in ledgers if m[key] is not None]) else None
    return {
        "ok": True, "limit": MAX_PILOT_TASKS, "enrolled_count": enrolled,
        "accepting_new_tasks": (not stopped) and enrolled < MAX_PILOT_TASKS,
        "stopped": stopped, "stop_events": data["stop_events"],
        "intent_unknown_count": intent_unknown, "intent_known_count": enrolled - intent_unknown,
        "signal_counts": signal_counts,
        "ledger_present_tasks": sum(1 for m in ledgers if m["ledger_status"] != "missing"),
        "ledger_missing_tasks": sum(1 for m in ledgers if m["ledger_status"] == "missing"),
        "tasks_with_incomplete_inputs": sum(1 for m in ledgers if m["incomplete_input_calls"]),
        "measured_uncached_input_tokens_total": sum_opt("measured_uncached_input_tokens"),
        "estimated_input_tokens_total": sum_opt("estimated_input_tokens"),
        "rework_business_count_total": sum_opt("rework_business_count"),
        "rework_env_count_total": sum_opt("rework_env_count"),
        "tasks": rows,
    }


def _format_text(rep: dict[str, Any]) -> str:
    fmt = lambda v: "缺失" if v is None else str(v)
    yn = lambda b: "是" if b else "否"
    sc = rep["signal_counts"]
    lines = [
        f"试点进度：{rep['enrolled_count']}/{rep['limit']} 单（可新录：{yn(rep['accepting_new_tasks'])}｜已停止：{yn(rep['stopped'])}）",
        f"原意认可：明确确认 {sc['confirmed']}｜原意纠正 {sc['intent_corrected']}｜原意认可未知 {rep['intent_unknown_count']}（已知分母 {rep['intent_known_count']}）",
        f"其他反馈：新增需求 {sc['new_requirement']}｜必要授权 {sc['necessary_auth']}",
        f"账本概况：有记录 {rep['ledger_present_tasks']}｜缺失 {rep['ledger_missing_tasks']}｜含数据不全 {rep['tasks_with_incomplete_inputs']}",
        f"输入与返修：实测净输入 {fmt(rep['measured_uncached_input_tokens_total'])}｜估算输入 {fmt(rep['estimated_input_tokens_total'])}｜业务返修 {fmt(rep['rework_business_count_total'])}｜环境返修 {fmt(rep['rework_env_count_total'])}",
    ]
    for row in rep["tasks"]:
        m, sigs = row["ledger"], "、".join(SIGNAL_LABELS[s] for s in row["signals"]) or "无"
        lines.append(
            f"- {row['task_id']}｜{INTENT_LABELS[row['intent_status']]}｜反馈：{sigs}｜账本：{LEDGER_LABELS[m['ledger_status']]}"
            f"｜实测净输入：{fmt(m['measured_uncached_input_tokens'])}｜业务返修：{fmt(m['rework_business_count'])}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="前瞻 10 单中台决策试点记录工具")
    parser.add_argument("--root", help="数据根目录（默认当前仓库）")
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("register", "update"):
        p = sub.add_parser(name)
        p.add_argument("--task-id", required=True)
        if name == "register":
            p.add_argument("--replay", action="store_true")
        for flag in ("--confirmed", "--intent-corrected", "--new-requirement", "--necessary-auth", "--unauthorized", "--unverified-misjudgment"):
            p.add_argument(flag, action="store_true")
        for opt in ("--evidence", "--risk", "--note", "--stop-reason"):
            p.add_argument(opt)

    stp = sub.add_parser("stop")
    stp.add_argument("--reason", required=True)
    stp.add_argument("--task-id")
    stp.add_argument("--unauthorized", action="store_true")
    stp.add_argument("--unverified-misjudgment", action="store_true")

    rep = sub.add_parser("report")
    rep.add_argument("--format", choices=("json", "text"), default="json")

    syn = sub.add_parser("sync")
    syn.add_argument("--root", default=argparse.SUPPRESS)
    syn.add_argument("--started-at", "--since", dest="started_at", required=True)

    args = parser.parse_args(argv)
    try:
        if args.command in ("register", "update"):
            result = _mutate_task(args, allow_create=(args.command == "register"))
        elif args.command == "stop":
            root, tid = _resolve_root(args.root), (_validate_task_id(args.task_id) if args.task_id else None)
            triggers = [k for k in ("unauthorized", "unverified_misjudgment") if getattr(args, k, False)]
            with _locked_store(root) as (_td, data):
                _record_stop(data, args.reason, tid, triggers)
                result = {"ok": True, "action": "stopped", "enrolled_count": len(data["tasks"]), "stopped": True}
        elif args.command == "sync":
            result = sync_tasks(args.root, args.started_at)
        else:
            result = _cmd_report(args)
            if args.format == "text":
                print(_format_text(result))
                return 0
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
