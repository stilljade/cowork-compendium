"""Goal-level view of the existing dispatch ledger. No separate job database."""
from __future__ import annotations

import re
import tempfile
from pathlib import Path

from . import auto_route, budget, contract, gate, quota, routing_engine, sessions
from .config import ROOT, load_team, resolve_active_pm, resolve_member_id


def configure(parser):
    actions = parser.add_subparsers(dest="action", required=True)
    descriptions = {
        "start": "Create a task brief and assign roles",
        "board": "Show task progress, attempts, and costs",
        "reject": "Return an attempt for revision",
        "handoff": "Hand off task author or reviewer",
        "review": "Start an independent read-only review job for a task",
        "export-thread": "Export task history as Markdown",
        "run": "Run a task or preview its dispatch",
        "dispatch": "Alias for run",
        "decide": "Choose an execution mode for a task",
        "finish": "Record the outcome of a current-session attempt",
    }
    for name in ("start", "board", "reject", "handoff", "review", "export-thread", "run", "dispatch", "decide", "finish"):
        sub = actions.add_parser(name, help=descriptions[name])
        sub.add_argument("--task-id", required=name not in ("board", "decide"))
        sub.add_argument("--json", action="store_true")
        if name in ("start", "decide"):
            sub.add_argument("--task-kind", choices=gate.get_kinds(), required=True)
            sub.add_argument("--task-profile", required=name == "decide")
            sub.add_argument("--risk", choices=auto_route.RISKS, default="unknown")
            sub.add_argument("--verifiability", choices=auto_route.VERIFIABILITIES, default="unknown")
            sub.add_argument("--isolated", action="store_true", help="Confirm the change is local, reversible, noncritical, and involves no publishing or paid work")
            sub.add_argument("--delegate", action="store_true", help="Assign the work to another member")
            sub.add_argument("--crisis", action="store_true", help="Major crisis requiring at least three cross-family council seats")
        if name == "finish":
            sub.add_argument("--attempt-id", required=True)
            sub.add_argument("--outcome", choices=("ok", "error"), required=True)
        if name == "start":
            sub.add_argument("--min-council-seats", type=int, help="Minimum cross-family council seats (at least 2)")
            sub.add_argument("--counterexample", dest="counterexamples", action="append", metavar="JSON")
            sub.add_argument("--reviewer", default="auto")
            for field in ("goal", "scope", "deliverable", "verify", "stop"):
                sub.add_argument("--" + field, required=True)
            sub.add_argument("--author", default="auto", help="Lead author (auto selects by client, with Codex writing in this session for ChatGPT and Codex)")
            sub.add_argument("--mode", choices=auto_route.MODES, default="auto")
            sub.add_argument("--cwd")
        if name in ("run", "dispatch"):
            sub.add_argument("--prompt", required=True)
            sub.add_argument("--allow-health-override", action="store_true", help="Retry once after resolving a health circuit failure")
            sub.add_argument("--task-kind", choices=gate.get_kinds())
            sub.add_argument("--reviewer")
            sub.add_argument("--cwd")
            sub.add_argument("--dry-run", "--preview", dest="dry_run", action="store_true")
        if name == "export-thread":
            sub.add_argument("--out", type=Path, help="Write Markdown atomically to this file (default: stdout)")
        if name == "handoff":
            sub.add_argument("--author")
            sub.add_argument("--reviewer")
            sub.add_argument("--reason")
        if name == "review":
            sub.add_argument("--files", nargs="*", default=[])
            sub.add_argument("--attempt-id")
            sub.add_argument("--prompt")
            sub.add_argument("--include-diff", action="store_true")
            sub.add_argument("--fresh-session", action="store_true")
            sub.add_argument("--dry-run", action="store_true")
        if name == "reject":
            sub.add_argument("--attempt-id", required=True)
            sub.add_argument("--reason", required=True)
            sub.add_argument("--rework-type", choices=budget.REWORK_TYPES)
            sub.add_argument(
                "--category", choices=("business", "env"), default="business",
                help="Use business for work quality (default) or env for tooling and environment failures",
            )
            sub.add_argument(
                "--reviewer",
                help="Reviewer from another model family (defaults to the task reviewer, then the active PM)",
            )


def _brief_reviewer(task_id: str) -> str | None:
    card = contract.read(ROOT / "tasks" / task_id)
    if card:
        return card["roles"]["reviewer"]
    brief = ROOT / "tasks" / task_id / "brief.md"
    if (
        brief.parent.parent.is_symlink()
        or brief.parent.is_symlink()
        or brief.is_symlink()
        or not brief.is_file()
    ):
        return None
    try:
        lines = brief.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    non_empty = [line for line in lines if line.strip()]
    candidates = [non_empty[2]] if len(non_empty) >= 3 else []
    candidates.extend(non_empty[:5])
    for line in candidates:
        match = re.search(r"复核\s+([\w-]+)", line)
        if match:
            return match.group(1)
    return None


def _council_requirement(args) -> dict | None:
    minimum = getattr(args, "min_council_seats", None)
    if minimum is not None and (type(minimum) is not int or minimum < 2):
        raise ValueError("--min-council-seats 必须为至少 2 的整数")
    return auto_route.council_spec(
        getattr(args, "task_kind", None),
        getattr(args, "task_profile", None),
        getattr(args, "risk", "unknown"),
        crisis=getattr(args, "crisis", False),
        min_seats=minimum,
    )


def _start_auto(args, *, card_root=None):
    if not all(v.strip() for v in (args.goal, args.scope, args.deliverable, args.verify, args.stop)):
        raise ValueError("任务卡不能留空")
    if not args.task_profile:
        raise ValueError("自动路由需要 --task-profile")
    council = _council_requirement(args)
    if council is None and getattr(args, "isolated", False):
        choice = _decide(args)
        if choice["execution"] == "solo":
            return dict(choice, ok=True, status="solo", dispatched=False, brief=None, task_id=args.task_id)
    route = auto_route.select_route(
        task_kind=args.task_kind,
        task_profile=args.task_profile,
        mode="quality" if getattr(args, "crisis", False) else args.mode,
        risk=args.risk,
        verifiability=args.verifiability,
        reviewer=args.reviewer,
        root=ROOT,
        cwd=args.cwd,
        delegate=getattr(args, "delegate", False),
    )
    folder = contract.create(card_root or ROOT, args, route, route["cwd"], auto_route.render_route, route,
                             council=council)
    return dict(
        ok=True, author=route["author"], reviewer=route["reviewer"], pm=route["pm"],
        task_id=args.task_id, brief=str(folder / "brief.md"), status="planned",
        route=route, channel=route["channel"], mode=route["mode"],
        reason_code=route["reason_code"], reason=route["reason"],
    )


def run_task(args):
    if not re.fullmatch(r"[\w-][\w.-]{0,159}", args.task_id) or not args.prompt.strip():
        raise ValueError("无效的任务编号或空 prompt")
    folder = ROOT / "tasks" / args.task_id
    fields = (args.task_kind, args.task_profile, args.goal, args.scope, args.deliverable, args.verify, args.stop)
    create = not folder.exists() and not folder.is_symlink() and all(fields)
    if create and folder.parent.is_symlink():
        raise ValueError("拒绝软链任务目录")
    if create and args.dry_run:
        with tempfile.TemporaryDirectory() as temp:
            return _launch(args, Path(temp), create)
    return _launch(args, ROOT, create)


def _launch(args, root, create):
    if create:
        _start_auto(args, card_root=root)
    return auto_route.launch_task(args.task_id, args.prompt, cwd=args.cwd, task_kind=args.task_kind,
                                  reviewer=args.reviewer, dry_run=args.dry_run, root=root,
                                  allow_health_override=args.allow_health_override)


def start(args):
    if args.author == "auto":
        return _start_auto(args)
    council = _council_requirement(args)
    team = load_team()
    reviewer = args.reviewer
    if reviewer in (None, "", "auto"):
        author_id = resolve_member_id(args.author, team)
        active_pm = resolve_active_pm(team)
        profile = args.task_profile or routing_engine.default_profile_for_kind(args.task_kind)
        if author_id != active_pm and profile is not None:
            routing_engine.require_capability(team, author_id, args.task_kind, profile)
        if not profile or args.task_kind in auto_route.AUTO_EXCLUDED_KINDS:
            raise ValueError(f"无法为 {author_id} 自动选择合法的跨家族可用复核人，请显式指定 --reviewer")
        try:
            route = auto_route.select_route(
                task_kind=args.task_kind,
                task_profile=profile,
                mode="quality" if getattr(args, "crisis", False) else args.mode,
                risk=args.risk,
                verifiability=args.verifiability,
                reviewer="auto",
                root=ROOT,
                cwd=args.cwd,
                delegate=True if author_id != active_pm else getattr(args, "delegate", False),
                author=author_id,
            )
        except ValueError as exc:
            raise ValueError(f"无法为 {author_id} 自动选择合法的跨家族可用复核人：{exc}") from exc
        reviewer = route["reviewer"]
    roles = gate.check_role(args.author, reviewer, team=team, task_kind=args.task_kind,
                            task_profile=args.task_profile)
    if roles["author"] == roles["pm"] and args.task_profile and args.task_kind not in auto_route.AUTO_EXCLUDED_KINDS:
        identity = sessions.get_active_main()
        if identity and team["policies"].get("pm_direct_author_by_main_cli", {}).get(identity[0]) == roles["pm"]:
            if args.delegate:
                raise ValueError("指定当前 PM 主写和 --delegate 互斥")
            return _start_auto(args)
    active = quota.list_cooldowns(prune=False)["active"]
    for key in ("author", "reviewer"):
        if roles[key] in active and roles[key] != roles["pm"]:
            raise ValueError(f"{roles[key]} 冷却中，请调整分工")
    selected_route = None
    if (
        roles["author"] != roles["pm"]
        and args.task_profile
        and args.task_kind not in auto_route.AUTO_EXCLUDED_KINDS
    ):
        selected_route = auto_route.select_route(
            task_kind=args.task_kind,
            task_profile=args.task_profile,
            mode="quality" if getattr(args, "crisis", False) else args.mode,
            risk=args.risk,
            verifiability=args.verifiability,
            reviewer=roles["reviewer"],
            root=ROOT,
            cwd=args.cwd,
            delegate=True,
            author=roles["author"],
        )
    cwd = selected_route["cwd"] if selected_route is not None else auto_route._normalize_cwd(args.cwd, ROOT)
    folder = contract.create(ROOT, args, roles, cwd, auto_route.render_route, route=selected_route,
                             council=council)
    result = dict(roles, task_id=args.task_id, brief=str(folder / "brief.md"), status="planned")
    if selected_route is not None:
        result["route"] = selected_route
    return result


def board(snapshot, task_id=None):
    decisions = {a["source_attempt_id"]: a for a in snapshot["acceptances"] if a.get("source_attempt_id")}
    groups = {}
    for row in snapshot["attempts"]:
        key = row.get("task_id")
        if key and (not task_id or task_id == key):
            groups.setdefault(key, []).append(row)
    for folder in (ROOT / "tasks").glob("*"):
        if (task_id and folder.name != task_id) or folder.is_symlink() or not folder.is_dir():
            continue
        for name in ("brief.md", "thread.md"):
            path = folder / name
            if not path.is_symlink() and path.is_file():
                groups.setdefault(folder.name, [])
                break
    result = []
    for key, rows in groups.items():
        calls = [r for r in rows if not r.get("cached")]
        work_calls = [r for r in calls if budget.infer_attempt_role(r) == "author"]
        if not work_calls:
            work_calls = calls
        last = work_calls[-1] if work_calls else (rows[-1] if rows else {})
        state = last.get("outcome", "planned")
        decision = decisions.get(last.get("attempt_id"), {})
        if state == "ok":
            state = {"passed": "review_passed", "failed": "rework"}.get(decision.get("outcome"), "needs_review")
        elif state in ("error", "timeout", "stopped") and len(work_calls) >= 2 and all(
                r["outcome"] in ("error", "timeout", "stopped") for r in work_calls[-2:]):
            state = "pm_intervention"
        result.append(dict(task_id=key, status=state, member=last.get("member"),
                           open_attempts=[r["attempt_id"] for r in calls if r["outcome"] == "running"],
                           attempt_id=last.get("attempt_id"), calls=len(calls), cache_hits=len(rows)-len(calls),
                           failed_reviews=sum(
                               decisions.get(r["attempt_id"], {}).get("outcome") == "failed"
                               for r in work_calls
                           ),
                           reason=decision.get("reason"), estimated=any(r.get("estimated") for r in calls),
                           input_tokens=sum(r.get("input_tokens", 0) for r in calls),
                           output_tokens=sum(r.get("output_tokens", 0) for r in calls)))
    return result


def _table(headers, rows):
    def line(values):
        cells = [str(v if v is not None else "—").replace("|", r"\|").replace("\n", "<br>")
                 for v in values]
        return "| " + " | ".join(cells) + " |"

    return [line(headers), line(["---"] * len(headers)), *(line(row) for row in rows)]


def export_thread(task_id, snapshot, out=None):
    brief = ROOT / "tasks" / task_id / "brief.md"
    if brief.parent.parent.is_symlink() or brief.parent.is_symlink() or not gate.evidence(brief):
        raise ValueError("缺少有效的 brief.md 或任务路径为软链")
    attempts = []
    ids = set()
    for row in snapshot["attempts"]:
        if row.get("task_id") != task_id:
            continue
        ids.add(row["attempt_id"])
        inputs = row.get("input_tokens") or 0
        cached = row.get("cached_input_tokens") or 0
        net = row.get("uncached_input_tokens")
        complete = net is not None and inputs == net + cached
        attempts.append((row.get("ts"), row["attempt_id"], row.get("member"),
                         budget.infer_attempt_role(row), row.get("model"), row.get("outcome"),
                         "估算" if row.get("estimated") else "实测", inputs, cached,
                         net if complete else None, row.get("output_tokens"),
                         f"{cached / inputs:.2%}" if inputs and complete else "—"))
    reviews = [(r.get("ts"), r.get("source_attempt_id"), r.get("reviewer"), r.get("outcome"),
                r.get("reason")) for r in snapshot["acceptances"]
               if r.get("task_id") == task_id or
               (not r.get("task_id") and r.get("source_attempt_id") in ids)]
    content = "\n".join([
        brief.read_text(encoding="utf-8").rstrip(), "", "## 派单记录（token）", "",
        *_table(("时间", "尝试 ID", "成员", "角色", "模型", "状态", "用量", "输入",
                 "缓存输入", "净输入", "输出", "缓存率"), attempts),
        "", "## 验收与返修", "",
        *_table(("时间", "尝试 ID", "验收人", "结果", "意见"), reviews), "",
    ])
    if out is None:
        return {"ok": True, "task_id": task_id, "content": content}

    path = Path(out)
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError("输出路径不能是软链")
    if path.exists() and (not path.is_file() or path.samefile(brief) or path.resolve() == brief.with_name("contract.json").resolve()):
        raise ValueError("输出必须是常规文件且不得覆盖任务卡")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(content)
        Path(tmp.name).replace(path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return {"ok": True, "task_id": task_id, "out": str(path)}


def _decide(args):
    return auto_route.decide(args.task_kind, args.task_profile, args.risk, args.verifiability,
                             isolated=args.isolated, delegate=args.delegate, crisis=getattr(args, "crisis", False))


_TIER_RANK = {"C": 0, "B": 1, "A": 2, "S": 3}


def _manual_handoff(args, snap, folder, card):
    team = load_team()
    pm = resolve_active_pm(team)
    old_roles = card["roles"]
    if old_roles["pm"] != pm:
        raise ValueError("PM 身份已变化")
    if any(r.get("task_id") == args.task_id and r.get("outcome") == "running" for r in snap["attempts"]):
        raise ValueError("任务存在运行中尝试")
    if args.author in (None, "auto"):
        raise ValueError("非自动路由任务卡交接须显式指定 --author")
    new_author = resolve_member_id(args.author, team)
    if new_author == old_roles["author"]:
        raise ValueError("交接目标作者不能与原作者相同")
    quota.check_available(new_author, team=team)
    members = team["members"]
    author_caps = (members.get(new_author) or {}).get("capabilities") or {}
    task_kind = card["task_kind"]
    if task_kind not in (author_caps.get("task_kinds") or ()):
        raise ValueError(f"成员 {new_author} 不支持任务类型 {task_kind}")
    task_profile = card.get("task_profile")
    if task_profile:
        min_tier = ((team.get("routing_policy") or {}).get("profile_min_tier") or {}).get(task_profile)
        max_tier = author_caps.get("max_tier")
        if min_tier in _TIER_RANK and max_tier in _TIER_RANK and _TIER_RANK[max_tier] < _TIER_RANK[min_tier]:
            raise ValueError(f"成员 {new_author} 档位 {max_tier} 不满足 {task_profile} 最低要求 {min_tier}")
    new_author_family = members[new_author]["family"]
    old_reviewer = old_roles["reviewer"]
    if getattr(args, "reviewer", None) not in (None, "auto"):
        new_reviewer = resolve_member_id(args.reviewer, team)
        if new_reviewer != pm:
            quota.check_available(new_reviewer, team=team)
    else:
        new_reviewer = None
        if members[old_reviewer]["family"] != new_author_family and old_reviewer != new_author:
            if old_reviewer == pm:
                new_reviewer = old_reviewer
            else:
                try:
                    quota.check_available(old_reviewer, team=team)
                    new_reviewer = old_reviewer
                except ValueError:
                    new_reviewer = None
        if new_reviewer is None:
            for cand in team.get("review_candidates") or ():
                if cand not in members or cand in (new_author, old_roles["author"]):
                    continue
                if members[cand]["family"] == new_author_family:
                    continue
                try:
                    quota.check_available(cand, team=team)
                except ValueError:
                    continue
                new_reviewer = cand
                break
        if new_reviewer is None:
            raise ValueError("未找到可用的跨家族复核成员，请显式指定 --reviewer")
    if members[new_reviewer]["family"] == new_author_family:
        raise ValueError("交接后作者与复核必须跨家族")
    gate.check_role(
        new_author, new_reviewer, pm=pm, team=team,
        task_kind=task_kind, task_profile=task_profile,
    )
    used_ids = {event.get("source_attempt_id") for event in card.get("handoff_history", [])}
    task_attempts = [
        r for r in snap["attempts"]
        if r.get("task_id") == args.task_id and r.get("member") == old_roles["author"]
    ]
    source_id = next(
        (r.get("attempt_id") for r in reversed(task_attempts)
         if isinstance(r.get("attempt_id"), str) and r.get("attempt_id") and r.get("attempt_id") not in used_ids),
        None,
    )
    if source_id is None:
        seq = len(used_ids) + 1
        while f"manual-{seq}" in used_ids:
            seq += 1
        source_id = f"manual-{seq}"
    plan = {"source_attempt_id": source_id, "rework_type": "env", "strategy": "manual_handoff"}
    reason = (args.reason or "manual_handoff").strip()
    new_roles = {"pm": pm, "author": new_author, "reviewer": new_reviewer}
    with budget._ledger_lock():
        latest = budget.ledger_snapshot(task_id=args.task_id, read_only=True)
        if latest != budget._filter_snapshot_by_task(snap, args.task_id):
            raise ValueError("交接期间任务账本已变化")
        updated = contract.handoff(
            folder, card, None, plan, reason, auto_route.render_route,
            roles_override=new_roles,
        )
    return dict(ok=True, task_id=args.task_id, route=None, handoff_history=updated["handoff_history"],
                sha256=updated["sha256"], **updated["roles"])


def _reviewer_unavailable_handoff(args, snap, folder, card):
    team = load_team()
    pm = resolve_active_pm(team)
    old_roles = card["roles"]
    if old_roles["pm"] != pm:
        raise ValueError("PM 身份已变化")
    if any(r.get("task_id") == args.task_id and r.get("outcome") == "running" for r in snap["attempts"]):
        raise ValueError("任务存在运行中尝试")
    old_reviewer = old_roles["reviewer"]
    avail = quota.member_availability(team).get(old_reviewer) or {}
    old_state = avail.get("state") or "available"
    if old_state not in ("paused", "cooldown", "exhausted"):
        raise ValueError(f"原复核人 {old_reviewer} 当前可用（状态：{old_state}），无需仅替换复核人")
    new_reviewer = resolve_member_id(args.reviewer, team)
    if new_reviewer == old_reviewer:
        raise ValueError("新复核人不能与原复核人相同")
    if new_reviewer != pm:
        quota.check_available(new_reviewer, team=team)
    author = old_roles["author"]
    gate.check_role(
        author, new_reviewer, pm=pm, team=team,
        task_kind=card["task_kind"], task_profile=card.get("task_profile"),
    )
    used_ids = {event.get("source_attempt_id") for event in card.get("handoff_history", [])}
    task_attempts = [
        r for r in snap["attempts"]
        if r.get("task_id") == args.task_id and r.get("member") == author and not r.get("cached")
    ]
    source_id = next(
        (r.get("attempt_id") for r in reversed(task_attempts)
         if isinstance(r.get("attempt_id"), str) and r.get("attempt_id") and r.get("attempt_id") not in used_ids),
        None,
    )
    if source_id is None:
        seq = len(used_ids) + 1
        while f"reviewer-handoff-{seq}" in used_ids:
            seq += 1
        source_id = f"reviewer-handoff-{seq}"
    plan = {"source_attempt_id": source_id, "rework_type": "env", "strategy": "reviewer_unavailable_handoff"}
    reason = (args.reason or f"reviewer_unavailable:{old_reviewer}:{old_state}").strip()
    new_roles = {"pm": pm, "author": author, "reviewer": new_reviewer}
    old_route = card.get("route")
    new_route = dict(old_route, reviewer=new_reviewer) if isinstance(old_route, dict) else None
    with budget._ledger_lock():
        latest = budget.ledger_snapshot(task_id=args.task_id, read_only=True)
        if latest != budget._filter_snapshot_by_task(snap, args.task_id):
            raise ValueError("交接期间任务账本已变化")
        updated = contract.handoff(
            folder, card, new_route, plan, reason, auto_route.render_route,
            roles_override=new_roles,
        )
    return dict(ok=True, task_id=args.task_id, route=new_route, handoff_history=updated["handoff_history"],
                sha256=updated["sha256"], **updated["roles"])


def review_task(args):
    from . import reviews

    folder = ROOT / "tasks" / args.task_id
    card = contract.read(folder)
    if not card:
        raise ValueError("复核需要有效的任务契约 contract.json")
    team = load_team()
    roles = card["roles"]
    author = roles["author"]
    reviewer = roles["reviewer"]
    task_kind = card["task_kind"]
    task_profile = card.get("task_profile")
    cwd = card["cwd"]
    snap = budget.ledger_snapshot(task_id=args.task_id, read_only=True)
    attempt_id = getattr(args, "attempt_id", None)
    if attempt_id:
        source = next((r for r in snap["attempts"] if r.get("attempt_id") == attempt_id), None)
        if (not source or source.get("task_id") != args.task_id or source.get("member") != author
                or source.get("cached") or source.get("outcome") != "ok"
                or budget.infer_attempt_role(source) != "author"):
            raise ValueError(f"未找到匹配的作者成功尝试: {attempt_id}")
    else:
        candidates = [
            r for r in snap["attempts"]
            if r.get("task_id") == args.task_id and r.get("member") == author
            and not r.get("cached") and r.get("outcome") == "ok"
            and budget.infer_attempt_role(r) == "author"
        ]
        if not candidates:
            raise ValueError(f"任务 {args.task_id} 尚无作者 {author} 的成功尝试可供复核")
        attempt_id = candidates[-1]["attempt_id"]
    if reviewer == "deepseek":
        review_channel = "deepseek_ro"
    else:
        caps = (team["members"].get(reviewer) or {}).get("capabilities") or {}
        review_channel = caps.get("review_channel") or caps.get("ro_channel") or reviewer
    files = list(getattr(args, "files", None) or ())
    verify_desc = (card.get("checks") or {}).get("description") or card.get("verify") or ""
    custom_prompt = getattr(args, "prompt", None)
    if custom_prompt and custom_prompt.strip():
        prompt = custom_prompt.strip()
    else:
        file_line = f"待审文件：{', '.join(files)}\n" if files else ""
        prompt = (
            f"请作为独立只读复核人审查任务 `{args.task_id}`（作者 {author}，尝试 `{attempt_id}`）。\n"
            f"{file_line}"
            f"验收标准：{verify_desc}\n"
            "仅做只读检查与实测取证，严禁修改文件。"
        )
    if getattr(args, "dry_run", False):
        return {
            "ok": True,
            "dry_run": True,
            "task_id": args.task_id,
            "author": author,
            "reviewer": reviewer,
            "channel": review_channel,
            "attempt_id": attempt_id,
            "files": files,
            "prompt": prompt,
        }
    if review_channel == "deepseek_ro":
        res = reviews.start_job(
            "deepseek",
            task=prompt,
            cwd=cwd,
            author=author,
            task_kind=task_kind,
            task_profile=task_profile,
            task_id=args.task_id,
            role="reviewer",
            reviewed_attempt_id=attempt_id,
            reviewed_files=files or None,
            context_files=files or None,
            include_diff=bool(getattr(args, "include_diff", False)),
            fresh_session=bool(getattr(args, "fresh_session", False)),
        )
    else:
        res = reviews.start_job(
            "cli",
            member=review_channel,
            prompt=prompt,
            cwd=cwd,
            task_kind=task_kind,
            task_profile=task_profile,
            task_id=args.task_id,
            role="reviewer",
            reviewed_attempt_id=attempt_id,
            reviewed_files=files or None,
            context_files=files or None,
            include_diff=bool(getattr(args, "include_diff", False)),
            fresh_session=bool(getattr(args, "fresh_session", False)),
        )
    if "error" in res:
        raise ValueError(res["error"])
    return {
        "ok": True,
        "task_id": args.task_id,
        "author": author,
        "reviewer": reviewer,
        "channel": review_channel,
        "reviewed_attempt_id": attempt_id,
        "job_id": res.get("job_id"),
        "attempt_id": res.get("attempt_id"),
        "output_file": res.get("output_file"),
        "meta_file": res.get("meta_file"),
    }


def _handoff(args, snap):
    folder = ROOT / "tasks" / args.task_id
    card = contract.read(folder)
    if not card:
        raise ValueError("交接需要任务契约")
    if (
        getattr(args, "reviewer", None) not in (None, "", "auto")
        and getattr(args, "author", None) in (None, "", "auto")
    ):
        return _reviewer_unavailable_handoff(args, snap, folder, card)
    if not card.get("route"):
        return _manual_handoff(args, snap, folder, card)
    route = card["route"]
    if route["pm"] != resolve_active_pm():
        raise ValueError("PM 身份已变化")
    if any(r.get("task_id") == args.task_id and r.get("outcome") == "running" for r in snap["attempts"]):
        raise ValueError("任务存在运行中尝试")
    auto_route._check_author_history(args.task_id, card, route, snap)
    plan = auto_route.rework_plan(args.task_id, snap, route)
    if not plan or plan["member"] != route["author"] or plan["strategy"] == "warm_same_tier":
        raise ValueError("仅允许当前主写环境、推理失败或熔断后交接")
    team = load_team()
    if plan["strategy"] == "escalate_tier":
        plan = auto_route.rework_plan(args.task_id, snap, route, force_circuit=True)
    author = None if args.author in (None, "auto") else resolve_member_id(args.author, team)
    new = auto_route.select_route(route["task_kind"], route["task_profile"], "quality", route["risk"],
                                  route["verifiability"], args.reviewer, ROOT, route["cwd"], delegate=True,
                                  author=author, excluded=plan["excluded"], failed_member=plan["member"])
    if new["pm"] != route["pm"]:
        raise ValueError("PM 身份已变化")
    reason = (args.reason or plan["rework_type"]).strip()
    with budget._ledger_lock():
        latest = budget.ledger_snapshot(task_id=args.task_id, read_only=True)
        if latest != budget._filter_snapshot_by_task(snap, args.task_id):
            raise ValueError("交接期间任务账本已变化")
        updated = contract.handoff(folder, card, new, plan, reason, auto_route.render_route)
    return dict(ok=True, task_id=args.task_id, route=new, handoff_history=updated["handoff_history"],
                sha256=updated["sha256"], **updated["roles"])


def run(args):
    if args.task_id is not None and not re.fullmatch(r"[\w-][\w.-]{0,159}", args.task_id):
        raise ValueError("任务编号只能包含文字、数字、点、下划线和连字符")
    if args.action == "decide":
        return dict(ok=True, **_decide(args))
    if args.action == "start":
        return start(args)
    if args.action == "review":
        return review_task(args)
    if args.action in ("run", "dispatch"):
        return auto_route.launch_task(
            args.task_id, args.prompt, cwd=args.cwd, task_kind=args.task_kind,
            reviewer=args.reviewer, dry_run=args.dry_run, root=ROOT,
            allow_health_override=args.allow_health_override,
        )
    snap = budget.ledger_snapshot()
    if args.action == "handoff":
        return _handoff(args, snap)
    if args.action == "finish":
        identity = sessions.get_active_main()
        pm = resolve_active_pm(load_team())
        row = next((item for item in snap["attempts"] if item["attempt_id"] == args.attempt_id), None)
        if (not row or not identity or row.get("source") != "pm.current_session"
                or row.get("session_id") != identity[1] or row.get("task_id") != args.task_id
                or row.get("member") != pm or row.get("outcome") != "running"
                or load_team()["policies"]["pm_direct_author_by_main_cli"].get(identity[0]) != pm):
            raise ValueError("只能结束本会话正在主写的任务")
        budget.finish_dispatch(args.attempt_id, outcome=args.outcome)
        return dict(ok=True, task_id=args.task_id, attempt_id=args.attempt_id, outcome=args.outcome, accepted=False)
    if args.action == "export-thread":
        return export_thread(args.task_id, snap, args.out)
    if args.action == "reject":
        row = next((r for r in snap["attempts"] if r["attempt_id"] == args.attempt_id
                    and r["task_id"] == args.task_id), None)
        if row and budget.infer_attempt_role(row) == "reviewer":
            raise ValueError("不能对复核尝试执行 pm reject，请传入作者尝试的 attempt_id")
        if not row or row["outcome"] != "ok" or row.get("cached") or not args.reason.strip():
            raise ValueError("需要同一任务的成功执行记录和明确的返修意见")
        pm = resolve_active_pm()
        card = contract.read(ROOT / "tasks" / args.task_id)
        declared = card["roles"]["reviewer"] if card else _brief_reviewer(args.task_id)
        effective_reviewer = args.reviewer or declared or pm
        roles = gate.check_role(row["member"], effective_reviewer)
        if card and (card["task_kind"] != row["task_kind"] or any(
                roles[key] != card["roles"][key] for key in ("author", "reviewer"))):
            raise ValueError("contract.json 与返修记录不一致")
        budget.record_acceptance(member=row["member"], task_kind=row["task_kind"], task_id=args.task_id,
                                 attempt_id=args.attempt_id, reviewer=roles["reviewer"], outcome="failed",
                                 reason=args.reason, category=getattr(args, "category", "business"),
                                 rework_type=getattr(args, "rework_type", None),
                                 source="pm.reject", require_match=True)
        snap = budget.ledger_snapshot()
    result = {"ok": True, "pm": resolve_active_pm(required=False), "tasks": board(snap, args.task_id)}
    if args.action == "reject" and card and card.get("route"):
        result["rework_plan"] = auto_route.rework_plan(args.task_id, snap, card["route"])
    return result
