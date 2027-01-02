"""Unified role, Web-first dispatch, cross-family review, and delivery gates."""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any

from .config import ROOT, load_team, resolve_active_pm, resolve_main_cli, resolve_member_id
from .taxonomy import TaskGroup, known_kinds
from . import budget, contract, quota, routing_engine

logger = logging.getLogger("cowork.gate")

_KIND_GROUPS = {
    "CODE_KINDS": TaskGroup.CODE,
    "TEXT_KINDS": TaskGroup.TEXT,
    "WEB_FIRST_KINDS": TaskGroup.WEB_FIRST,
}


def get_kinds(group: str | None = None):
    if group is not None:
        return known_kinds(group)
    return sorted(known_kinds())


def __getattr__(name: str):
    if name == "KINDS":
        return get_kinds()
    if name in _KIND_GROUPS:
        return get_kinds(_KIND_GROUPS[name])
    raise AttributeError(name)


WEB_CHANNELS = frozenset({"google_flow", "chatgpt_web"})
VISUAL_CHANNELS = WEB_CHANNELS
ALL_DISPATCH_CHANNELS = sorted(WEB_CHANNELS | {"local_cli"})
PLATFORMS = ("generic", "blog", "social")
FALLBACK_REASONS = ("quota_exhausted", "web_unavailable", "auth_or_captcha")
REVIEW_VERDICT_INSTRUCTION = (
    "\n\n【复核结论格式契约】复核结论首行必须独立输出 VERDICT: APPROVE 或 "
    "VERDICT: REQUEST_CHANGES（不加前缀编号与额外修饰），随后给出一手实测依据或逐条缺陷清单。"
)
_VISUAL_PASS_RE = re.compile(r"\bVISUAL-PASS\b")
_REVIEW_VERDICT = re.compile(
    r"^[#*_>`\s-]*VERDICT[*_`\s]*:[*_`\s]*(APPROVED?|PASS(?:ED)?|REJECT(?:ED)?|FAIL(?:ED)?|REQUEST_CHANGES)(?=\b|_+(?:\W|$))",
    re.IGNORECASE,
)


def get_web_channels(team: dict[str, Any] | None = None) -> frozenset[str]:
    try:
        data = load_team() if team is None else team
    except (OSError, ValueError):
        return WEB_CHANNELS
    members = data.get("members") or {}
    channels = {
        ident
        for ident, cfg in members.items()
        if isinstance(cfg, dict) and isinstance(cfg.get("web"), dict)
    }
    return frozenset(channels) if channels else WEB_CHANNELS


def _has_visual_pass(path: str | Path) -> bool:
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return False
    return _VISUAL_PASS_RE.search(text) is not None


class GateInputError(ValueError):
    """A delivery input the caller can correct without consuming the attempt."""


def evidence(path: str | Path | None) -> bool:
    if not path:
        return False
    try:
        p = Path(path)
        return p.exists() and p.is_file() and not p.is_symlink() and p.stat().st_size > 0
    except OSError:
        return False


def json_evidence(path: str | Path | None) -> dict[str, Any] | None:
    if not evidence(path):
        return None
    try:
        with Path(path).open(encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else None
    except (OSError, UnicodeError, ValueError):
        return None


def nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _check_verification(data: dict[str, Any]) -> None:
    if "tests" in data and not isinstance(data["tests"], dict):
        raise GateInputError("verification evidence tests must be a JSON object")
    tests = data.get("tests") if isinstance(data.get("tests"), dict) else {}
    for obj in (data, tests):
        if "ok" in obj and type(obj["ok"]) is not bool:
            raise GateInputError("verification evidence ok must be a boolean")
        if "returncode" in obj and type(obj["returncode"]) is not int:
            raise GateInputError("verification evidence returncode must be an integer (top-level or in tests)")
    codes = [obj["returncode"] for obj in (data, tests) if "returncode" in obj]
    if any(obj.get("ok") is False for obj in (data, tests)) or any(code != 0 for code in codes):
        raise ValueError("verification evidence must report ok=true or returncode=0 (top-level or in tests)")
    if "ok" not in data and not codes:
        raise GateInputError("verification evidence requires ok, returncode or tests.returncode")


def web_receipt(
    path: str | Path | None,
    author_family: str,
    *,
    task_kind: str | None = None,
    expected_task_id: str | None = None,
    expected_frozen_file: str | Path | None = None,
) -> bool:
    return _valid_receipt(json_evidence(path), author_family, task_kind, expected_task_id, expected_frozen_file)


def _valid_receipt(data, author_family, task_kind, expected_task_id, expected_frozen_file) -> bool:
    if data is None or (task_kind is not None and task_kind not in get_kinds(TaskGroup.WEB_FIRST.value)):
        return False
    if not (
        nonempty(data.get("task_id"))
        and nonempty(data.get("frozen_file"))
        and nonempty(data.get("evidence_file"))
        and isinstance(data.get("frozen_sha256"), str)
        and re.fullmatch(r"[0-9a-fA-F]{64}", data["frozen_sha256"]) is not None
        and nonempty(data.get("channel"))
        and data["channel"] in get_web_channels()
        and nonempty(data.get("author_family"))
        and data["author_family"].strip().lower() == author_family
    ):
        return False
    frozen_path = Path(data["frozen_file"])
    if not evidence(frozen_path) or not evidence(data["evidence_file"]) or not _has_visual_pass(data["evidence_file"]):
        return False
    try:
        actual_sha = hashlib.sha256(frozen_path.read_bytes()).hexdigest().lower()
    except OSError:
        return False
    if actual_sha != data["frozen_sha256"].lower():
        return False
    if expected_task_id is not None:
        if not nonempty(expected_task_id) or data["task_id"].strip() != expected_task_id.strip():
            return False
    if expected_frozen_file is not None:
        if not evidence(expected_frozen_file):
            return False
        try:
            if not frozen_path.samefile(Path(expected_frozen_file)):
                return False
        except OSError:
            return False
    return True


def check_role(
    author: str,
    reviewer: str,
    pm: str | None = None,
    fallback_reason: str | None = None,
    fallback_evidence: str | Path | None = None,
    team: dict[str, Any] | None = None,
    *,
    task_kind: str | None = None,
    task_profile: str | None = None,
    main_cli: str | None = None,
    main_session_id: str | None = None,
) -> dict[str, Any]:
    team = load_team() if team is None else team
    entry = resolve_main_cli(main_cli, main_session_id)
    return _check_role(author, reviewer, pm, fallback_reason, fallback_evidence, team, entry,
                       task_kind=task_kind, task_profile=task_profile)


def _check_role(author, reviewer, pm, fallback_reason, fallback_evidence, team, entry, *,
                task_kind=None, task_profile=None):
    from . import quota as _quota

    members = team["members"]
    active_pm = resolve_active_pm(team, main_cli=entry)
    if pm is not None and pm != active_pm:
        raise ValueError("pm does not match active PM")
    try:
        author = resolve_member_id(author, team)
        reviewer = resolve_member_id(reviewer, team)
    except ValueError as exc:
        raise ValueError("author, reviewer and PM must be known members") from exc
    if fallback_reason == "auth_or_captcha":
        raise ValueError("authentication or captcha prohibits fallback")
    if active_pm not in members:
        raise ValueError("author, reviewer and PM must be known members")
    direct = team["policies"].get("pm_direct_author_by_main_cli", {}).get(entry)
    dynamic_direct = _quota.is_pm_direct_author_active(active_pm, team=team) is not None
    if author == active_pm and direct != active_pm and not dynamic_direct and (
        not nonempty(fallback_reason) or not evidence(fallback_evidence)
    ):
        raise ValueError("PM author requires a nonempty fallback reason and evidence file")
    if author == reviewer:
        raise ValueError("author and reviewer must differ")
    for ident in (author, reviewer):
        is_paused, reason = _quota.is_member_paused(ident, team, active_pm=active_pm)
        if is_paused:
            suffix = f": {reason}" if reason else ""
            raise ValueError(f"member {ident} is paused{suffix}")
    if members[author]["family"] == members[reviewer]["family"]:
        raise ValueError("same-family review forbidden")
    allowed = members[author].get("reviewer_families")
    if allowed is not None and members[reviewer]["family"] not in allowed:
        raise ValueError(f"reviewer family not allowed for {author}")
    profile = None if task_profile == "local" else task_profile
    routing_engine.require_capability(team, reviewer, task_kind, profile, reviewer=True)
    if task_profile == "local":
        raise ValueError("固定工作请使用本地脚本 local_script，不派模型")
    if author != active_pm:
        author_profile = profile if profile is not None else routing_engine.default_profile_for_kind(task_kind)
        if author_profile is not None:
            routing_engine.require_capability(team, author, task_kind, author_profile)
    return {"ok": True, "author": author, "reviewer": reviewer, "pm": active_pm}


def check_skip_member(
    member: str,
    team: dict[str, Any] | None = None,
    *,
    quota_path: str | Path | None = None,
    quota_cache_path: str | Path | None = None,
    now: Any = None,
) -> dict[str, Any]:
    """Allow skipping/not scheduling a member ONLY when paused or in active cooldown."""
    from . import quota as _quota

    resolved_team = load_team() if team is None else team
    canonical = resolve_member_id(member, resolved_team)
    policies = resolved_team.get("policies") or {}
    allowed_states = tuple(policies.get("skip_member_only_when") or ("paused", "cooldown"))
    if "cooldown" in allowed_states and "exhausted" not in allowed_states:
        allowed_states = (*allowed_states, "exhausted")
    path_arg = Path(quota_path) if quota_path is not None else None
    cache_arg = Path(quota_cache_path) if quota_cache_path is not None else None
    avail = _quota.member_availability(
        resolved_team, path=path_arg, quota_cache_path=cache_arg, now=now,
    ).get(canonical)
    state = (avail or {}).get("state") or "available"
    if state not in allowed_states:
        raise ValueError(
            f"成员 {canonical} 未停用且未耗尽额度（当前状态：{state}），"
            "禁止跳过调度；出现工具/超时/脚本问题须先定位并修复"
        )
    return {
        "ok": True,
        "member": canonical,
        "state": state,
        "available_at": (avail or {}).get("available_at"),
        "reason": (avail or {}).get("reason"),
    }


def check_dispatch(
    *,
    task_kind: str,
    channel: str,
    platform: str = "generic",
    fallback_reason: str | None = None,
    web_evidence: str | Path | None = None,
    chatgpt_web_evidence: str | Path | None = None,
    google_flow_evidence: str | Path | None = None,
    context_file: str | Path | None = None,
    require_context_if_exists: str | Path | None = None,
) -> dict[str, Any]:
    web_channels = get_web_channels()
    if platform not in PLATFORMS:
        raise ValueError(f"unsupported platform: {platform}")
    if task_kind not in get_kinds():
        raise ValueError(f"unknown task kind: {task_kind}")
    if channel not in (web_channels | {"local_cli"}):
        raise ValueError(f"unknown channel: {channel}")
    if fallback_reason is not None and fallback_reason not in FALLBACK_REASONS:
        raise ValueError(f"unknown fallback reason: {fallback_reason}")

    for value in (require_context_if_exists, context_file):
        if value is not None and not str(value).strip():
            raise ValueError("context path must be nonempty")

    for ev in (web_evidence, chatgpt_web_evidence, google_flow_evidence):
        if ev is not None and not evidence(ev):
            raise ValueError("web evidence must be a nonempty regular non-symlink file")

    expected = Path(require_context_if_exists) if require_context_if_exists is not None else None
    if expected is not None and expected.exists():
        if not evidence(context_file) or not Path(context_file).samefile(expected):
            raise ValueError("existing expected context requires the matching nonempty context file")
    elif context_file is not None and not evidence(context_file):
        raise ValueError("context file must be a nonempty regular non-symlink file")

    if fallback_reason == "auth_or_captcha":
        raise ValueError("authentication or captcha prohibits fallback")

    if task_kind in get_kinds(TaskGroup.WEB_FIRST.value):
        if channel not in web_channels or fallback_reason is not None:
            names = "google_flow or chatgpt_web" if web_channels == WEB_CHANNELS else " or ".join(sorted(web_channels))
            raise ValueError(f"{task_kind} requires {names} and does not permit fallback")
    elif channel != "local_cli":
        raise ValueError("text and code tasks require local_cli")
    return {"ok": True}


def check_review(
    *,
    task_kind: str,
    author_family: str,
    reviewer_family: str,
    platform: str = "generic",
    web_receipt_path: str | Path | None = None,
    expected_task_id: str | None = None,
    expected_frozen_file: str | Path | None = None,
    fallback_reason: str | None = None,
    web_evidence: str | Path | None = None,
    google_flow_evidence: str | Path | None = None,
    chatgpt_web_evidence: str | Path | None = None,
) -> dict[str, Any]:
    if fallback_reason == "auth_or_captcha":
        raise ValueError("authentication or captcha prohibits fallback")
    if platform not in PLATFORMS:
        raise ValueError(f"unsupported platform: {platform}")
    if task_kind not in get_kinds():
        raise ValueError(f"unknown task kind: {task_kind}")
    author = author_family.strip().lower()
    reviewer = reviewer_family.strip().lower()
    if not author or not reviewer:
        raise ValueError("author and reviewer families must be nonempty")
    if author == reviewer:
        raise ValueError("same-family review forbidden")
    if task_kind in get_kinds(TaskGroup.WEB_FIRST.value):
        if fallback_reason is not None:
            raise ValueError(f"{task_kind} does not permit fallback")
        effective_evidence = (
            web_evidence
            if web_evidence is not None
            else (chatgpt_web_evidence if chatgpt_web_evidence is not None else google_flow_evidence)
        )
        effective_receipt = web_receipt_path if web_receipt_path is not None else effective_evidence
        if effective_evidence is not None and not evidence(effective_evidence):
            raise GateInputError("Web-first review web_evidence must be a nonempty regular non-symlink file")
        receipt = json_evidence(effective_receipt)
        if not _valid_receipt(receipt, author, task_kind, expected_task_id, expected_frozen_file):
            raise GateInputError("Web-first review requires a valid Web JSON receipt matching the author")
    return {"ok": True}


def _review_verdict(path: Path) -> str:
    approved = None
    try:
        with path.open(encoding="utf-8-sig") as review:
            for index, line in enumerate(review):
                if index == 0 and line.lstrip().startswith("[ERROR]"):
                    raise GateInputError("review file appears to be an error log, not a review")
                match = _REVIEW_VERDICT.match(line)
                if match:
                    verdict = match[1].upper()
                    if verdict.startswith(("REJECT", "FAIL", "REQUEST_CHANGES")):
                        raise GateInputError(f"review file verdict is {verdict}")
                    approved = verdict
    except (OSError, UnicodeError) as exc:
        raise GateInputError("could not read review file") from exc
    if not approved:
        raise GateInputError("review file requires an explicit approving VERDICT")
    return approved


_COUNCIL_HEADING = "## 合议要求"
_COUNCIL_LINE = re.compile(r"^至少 ([1-9]\d*) 席跨家族独立复核。原因：(.+)。$")


def _parse_brief_council(text: str) -> dict[str, Any] | None:
    lines = text.splitlines()
    indexes = [idx for idx, line in enumerate(lines) if line.strip() == _COUNCIL_HEADING]
    if not indexes:
        return None
    if len(indexes) != 1:
        raise GateInputError("brief.md council requirement is malformed")
    body = []
    for line in lines[indexes[0] + 1:]:
        if line.startswith("## "):
            break
        if line.strip():
            body.append(line.strip())
    if len(body) != 1:
        raise GateInputError("brief.md council requirement is malformed")
    match = _COUNCIL_LINE.match(body[0])
    if match is None:
        raise GateInputError("brief.md council requirement is malformed")
    return dict(required=True, min_seats=int(match.group(1)), reason=match.group(2))


def _brief_council(folder: Path) -> dict[str, Any] | None:
    brief = folder / "brief.md"
    if not evidence(brief):
        return None
    try:
        return _parse_brief_council(brief.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        raise GateInputError("could not read brief.md") from exc


def _consumed_review_ids(acceptances: list[dict[str, Any]]) -> set[str]:
    return budget.consumed_review_ids(acceptances)


def _council_evidence(entries: list[str] | tuple[str, ...], author: str,
                      reviewer: str, pm: str, team: dict[str, Any], *,
                      task_kind: str, task_profile: str | None = None,
                      main_cli: str | None = None, main_session_id: str | None = None) -> list[tuple[str, Path]]:
    if not isinstance(entries, (list, tuple)):
        raise GateInputError("council_reviews must be a list or tuple of MEMBER:PATH entries")
    members = team["members"]
    families = {members[author]["family"], members[reviewer]["family"]}
    reviews = []
    for entry in entries:
        member, sep, path = entry.partition(":") if isinstance(entry, str) else ("", "", "")
        if not sep or not member.strip() or not path.strip():
            raise GateInputError("council review must use MEMBER:PATH")
        try:
            member = resolve_member_id(member.strip(), team)
        except ValueError as exc:
            raise GateInputError(str(exc)) from exc
        if quota.is_member_paused(member, team, active_pm=pm)[0]:
            raise GateInputError(f"council reviewer {member} is paused")
        family = members[member]["family"]
        if family in families:
            raise GateInputError(f"same-family council review forbidden: {member}")
        if member == pm:
            raise GateInputError(f"council reviewer {member} cannot be the active PM")
        try:
            check_role(author, member, pm, team=team, task_kind=task_kind, task_profile=task_profile,
                       main_cli=main_cli, main_session_id=main_session_id)
        except ValueError as exc:
            raise GateInputError(str(exc)) from exc
        families.add(family)
        reviews.append((member, Path(path)))
    return reviews


def _check_registered_card(folder, key):
    if key and Path(key).name == key:
        registered = ROOT / "tasks" / key
        path = registered / "contract.json"
        if (path.is_symlink() or path.exists()) and registered.resolve() != folder.resolve():
            raise GateInputError("registered contract.json required")


def _bind_review(folder, task_id, attempt_id, reviewer_attempt_id, author, reviewer, kind, digest, strict,
                 exclude=None):
    snapshot = budget.ledger_snapshot(read_only=True)
    rows = snapshot["attempts"]
    source = next((r for r in rows if r.get("attempt_id") == attempt_id), None)
    if (not source or not attempt_id or source.get("member") != author or source.get("task_kind") != kind
            or (task_id is not None and source.get("task_id") != task_id)
            or source.get("cached") or source.get("outcome") != "ok"
            or budget.infer_attempt_role(source) != "author"
            or (kind in ("code", "script") and source.get("access") == "read-only")
            or any(e.get("source_attempt_id") == attempt_id for e in snapshot["acceptances"])):
        raise GateInputError("派单不存在、已验收或与任务不符")
    _check_registered_card(folder, source.get("task_id"))
    if not strict:
        return None
    author_end_ts = budget._parse_event_ts(source.get("finish_ts") or source.get("ts"))
    if source.get("finish_seq") is None or author_end_ts is None:
        raise GateInputError("missing author completion evidence")
    consumed = _consumed_review_ids(snapshot["acceptances"])
    if exclude:
        consumed.update(exclude)
    latest = None
    selected = None
    for row in rows:
        rid = row.get("attempt_id")
        if rid in consumed or (reviewer_attempt_id is not None and rid != reviewer_attempt_id):
            continue
        ts = budget._parse_event_ts(row.get("ts"))
        if (not rid or rid == attempt_id or not source.get("task_id") or row.get("task_id") != source["task_id"]
                or row.get("member") != reviewer or row.get("role") != "reviewer"
                or row.get("access") != "read-only" or row.get("cached") or row.get("outcome") != "ok"
                or row.get("start_seq") is None or row["start_seq"] <= source["finish_seq"]
                or ts is None or ts < author_end_ts):
            continue
        if latest is None or ts >= latest:
            latest, selected = ts, row
    if selected is None:
        raise GateInputError("missing independent read-only reviewer attempt")
    if selected.get("reviewed_attempt_id") != attempt_id:
        raise GateInputError("reviewed_attempt_id mismatch")
    if selected.get("reviewed_files_sha256") != digest:
        raise GateInputError("reviewed_files_sha256 mismatch")
    return selected["attempt_id"]


def check_pre_review(task_dir, *, task_id=None, author_log=None, delivery_files=None):
    from . import annotation_guard, config

    folder = Path(task_dir)
    brief = folder / "brief.md"
    credentials = [brief, folder / "contract.json"]
    checks, failures = [], []

    def check(label, action):
        try:
            result = action()
        except (OSError, ValueError, TypeError, SyntaxError, RuntimeError, KeyError, AttributeError) as exc:
            failures.append({"check": label, "error": str(exc)})
            return None
        checks.append(label)
        return result

    def read_card():
        if task_id is not None and task_id != folder.name:
            raise ValueError("task_id mismatch")
        _check_registered_card(folder, folder.name)
        if annotation_guard._linked(brief):
            raise ValueError("linked task directory")
        return contract.read(folder)

    def read_evidence(path):
        if not evidence(path) or annotation_guard._linked(path) or path.stat().st_nlink != 1:
            raise ValueError(f"{path} must be a nonempty unlinked regular file")
        text = path.read_text(encoding="utf-8-sig")
        if not text.strip():
            raise ValueError(f"{path} is blank")
        return text

    card = check("contract.json", read_card)
    text = check("brief.md", lambda: read_evidence(brief))
    if card and text:
        def match_brief():
            from .auto_route import render_route

            if not text.startswith(contract.render_brief(card, render_route).rstrip()):
                raise ValueError("brief.md conflicts with contract.json")
        check("brief contract", match_brief)

    def read_log():
        if not isinstance(author_log, (str, Path)) or not str(author_log).strip():
            raise ValueError("--author-log is required")
        log = Path(author_log)
        if any(p.exists() and log.samefile(p) for p in credentials):
            raise ValueError("author_log must be separate from task files")
        read_evidence(log)
        credentials.append(log)

    def read_kind():
        from .auto_route import parse_brief_header

        kind = card["task_kind"] if card else parse_brief_header(text or "")[0]
        if kind not in get_kinds():
            raise ValueError("unknown task kind")
        return kind

    check("author_log", read_log)
    kind = check("task_kind", read_kind)

    if isinstance(delivery_files, (str, Path)):
        delivery_files = [delivery_files]

    def scan():
        annotation_guard.check_files(kind, delivery_files, credentials)
        paths = [Path(item) for item in delivery_files or ()]
        for path in paths:
            if path.stat().st_nlink != 1:
                raise ValueError(f"{path} must not be hard-linked")
        return paths

    paths = check("annotation_guard", scan) if kind else None
    if paths is not None:
        check("delivery_digest", lambda: budget.delivery_digest(delivery_files))
    for path in paths or ():
        if path.suffix.lower() in (".py", ".pyi", ".pyw"):
            check(f"ast {path}", lambda: ast.parse(path.read_bytes(), filename=str(path)))
        if path.suffix.lower() == ".json":
            check(f"json {path}", lambda: json.loads(path.read_text(encoding="utf-8-sig")))
            if path.absolute().parent.name == "config" and path.name in ("team.json", "guide.json"):
                if path.name == "guide.json":
                    check(f"guide {path}", lambda: config.load_guide(path))
                check(f"team {path}", lambda: config.load_team(path) if path.name == "team.json" else config.load_team())
    if card and card.get("counterexamples"):
        check("counterexamples", lambda: contract.require_counterexamples(folder, "post_write"))
    return {"ok": not failures, "checks": checks, "failures": failures}


def _check_delivery_impl(
    task_dir: str | Path,
    author: str,
    reviewer: str,
    author_log: str | Path,
    review_file: str | Path,
    task_kind: str,
    web_receipt: str | Path | None = None,
    pm: str | None = None,
    fallback_reason: str | None = None,
    fallback_evidence: str | Path | None = None,
    platform: str = "generic",
    team: dict[str, Any] | None = None,
    *,
    main_cli: str | None = None,
    main_session_id: str | None = None,
    verify_evidence: str | Path | None = None,
    require_matching_fingerprint: bool = False,
    web_evidence: str | Path | None = None,
    google_flow_evidence: str | Path | None = None,
    chatgpt_web_evidence: str | Path | None = None,
    task_id: str | None = None,
    attempt_id: str | None = None,
    reviewer_attempt_id: str | None = None,
    delivery_files=None,
    council_reviews: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    team = load_team() if team is None else team
    if not nonempty(task_kind) or task_kind not in get_kinds():
        raise GateInputError("unknown task kind")
    try:
        folder = Path(task_dir)
    except TypeError as exc:
        raise GateInputError("task directory must be a path") from exc
    try:
        _check_registered_card(folder, task_id or folder.name)
        card = contract.read(folder, team)
    except (OSError, ValueError) as exc:
        raise GateInputError(str(exc)) from exc
    try:
        if card:
            if task_id not in (None, card["task_id"]) or task_kind != card["task_kind"] or not attempt_id:
                raise GateInputError("contract.json task mismatch, matching attempt_id required")
            task_id = card["task_id"]
        declared = _brief_council(folder)
        if declared is not None and card is None:
            raise GateInputError("brief.md council requirement requires contract.json")
        if card is not None and declared != card.get("council"):
            raise GateInputError("brief.md council requirement mismatch")
        task_profile = (card.get("task_profile") or (card.get("route") or {}).get("task_profile")) if card else None
        result = check_role(author, reviewer, pm, fallback_reason, fallback_evidence, team,
                            task_kind=task_kind, task_profile=task_profile,
                            main_cli=main_cli, main_session_id=main_session_id)
        if card and any(result[key] != value for key, value in card["roles"].items()):
            raise GateInputError("contract.json role mismatch")
        if card and card.get("counterexamples"):
            contract.require_counterexamples(folder, "post_write")
    except GateInputError:
        raise
    except (OSError, ValueError) as exc:
        if card or reviewer_attempt_id is not None:
            raise GateInputError(str(exc)) from exc
        raise
    author, reviewer = result["author"], result["reviewer"]
    extra_reviews = [] if council_reviews is None else _council_evidence(
        council_reviews, author, reviewer, result["pm"], team, task_kind=task_kind, task_profile=task_profile,
        main_cli=main_cli, main_session_id=main_session_id)
    council_seats = [reviewer, *(member for member, _ in extra_reviews)]
    council = (card.get("council") if card else None) or declared
    if council and len(council_seats) < council["min_seats"]:
        raise GateInputError(f"council requires at least {council['min_seats']} seats, got {len(council_seats)}")
    try:
        files = (
            ("brief", Path(task_dir) / "brief.md"),
            ("author log", Path(author_log)),
            ("review file", Path(review_file)),
        )
    except TypeError as exc:
        raise GateInputError("task directory, author log and review file must be paths") from exc
    if card:
        files += (("contract", folder / "contract.json"),)
    thread = Path(task_dir) / "thread.md"
    if thread.is_symlink() or thread.exists():
        files += (("thread", thread),)
    files += tuple((f"council review file for {member}", path) for member, path in extra_reviews)
    for label, path in files:
        if not evidence(path):
            raise GateInputError(label + " must be a nonempty regular non-symlink file")
    for idx, (label, path) in enumerate(files):
        for other_label, other_path in files[idx + 1 :]:
            try:
                same_file = path.samefile(other_path)
            except OSError as exc:
                raise GateInputError(f"could not compare {label} and {other_label}") from exc
            if same_file:
                raise GateInputError(label + " and " + other_label + " must be different files")
    _review_verdict(Path(review_file))
    for _, path in extra_reviews:
        _review_verdict(path)
    from .annotation_guard import check_files

    credentials = [path for _, path in files]
    credentials.extend((verify_evidence, fallback_evidence, web_receipt, web_evidence, google_flow_evidence, chatgpt_web_evidence))
    if delivery_files and web_receipt and task_kind in get_kinds(TaskGroup.WEB_FIRST.value):
        receipt = json_evidence(web_receipt) or {}
        credentials.extend((receipt.get('frozen_file'), receipt.get('evidence_file')))
    check_files(task_kind, delivery_files, credentials)
    try:
        digest = budget.delivery_digest(delivery_files)
    except (OSError, ValueError) as exc:
        raise GateInputError(str(exc)) from exc
    if task_kind in get_kinds(TaskGroup.WEB_FIRST.value):
        check_review(
            task_kind=task_kind,
            platform=platform,
            author_family=team["members"][author]["family"],
            reviewer_family=team["members"][reviewer]["family"],
            web_receipt_path=web_receipt,
            expected_task_id=Path(task_dir).resolve().name or None,
            expected_frozen_file=author_log,
            fallback_reason=fallback_reason,
            web_evidence=web_evidence,
            google_flow_evidence=google_flow_evidence,
            chatgpt_web_evidence=chatgpt_web_evidence,
        )
    if require_matching_fingerprint and verify_evidence is None:
        raise GateInputError("verification evidence with workspace fingerprint is required")
    if task_kind in ("code", "script") and verify_evidence is None:
        raise GateInputError("verification evidence is required for code/script delivery")
    if verify_evidence is not None:
        try:
            data = json_evidence(verify_evidence)
        except (RecursionError, TypeError):
            data = None
        if data is None:
            raise GateInputError("verification evidence must be a nonempty regular non-symlink JSON object file")
        from . import verification
        try:
            if task_kind in ("code", "script"):
                verification.verify(data, Path(verify_evidence), task_dir, task_id, attempt_id, delivery_files)
            elif require_matching_fingerprint and data.get("workspace_fingerprint") != verification.fingerprint():
                raise ValueError("workspace fingerprint mismatch")
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise GateInputError(f"verification evidence rejected: {exc}") from exc
        _check_verification(data)
    council_reviewer_attempt_ids = []
    if attempt_id is not None or reviewer_attempt_id is not None:
        strict = reviewer_attempt_id is not None or bool(card and card["review"]["strict_version_binding"])
        reviewer_attempt_id = _bind_review(folder, task_id, attempt_id, reviewer_attempt_id,
                                           author, reviewer, task_kind, digest, strict)
        if strict:
            bound = {reviewer_attempt_id} if reviewer_attempt_id else set()
            for member, _ in extra_reviews:
                council_attempt_id = _bind_review(folder, task_id, attempt_id, None,
                                                  author, member, task_kind, digest, True, exclude=bound)
                if not council_attempt_id or council_attempt_id in bound:
                    raise GateInputError("missing independent read-only reviewer attempt")
                bound.add(council_attempt_id)
                council_reviewer_attempt_ids.append(council_attempt_id)
    return dict(result, reviewer_attempt_id=reviewer_attempt_id, delivery_sha256=digest,
                council_seats=council_seats, council_reviewer_attempt_ids=council_reviewer_attempt_ids)


def _record_acceptance(args, kwargs, outcome: str, reason: str | None) -> None:
    author = kwargs.get("author")
    if author is None and len(args) > 1:
        author = args[1]
    task_kind = kwargs.get("task_kind")
    if task_kind is None and len(args) > 5:
        task_kind = args[5]
    if not isinstance(author, str) or not isinstance(task_kind, str):
        return
    if task_kind not in get_kinds():
        return
    council_ids = None
    try:
        task_dir = kwargs.get("task_dir") or (args[0] if args else None)
        task_id = kwargs.get("task_id")
        if task_id is None and task_dir and kwargs.get("attempt_id") is None:
            task_id = Path(task_dir).resolve().name
        raw_council = kwargs.get("council_reviewer_attempt_ids")
        if isinstance(raw_council, (list, tuple)):
            council_ids = [item for item in raw_council if isinstance(item, str) and item] or None
        budget.record_acceptance(
            member=author,
            task_kind=task_kind,
            outcome=outcome,
            team=kwargs.get("team"),
            reviewer=kwargs.get("reviewer") or (args[2] if len(args) > 2 else None),
            reason=reason,
            source="gate.check_delivery",
            task_id=task_id,
            attempt_id=kwargs.get("attempt_id"),
            reviewer_attempt_id=kwargs.get("reviewer_attempt_id"),
            council_reviewer_attempt_ids=council_ids,
            delivery_sha256=kwargs.get("delivery_sha256"),
            require_match=kwargs.get("attempt_id") is not None,
        )
    except Exception as exc:
        if outcome == "passed" and (
            kwargs.get("attempt_id") is not None
            or kwargs.get("reviewer_attempt_id") is not None
            or bool(council_ids)
        ):
            if isinstance(exc, ValueError):
                raise GateInputError(str(exc)) from exc
            raise
        logger.warning("acceptance record failed author=%s task_kind=%s err=%s", author, task_kind, exc)


def check_delivery(*args, reviewer_attempt_id: str | None = None, dry_run: bool = False,
                   council_reviews: list[str] | tuple[str, ...] | None = None, **kwargs):
    kwargs["reviewer_attempt_id"] = reviewer_attempt_id
    try:
        result = _check_delivery_impl(*args, council_reviews=council_reviews, **kwargs)
    except (GateInputError, TypeError):
        raise
    except Exception as exc:
        if not dry_run:
            _record_acceptance(args, kwargs, "failed", str(exc))
        raise
    result["dry_run"] = dry_run
    if not dry_run:
        _record_acceptance(args, {**kwargs, **result}, "passed", None)
    return result
