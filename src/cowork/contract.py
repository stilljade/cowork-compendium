from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

from . import browser_policy, config
from .taxonomy import TASK_SPECS, TaskGroup, TaskKind, known_kinds

_REVIEW = dict(required=True, cross_family=True, strict_version_binding=True)
_ROLES = ("pm", "author", "reviewer")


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
    if "counterexamples" in data:
        _examples(data["counterexamples"])
    route = data["route"]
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
    spec = TASK_SPECS[TaskKind(data["task_kind"])].contract
    brief.append("## 类型要求\n" + "、".join(data["checks"]["expected_deliverables"]) + "。 " + spec.verification)
    return "\n\n".join(brief) + "\n"


def create(root, args, roles, cwd, render_route, route=None):
    data = dict(version=1, task_id=args.task_id, task_kind=args.task_kind,
                roles={key: roles[key] for key in _ROLES}, goal=args.goal, scope=args.scope,
                outputs=args.deliverable, checks=_checks(args.task_kind, args.verify),
                review=_REVIEW, stop_conditions=args.stop, cwd=cwd, route=route)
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
            proc = subprocess.run(browser_policy.seatbelt(item["argv"]), cwd=card["cwd"], timeout=item["timeout_sec"],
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
