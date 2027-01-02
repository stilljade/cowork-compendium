from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .config import load_team


def _normalize_rel(raw: str) -> str:
    text = raw.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def frozen_paths(team: dict[str, Any] | None = None) -> list[str]:
    resolved = load_team() if team is None else team
    policies = resolved.get("policies") if isinstance(resolved, dict) else {}
    raw = policies.get("frozen_paths") if isinstance(policies, dict) else None
    if not isinstance(raw, list):
        return []
    return [item.strip() for item in raw if isinstance(item, str) and item.strip()]


def matches_frozen(rel_path: str, pattern: str) -> bool:
    norm_path = _normalize_rel(rel_path)
    norm_pat = _normalize_rel(pattern)
    if not norm_path or not norm_pat:
        return False
    if norm_pat.endswith("/"):
        prefix = norm_pat.rstrip("/")
        return norm_path == prefix or norm_path.startswith(norm_pat)
    return norm_path == norm_pat


def _collect_git_changed_paths(root: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "status", "--porcelain", "-z", "--untracked-files=all"],
        cwd=root,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"git status failed: {stderr or proc.returncode}")
    tokens = proc.stdout.decode("utf-8", "surrogateescape").split("\x00")
    changed: list[str] = []
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if len(entry) < 4:
            continue
        status = entry[:2]
        path = entry[3:]
        if path:
            changed.append(_normalize_rel(path))
        if ("R" in status or "C" in status) and idx < len(tokens):
            old_path = tokens[idx]
            idx += 1
            if old_path:
                changed.append(_normalize_rel(old_path))
    return sorted(dict.fromkeys(p for p in changed if p))


def _is_git_ignored(root: Path, pattern: str) -> bool:
    norm = _normalize_rel(pattern).rstrip("/")
    if not norm:
        return False
    proc = subprocess.run(
        ["git", "check-ignore", "-q", "--no-index", norm],
        cwd=root,
        capture_output=True,
        check=False,
    )
    return proc.returncode == 0


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def path_content_digest(root: Path, pattern: str) -> str | None:
    norm = _normalize_rel(pattern).rstrip("/")
    if not norm:
        return None
    target = root / norm
    try:
        if not target.exists() and not target.is_symlink():
            return None
        if target.is_symlink():
            return hashlib.sha256(f"link:{os.readlink(target)}".encode("utf-8", "surrogateescape")).hexdigest()
        if target.is_file():
            return _sha256_file(target)
        if not target.is_dir():
            return None
        records: list[str] = []
        for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
            dirnames.sort()
            filenames.sort()
            base = Path(dirpath)
            for name in list(dirnames):
                child = base / name
                if child.is_symlink():
                    rel = child.relative_to(target).as_posix()
                    records.append(f"{rel}:link:{os.readlink(child)}")
                    dirnames.remove(name)
            for name in filenames:
                child = base / name
                rel = child.relative_to(target).as_posix()
                if child.is_symlink():
                    records.append(f"{rel}:link:{os.readlink(child)}")
                elif child.is_file():
                    records.append(f"{rel}:file:{_sha256_file(child)}")
        combined = "\n".join(sorted(records)).encode("utf-8", "surrogateescape")
        return hashlib.sha256(combined).hexdigest()
    except OSError:
        return None


def _default_baseline_path(root: Path, baseline_path: Path | None) -> Path:
    return Path(baseline_path) if baseline_path is not None else (root / "state" / "frozen_baseline.json")


def _load_baseline(path: Path) -> dict[str, str]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    digests = raw.get("digests") if isinstance(raw, dict) else None
    if not isinstance(digests, dict):
        return {}
    return {k: v for k, v in digests.items() if isinstance(k, str) and (isinstance(v, str) or v is None)}


def _has_nonempty_content(root: Path, pattern: str) -> bool:
    norm = _normalize_rel(pattern).rstrip("/")
    if not norm:
        return False
    target = root / norm
    if target.is_symlink() or target.is_file():
        return True
    if target.is_dir():
        try:
            return any(target.iterdir())
        except OSError:
            return False
    return False


def record_ignored_baseline(
    root: Path,
    *,
    team: dict[str, Any] | None = None,
    baseline_path: Path | None = None,
) -> dict[str, Any]:
    patterns = frozen_paths(team)
    digests: dict[str, str | None] = {}
    for pat in patterns:
        if _is_git_ignored(root, pat):
            digests[pat] = path_content_digest(root, pat)
    target = _default_baseline_path(root, baseline_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "digests": digests}
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
        os.replace(tmp, target)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
    return {"ok": True, "baseline_file": str(target), "digests": digests}


def _effective_allow(allow: Sequence[str]) -> list[str]:
    items = [str(p).strip() for p in allow if str(p).strip()]
    env_raw = os.environ.get("COWORK_ALLOW_FROZEN", "")
    if env_raw:
        items.extend(part.strip() for part in env_raw.split(",") if part.strip())
    return list(dict.fromkeys(items))


def _is_allowed(rel_path: str, allowed: Sequence[str]) -> bool:
    for pattern in allowed:
        if pattern == "*" or matches_frozen(rel_path, pattern):
            return True
    return False


def check_frozen_paths(
    root: Path,
    *,
    changed_paths: Sequence[str] | None = None,
    allow: Sequence[str] = (),
    team: dict[str, Any] | None = None,
    baseline_path: Path | None = None,
) -> dict[str, Any]:
    patterns = frozen_paths(team)
    allowed = _effective_allow(allow)
    candidates = (
        sorted(dict.fromkeys(_normalize_rel(p) for p in changed_paths if _normalize_rel(p)))
        if changed_paths is not None
        else _collect_git_changed_paths(root)
    )
    violations: list[str] = []
    for rel_path in candidates:
        if any(matches_frozen(rel_path, pat) for pat in patterns) and not _is_allowed(rel_path, allowed):
            violations.append(rel_path)

    ignored_unbaselined: list[str] = []
    if changed_paths is None:
        base_file = _default_baseline_path(root, baseline_path)
        baseline = _load_baseline(base_file) if base_file.is_file() else {}
        for pat in patterns:
            if not _is_git_ignored(root, pat) or _is_allowed(pat, allowed):
                continue
            if pat in baseline:
                current = path_content_digest(root, pat)
                if current != baseline[pat] and pat not in violations:
                    violations.append(pat)
            elif _has_nonempty_content(root, pat):
                ignored_unbaselined.append(pat)
                if pat not in violations:
                    violations.append(pat)

    result: dict[str, Any] = {
        "ok": not violations,
        "frozen_paths": patterns,
        "allowed": allowed,
        "violations": violations,
    }
    if ignored_unbaselined:
        result["ignored_unbaselined"] = ignored_unbaselined
    return result
