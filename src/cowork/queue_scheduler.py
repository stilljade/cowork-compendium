from __future__ import annotations

import fcntl
import json
import os
import secrets
import sys
import tempfile
import unicodedata
from contextlib import contextmanager
from pathlib import Path

from . import config, dispatch, quota, reviews, sessions


def metadata(member, role, cwd, task_id, write_scopes=None, *, team=None):
    team = team or config.load_team()
    ident = "deepseek" if member in dispatch.DEEPSEEK_CHANNELS else config.resolve_member_id(member, team)
    root = Path(cwd or dispatch.DEFAULT_CWD).resolve()
    if not root.is_dir():
        raise ValueError("invalid queue cwd")
    access = sessions.worker_access(member, {"role": role})
    row = dict(member=ident, family=team["members"][ident]["family"], role=role,
               cwd=str(root), task_id=task_id, access=access, write_scopes=write_scopes)
    row["write_scopes"] = [str(path) for path in _paths(row)]
    return row


def _canonical_path(path):
    value = os.path.normcase(os.path.realpath(path))
    if sys.platform == "darwin":
        value = unicodedata.normalize("NFD", value).casefold()
    return Path(value)


def _scope_path(root, name):
    path = root / name
    try:
        resolved = path.resolve()
        for target in {path, resolved}:
            try:
                target.stat()
            except FileNotFoundError:
                pass
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("invalid write_scopes") from exc
    if not resolved.is_relative_to(root):
        raise ValueError("write scope outside cwd")
    return resolved


def _paths(row):
    root = Path(row["cwd"])
    scopes = row.get("write_scopes")
    readonly = row.get("access") == "read-only"
    if scopes is None:
        return [] if readonly else [root]
    if (not isinstance(scopes, list) or (not scopes and not readonly)
            or any(not isinstance(p, str) or not p.strip() for p in scopes)):
        raise ValueError("invalid write_scopes")
    paths = [_scope_path(root, name) for name in scopes]
    return [] if readonly else paths


def _reserved_paths(row):
    try:
        return _paths(row)
    except ValueError:
        return [Path(row["cwd"])]


def conflicts(left, right):
    return _overlap(_paths(left), _reserved_paths(right))


def _overlap(left, right):
    for a in left:
        for b in right:
            x, y = _canonical_path(a), _canonical_path(b)
            if x.is_relative_to(y) or y.is_relative_to(x):
                return True
            try:
                if a.samefile(b):
                    return True
            except OSError:
                pass
    return False


def plan_dispatch(queued, running=(), *, availability=None, health=None, slots=None, errors=None):
    live = quota.member_availability() if availability is None else availability
    if health is None:
        health = quota.health_circuits(config.load_team()["members"])
    active = [(row, _reserved_paths(row)) for row in running]
    limit = reviews.running_limit() if slots is None else slots
    pending = []
    for row in queued:
        if row.get("status", "queued") != "queued":
            continue
        try:
            paths = _paths(row)
        except ValueError as exc:
            row.update(status="failed", error=str(exc))
            row.pop("request", None)
            if errors is not None:
                errors.append(dict(id=row.get("id"), error=str(exc)))
            continue
        info = live.get(row["member"])
        if not info or info.get("available") is False or info.get("state") in ("paused", "cooldown"):
            continue
        override = row.get("request", {}).get("allow_health_override", row.get("allow_health_override"))
        if health.get(row["member"], {}).get("state") == "open" and override is not True:
            continue
        pending.append((row, paths))
    selected = []
    while len(active) < limit:
        busy = {row["family"] for row, _ in active}
        candidates = []
        for item in pending:
            if any(_overlap(item[1], other[1]) for other in active + candidates):
                continue
            candidates.append(item)
        if not candidates:
            break
        item = min(candidates, key=lambda pair: pair[0]["family"] in busy)
        pending.remove(item)
        active.append(item)
        selected.append(item[0])
    return selected


@contextmanager
def _locked():
    folder = reviews._active_state_dir() / "queue"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink():
        raise ValueError("linked queue directory")
    path = folder / "queue.json"
    try:
        with (folder / ".gitignore").open("x") as ignore:
            ignore.write("*\n")
    except FileExistsError:
        pass
    with os.fdopen(os.open(folder / "queue.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.is_symlink():
            raise ValueError("linked queue")
        rows = json.loads(path.read_text()) if path.exists() else []
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("invalid queue")
        yield rows, path


def _save(rows, path):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(json.dumps(rows, ensure_ascii=False).encode())
            f.flush()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def _public(row):
    return {k: v for k, v in row.items() if k != "request"}


def submit(*, task_id, member, cwd, role=None, write_scopes=None, kind="cli", **request):
    if not isinstance(task_id, str) or not task_id.strip() or kind not in ("cli", "deepseek") or (kind == "deepseek" and member != "deepseek"):
        raise ValueError("invalid queue task")
    fields, required = (reviews._CLI_JOB_FIELDS, "prompt") if kind == "cli" else (reviews._DEEPSEEK_JOB_FIELDS, "task")
    extras = sorted(request.keys() - fields)
    if extras:
        raise ValueError(f"invalid queue fields: {', '.join(extras)}")
    if not isinstance(request.get(required), str) or not request[required].strip():
        raise ValueError(f"missing nonempty {required}")
    if request.get("timeout_sec") is not None:
        raise ValueError("queue does not accept dispatch timeouts")
    if role == "read-only":
        role = "reviewer"
    role = dispatch.dispatch_role(member, request.get("task_kind"), request.get("reviewer"),
                                  "dispatch_deepseek" if kind == "deepseek" else "cli_job", role, request.get("allowed_tools"))
    meta = metadata(member, role, cwd, task_id, write_scopes)
    if kind == "cli":
        request["member"] = member
    request.update(task_id=task_id, cwd=meta["cwd"], role=role, write_scopes=meta["write_scopes"])
    row = dict(meta, id=secrets.token_hex(16), kind=kind, status="queued", request=request)
    with _locked() as (rows, path):
        rows.append(row)
        _save(rows, path)
    return _public(row)


def _refresh(rows):
    with reviews.database() as db:
        running = reviews.running_metadata(db)
        states = dict(db.execute("SELECT id,status FROM reviews"))
    changed = False
    for row in rows:
        if row["status"] == "running":
            key = row["job_id"]
            state = states.get(key)
            if state is None:
                disk = reviews._read_disk_job(key, include_result=False)
                state = disk["status"] if disk else "unknown"
            if state != row["status"]:
                row["status"] = state
                changed = True
    return running, changed


def status():
    if not (reviews._active_state_dir() / "queue").exists():
        return dict(ok=True, jobs=[])
    with _locked() as (rows, path):
        _, changed = _refresh(rows)
        if changed:
            _save(rows, path)
        return dict(ok=True, jobs=list(map(_public, rows)))


def drain():
    with _locked() as (rows, path):
        running, changed = _refresh(rows)
        if changed:
            _save(rows, path)
        started = []
        errors = []
        pending = list(rows)
        while True:
            previous = len(errors)
            plan = plan_dispatch(pending, running, errors=errors)
            if len(errors) != previous:
                _save(rows, path)
            if not plan:
                break
            item = plan[0]
            pending.remove(item)
            try:
                result = reviews.start_job(item["kind"], **item["request"])
            except (ValueError, TypeError, OSError) as exc:
                result = {"error": str(exc)}
            if not result.get("job_id"):
                error = result.get("error") or "missing job_id"
                errors.append(dict(id=item["id"], error=error))
                if error == reviews.SLOTS_FULL:
                    break
                if error == reviews.WRITE_CONFLICT:
                    continue
                item.update(status="failed", error=error)
            else:
                item.update(status="running", job_id=result["job_id"])
                started.append(item["job_id"])
                running.append(item)
            item.pop("request")
            _save(rows, path)
        return dict(ok=not errors, started=started, errors=errors, jobs=list(map(_public, rows)))
