from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

from . import config
from .taxonomy import TASK_SPECS, TaskGroup, TaskKind, known_kinds

_REVIEW = dict(required=True, cross_family=True, strict_version_binding=True)
_ROLES = ("pm", "author", "reviewer")
_COUNCIL_REASONS = frozenset({
    "crisis", "high_risk_decision", "high_risk_or_critical_profile", "second_opinion", "explicit",
})


def _checks(kind, description):
    verifier = "project" if kind in ("code", "script") else (
        "web_receipt" if kind in known_kinds(TaskGroup.WEB_FIRST.value) else "review_only")
    return dict(description=description, verifier=verifier,
                expected_deliverables=list(TASK_SPECS[TaskKind(kind)].contract.deliverables))


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _validate(data, task_id, team):
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError("invalid contract.json version")
    if data.get("task_id") != task_id or not re.fullmatch(r"[\w-][\w.-]{0,159}", task_id):
        raise ValueError("contract.json task_id mismatch")
    for key in ("task_kind", "goal", "scope", "outputs", "stop_conditions", "cwd"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise ValueError(f"invalid contract.json {key}")
    if "task_profile" in data:
        task_profile = data.get("task_profile")
        if not isinstance(task_profile, str) or not task_profile.strip():
            raise ValueError("invalid contract.json task_profile")
        profile_tiers = (team.get("routing_policy") or {}).get("profile_min_tier")
        if isinstance(profile_tiers, dict) and profile_tiers and task_profile not in profile_tiers:
            raise ValueError(f"invalid contract.json task_profile: {task_profile}")
    roles = data.get("roles")
    if not isinstance(roles, dict) or set(roles) != set(_ROLES) or any(
            not isinstance(m, str) or m not in team["members"] for m in roles.values()):
        raise ValueError("invalid contract.json roles")
    members = team["members"]
    if members[roles["author"]]["family"] == members[roles["reviewer"]]["family"]:
        raise ValueError("same-family contract.json roles")
    checks = data.get("checks")
    description = checks.get("description") if isinstance(checks, dict) else None
    if (not isinstance(description, str) or not description.strip()
            or checks != _checks(data["task_kind"], description)
            or data.get("review") != _REVIEW or any(v is not True for v in data["review"].values())
            or not Path(data["cwd"]).is_absolute() or "route" not in data):
        raise ValueError("invalid contract.json requirements")
    if "council" in data:
        council = data["council"]
        if (not isinstance(council, dict) or set(council) != {"required", "min_seats", "reason"}
                or council["required"] is not True
                or type(council["min_seats"]) is not int or council["min_seats"] < 2
                or council["reason"] not in _COUNCIL_REASONS
                or (council["reason"] in ("crisis", "high_risk_decision") and council["min_seats"] < 3)):
            raise ValueError("invalid contract.json council")
    if "counterexamples" in data:
        _examples(data["counterexamples"])
    route = data["route"]
    history = data.get("handoff_history", [])
    if not isinstance(history, list):
        raise ValueError("invalid handoff_history")
    previous = None
    used = set()
    for event in history:
        if (not isinstance(event, dict) or not isinstance(event.get("source_attempt_id"), str)
                or not event["source_attempt_id"] or not isinstance(event.get("reason"), str)
                or not re.fullmatch("[0-9a-f]{64}", event.get("previous_sha256", ""))
                or event.get("rework_type") not in ("env", "reasoning", "local_fix", "missing_evidence")
                or event["source_attempt_id"] in used or not event.get("reason")
                or event.get("strategy") not in (
                    "handoff_cross_family", "reroute_same_tier", "manual_handoff", "reviewer_unavailable_handoff"
                )
                or event.get("pm") != roles["pm"]
                or (not route and event.get("strategy") not in ("manual_handoff", "reviewer_unavailable_handoff"))
                or previous and event.get("from_roles") != previous):
            raise ValueError("invalid handoff_history entry")
        before, after = event["from_roles"], event["to_roles"]
        for pair in (before, after):
            if (not isinstance(pair, dict) or set(pair) != set(_ROLES) or pair["pm"] != roles["pm"]
                    or members[pair["author"]]["family"] == members[pair["reviewer"]]["family"]):
                raise ValueError("invalid handoff roles")
        if event.get("strategy") == "manual_handoff":
            if before["author"] == after["author"]:
                raise ValueError("manual handoff must change author")
        elif event.get("strategy") == "reviewer_unavailable_handoff":
            if before["author"] != after["author"] or before["reviewer"] == after["reviewer"]:
                raise ValueError("reviewer_unavailable_handoff must keep author and change reviewer")
        elif (
            members[before["author"]]["family"] == members[after["author"]]["family"]
            or before["author"] == after["reviewer"]
        ):
            raise ValueError("same-family handoff")
        previous = after
        used.add(event["source_attempt_id"])
    if previous and previous != roles:
        raise ValueError("handoff_history roles mismatch")
    if route is not None and (not isinstance(route, dict) or route.get("member") != roles["author"]
            or any(route.get(k) != v for k, v in dict(roles, task_kind=data["task_kind"], cwd=data["cwd"]).items())):
        raise ValueError("contract.json route mismatch")


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate contract field")
    return data


def read(folder: Path, team=None) -> dict | None:
    path = folder / "contract.json"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (folder.is_symlink() or folder.parent.is_symlink()
            or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise ValueError("linked or invalid contract.json")
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), encoding="utf-8") as stream:
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(info, opened) or opened.st_nlink != 1:
                raise ValueError("contract.json changed while opening")
            data = json.load(stream, object_pairs_hook=_unique)
        _validate(data, folder.name, team if team is not None else config.load_team())
        if data.pop("sha256", None) != _digest(data):
            raise ValueError("contract.json checksum mismatch")
        return data
    except (OSError, RecursionError, TypeError, KeyError, ValueError) as exc:
        raise ValueError(f"invalid contract.json: {exc}") from exc


def render_brief(data, render_route):
    route = data["route"]
    brief = [f"# {data['task_id']}", data["task_kind"],
             "PM {pm} · 主写 {author} · 复核 {reviewer}".format(**data["roles"]),
             "## 业务目标\n" + data["goal"], "## 范围与禁止项\n" + data["scope"],
             "## 产物\n" + data["outputs"], "## 验收标准\n" + data["checks"]["description"],
             "## 停止与升级条件\n" + data["stop_conditions"]]
    if route is not None:
        brief.append(render_route(data["route"]))
    if (council := data.get("council")) is not None:
        brief.append(f"## 合议要求\n至少 {council['min_seats']} 席跨家族独立复核。原因：{council['reason']}。")
    if data.get("handoff_history"):
        brief.append("## 交接记录\n" + "\n".join(
            "- " + json.dumps(event, ensure_ascii=False) for event in data["handoff_history"]))
    spec = TASK_SPECS[TaskKind(data["task_kind"])].contract
    brief.append("## 类型要求\n" + "、".join(data["checks"]["expected_deliverables"]) + "。 " + spec.verification)
    return "\n\n".join(brief) + "\n"


def create(root, args, roles, cwd, render_route, route=None, *, council: dict | None = None):
    data = dict(version=1, task_id=args.task_id, task_kind=args.task_kind,
                roles={key: roles[key] for key in _ROLES}, goal=args.goal, scope=args.scope,
                outputs=args.deliverable, checks=_checks(args.task_kind, args.verify),
                review=_REVIEW, stop_conditions=args.stop, cwd=cwd, route=route)
    task_profile = getattr(args, "task_profile", None) or (
        route.get("task_profile") if isinstance(route, dict) else None
    )
    if task_profile:
        data["task_profile"] = task_profile
    if council is not None:
        data["council"] = council
    items = getattr(args, "counterexamples", None) or []
    if items:
        data["counterexamples"] = _examples([
            json.loads(item, object_pairs_hook=_unique) if isinstance(item, str) else item for item in items
        ])
    _validate(data, args.task_id, config.load_team())
    data["sha256"] = _digest(data)
    folder = root / "tasks" / args.task_id
    if folder.parent.is_symlink():
        raise ValueError("拒绝软链任务目录")
    folder.parent.mkdir(parents=True, exist_ok=True)
    if folder.is_symlink() or folder.exists():
        raise FileExistsError(folder)
    with tempfile.TemporaryDirectory(dir=folder.parent) as staging:
        staged = Path(staging)
        (staged / "contract.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (staged / "brief.md").write_text(render_brief(data, render_route), encoding="utf-8")
        staged.rename(folder)
    return folder


def handoff(folder, card, route, plan, reason, render_route, *, roles_override=None):
    roles = {k: roles_override[k] for k in _ROLES} if roles_override is not None else {k: route[k] for k in _ROLES}
    event = dict(ts=datetime.now().astimezone().isoformat(), pm=roles["pm"], from_roles=card["roles"],
                 to_roles=roles, reason=reason, source_attempt_id=plan["source_attempt_id"],
                 rework_type=plan["rework_type"], strategy=plan["strategy"], previous_sha256=_digest(card))
    updated = dict(card, roles=roles, route=route, handoff_history=[*card.get("handoff_history", []), event])
    _validate(updated, folder.name, config.load_team())
    updated["sha256"] = _digest(updated)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    staged = []
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        brief = folder / "brief.md"
        if (read(folder) != card or brief.is_symlink() or not brief.is_file() or brief.stat().st_nlink != 1
                or brief.read_text(encoding="utf-8") != render_brief(card, render_route)):
            raise ValueError("交接前任务卡已变化或 brief.md 不一致")
        for text in (render_brief(card, render_route), render_brief(updated, render_route),
                     json.dumps(updated, ensure_ascii=False, indent=2) + "\n"):
            with tempfile.NamedTemporaryFile(dir=folder.parent, mode="w", encoding="utf-8", delete=False) as tmp:
                staged.append(Path(tmp.name))
                tmp.write(text)
                tmp.flush()
                os.fsync(tmp.fileno())
        os.replace(staged[1], brief)
        try:
            os.replace(staged[2], folder / "contract.json")
        except BaseException:
            os.replace(staged[0], brief)
            raise
    finally:
        os.close(fd)
        for path in staged:
            path.unlink(missing_ok=True)
    return updated


def _examples(items):
    if not isinstance(items, list):
        raise ValueError("counterexamples must be a list")
    examples = []
    names = set()
    for item in items:
        if not isinstance(item, dict) or item.keys() - {"name", "argv", "expect_fail_before_write", "timeout_sec"}:
            raise ValueError("invalid counterexample fields")
        name, argv = item.get("name"), item.get("argv")
        expect, limit = item.get("expect_fail_before_write", True), item.get("timeout_sec", 15)
        if (not isinstance(name, str) or not re.fullmatch(r"[\w.-]{1,64}", name) or name in names
                or not isinstance(argv, list) or not argv
                or not all(isinstance(arg, str) and arg.strip() and "\x00" not in arg for arg in argv)
                or type(expect) is not bool or type(limit) is not int or not 1 <= limit <= 60):
            raise ValueError("invalid counterexample")
        names.add(name)
        examples.append(dict(name=name, argv=argv, expect_fail_before_write=expect, timeout_sec=limit))
    return examples


def run_counterexamples(folder, phase):
    if phase not in ("pre_write", "post_write"):
        raise ValueError("invalid counterexample phase")
    card = read(Path(folder))
    if not card:
        raise ValueError("contract.json required")
    results = []
    for item in _examples(card.get("counterexamples", [])):
        before = phase == "pre_write"
        if before and not item["expect_fail_before_write"]:
            continue
        row = dict(name=item["name"], ok=False, returncode=None)
        try:
            proc = subprocess.run(item["argv"], cwd=card["cwd"], timeout=item["timeout_sec"],
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace")
            row.update(returncode=proc.returncode, ok=proc.returncode > 0 if before else proc.returncode == 0,
                       stdout=proc.stdout, stderr=proc.stderr)
        except (subprocess.TimeoutExpired, OSError) as exc:
            row["error"] = str(exc)
        results.append(row)
    return dict(phase=phase, results=results, ok=all(row["ok"] for row in results))


def require_counterexamples(folder, phase):
    result = run_counterexamples(folder, phase=phase)
    if not result["ok"]:
        failed = [row["name"] for row in result["results"] if not row["ok"]]
        raise ValueError(f"{phase} counterexamples failed: " + ", ".join(failed))
