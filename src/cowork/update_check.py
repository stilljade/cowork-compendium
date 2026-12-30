from __future__ import annotations

import json
import os
import re
import tempfile
import time
import urllib.request
from http.client import HTTPException
from pathlib import Path
from typing import Any

from . import __version__, config

REPO = "stilljade/cowork-compendium"
RELEASES_API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE_URL = f"https://github.com/{REPO}/releases/latest"
CACHE_TTL_SECONDS = 24 * 3600
ERROR_TTL_SECONDS = 3600
DEFAULT_TIMEOUT_SECONDS = 1.5
MAX_RESPONSE_BYTES = 65536


def parse_semver(raw: str) -> tuple[int, int, int] | None:
    if not isinstance(raw, str):
        return None
    match = re.fullmatch(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", raw)
    if not match:
        return None
    try:
        return int(match[1]), int(match[2]), int(match[3])
    except ValueError:
        return None


def update_check_disabled() -> bool:
    return any(
        os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}
        for name in ("COWORK_NO_UPDATE_CHECK", "CI")
    )


def _release_url(url: Any) -> str:
    if isinstance(url, str) and url.startswith(f"https://github.com/{REPO}/") and url.isprintable():
        return url
    return RELEASES_PAGE_URL


def _read_cache(path: Path, now: float) -> dict[str, Any] | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as file:
            data = json.loads(file.read(MAX_RESPONSE_BYTES))
        if not isinstance(data, dict) or "latest_version" not in data:
            return None
        latest = data["latest_version"]
        if latest is not None and parse_semver(latest) is None:
            return None
        ttl = ERROR_TTL_SECONDS if latest is None else CACHE_TTL_SECONDS
        if 0 <= now - data.get("checked_at") < ttl:
            return data
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        pass
    return None


def _write_cache(path: Path, data: dict[str, Any]) -> None:
    temp = None
    try:
        if path.is_symlink():
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temp = Path(file.name)
            file.write(json.dumps(data).encode())
        if not path.is_symlink():
            temp.replace(path)
            temp = None
    except OSError:
        pass
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


def check_for_update(
    *,
    current_version: str = __version__,
    cache_path: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    now: float | None = None,
    opener=None,
) -> dict[str, Any] | None:
    if update_check_disabled():
        return None
    current = parse_semver(current_version)
    if current is None:
        return None
    path = cache_path if cache_path is not None else config.STATE_DIR / "update_check.json"
    now_ts = time.time() if now is None else now
    data = _read_cache(path, now_ts)
    if data is None:
        data = {"checked_at": now_ts, "latest_version": None, "release_url": None}
        req = urllib.request.Request(RELEASES_API_URL, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"cowork-compendium/{current_version}",
        })
        try:
            with (opener or urllib.request.urlopen)(req, timeout=timeout) as response:
                payload = json.loads(response.read(MAX_RESPONSE_BYTES))
            tag = payload.get("tag_name") if isinstance(payload, dict) else None
            if parse_semver(tag) is not None:
                data.update(latest_version=tag.removeprefix("v"), release_url=_release_url(payload.get("html_url")))
        except (OSError, HTTPException, ValueError, RecursionError):
            pass
        _write_cache(path, data)
    latest = parse_semver(data["latest_version"])
    if latest is None or latest <= current:
        return None
    return {
        "current_version": current_version.removeprefix("v"),
        "latest_version": data["latest_version"].removeprefix("v"),
        "release_url": _release_url(data.get("release_url")),
        "upgrade_command": "git pull && python3 -B manage.py doctor",
    }


def format_update_notice(info: dict[str, Any]) -> str:
    return (
        f"新版 v{info['latest_version']}（当前 v{info['current_version']}） {info['release_url']}\n"
        f"升级命令 {info['upgrade_command']}  ·  关闭提示 COWORK_NO_UPDATE_CHECK=1"
    )
