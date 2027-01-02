"""Persistent member quota cooldowns used as dispatch hard gates."""
from __future__ import annotations

import copy
import fcntl
import errno
import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import STATE_DIR, load_team, resolve_active_pm, resolve_member_id, resolve_quota_source

_DEFAULT_COOLDOWN_FILE = STATE_DIR / "quota_cooldowns.json"
COOLDOWN_FILE = _DEFAULT_COOLDOWN_FILE
EXECUTION_MODE_LABELS = {"economy": "经济巡航", "quality": "火力全开"}
_TEST_SUITE_ACTIVE = False
_KEEP = object()

_ALL_CLI_PROFILE_KEYS: tuple[str, ...] = (
    "local",
    "copy",
    "extract",
    "classify",
    "organize",
    "document",
    "script",
    "simple_fix",
    "research",
    "development",
    "screenshot",
    "reconstruction",
    "design",
    "visual_acceptance",
    "requirements",
    "technical_plan",
    "code_review",
    "debug",
    "cross_module",
    "architecture",
    "core_review",
    "decision",
    "breakthrough",
    "doc_review",
)


def _cli_preset_profiles(
    default_model: str,
    default_effort: str | None,
    overrides: dict[str, tuple[str, str | None]],
) -> dict[str, dict[str, Any]]:
    profiles: dict[str, dict[str, Any]] = {}
    for key in _ALL_CLI_PROFILE_KEYS:
        if key == "local":
            profiles[key] = {"model": None, "effort": None}
        elif key in overrides:
            m_val, e_val = overrides[key]
            profiles[key] = {"model": m_val, "effort": e_val}
        else:
            profiles[key] = {"model": default_model, "effort": default_effort}
    return profiles


TOP_PROFILES = ("architecture", "core_review", "decision", "breakthrough")
XHIGH_PROFILES = ("technical_plan", "code_review", "debug", "cross_module")


def _ladder(*steps: tuple[str, str]) -> list[dict[str, str]]:
    return [{"model": model, "effort": effort} for model, effort in steps]


_GPT_HIGH_QUALITY_PRESET: dict[str, Any] = {
    "worker_effort_levels": ["low", "medium", "high", "max"],
    "escalation_ladder": _ladder(
        ("gpt-5-mini", "low"),
        ("gpt-5", "medium"),
        ("gpt-5", "high"),
        ("gpt-5-pro", "medium"),
        ("gpt-5-pro", "high"),
        ("gpt-5-pro", "max"),
    ),
    "default_model": "gpt-5-pro",
    "default_effort": "high",
    "model_by_task_kind": {
        "script": "gpt-5",
        "code": "gpt-5-pro",
        "research": "gpt-5",
        "planning": "gpt-5-pro",
        "writing": "gpt-5",
        "novel_writing": "gpt-5-pro",
        "doc_review": "gpt-5-pro",
        "second_opinion": "gpt-5-pro",
    },
    "effort_by_task_kind": {
        "script": "medium",
        "code": "medium",
        "research": "high",
        "planning": "high",
        "writing": "high",
        "novel_writing": "high",
        "doc_review": "high",
        "second_opinion": "high",
    },
    "task_profiles": _cli_preset_profiles(
        "gpt-5-pro",
        "high",
        {
            "copy": ("gpt-5-mini", "low"),
            "extract": ("gpt-5-mini", "low"),
            "classify": ("gpt-5-mini", "low"),
            "organize": ("gpt-5-mini", "low"),
            "script": ("gpt-5", "medium"),
            **dict.fromkeys(("document", "simple_fix", "research"), ("gpt-5", "high")),
            "development": ("gpt-5-pro", "medium"),
            "screenshot": ("gpt-5-vision", "low"),
            "reconstruction": ("gpt-5-vision", "medium"),
            "design": ("gpt-5-vision", "medium"),
            "visual_acceptance": ("gpt-5-vision", "high"),
            **dict.fromkeys(TOP_PROFILES, ("gpt-5-pro", "max")),
        },
    ),
}


_GPT_5_PRO_PRESET: dict[str, Any] = {
    "worker_effort_levels": ["low", "medium", "high", "xhigh", "max"],
    "escalation_ladder": _ladder(
        ("gpt-5-pro", "low"),
        ("gpt-5-pro", "medium"),
        ("gpt-5-pro", "high"),
        ("gpt-5-pro", "xhigh"),
        ("gpt-5-pro", "max"),
    ),
    "default_model": "gpt-5-pro",
    "default_effort": "high",
    "model_by_task_kind": {
        "script": "gpt-5-pro",
        "code": "gpt-5-pro",
        "research": "gpt-5-pro",
        "planning": "gpt-5-pro",
        "writing": "gpt-5-pro",
        "novel_writing": "gpt-5-pro",
        "doc_review": "gpt-5-pro",
        "second_opinion": "gpt-5-pro",
    },
    "effort_by_task_kind": {
        "script": "medium",
        "code": "medium",
        "research": "high",
        "planning": "high",
        "writing": "high",
        "novel_writing": "high",
        "doc_review": "high",
        "second_opinion": "high",
    },
    "task_profiles": _cli_preset_profiles(
        "gpt-5-pro",
        "high",
        {
            "copy": ("gpt-5-pro", "low"),
            "extract": ("gpt-5-pro", "low"),
            "classify": ("gpt-5-pro", "low"),
            "organize": ("gpt-5-pro", "low"),
            "screenshot": ("gpt-5-pro", "low"),
            "script": ("gpt-5-pro", "medium"),
            "development": ("gpt-5-pro", "medium"),
            "reconstruction": ("gpt-5-pro", "medium"),
            "design": ("gpt-5-pro", "medium"),
            **dict.fromkeys(XHIGH_PROFILES, ("gpt-5-pro", "xhigh")),
            **dict.fromkeys(TOP_PROFILES, ("gpt-5-pro", "max")),
        },
    ),
}


def _codex_high_quality_preset() -> dict[str, Any]:
    preset = copy.deepcopy(_GPT_HIGH_QUALITY_PRESET)
    preset["worker_effort_levels"] = ["low", "medium", "high", "xhigh", "max"]
    preset["escalation_ladder"].insert(-1, {"model": "gpt-5-pro", "effort": "xhigh"})
    for profile in XHIGH_PROFILES:
        preset["task_profiles"][profile] = {"model": "gpt-5-pro", "effort": "xhigh"}
    return preset


def _claude_high_quality_preset() -> dict[str, Any]:
    preset = copy.deepcopy(_GPT_HIGH_QUALITY_PRESET)
    preset["worker_effort_levels"][-1] = "xhigh"
    preset["escalation_ladder"][-1]["effort"] = "xhigh"
    for profile in TOP_PROFILES:
        preset["task_profiles"][profile]["effort"] = "xhigh"
    return preset


REVIEW_AND_CRITICAL_PROFILES = frozenset({
    "code_review", "doc_review", *TOP_PROFILES,
})
LOW_QUOTA_AUTO_ECONOMY_THRESHOLD = 0.20
AUTO_ECONOMY_LONG_WINDOW_GRACE_HOURS = 18.0
AUTO_ECONOMY_SHORT_WINDOW_GRACE_HOURS = 1.0
AUTO_ECONOMY_CRITICAL_FLOOR = 0.05


def _writer_profiles(names: str, model: str, effort: str) -> dict[str, Any]:
    return {name: {"model": model, "effort": effort} for name in names.split()
            if name not in REVIEW_AND_CRITICAL_PROFILES}


_GPT_ECONOMY = _writer_profiles("cross_module technical_plan debug", "gpt-5", "low")
_ECONOMY_PROFILES = {
    "grok": {
        name: {"model": "grok-3", "effort": level}
        for level, names in (
            ("low", "copy extract classify organize"),
            ("medium", "document script simple_fix research screenshot reconstruction design visual_acceptance requirements technical_plan development cross_module debug doc_review"),
        ) for name in names.split() if name not in REVIEW_AND_CRITICAL_PROFILES
    },
    "codex": _GPT_ECONOMY,
    "claude": _GPT_ECONOMY,
    "agy_worker": _writer_profiles("cross_module technical_plan visual_acceptance", "gemini-2.5-flash-medium", "medium"),
    "deepseek": _writer_profiles("cross_module technical_plan debug visual_acceptance", "deepseek-reasoner", "off"),
    "aws_quick": _writer_profiles("cross_module technical_plan debug visual_acceptance", "quick-balanced", "low"),
    "gemini_pi": _writer_profiles("research simple_fix", "gemini-pro", "minimal"),
    "doubao": {
        **_writer_profiles("document reconstruction design", "doubao-1.5-pro", "medium"),
        **_writer_profiles("development research", "deepseek-v3", "medium"),
    },
    "chatgpt_web": {
        **_writer_profiles("image_default video_fallback", "gpt-5", "medium"),
        **_writer_profiles("image_complex", "gpt-5", "medium"),
    },
}

MEMBER_MODE_PRESETS: dict[str, dict[str, dict[str, Any]]] = {
    "agy_worker": {
        "cost_effective": {},
        "high_quality": {
            "worker_effort_levels": ["low", "medium", "high", "xhigh"],
            "escalation_ladder": _ladder(
                ("gemini-2.5-flash-medium", "medium"),
                ("gemini-2.5-pro-high", "high"),
                ("gemini-2.5-ultra-high", "high"),
                ("gemini-2.5-ultra-xhigh", "xhigh"),
            ),
            "default_model": "gemini-2.5-pro-high",
            "default_effort": "high",
            "model_by_task_kind": {
                "script": "gemini-2.5-flash-medium",
                "code": "gemini-2.5-pro-high",
                "research": "gemini-2.5-pro-high",
                "planning": "gemini-2.5-ultra-high",
                "writing": "gemini-2.5-pro-high",
                "novel_writing": "gemini-2.5-pro-high",
                "doc_review": "gemini-2.5-pro-high",
                "second_opinion": "gemini-2.5-ultra-high",
            },
            "effort_by_task_kind": {
                "script": "medium",
                "code": "high",
                "research": "high",
                "planning": "high",
                "writing": "high",
                "novel_writing": "high",
                "doc_review": "high",
                "second_opinion": "high",
            },
            "task_profiles": _cli_preset_profiles(
                "gemini-2.5-pro-high",
                "high",
                {
                    "copy": ("gemini-2.5-flash-medium", "medium"),
                    "extract": ("gemini-2.5-flash-medium", "medium"),
                    "classify": ("gemini-2.5-flash-medium", "medium"),
                    "organize": ("gemini-2.5-flash-medium", "medium"),
                    "script": ("gemini-2.5-flash-medium", "medium"),
                    "screenshot": ("gemini-2.5-flash-medium", "medium"),
                    "visual_acceptance": ("gemini-2.5-ultra-high", "high"),
                    "technical_plan": ("gemini-2.5-ultra-high", "high"),
                    "cross_module": ("gemini-2.5-ultra-high", "high"),
                    "debug": ("gemini-2.5-ultra-high", "high"),
                    **dict.fromkeys(TOP_PROFILES, ("gemini-2.5-ultra-xhigh", "xhigh")),
                },
            ),
        },
    },
    "claude": {
        "cost_effective": {},
        "high_quality": _claude_high_quality_preset(),
    },
    "codex": {
        "cost_effective": {},
        "high_quality": _codex_high_quality_preset(),
        "gpt_5_pro": copy.deepcopy(_GPT_5_PRO_PRESET),
    },
    "deepseek": {
        "cost_effective": {},
        "high_quality": {
            "worker_effort_levels": ["off", "low", "high", "max"],
            "escalation_ladder": [
                {"model": "deepseek-reasoner", "effort": level} for level in ("low", "high", "max")
            ],
            "default_effort": "high",
            "effort_by_task_kind": {
                "script": "low",
                "code": "high",
                "research": "high",
                "planning": "high",
                "writing": "low",
                "novel_writing": "high",
                "doc_review": "high",
                "second_opinion": "high",
            },
            "task_profiles": _cli_preset_profiles(
                "deepseek-reasoner",
                "low",
                {
                    "simple_fix": ("deepseek-reasoner", "high"),
                    "research": ("deepseek-reasoner", "high"),
                    "development": ("deepseek-reasoner", "high"),
                    "visual_acceptance": ("deepseek-reasoner", "high"),
                    "requirements": ("deepseek-reasoner", "high"),
                    "technical_plan": ("deepseek-reasoner", "high"),
                    "code_review": ("deepseek-reasoner", "high"),
                    "doc_review": ("deepseek-reasoner", "high"),
                    "debug": ("deepseek-reasoner", "high"),
                    "cross_module": ("deepseek-reasoner", "high"),
                    **dict.fromkeys(TOP_PROFILES, ("deepseek-reasoner", "max")),
                },
            ),
        },
    },
    "gemini_pi": {
        "cost_effective": {},
        "high_quality": {
            "default_model": "gemini-pro",
            "default_effort": "medium",
            "model_by_task_kind": {
                "script": "gemini-flash",
                "code": "gemini-pro",
                "research": "gemini-pro",
                "planning": "gemini-pro",
                "writing": "gemini-pro",
                "novel_writing": "gemini-pro",
                "doc_review": "gemini-pro",
                "second_opinion": "gemini-pro",
            },
            "effort_by_task_kind": {
                "code": "medium",
                "research": "medium",
                "planning": "medium",
                "writing": "medium",
                "novel_writing": "medium",
                "doc_review": "medium",
                "second_opinion": "medium",
            },
            "task_profiles": _cli_preset_profiles(
                "gemini-pro",
                "medium",
                {
                    "copy": ("gemini-flash", None),
                    "extract": ("gemini-flash", None),
                    "classify": ("gemini-flash", None),
                    "organize": ("gemini-flash", None),
                    "script": ("gemini-flash", None),
                    "screenshot": ("gemini-flash", None),
                },
            ),
        },
    },
    "aws_quick": {
        "cost_effective": {},
        "high_quality": {
            "default_model": "quick-smart",
            "default_effort": "high",
            "model_by_task_kind": {
                "research": "quick-balanced",
                "planning": "quick-smart",
                "writing": "quick-balanced",
                "novel_writing": "quick-smart",
                "doc_review": "quick-smart",
                "second_opinion": "quick-smart",
            },
            "effort_by_task_kind": {
                "research": "medium",
                "planning": "high",
                "writing": "medium",
                "novel_writing": "high",
                "doc_review": "high",
                "second_opinion": "high",
            },
            "task_profiles": _cli_preset_profiles(
                "quick-balanced",
                "medium",
                {
                    "copy": ("quick-fast", None),
                    "extract": ("quick-fast", None),
                    "classify": ("quick-fast", None),
                    "organize": ("quick-fast", None),
                    "screenshot": ("quick-fast", None),
                    "visual_acceptance": ("quick-smart", "medium"),
                    "requirements": ("quick-smart", "medium"),
                    "code_review": ("quick-smart", "medium"),
                    "doc_review": ("quick-smart", "medium"),
                    "technical_plan": ("quick-smart", "high"),
                    "debug": ("quick-smart", "high"),
                    "cross_module": ("quick-smart", "high"),
                    "architecture": ("quick-smart", "high"),
                    "core_review": ("quick-smart", "high"),
                    "decision": ("quick-smart", "high"),
                    "breakthrough": ("quick-smart", "high"),
                },
            ),
        },
    },
    "doubao": {
        "cost_effective": {},
        "high_quality": {
            "default_model": "doubao-1.5-pro",
            "default_effort": "high",
            "model_by_task_kind": {
                "script": "doubao-1.5-pro",
                "code": "glm-4-plus",
                "research": "qwen-max",
                "planning": "deepseek-v3",
                "writing": "kimi-k2",
                "novel_writing": "kimi-k2",
                "doc_review": "deepseek-v3",
                "second_opinion": "deepseek-v3",
            },
            "effort_by_task_kind": {
                "script": "medium",
                "code": "high",
                "research": "high",
                "planning": "high",
                "writing": "high",
                "novel_writing": "high",
                "doc_review": "high",
                "second_opinion": "high",
            },
            "task_profiles": _cli_preset_profiles(
                "deepseek-v3",
                "high",
                {
                    "copy": ("Auto", "medium"),
                    "extract": ("Auto", "medium"),
                    "classify": ("Auto", "medium"),
                    "organize": ("Auto", "medium"),
                    "screenshot": ("Auto", "medium"),
                    "script": ("doubao-1.5-pro", "medium"),
                    "simple_fix": ("doubao-1.5-pro", "medium"),
                    "document": ("doubao-1.5-pro", "high"),
                    "reconstruction": ("doubao-1.5-pro", "high"),
                    "design": ("doubao-1.5-pro", "high"),
                    "research": ("qwen-max", "high"),
                    "visual_acceptance": ("qwen-max", "high"),
                    "requirements": ("qwen-max", "high"),
                    "development": ("glm-4-plus", "high"),
                    "cross_module": ("glm-4-plus", "high"),
                    "doc_review": ("kimi-k2", "high"),
                },
            ),
        },
    },
    "chatgpt_web": {
        "cost_effective": {},
        "high_quality": {
            "default_model": "gpt-5-pro",
            "default_effort": "medium",
            "model_by_task_kind": {
                "image": "gpt-5-pro",
                "video": "gpt-5-pro",
            },
            "effort_by_task_kind": {
                "image": "medium",
                "video": "medium",
            },
            "task_profiles": {
                "image_default": {"label": "日常生图与系列锚图", "model": "gpt-5-pro", "effort": "medium"},
                "image_complex": {"label": "复杂多图一致性与精修", "model": "gpt-5-pro", "effort": "high"},
                "image_draft": {"label": "快速草图与风格试探", "model": "gpt-5", "effort": "medium"},
                "video_fallback": {"label": "视频备选", "model": "gpt-5-pro", "effort": "medium"},
            },
        },
    },
    "google_flow": {
        "cost_effective": {},
        "high_quality": {
            "default_model": "imagen-4",
            "default_effort": "high",
            "model_by_task_kind": {
                "image": "imagen-4",
                "video": "veo-3-flash",
            },
            "effort_by_task_kind": {
                "image": "high",
                "video": "medium",
            },
            "task_profiles": {
                "image_default": {
                    "label": "默认高清生图（Imagen 4 / 2K / 高思考 / x1）",
                    "model": "imagen-4",
                    "effort": "high",
                    "resolution": "2K",
                    "output_count": 1,
                },
                "image_draft": {
                    "label": "快速草图（Imagen 3 / 1K / 中思考 / x1）",
                    "model": "imagen-3",
                    "effort": "medium",
                    "resolution": "1K",
                    "output_count": 1,
                },
                "video_default": {
                    "label": "默认视频生成（Veo 3 Flash / 16:9 / x1）",
                    "model": "veo-3-flash",
                    "effort": "medium",
                    "aspect_ratio": "16:9",
                    "output_count": 1,
                },
            },
        },
    },
}

AGY_MODE_PRESETS: dict[str, dict[str, Any]] = MEMBER_MODE_PRESETS["agy_worker"]

QUALITY_MODES: tuple[str, ...] = ("cost_effective", "high_quality", "gpt_5_pro")
ACTIVE_QUALITY_MODES = QUALITY_MODES[1:]
PM_DIRECT_AUTHOR_MODES: tuple[str, ...] = ("pm_only", "direct_author")
SPEED_TIERS: tuple[str, ...] = ("default", "priority")
SPEED_TIER_MEMBERS: tuple[str, ...] = ("codex",)

_DURATION_RE = re.compile(
    r"^\s*(?:(\d+)\s*d)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?\s*$",
    re.IGNORECASE,
)


def parse_duration(raw: str) -> timedelta:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"无效的持续时长: {raw!r}（示例: 2d21h, 3h30m, 45m）")
    match = _DURATION_RE.match(raw)
    if match is None or not any(match.groups()):
        raise ValueError(f"无效的持续时长: {raw!r}（示例: 2d21h, 3h30m, 45m）")
    days, hours, minutes, seconds = (int(g or 0) for g in match.groups())
    delta = timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    if delta.total_seconds() <= 0:
        raise ValueError(f"持续时长必须大于 0: {raw!r}")
    return delta


def _now(value: datetime | None) -> datetime:
    return value if value is not None else datetime.now().astimezone()


def _path(path: Path | None) -> Path:
    override = os.environ.get("COWORK_QUOTA_FILE")
    target = Path(path) if path is not None else (Path(override) if override else COOLDOWN_FILE)
    target = target.absolute()
    # Reject symlinks in every existing component, including parent directories.
    cursor = Path(target.anchor)
    for part in target.parts[1:]:
        cursor = cursor / part
        try:
            mode = cursor.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode):
            # macOS exposes /var as a system alias for /private/var.
            if cursor == Path("/var"):
                continue
            raise ValueError(f"拒绝软链接额度路径: {cursor}")
    return target


@contextmanager
def _locked(target: Path) -> Iterator[None]:
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Recheck after mkdir, then open the lock without following its final component.
    target = _path(target)
    lock_path = Path(str(target) + ".lock")
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"拒绝软链接额度锁文件: {lock_path}") from exc
        raise
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def parse_reset_at(value: str, *, now: datetime | None = None) -> datetime:
    current = _now(now)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("reset_at 必须是 ISO-8601 或 HH:MM[:SS]")
    raw = value.strip()
    try:
        if len(raw) in (5, 8) and raw[2] == ":":
            parsed_time = time.fromisoformat(raw)
            result = datetime.combine(current.date(), parsed_time, tzinfo=current.tzinfo)
        else:
            result = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if result.tzinfo is None:
                result = result.replace(tzinfo=current.tzinfo)
    except ValueError as exc:
        raise ValueError(f"无效的重置时间: {value!r}") from exc
    if result <= current:
        raise ValueError("重置时间已过；如需次日请显式传入日期")
    return result


def _load_full_state(
    target: Path,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    target = _path(target)
    try:
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return {}, {}, {}, {}, {}
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            data = json.load(stream)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"拒绝软链接额度文件: {target}") from exc
        raise
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("cooldowns", {}), dict)
        or not isinstance(data.get("low_quota", {}), dict)
        or not isinstance(data.get("member_modes", {}), dict)
        or not isinstance(data.get("paused_members", {}), dict)
        or not isinstance(data.get("speed_tiers", {}), dict)
    ):
        raise ValueError(f"额度文件格式无效: {target}")
    return (
        data.get("cooldowns", {}),
        data.get("low_quota", {}),
        data.get("member_modes", {}),
        data.get("paused_members", {}),
        data.get("speed_tiers", {}),
    )


def _load_state(target: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    cooldowns, low_quota, _, _, _ = _load_full_state(target)
    return cooldowns, low_quota


def _write_full_state(
    target: Path,
    cooldowns: dict[str, Any],
    low_quota: dict[str, Any] | None = None,
    member_modes: dict[str, Any] | None = None,
    paused_members: dict[str, Any] | None = None,
    speed_tiers: dict[str, Any] | None = None,
) -> None:
    target = _path(target)
    if _is_test_runner_unisolated(target):
        raise ValueError("测试不得写入中台实际额度文件")
    if speed_tiers is None:
        try:
            _, _, _, _, speed_tiers = _load_full_state(target)
        except (FileNotFoundError, OSError, ValueError):
            speed_tiers = {}
    payload: dict[str, Any] = {"cooldowns": cooldowns}
    if low_quota:
        payload["low_quota"] = low_quota
    if member_modes:
        payload["member_modes"] = member_modes
    if paused_members:
        payload["paused_members"] = paused_members
    if speed_tiers:
        payload["speed_tiers"] = speed_tiers
    _write_json(target, payload)


def _write_json(target: Path, payload: dict[str, Any]) -> None:
    dirfd = os.open(target.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        try:
            st = os.stat(target.name, dir_fd=dirfd, follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"拒绝软链接额度文件: {target}")
        except FileNotFoundError:
            pass
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            # Ensure the destination wasn't swapped for a symlink before replacement.
            try:
                st = os.stat(target.name, dir_fd=dirfd, follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode):
                    raise ValueError(f"拒绝软链接额度文件: {target}")
            except FileNotFoundError:
                pass
            os.replace(tmp_name, target.name, dst_dir_fd=dirfd)
            mode_fd = os.open(target.name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dirfd)
            try:
                os.fchmod(mode_fd, 0o600)
            finally:
                os.close(mode_fd)
            os.fsync(dirfd)
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
    finally:
        os.close(dirfd)


def _execution_mode_path(quota_path: Path | None = None) -> Path:
    override = os.environ.get("COWORK_EXECUTION_MODE_FILE")
    return _path(Path(override) if override else _path(quota_path).with_name("execution_mode.json"))


def _read_execution_modes(target: Path) -> tuple[str, dict[str, str]]:
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return "quality", {}
    if not isinstance(data, dict):
        return "quality", {}
    mode = data.get("mode")
    overrides = data.get("member_overrides")
    return (
        mode if isinstance(mode, str) and mode in EXECUTION_MODE_LABELS else "quality",
        {k: v for k, v in overrides.items() if isinstance(v, str) and v in EXECUTION_MODE_LABELS}
        if isinstance(overrides, dict) else {},
    )


def get_execution_mode(*, quota_path: Path | None = None) -> str:
    return _read_execution_modes(_execution_mode_path(quota_path))[0]


def get_member_execution_mode_overrides(quota_path: Path | None = None) -> dict[str, str]:
    return _read_execution_modes(_execution_mode_path(quota_path))[1]


def _validate_execution_member(member: str, team: dict[str, Any]) -> None:
    entry = team["members"].get(member) if isinstance(member, str) else None
    if not isinstance(entry, dict) or entry.get("hidden") is True:
        raise ValueError("member 必须是可见成员 ID")


def _update_execution_mode(mode: str, member: str | None = None) -> None:
    target = _execution_mode_path()
    if target == _DEFAULT_COOLDOWN_FILE.with_name("execution_mode.json") and _is_test_runner_unisolated(_DEFAULT_COOLDOWN_FILE):
        raise ValueError("测试不得写入中台实际执行模式文件")
    with _locked(target):
        current, overrides = _read_execution_modes(target)
        if member is None:
            current = mode
        elif mode == "follow":
            overrides.pop(member, None)
        else:
            overrides[member] = mode
        _write_json(target, {"mode": current, "member_overrides": overrides})


def set_execution_mode(mode: str) -> str:
    if not isinstance(mode, str) or mode not in EXECUTION_MODE_LABELS:
        raise ValueError("mode 必须是 economy 或 quality")
    _update_execution_mode(mode)
    return mode


def set_member_execution_mode(member: str, mode: str | None) -> str | None:
    _validate_execution_member(member, load_team())
    if mode is None:
        mode = "follow"
    if not isinstance(mode, str) or mode not in ("follow", *EXECUTION_MODE_LABELS):
        raise ValueError("mode 必须是 follow、economy 或 quality")
    _update_execution_mode(mode, member)
    return None if mode == "follow" else mode


def _write_state(
    target: Path,
    cooldowns: dict[str, Any],
    low_quota: dict[str, Any] | None = None,
    member_modes: Any = _KEEP,
    paused_members: Any = _KEEP,
    speed_tiers: Any = _KEEP,
) -> None:
    existing_modes: dict[str, Any] = {}
    existing_paused: dict[str, Any] = {}
    existing_speed: dict[str, Any] = {}
    if member_modes is _KEEP or paused_members is _KEEP or speed_tiers is _KEEP:
        try:
            _, _, existing_modes, existing_paused, existing_speed = _load_full_state(target)
        except (FileNotFoundError, ValueError):
            existing_modes, existing_paused, existing_speed = {}, {}, {}
    if member_modes is _KEEP:
        modes_to_write: dict[str, Any] | None = existing_modes or None
    else:
        modes_to_write = member_modes if isinstance(member_modes, dict) and member_modes else None
    if paused_members is _KEEP:
        paused_to_write: dict[str, Any] | None = existing_paused or None
    else:
        paused_to_write = paused_members if isinstance(paused_members, dict) and paused_members else None
    if speed_tiers is _KEEP:
        speed_to_write: dict[str, Any] | None = existing_speed
    else:
        speed_to_write = speed_tiers if isinstance(speed_tiers, dict) else None
    _write_full_state(target, cooldowns, low_quota, modes_to_write, paused_to_write, speed_to_write)


def _write(target: Path, records: dict[str, Any]) -> None:
    try:
        _, existing_low, existing_modes, existing_paused, existing_speed = _load_full_state(target)
    except (FileNotFoundError, ValueError):
        existing_low, existing_modes, existing_paused, existing_speed = {}, {}, {}, {}
    _write_full_state(
        target, records, existing_low or None, existing_modes or None,
        existing_paused or None, existing_speed,
    )


def _reset(record: Any, current: datetime) -> datetime | None:
    if not isinstance(record, dict) or not isinstance(record.get("reset_at"), str):
        return None
    try:
        reset = datetime.fromisoformat(record["reset_at"].replace("Z", "+00:00"))
    except ValueError:
        return None
    if reset.tzinfo is None:
        reset = reset.replace(tzinfo=current.tzinfo)
    return reset


def _canonical(member: str, team: dict[str, Any] | None) -> str:
    if not isinstance(member, str) or not member.strip():
        raise ValueError(f"unknown member or variant: {member!r}")
    resolved_team = load_team() if team is None else team
    raw = member.strip()
    try:
        return resolve_member_id(raw, resolved_team)
    except ValueError:
        pass
    needle = raw.lower()
    for ident, cfg in resolved_team["members"].items():
        if not isinstance(cfg, dict):
            continue
        if ident.lower() == needle:
            return ident
        variants = (cfg.get("cli") or {}).get("variants") or {}
        if any(isinstance(v, str) and v.lower() == needle for v in variants):
            return ident
        if any(isinstance(a, str) and a.lower() == needle for a in (cfg.get("aliases") or ())):
            return ident
        raw_name = cfg.get("name")
        if isinstance(raw_name, str) and raw_name.strip().lower() == needle:
            return ident
    raise ValueError(f"unknown member or variant: {member}")


def _filter_paused_members(records: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(records, Mapping):
        return {}
    active: dict[str, dict[str, Any]] = {}
    for member, record in records.items():
        if not isinstance(member, str) or not member.strip():
            continue
        if not isinstance(record, Mapping):
            continue
        paused_val = record.get("paused")
        if not isinstance(paused_val, bool):
            continue
        raw_reason = record.get("reason")
        reason = str(raw_reason).strip() if raw_reason is not None else ""
        raw_updated = record.get("updated_at")
        updated_at = raw_updated.strip() if isinstance(raw_updated, str) and raw_updated.strip() else None
        active[member] = {
            "paused": paused_val,
            "reason": reason,
            "updated_at": updated_at,
        }
    return active


def _is_pm_member(canonical: str, team: dict[str, Any] | None) -> bool:
    resolved_team = load_team() if team is None else team
    policies = resolved_team.get("policies") or {}
    mappings = policies.get("pm_by_main_cli") or {}
    values = set(mappings.values()) if isinstance(mappings, dict) else set()
    top_level = resolved_team.get("pm_by_main_cli")
    if isinstance(top_level, dict):
        values.update(top_level.values())
    return canonical in values


def _filter_low_quota(records: dict[str, Any], current: datetime) -> tuple[dict[str, Any], list[str]]:
    active: dict[str, Any] = {}
    discarded: list[str] = []
    for member, record in records.items():
        if not isinstance(record, dict):
            discarded.append(member)
            continue
        raw_reset = record.get("reset_at")
        if raw_reset is None:
            active[member] = record
            continue
        reset = _reset(record, current)
        if reset is None or reset <= current:
            discarded.append(member)
        else:
            active[member] = record
    return active, discarded


_MODE_SLOT_KEYS: tuple[str, ...] = (
    "mode",
    "fallback_mode",
    "reset_at",
    "reason",
    "recorded_at",
)


def _normalize_mode_slot(raw: Mapping[str, Any], *, mode: str, default_fallback: str) -> dict[str, Any]:
    return {
        "mode": mode,
        "fallback_mode": str(raw.get("fallback_mode") or default_fallback),
        "reset_at": raw.get("reset_at"),
        "reason": str(raw.get("reason") or ""),
        "recorded_at": raw.get("recorded_at"),
    }


def _extract_member_mode_slots(
    member: str,
    record: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Extract orthogonal (quality_slot, pm_slot) from a flat or dual-slot member_modes entry."""
    if not isinstance(record, Mapping):
        return None, None
    nested = record.get("modes")
    nested_map = nested if isinstance(nested, Mapping) else {}

    raw_quality = nested_map.get("quality")
    if not isinstance(raw_quality, Mapping):
        raw_quality = record

    raw_pm = nested_map.get("pm")
    if not isinstance(raw_pm, Mapping):
        pm_alt = record.get("pm_mode")
        if isinstance(pm_alt, Mapping):
            raw_pm = pm_alt
        elif record.get("mode") == "direct_author":
            raw_pm = record

    quality_rec: dict[str, Any] | None = None
    quality_mode = raw_quality.get("mode")
    if quality_mode in ACTIVE_QUALITY_MODES and quality_mode in MEMBER_MODE_PRESETS.get(member, {}):
        quality_rec = _normalize_mode_slot(
            raw_quality, mode=quality_mode, default_fallback="cost_effective",
        )

    pm_rec: dict[str, Any] | None = None
    if isinstance(raw_pm, Mapping) and raw_pm.get("mode") == "direct_author":
        pm_rec = _normalize_mode_slot(
            raw_pm, mode="direct_author", default_fallback="pm_only",
        )

    return quality_rec, pm_rec


extract_member_mode_slots = _extract_member_mode_slots


def _compose_member_mode_record(
    quality_rec: dict[str, Any] | None,
    pm_rec: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Compose flat single-slot record when only 1 slot is active, or backward-compatible dual-slot dict."""
    if quality_rec is None and pm_rec is None:
        return None
    if quality_rec is not None and pm_rec is None:
        return {k: quality_rec.get(k) for k in _MODE_SLOT_KEYS}
    if quality_rec is None and pm_rec is not None:
        return {k: pm_rec.get(k) for k in _MODE_SLOT_KEYS}
    assert quality_rec is not None and pm_rec is not None
    q_clean = {k: quality_rec.get(k) for k in _MODE_SLOT_KEYS}
    pm_clean = {k: pm_rec.get(k) for k in _MODE_SLOT_KEYS}
    return {
        **q_clean,
        "pm_mode": dict(pm_clean),
        "modes": {
            "quality": dict(q_clean),
            "pm": dict(pm_clean),
        },
    }


def _filter_member_modes(records: dict[str, Any], current: datetime) -> tuple[dict[str, Any], list[str]]:
    active: dict[str, Any] = {}
    discarded: list[str] = []
    for member, record in records.items():
        if not isinstance(record, dict):
            discarded.append(member)
            continue
        q_rec, pm_rec = _extract_member_mode_slots(member, record)
        if q_rec is None and pm_rec is None:
            discarded.append(member)
            continue
        slot_pruned = False
        if q_rec is not None:
            q_reset = _reset(q_rec, current)
            if q_reset is None or q_reset <= current:
                q_rec = None
                slot_pruned = True
        if pm_rec is not None:
            pm_reset = _reset(pm_rec, current)
            if pm_reset is None or pm_reset <= current:
                pm_rec = None
                slot_pruned = True
        composed = _compose_member_mode_record(q_rec, pm_rec)
        if composed is None:
            discarded.append(member)
        else:
            active[member] = composed
            if (
                slot_pruned
                or record.get("mode") != composed.get("mode")
                or ("modes" in record) != ("modes" in composed)
            ):
                discarded.append(member)
    return active, discarded


def _filter_speed_tiers(records: Any, current: datetime) -> tuple[dict[str, Any], list[str]]:
    if not isinstance(records, Mapping):
        return {}, []
    active: dict[str, Any] = {}
    discarded: list[str] = []
    for member, record in records.items():
        if not isinstance(member, str) or not member.strip() or not isinstance(record, Mapping):
            discarded.append(str(member))
            continue
        if record.get("tier") not in SPEED_TIERS:
            discarded.append(member)
            continue
        reset = _reset(dict(record), current)
        if reset is None or reset <= current:
            discarded.append(member)
            continue
        active[member] = dict(record)
    return active, discarded


def _resolve_speed_tier_member(member: str, team: dict[str, Any] | None) -> str:
    canonical = _canonical(member, team)
    if canonical not in SPEED_TIER_MEMBERS:
        raise ValueError(
            f"成员 {member!r} ({canonical!r}) 不支持速度档位切换"
            f"（可切换成员: {list(SPEED_TIER_MEMBERS)}）"
        )
    return canonical


def active_speed_tiers(
    *,
    path: Path | None = None,
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    current = _now(now)
    target = _path(path)
    with _read_lock(target):
        _, _, _, _, speed_records = _load_full_state(target)
    active, _ = _filter_speed_tiers(speed_records, current)
    return active


def get_member_speed_tier(
    member: str,
    *,
    path: Path | None = None,
    now: datetime | None = None,
    team: dict[str, Any] | None = None,
) -> str:
    if _is_test_runner_unisolated(path):
        return "default"
    try:
        canonical = _canonical(member, team)
    except ValueError:
        return "default"
    if canonical not in SPEED_TIER_MEMBERS:
        return "default"
    record = active_speed_tiers(path=path, now=now).get(canonical)
    if isinstance(record, dict) and record.get("tier") == "priority":
        return "priority"
    return "default"


def clear_member_speed_tier(
    member: str,
    *,
    path: Path | None = None,
    now: datetime | None = None,
    team: dict[str, Any] | None = None,
) -> dict[str, Any]:
    canonical = _resolve_speed_tier_member(member, team)
    target = _path(path)
    with _locked(target):
        cooldowns, low_records, mode_records, paused_records, speed_records = _load_full_state(target)
        removed = speed_records.pop(canonical, None) is not None
        if removed:
            current = _now(now)
            cooldowns = {
                key: record for key, record in cooldowns.items()
                if (reset := _reset(record, current)) is not None and reset > current
            }
            low_records, _ = _filter_low_quota(low_records, current)
            mode_records, _ = _filter_member_modes(mode_records, current)
            paused_records = _filter_paused_members(paused_records)
            speed_records, _ = _filter_speed_tiers(speed_records, current)
            _write_full_state(
                target, cooldowns, low_records, mode_records, paused_records, speed_records,
            )
    return {"ok": True, "member": canonical, "removed": removed}


def set_member_speed_tier(
    member: str,
    tier: str,
    *,
    reset_at: str | datetime | None = None,
    duration: str | None = None,
    reason: str = "",
    path: Path | None = None,
    now: datetime | None = None,
    team: dict[str, Any] | None = None,
) -> dict[str, Any]:
    canonical = _resolve_speed_tier_member(member, team)
    if not isinstance(tier, str) or tier.strip() not in SPEED_TIERS:
        raise ValueError(f"不支持的速度档位: {tier!r}，允许值: {list(SPEED_TIERS)}")
    norm_tier = tier.strip()
    if norm_tier == "default":
        cleared = clear_member_speed_tier(canonical, path=path, now=now, team=team)
        return {
            "ok": True,
            "member": canonical,
            "tier": "default",
            "fallback_tier": "default",
            "reset_at": None,
            "removed": cleared["removed"],
        }
    current = _now(now)
    has_reset = reset_at is not None and (not isinstance(reset_at, str) or bool(reset_at.strip()))
    has_duration = duration is not None and (not isinstance(duration, str) or bool(duration.strip()))
    if has_reset and has_duration:
        raise ValueError("reset_at 与 duration 不能同时指定")
    if not has_reset and not has_duration:
        raise ValueError("priority 速度档必须指定 reset_at 或 duration 以确保到期自动恢复")
    if has_duration:
        if not isinstance(duration, str):
            raise ValueError("duration 必须是字符串（如 2d21h, 3h30m, 45m）")
        reset_dt = current + parse_duration(duration)
    else:
        reset_dt = parse_reset_at(reset_at, now=current) if isinstance(reset_at, str) else reset_at
        if not isinstance(reset_dt, datetime):
            raise ValueError("reset_at 必须是日期时间或 ISO-8601 字符串")
        if reset_dt.tzinfo is None:
            reset_dt = reset_dt.replace(tzinfo=current.tzinfo)
        if reset_dt <= current:
            raise ValueError("重置时间已过；如需次日请显式传入日期")
    target = _path(path)
    with _locked(target):
        cooldowns, low_records, mode_records, paused_records, speed_records = _load_full_state(target)
        cooldowns = {
            key: record for key, record in cooldowns.items()
            if (reset := _reset(record, current)) is not None and reset > current
        }
        low_records, _ = _filter_low_quota(low_records, current)
        mode_records, _ = _filter_member_modes(mode_records, current)
        paused_records = _filter_paused_members(paused_records)
        speed_records, _ = _filter_speed_tiers(speed_records, current)
        record = {
            "tier": norm_tier,
            "reset_at": reset_dt.isoformat(),
            "fallback_tier": "default",
            "reason": str(reason).strip(),
            "recorded_at": current.isoformat(),
        }
        speed_records[canonical] = record
        _write_full_state(
            target, cooldowns, low_records, mode_records, paused_records, speed_records,
        )
    return {"ok": True, "member": canonical, **record}


def set_cooldown(member: str, reset_at: str, reason: str = "", *, path: Path | None = None,
                 now: datetime | None = None, team: dict[str, Any] | None = None) -> dict[str, Any]:
    current = _now(now)
    canonical = _canonical(member, team)
    reset = parse_reset_at(reset_at, now=current) if isinstance(reset_at, str) else reset_at
    if not isinstance(reset, datetime):
        raise ValueError("reset_at 必须是日期时间或 ISO-8601 字符串")
    if reset.tzinfo is None:
        reset = reset.replace(tzinfo=current.tzinfo)
    if reset <= current:
        raise ValueError("重置时间已过；如需次日请显式传入日期")
    target = _path(path)
    with _locked(target):
        records, low_records, mode_records, paused_records, speed_records = _load_full_state(target)
        records = {key: record for key, record in records.items()
                   if (r := _reset(record, current)) is not None and r > current}
        low_records, _ = _filter_low_quota(low_records, current)
        mode_records, _ = _filter_member_modes(mode_records, current)
        paused_records = _filter_paused_members(paused_records)
        speed_records, _ = _filter_speed_tiers(speed_records, current)
        result = {"ok": True, "member": canonical, "reset_at": reset.isoformat(),
                  "reason": str(reason), "recorded_at": current.isoformat()}
        records[canonical] = {k: result[k] for k in ("reset_at", "reason", "recorded_at")}
        _write_full_state(target, records, low_records, mode_records, paused_records, speed_records)
    return result


def clear_cooldown(member: str, *, path: Path | None = None, now: datetime | None = None,
                   team: dict[str, Any] | None = None) -> dict[str, Any]:
    canonical = _canonical(member, team)
    target = _path(path)
    with _locked(target):
        records, low_records, mode_records, paused_records, speed_records = _load_full_state(target)
        removed = records.pop(canonical, None) is not None
        if removed:
            current = _now(now)
            records = {key: record for key, record in records.items()
                       if (reset := _reset(record, current)) is not None and reset > current}
            low_records, _ = _filter_low_quota(low_records, current)
            mode_records, _ = _filter_member_modes(mode_records, current)
            paused_records = _filter_paused_members(paused_records)
            speed_records, _ = _filter_speed_tiers(speed_records, current)
            _write_full_state(target, records, low_records, mode_records, paused_records, speed_records)
    return {"ok": True, "member": canonical, "removed": removed}


def set_low_quota(member: str, reason: str = "", *, reset_at: str | datetime | None = None,
                  path: Path | None = None, now: datetime | None = None,
                  team: dict[str, Any] | None = None) -> dict[str, Any]:
    current = _now(now)
    canonical = _canonical(member, team)
    reset_iso: str | None = None
    if reset_at is not None and (not isinstance(reset_at, str) or reset_at.strip()):
        reset = parse_reset_at(reset_at, now=current) if isinstance(reset_at, str) else reset_at
        if not isinstance(reset, datetime):
            raise ValueError("reset_at 必须是日期时间或 ISO-8601 字符串")
        if reset.tzinfo is None:
            reset = reset.replace(tzinfo=current.tzinfo)
        if reset <= current:
            raise ValueError("重置时间已过；如需次日请显式传入日期")
        reset_iso = reset.isoformat()
    target = _path(path)
    with _locked(target):
        cooldowns, low_records, mode_records, paused_records, speed_records = _load_full_state(target)
        cooldowns = {key: record for key, record in cooldowns.items()
                     if (r := _reset(record, current)) is not None and r > current}
        low_records, _ = _filter_low_quota(low_records, current)
        mode_records, _ = _filter_member_modes(mode_records, current)
        paused_records = _filter_paused_members(paused_records)
        speed_records, _ = _filter_speed_tiers(speed_records, current)
        result = {"ok": True, "member": canonical, "reason": str(reason).strip(),
                  "reset_at": reset_iso, "recorded_at": current.isoformat()}
        low_records[canonical] = {k: result[k] for k in ("reason", "reset_at", "recorded_at")}
        _write_full_state(target, cooldowns, low_records, mode_records, paused_records, speed_records)
    return result


def clear_low_quota(member: str, *, path: Path | None = None, now: datetime | None = None,
                    team: dict[str, Any] | None = None) -> dict[str, Any]:
    canonical = _canonical(member, team)
    target = _path(path)
    with _locked(target):
        cooldowns, low_records, mode_records, paused_records, speed_records = _load_full_state(target)
        removed = low_records.pop(canonical, None) is not None
        if removed:
            current = _now(now)
            cooldowns = {key: record for key, record in cooldowns.items()
                         if (reset := _reset(record, current)) is not None and reset > current}
            low_records, _ = _filter_low_quota(low_records, current)
            mode_records, _ = _filter_member_modes(mode_records, current)
            paused_records = _filter_paused_members(paused_records)
            speed_records, _ = _filter_speed_tiers(speed_records, current)
            _write_full_state(target, cooldowns, low_records, mode_records, paused_records, speed_records)
    return {"ok": True, "member": canonical, "removed": removed}


def list_low_quota(*, path: Path | None = None, now: datetime | None = None, prune: bool = True) -> dict[str, Any]:
    current = _now(now)
    target = _path(path)
    guard = _locked(target) if prune else _read_lock(target)
    with guard:
        cooldowns, low_records, mode_records, paused_records, speed_records = _load_full_state(target)
        active, discarded = _filter_low_quota(low_records, current)
        if prune and discarded:
            cooldowns = {key: record for key, record in cooldowns.items()
                         if (r := _reset(record, current)) is not None and r > current}
            active_modes, _ = _filter_member_modes(mode_records, current)
            unisolated = _is_test_runner_unisolated(path)
            paused_to_persist = paused_records if unisolated else _filter_paused_members(paused_records)
            active_speed, _ = _filter_speed_tiers(speed_records, current)
            speed_to_persist = speed_records if unisolated else active_speed
            _write_full_state(target, cooldowns, active, active_modes, paused_to_persist, speed_to_persist)
    return {"ok": True, "path": str(target), "active": active,
            "expired_pruned": discarded if prune else []}


def _clear_all_quality_modes(
    *,
    path: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = _now(now)
    target = _path(path)
    with _locked(target):
        cooldowns, low_records, raw_mode_records, paused_records, speed_records = _load_full_state(target)
        active_modes, discarded_modes = _filter_member_modes(raw_mode_records, current)
        cleared_members: list[str] = []
        next_modes: dict[str, Any] = {}
        for m, rec in active_modes.items():
            q_slot, pm_slot = _extract_member_mode_slots(m, rec)
            if q_slot is not None:
                cleared_members.append(m)
            kept = _compose_member_mode_record(None, pm_slot)
            if kept is not None:
                next_modes[m] = kept
        if cleared_members or discarded_modes:
            cooldowns = {
                key: record for key, record in cooldowns.items()
                if (r := _reset(record, current)) is not None and r > current
            }
            low_records, _ = _filter_low_quota(low_records, current)
            paused_clean = _filter_paused_members(paused_records)
            speed_clean, _ = _filter_speed_tiers(speed_records, current)
            _write_full_state(target, cooldowns, low_records, next_modes, paused_clean, speed_clean)
    return {
        "ok": True,
        "member": "all",
        "mode": "cost_effective",
        "cleared_members": cleared_members,
        "removed": bool(cleared_members),
    }


def set_member_mode(
    member: str,
    mode: str,
    *,
    reset_at: str | datetime | None = None,
    duration: str | None = None,
    fallback_mode: str | None = None,
    reason: str = "",
    path: Path | None = None,
    now: datetime | None = None,
    team: dict[str, Any] | None = None,
) -> dict[str, Any]:
    current = _now(now)
    all_supported_modes = (*QUALITY_MODES, *PM_DIRECT_AUTHOR_MODES)
    if not isinstance(mode, str) or (norm_mode := mode.strip()) not in all_supported_modes:
        raise ValueError(
            f"不支持的成员模式: {mode!r}，允许值: {list(all_supported_modes)}"
        )
    if isinstance(member, str) and member.strip().lower() == "all":
        if norm_mode != "cost_effective":
            raise ValueError(
                f"member='all' 仅支持回退至 'cost_effective'，不支持批量设置 {norm_mode!r}"
            )
        return _clear_all_quality_modes(path=path, now=current)

    resolved_team = load_team() if team is None else team
    canonical = _canonical(member, resolved_team)
    if norm_mode in QUALITY_MODES:
        presets = MEMBER_MODE_PRESETS.get(canonical, {})
        if not presets:
            raise ValueError(
                f"成员 {member!r} ({canonical!r}) 为固定模型或不支持品质模式切换"
                f"（可切换成员: {sorted(MEMBER_MODE_PRESETS)}）"
            )
        if norm_mode not in presets:
            raise ValueError(
                f"成员 {member!r} ({canonical!r}) 不支持的成员模式: {norm_mode!r}"
            )
        allowed_modes: Sequence[str] = tuple(mode for mode in QUALITY_MODES if mode in presets)
        default_fallback = "cost_effective"
        clear_mode = "cost_effective"
        only_clear_target = "cost_effective"
    else:
        if not _is_pm_member(canonical, resolved_team):
            raise ValueError(
                f"成员 {member!r} ({canonical!r}) 非主会话 PM 成员，不支持 {norm_mode!r} 模式"
            )
        allowed_modes = PM_DIRECT_AUTHOR_MODES
        default_fallback = "pm_only"
        clear_mode = "pm_only"
        only_clear_target = "direct_author"

    effective_fallback = default_fallback if fallback_mode is None else fallback_mode
    if not isinstance(effective_fallback, str) or (
        norm_fallback := effective_fallback.strip()
    ) not in allowed_modes:
        raise ValueError(
            f"不支持的回退模式: {fallback_mode!r}，允许值: {list(allowed_modes)}"
        )
    if norm_mode == clear_mode:
        cleared = clear_member_mode(
            canonical,
            path=path,
            now=current,
            team=resolved_team,
            only_mode=only_clear_target,
        )
        return {
            "ok": True,
            "member": canonical,
            "mode": clear_mode,
            "fallback_mode": clear_mode,
            "reset_at": None,
            "removed": cleared["removed"],
        }
    has_reset = reset_at is not None and (not isinstance(reset_at, str) or bool(reset_at.strip()))
    has_duration = duration is not None and (not isinstance(duration, str) or bool(duration.strip()))
    if has_reset and has_duration:
        raise ValueError("reset_at 与 duration 不能同时指定")
    if not has_reset and not has_duration:
        raise ValueError("定时模式切换必须指定 reset_at 或 duration 以确保到期自动恢复")
    if has_duration:
        if not isinstance(duration, str):
            raise ValueError("duration 必须是字符串（如 2d21h, 3h30m, 45m）")
        reset_dt = current + parse_duration(duration)
    else:
        reset_dt = parse_reset_at(reset_at, now=current) if isinstance(reset_at, str) else reset_at
        if not isinstance(reset_dt, datetime):
            raise ValueError("reset_at 必须是日期时间或 ISO-8601 字符串")
        if reset_dt.tzinfo is None:
            reset_dt = reset_dt.replace(tzinfo=current.tzinfo)
        if reset_dt <= current:
            raise ValueError("重置时间已过；如需次日请显式传入日期")
    target = _path(path)
    with _locked(target):
        cooldowns, low_records, mode_records, paused_records, speed_records = _load_full_state(target)
        cooldowns = {
            key: record for key, record in cooldowns.items()
            if (r := _reset(record, current)) is not None and r > current
        }
        low_records, _ = _filter_low_quota(low_records, current)
        mode_records, _ = _filter_member_modes(mode_records, current)
        paused_records = _filter_paused_members(paused_records)
        speed_records, _ = _filter_speed_tiers(speed_records, current)
        result = {
            "ok": True,
            "member": canonical,
            "mode": norm_mode,
            "fallback_mode": norm_fallback,
            "reset_at": reset_dt.isoformat(),
            "reason": str(reason).strip(),
            "recorded_at": current.isoformat(),
        }
        new_slot = {
            k: result[k]
            for k in _MODE_SLOT_KEYS
        }
        existing_q, existing_pm = _extract_member_mode_slots(canonical, mode_records.get(canonical))
        if norm_mode in ACTIVE_QUALITY_MODES:
            composed = _compose_member_mode_record(new_slot, existing_pm)
        else:
            composed = _compose_member_mode_record(existing_q, new_slot)
        assert composed is not None
        mode_records[canonical] = composed
        _write_full_state(target, cooldowns, low_records, mode_records, paused_records, speed_records)
    return result


def clear_member_mode(
    member: str,
    *,
    path: Path | None = None,
    now: datetime | None = None,
    team: dict[str, Any] | None = None,
    only_mode: str | None = None,
) -> dict[str, Any]:
    if isinstance(member, str) and member.strip().lower() == "all":
        return _clear_all_quality_modes(path=path, now=now)
    resolved_team = load_team() if team is None else team
    canonical = _canonical(member, resolved_team)
    target = _path(path)
    q_slot: dict[str, Any] | None = None
    pm_slot: dict[str, Any] | None = None
    with _locked(target):
        cooldowns, low_records, mode_records, paused_records, speed_records = _load_full_state(target)
        existing = mode_records.get(canonical)
        q_slot, pm_slot = _extract_member_mode_slots(canonical, existing)
        if only_mode in QUALITY_MODES:
            if q_slot is not None and (only_mode == "cost_effective" or q_slot["mode"] == only_mode):
                removed = True
                kept = _compose_member_mode_record(None, pm_slot)
                if kept is None:
                    mode_records.pop(canonical, None)
                else:
                    mode_records[canonical] = kept
            else:
                removed = False
        elif only_mode == "direct_author":
            if pm_slot is not None:
                removed = True
                kept = _compose_member_mode_record(q_slot, None)
                if kept is None:
                    mode_records.pop(canonical, None)
                else:
                    mode_records[canonical] = kept
            else:
                removed = False
        else:
            removed = mode_records.pop(canonical, None) is not None
        if removed:
            current = _now(now)
            cooldowns = {
                key: record for key, record in cooldowns.items()
                if (reset := _reset(record, current)) is not None and reset > current
            }
            low_records, _ = _filter_low_quota(low_records, current)
            mode_records, _ = _filter_member_modes(mode_records, current)
            paused_records = _filter_paused_members(paused_records)
            speed_records, _ = _filter_speed_tiers(speed_records, current)
            _write_full_state(target, cooldowns, low_records, mode_records, paused_records, speed_records)
    if only_mode == "direct_author" or (only_mode is None and pm_slot is not None and q_slot is None):
        cleared_mode = "pm_only"
    elif only_mode in QUALITY_MODES or canonical in MEMBER_MODE_PRESETS:
        cleared_mode = "cost_effective"
    elif _is_pm_member(canonical, resolved_team):
        cleared_mode = "pm_only"
    else:
        cleared_mode = "cost_effective"
    return {"ok": True, "member": canonical, "removed": removed, "mode": cleared_mode}


def list_member_modes(
    *,
    path: Path | None = None,
    now: datetime | None = None,
    prune: bool = True,
) -> dict[str, Any]:
    current = _now(now)
    target = _path(path)
    guard = _locked(target) if prune else _read_lock(target)
    with guard:
        cooldowns, low_records, mode_records, paused_records, speed_records = _load_full_state(target)
        active, discarded = _filter_member_modes(mode_records, current)
        if prune and discarded:
            cooldowns = {
                key: record for key, record in cooldowns.items()
                if (r := _reset(record, current)) is not None and r > current
            }
            active_low, _ = _filter_low_quota(low_records, current)
            unisolated = _is_test_runner_unisolated(path)
            paused_to_persist = paused_records if unisolated else _filter_paused_members(paused_records)
            active_speed, _ = _filter_speed_tiers(speed_records, current)
            speed_to_persist = speed_records if unisolated else active_speed
            _write_full_state(target, cooldowns, active_low, active, paused_to_persist, speed_to_persist)
    return {
        "ok": True,
        "path": str(target),
        "active": active,
        "expired_pruned": discarded if prune else [],
    }


def active_member_mode(
    member: str,
    *,
    path: Path | None = None,
    now: datetime | None = None,
    team: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if _is_test_runner_unisolated(path):
        return None
    canonical = _canonical(member, team)
    modes = list_member_modes(path=path, now=now, prune=False)["active"]
    q_slot, pm_slot = _extract_member_mode_slots(canonical, modes.get(canonical))
    return _compose_member_mode_record(q_slot, pm_slot)


def is_pm_direct_author_active(
    member: str,
    *,
    path: Path | None = None,
    now: datetime | None = None,
    team: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if _is_test_runner_unisolated(path):
        return None
    canonical = _canonical(member, team)
    modes = list_member_modes(path=path, now=now, prune=False)["active"]
    _, pm_slot = _extract_member_mode_slots(canonical, modes.get(canonical))
    return dict(pm_slot) if isinstance(pm_slot, dict) else None


def _resolve_preset_cli_profiles(
    preset: dict[str, Any],
    fixed_model: str | None = None,
) -> dict[str, dict[str, Any]] | None:
    raw_profiles = preset.get("task_profiles")
    if isinstance(raw_profiles, dict):
        return raw_profiles
    default_cfg = preset.get("task_profile_default") or preset.get("default")
    if not isinstance(default_cfg, dict):
        return None
    overrides = preset.get("task_profile_overrides") or preset.get("overrides") or {}
    expanded: dict[str, dict[str, Any]] = {}
    for key in _ALL_CLI_PROFILE_KEYS:
        if key == "local":
            expanded[key] = {"model": None, "effort": None}
            continue
        row = {
            "model": default_cfg.get("model", fixed_model),
            "effort": default_cfg.get("effort"),
        }
        ov = overrides.get(key) if isinstance(overrides, dict) else None
        if isinstance(ov, dict):
            if "model" in ov:
                row["model"] = ov["model"]
            if "effort" in ov:
                row["effort"] = ov["effort"]
        expanded[key] = row
    return expanded


def _read_cached_quota_windows(
    quota_cache_path: Path | None = None, *, now: datetime | None = None,
) -> dict[str, list[dict[str, Any]]]:
    from . import provider_quota

    try:
        entries = provider_quota.get_cached_quotas(
            path=quota_cache_path or provider_quota.cache_path(),
            now_ts=now.timestamp() if now is not None else None,
        )
    except (OSError, TypeError, ValueError, OverflowError, KeyError):
        return {}

    def valid(window):
        ratio = window.get("remaining_ratio") if isinstance(window, dict) else None
        return isinstance(ratio, (int, float)) and not isinstance(ratio, bool) and 0 <= ratio <= 1

    selected = {}
    for key, row in entries.items():
        windows = row.get("windows")
        candidates = [w for w in windows if valid(w)] if isinstance(windows, list) else []
        if candidates:
            selected[key] = candidates
        elif valid(row):
            selected[key] = [row]
    return selected


def _read_cached_remaining_ratios(quota_cache_path: Path | None = None, *, now=None) -> dict[str, float]:
    return {key: min(float(window["remaining_ratio"]) for window in windows)
            for key, windows in _read_cached_quota_windows(quota_cache_path, now=now).items()}


def _within_reset_grace(window: dict[str, Any], current: datetime) -> bool:
    if window["remaining_ratio"] < AUTO_ECONOMY_CRITICAL_FLOOR:
        return False
    reset = _reset(window, current)
    if reset is None:
        return False
    label = " ".join(str(window.get(k) or "") for k in ("window_label", "label", "id")).lower()
    long_window = any(token in label for token in ("周", "月", "week", "month", "plan"))
    hours = AUTO_ECONOMY_LONG_WINDOW_GRACE_HOURS if long_window else AUTO_ECONOMY_SHORT_WINDOW_GRACE_HOURS
    return 0 < (reset - current).total_seconds() <= hours * 3600


@dataclass(frozen=True)
class ExecutionModes:
    mode: str
    overrides: dict[str, str]
    low_reasons: dict[str, str]

    def resolve(self, member: str) -> tuple[str, str, str | None, str]:
        override = self.overrides.get(member)
        mode = override or self.mode
        source = "override" if override else "global"
        if mode == "quality" and member in self.low_reasons:
            mode, source = "economy", "low_quota"
        return mode, EXECUTION_MODE_LABELS[mode], override, source


def execution_modes(
    team: dict[str, Any], *, path: Path | None = None, now: datetime | None = None,
    quota_cache_path: Path | None = None, low_quota: dict[str, Any] | None = None,
    auto_economy_threshold: float = LOW_QUOTA_AUTO_ECONOMY_THRESHOLD,
) -> ExecutionModes:
    mode, overrides = _read_execution_modes(_execution_mode_path(path))
    current = _now(now)
    if current.tzinfo is None:
        current = current.astimezone()
    low = effective_low_quota(team, path=path, now=current, dynamic_low=low_quota)
    isolated = path is not None or os.environ.get("COWORK_QUOTA_FILE") or COOLDOWN_FILE != _DEFAULT_COOLDOWN_FILE
    windows = {}
    if not isolated or quota_cache_path is not None or os.environ.get("COWORK_PROVIDER_QUOTA_CACHE"):
        windows = _read_cached_quota_windows(quota_cache_path, now=current)
    reasons = {}
    for member in _ECONOMY_PROFILES:
        if member not in team["members"]:
            continue
        sources = (member, resolve_quota_source(member, team))
        if member == "agy_worker":
            sources += ("antigravity",)
        if any(key in low for key in sources):
            reasons[member] = "low_quota"
            continue
        ratio = min((
            float(window["remaining_ratio"])
            for key in sources if key is not None
            for window in windows.get(key, ())
            if window["remaining_ratio"] < auto_economy_threshold
            and not _within_reset_grace(window, current)
        ), default=None)
        if ratio is not None:
            reasons[member] = f"remaining_ratio={ratio}<{auto_economy_threshold}"
    return ExecutionModes(mode, overrides, reasons)


def resolve_member_execution_mode(
    member: str, *, team: dict[str, Any] | None = None, path: Path | None = None,
    now: datetime | None = None, quota_cache_path: Path | None = None,
) -> tuple[str, str, str | None, str]:
    team = load_team() if team is None else team
    _validate_execution_member(member, team)
    return execution_modes(team, path=path, now=now, quota_cache_path=quota_cache_path).resolve(member)


def apply_member_modes(
    team: dict[str, Any],
    *,
    path: Path | None = None,
    now: datetime | None = None,
    quota_cache_path: Path | None = None,
    auto_economy_threshold: float = LOW_QUOTA_AUTO_ECONOMY_THRESHOLD,
) -> dict[str, Any]:
    if not isinstance(team, dict):
        return team
    members = team.get("members")
    if not isinstance(members, dict) or _is_test_runner_unisolated(path):
        return team
    snapshot = list_cooldowns(path=path, now=now, prune=False)
    modes = execution_modes(team, path=path, now=now, quota_cache_path=quota_cache_path,
                            low_quota=snapshot["low_quota"], auto_economy_threshold=auto_economy_threshold)
    pending: dict[str, tuple[str, str | None]] = {}
    for member_id in (*MEMBER_MODE_PRESETS, "grok"):
        entry = members.get(member_id)
        if not isinstance(entry, dict):
            continue
        effective, _, _, source = modes.resolve(member_id)
        if effective == "economy" and member_id in _ECONOMY_PROFILES:
            reason = modes.low_reasons[member_id] if source == "low_quota" else "execution_mode"
            pending[member_id] = ("auto_economy", reason)
            continue
        quality_slot, _ = _extract_member_mode_slots(member_id, snapshot["member_modes"].get(member_id))
        if quality_slot is not None and entry.get("_active_member_mode") != quality_slot["mode"]:
            pending[member_id] = (quality_slot["mode"], None)
    if not pending:
        return team

    copied = copy.deepcopy(team)
    labels = (
        copied.get("task_profile_labels")
        if isinstance(copied.get("task_profile_labels"), dict)
        else {}
    )
    for member_id, (active_mode, reason) in pending.items():
        preset = (
            {"task_profiles": _ECONOMY_PROFILES[member_id]}
            if reason else MEMBER_MODE_PRESETS[member_id][active_mode]
        )
        if not isinstance(preset, dict):
            continue
        member_entry = copied["members"][member_id]
        member_entry["_active_member_mode"] = active_mode
        if reason:
            member_entry["_auto_economy_reason"] = reason
        else:
            member_entry.pop("_auto_economy_reason", None)

        cli_cfg = member_entry.get("cli")
        if isinstance(cli_cfg, dict):
            allowed = set(cli_cfg.get("allowed_models") or ())
            if member_id == "grok" and reason:
                cli_cfg["default_effort"] = "medium"
                cli_cfg["effort_by_task_kind"] = {
                    k: "high" if k == "code" else "medium" for k in cli_cfg["effort_by_task_kind"]
                }
            if cli_cfg.get("dynamic_model") is not False and "default_model" in preset:
                if not allowed or preset["default_model"] in allowed:
                    cli_cfg["default_model"] = preset["default_model"]
            if "default_effort" in preset:
                cli_cfg["default_effort"] = preset["default_effort"]
            if "escalation_ladder" in preset:
                cli_cfg["escalation_ladder"] = copy.deepcopy(preset["escalation_ladder"])
            for key in ("effort_levels", "worker_effort_levels"):
                if key in preset:
                    cli_cfg[key] = list(preset[key])
            if "model_by_task_kind" in cli_cfg and isinstance(preset.get("model_by_task_kind"), dict):
                cli_cfg["model_by_task_kind"] = {
                    kind: model
                    for kind, model in preset["model_by_task_kind"].items()
                    if not allowed or model in allowed
                }
            if "effort_by_task_kind" in cli_cfg and isinstance(preset.get("effort_by_task_kind"), dict):
                cli_cfg["effort_by_task_kind"] = dict(preset["effort_by_task_kind"])
            profiles = cli_cfg.get("task_profiles")
            fixed_model = cli_cfg.get("fixed_model") if isinstance(cli_cfg.get("fixed_model"), str) else None
            preset_profiles = _resolve_preset_cli_profiles(preset, fixed_model=fixed_model)
            if isinstance(profiles, dict) and isinstance(preset_profiles, dict):
                valid_models = allowed or ({fixed_model} if fixed_model else set())
                for prof_key, prof_ov in preset_profiles.items():
                    if not isinstance(prof_ov, dict):
                        continue
                    if prof_key == "local":
                        existing_local = profiles.get("local")
                        local_label = (
                            existing_local.get("label")
                            if isinstance(existing_local, dict) and isinstance(existing_local.get("label"), str)
                            else labels.get("local", "local")
                        )
                        profiles["local"] = {"label": local_label, "model": None, "effort": None}
                        continue
                    model_val = prof_ov["model"] if "model" in prof_ov else fixed_model
                    if model_val is not None and valid_models and model_val not in valid_models:
                        continue
                    if isinstance(profiles.get(prof_key), dict):
                        profiles[prof_key]["model"] = model_val
                        profiles[prof_key]["effort"] = prof_ov.get("effort")
                    else:
                        profiles[prof_key] = {
                            "label": labels.get(prof_key, prof_key),
                            "model": model_val,
                            "effort": prof_ov.get("effort"),
                        }

        web_cfg = member_entry.get("web")
        if isinstance(web_cfg, dict):
            web_allowed = set(web_cfg.get("allowed_models") or ())
            if "default_model" in preset and (not web_allowed or preset["default_model"] in web_allowed):
                web_cfg["default_model"] = preset["default_model"]
            if "default_effort" in preset:
                web_cfg["default_effort"] = preset["default_effort"]
            if isinstance(preset.get("model_by_task_kind"), dict):
                web_cfg["model_by_task_kind"] = {
                    kind: model
                    for kind, model in preset["model_by_task_kind"].items()
                    if not web_allowed or model in web_allowed
                }
            if isinstance(preset.get("effort_by_task_kind"), dict):
                web_cfg["effort_by_task_kind"] = dict(preset["effort_by_task_kind"])
            web_profiles = web_cfg.get("task_profiles")
            if isinstance(web_profiles, dict) and isinstance(preset.get("task_profiles"), dict):
                for prof_key, prof_ov in preset["task_profiles"].items():
                    if not isinstance(prof_ov, dict):
                        continue
                    model_val = prof_ov.get("model")
                    if model_val is not None and web_allowed and model_val not in web_allowed:
                        continue
                    if isinstance(web_profiles.get(prof_key), dict):
                        merged_prof = dict(web_profiles[prof_key])
                        merged_prof.update(prof_ov)
                        web_profiles[prof_key] = merged_prof
                    else:
                        web_profiles[prof_key] = dict(prof_ov)
    return copied


def list_cooldowns(*, path: Path | None = None, now: datetime | None = None, prune: bool = True) -> dict[str, Any]:
    current = _now(now)
    target = _path(path)
    unisolated_test = _is_test_runner_unisolated(path)
    guard = _locked(target) if prune else _read_lock(target)
    with guard:
        records, low_records, mode_records, paused_records, speed_records = _load_full_state(target)
        active: dict[str, Any] = {}
        discarded: list[str] = []
        for member, record in records.items():
            reset = _reset(record, current)
            if reset is None or reset <= current:
                discarded.append(member)
            else:
                active[member] = record
        active_low, discarded_low = _filter_low_quota(low_records, current)
        active_modes, discarded_modes = _filter_member_modes(mode_records, current)
        active_paused = _filter_paused_members(paused_records)
        active_speed, discarded_speed = _filter_speed_tiers(speed_records, current)
        dirty_paused = len(active_paused) != len(paused_records)
        if prune and (
            discarded
            or discarded_low
            or discarded_speed
            or ((discarded_modes or dirty_paused) and not unisolated_test)
        ):
            modes_to_persist = mode_records if unisolated_test else active_modes
            paused_to_persist = paused_records if unisolated_test else active_paused
            speed_to_persist = speed_records if unisolated_test else active_speed
            _write_full_state(
                target, active, active_low, modes_to_persist, paused_to_persist, speed_to_persist,
            )
    return {"ok": True, "path": str(target), "active": active,
            "low_quota": active_low,
            "member_modes": {} if unisolated_test else active_modes,
            "paused_members": {} if unisolated_test else active_paused,
            "speed_tiers": {} if unisolated_test else active_speed,
            "expired_pruned": discarded if prune else [],
            "low_quota_expired_pruned": discarded_low if prune else []}


def effective_paused_members(
    team: dict[str, Any] | None = None,
    *,
    path: Path | None = None,
    dynamic_paused: dict[str, Any] | None = None,
    active_pm=_KEEP,
) -> dict[str, dict[str, Any]]:
    resolved_team = load_team() if team is None else team
    if dynamic_paused is None:
        if _is_test_runner_unisolated(path):
            dyn_map: dict[str, dict[str, Any]] = {}
        else:
            snap = list_cooldowns(path=path, prune=False)
            raw_dyn = snap.get("paused_members")
            dyn_map = _filter_paused_members(raw_dyn) if isinstance(raw_dyn, Mapping) else {}
    else:
        dyn_map = _filter_paused_members(dynamic_paused)

    merged: dict[str, dict[str, Any]] = {}
    for ident, cfg in resolved_team["members"].items():
        if not isinstance(cfg, dict):
            continue
        if cfg.get("hidden") is True:
            merged[ident] = {
                "paused": True,
                "reason": str(cfg.get("paused_reason") or "").strip(),
                "source": "config",
                "updated_at": None,
            }
            continue
        if ident in dyn_map:
            rec = dyn_map[ident]
            if rec["paused"] is True:
                merged[ident] = {
                    "paused": True,
                    "reason": str(rec.get("reason") or "").strip(),
                    "source": "dynamic",
                    "updated_at": rec.get("updated_at"),
                }
            continue
        if cfg.get("paused") is True:
            merged[ident] = {
                "paused": True,
                "reason": str(cfg.get("paused_reason") or "").strip(),
                "source": "config",
                "updated_at": None,
            }
    restricted = resolved_team.get("policies", {}).get("pm_only_members", ())
    if restricted and active_pm is _KEEP:
        from .config import resolve_main_cli
        active_pm = os.environ.get("COWORK_ACTIVE_PM")
        if active_pm is None:
            active_pm = resolved_team.get("pm_by_main_cli", {}).get(resolve_main_cli(None, None))
    for ident in restricted:
        if ident != active_pm and ident in resolved_team["members"]:
            merged.setdefault(ident, dict(paused=True, reason="仅在担任当前 PM 时启用", source="pm_policy", updated_at=None))
    return merged


def is_member_paused(
    member: str,
    team: dict[str, Any] | None = None,
    *,
    path: Path | None = None,
    dynamic_paused: dict[str, Any] | None = None,
    active_pm=_KEEP,
) -> tuple[bool, str]:
    resolved_team = load_team() if team is None else team
    canonical = _canonical(member, resolved_team)
    paused_map = effective_paused_members(
        resolved_team, path=path, dynamic_paused=dynamic_paused, active_pm=active_pm,
    )
    info = paused_map.get(canonical)
    if info is not None:
        return True, str(info.get("reason") or "")
    return False, ""


def _apply_member_pause(
    member: str,
    paused: bool | None,
    reason: str = "",
    *,
    force: bool = False,
    path: Path | None = None,
    now: datetime | None = None,
    team: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if paused is not None and not isinstance(paused, bool):
        raise ValueError("paused 必须是布尔值")
    if not isinstance(force, bool):
        raise ValueError("force 必须是布尔值")
    current = _now(now)
    resolved_team = load_team() if team is None else team
    canonical = _canonical(member, resolved_team)
    member_cfg = resolved_team["members"][canonical]
    member_name = member_cfg.get("name") or canonical
    is_hidden = member_cfg.get("hidden") is True

    if paused is False and is_hidden:
        raise ValueError(
            f"成员 {canonical} 已由 init 隐藏（本机未安装对应 CLI），请先安装后运行 manage.py init"
        )
    active_pm = resolve_active_pm(resolved_team, required=False) if not force else None
    if paused is True and not force and active_pm is not None and active_pm == canonical:
        raise ValueError(f"不能停用当前活跃主会话 PM（{canonical}）；确需停用请加 --force")

    target = _path(path)
    with _locked(target):
        cooldowns, low_records, mode_records, raw_paused, speed_records = _load_full_state(target)
        paused_records = _filter_paused_members(raw_paused)
        prev_map = effective_paused_members(resolved_team, dynamic_paused=paused_records)
        previous_paused = canonical in prev_map
        target_paused = (not previous_paused) if paused is None else paused
        if not target_paused and prev_map.get(canonical, {}).get("source") == "pm_policy":
            raise ValueError("该成员仅在担任当前 PM 时启用")

        if target_paused is False and is_hidden:
            raise ValueError(
                f"成员 {canonical} 已由 init 隐藏（本机未安装对应 CLI），请先安装后运行 manage.py init"
            )
        if target_paused is True and not force and active_pm is not None and active_pm == canonical:
            raise ValueError(f"不能停用当前活跃主会话 PM（{canonical}）；确需停用请加 --force")

        cooldowns = {
            key: record for key, record in cooldowns.items()
            if (r := _reset(record, current)) is not None and r > current
        }
        low_records, _ = _filter_low_quota(low_records, current)
        mode_records, _ = _filter_member_modes(mode_records, current)
        speed_records, _ = _filter_speed_tiers(speed_records, current)

        static_paused = bool(member_cfg.get("paused") is True)
        clean_reason = str(reason).strip() if target_paused else ""
        if target_paused == static_paused:
            paused_records.pop(canonical, None)
            source = "config"
            effective_reason = str(member_cfg.get("paused_reason") or "").strip() if target_paused else ""
        else:
            paused_records[canonical] = {
                "paused": target_paused,
                "reason": clean_reason,
                "updated_at": current.isoformat(),
            }
            source = "dynamic"
            effective_reason = clean_reason

        _write_full_state(target, cooldowns, low_records, mode_records, paused_records, speed_records)

    return {
        "ok": True,
        "member": canonical,
        "name": member_name,
        "paused": target_paused,
        "previous_paused": previous_paused,
        "changed": target_paused != previous_paused,
        "reason": effective_reason,
        "source": source,
        "path": str(target),
    }


def set_member_paused(
    member: str,
    paused: bool,
    reason: str = "",
    *,
    force: bool = False,
    path: Path | None = None,
    now: datetime | None = None,
    team: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(paused, bool):
        raise ValueError("paused 必须是布尔值")
    return _apply_member_pause(
        member,
        paused,
        reason,
        force=force,
        path=path,
        now=now,
        team=team,
    )


def pause_member(
    member: str,
    reason: str = "",
    *,
    force: bool = False,
    path: Path | None = None,
    now: datetime | None = None,
    team: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return set_member_paused(
        member, True, reason, force=force, path=path, now=now, team=team,
    )


def resume_member(
    member: str,
    *,
    path: Path | None = None,
    now: datetime | None = None,
    team: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return set_member_paused(
        member, False, "", path=path, now=now, team=team,
    )


def toggle_member(
    member: str,
    reason: str = "",
    *,
    force: bool = False,
    path: Path | None = None,
    now: datetime | None = None,
    team: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return _apply_member_pause(
        member, None, reason, force=force, path=path, now=now, team=team,
    )


def list_member_switches(
    *,
    path: Path | None = None,
    team: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    resolved_team = load_team() if team is None else team
    paused_map = effective_paused_members(resolved_team, path=path)
    active_pm = resolve_active_pm(resolved_team, required=False)
    items: list[dict[str, Any]] = []
    for ident, cfg in resolved_team["members"].items():
        if not isinstance(cfg, dict) or cfg.get("hidden") is True:
            continue
        p_info = paused_map.get(ident)
        is_paused = p_info is not None
        items.append({
            "member": ident,
            "id": ident,
            "name": cfg.get("name") or ident,
            "family": cfg.get("family"),
            "tier": cfg.get("tier"),
            "paused": is_paused,
            "enabled": not is_paused,
            "reason": p_info["reason"] if p_info else "",
            "source": p_info["source"] if p_info else "config",
            "updated_at": p_info["updated_at"] if p_info else None,
            "is_pm": ident == active_pm,
        })
    return items


@contextmanager
def _read_lock(target: Path) -> Iterator[None]:
    # A hard-gate read never creates a directory or lock file. Writers create the
    # lock first; once present, readers share it and wait for complete transactions.
    target = _path(target)
    lock_path = Path(str(target) + ".lock")
    try:
        fd = os.open(lock_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        yield
        return
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"拒绝软链接额度锁文件: {lock_path}") from exc
        raise
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _official_quota_states(
    resolved_team: dict[str, Any],
    *,
    path: Path | None = None,
    now: datetime | None = None,
    quota_cache_path: Path | None = None,
    official_quotas: Mapping[str, Any] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    from . import provider_quota

    current = _now(now)
    if official_quotas is None:
        if quota_cache_path is None and _is_test_runner_unisolated(path):
            return {}, {}
        entries = provider_quota.get_cached_quotas(path=quota_cache_path, now_ts=current.timestamp())
    else:
        entries = official_quotas
    if not isinstance(entries, Mapping) or not entries:
        return {}, {}

    exhausted_map: dict[str, dict[str, Any]] = {}
    soft_limit_map: dict[str, dict[str, Any]] = {}
    members = resolved_team.get("members") or {}
    for ident, cfg in members.items():
        if not isinstance(cfg, dict):
            continue
        parent = resolve_quota_source(ident, resolved_team)
        entry = entries.get(ident)
        inherited_from: str | None = None
        if not isinstance(entry, Mapping) and parent is not None:
            parent_entry = entries.get(parent)
            if isinstance(parent_entry, Mapping):
                entry = parent_entry
                inherited_from = parent
        if not isinstance(entry, Mapping) and ident == "agy_worker":
            agy_entry = entries.get("antigravity")
            if isinstance(agy_entry, Mapping):
                entry = agy_entry
                inherited_from = "antigravity"
        if not isinstance(entry, Mapping):
            continue
        label = str(entry.get("window_label") or "限额")
        reset_at = entry.get("reset_at") if isinstance(entry.get("reset_at"), str) else None
        if provider_quota.is_entry_exhausted(entry, now=current):
            if inherited_from is not None:
                source = "shared_official_quota"
                reason = _shared_quota_reason(
                    resolved_team, inherited_from, f"官方{label}已用尽", None,
                )
            else:
                source = "official_quota"
                reason = f"官方{label}已用尽"
            exhausted_map[ident] = {
                "reset_at": reset_at,
                "window_label": label,
                "source": source,
                "reason": reason,
            }
        elif provider_quota.is_entry_soft_limit(entry, now=current):
            soft_limit_map[ident] = {
                "reset_at": reset_at,
                "window_label": label,
                "source": "official_quota_soft_limit",
                "reason": f"官方{label}已达 100%（仍允许普通使用，路由优先避让）",
            }
    return exhausted_map, soft_limit_map


def check_available(member: str, *, path: Path | None = None, now: datetime | None = None,
                    team: dict[str, Any] | None = None,
                    quota_cache_path: Path | None = None) -> None:
    resolved_team = load_team() if team is None else team
    canonical = _canonical(member, resolved_team)
    paused, reason = is_member_paused(canonical, resolved_team, path=path)
    if paused:
        suffix = f"（原因：{reason}）" if reason else ""
        raise ValueError(f"成员 {canonical} 已暂停使用{suffix}")
    current = _now(now)
    cooldowns = list_cooldowns(path=path, now=current, prune=False)["active"]
    record = cooldowns.get(canonical)
    if record:
        raise ValueError(f"成员 {canonical} 额度冷却中，预计 {record['reset_at']} 重置（原因：{record.get('reason', '')}）")
    parent = resolve_quota_source(canonical, resolved_team)
    if parent is not None and (record := cooldowns.get(parent)):
        reason = _shared_quota_reason(resolved_team, parent, "额度冷却中", record.get("reason"))
        raise ValueError(f"成员 {canonical}：{reason}，预计 {record['reset_at']} 重置")
    exhausted_map, _ = _official_quota_states(
        resolved_team, path=path, now=current, quota_cache_path=quota_cache_path,
    )
    if canonical in exhausted_map:
        info = exhausted_map[canonical]
        reset_suffix = f"，预计 {info['reset_at']} 重置" if info.get("reset_at") else ""
        raise ValueError(f"成员 {canonical}：{info['reason']}{reset_suffix}")


def _shared_quota_reason(team: dict[str, Any], parent: str, state: str, reason: Any) -> str:
    parent_name = team["members"][parent].get("name") or parent
    suffix = f"：{reason}" if reason else ""
    return f"共享额度源 {parent_name}（{parent}）{state}{suffix}"


def _active_quota_maps(*, path: Path | None = None, now: datetime | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    snapshot = list_cooldowns(path=path, now=now, prune=False)
    active_cd = snapshot.get("active")
    active_low = snapshot.get("low_quota")
    return (
        active_cd if isinstance(active_cd, dict) else {},
        active_low if isinstance(active_low, dict) else {},
    )


def effective_low_quota(team: dict[str, Any] | None = None, *, path: Path | None = None,
                        now: datetime | None = None,
                        dynamic_low: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    resolved_team = load_team() if team is None else team
    if dynamic_low is None:
        _, dynamic_low = _active_quota_maps(path=path, now=now)
    merged: dict[str, dict[str, Any]] = {}
    for ident, cfg in resolved_team["members"].items():
        if not isinstance(cfg, dict):
            continue
        static_low = cfg.get("quota_status") == "low"
        dyn = dynamic_low.get(ident) if isinstance(dynamic_low, dict) else None
        if isinstance(dyn, dict):
            reason = str(dyn.get("reason") or cfg.get("quota_note") or "").strip()
            merged[ident] = {
                "reason": reason,
                "reset_at": dyn.get("reset_at"),
                "recorded_at": dyn.get("recorded_at"),
                "source": "dynamic",
            }
        elif static_low:
            merged[ident] = {
                "reason": str(cfg.get("quota_note") or "").strip(),
                "reset_at": None,
                "recorded_at": None,
                "source": "config",
            }
    # Inherit only the configured parent's own quota state, independent of member order.
    own_low = merged.copy()
    for ident, cfg in resolved_team["members"].items():
        if not isinstance(cfg, dict) or ident in own_low:
            continue
        parent = resolve_quota_source(ident, resolved_team)
        if parent not in own_low:
            continue
        parent_info = own_low[parent]
        merged[ident] = {
            "source": "shared",
            "quota_source": parent,
            "reset_at": parent_info.get("reset_at"),
            "recorded_at": parent_info.get("recorded_at"),
            "reason": _shared_quota_reason(resolved_team, parent, "额度偏紧", parent_info.get("reason")),
        }
    return merged


def _zone_for_name(name: str):
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        if name in ("Asia/Shanghai", "PRC", "UTC+8", "GMT+8"):
            return timezone(timedelta(hours=8))
        return timezone.utc


def active_avoid_window(member_cfg: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any] | None:
    """Return active avoid-window metadata if `now` falls inside member's configured peak/avoid window."""
    aw = member_cfg.get("avoid_windows")
    if not isinstance(aw, dict):
        return None
    tz_name = str(aw.get("timezone") or "Asia/Shanghai").strip()
    weekdays = aw.get("weekdays")
    ranges = aw.get("ranges")
    if not isinstance(weekdays, list) or not isinstance(ranges, list):
        return None
    local_now = _now(now).astimezone(_zone_for_name(tz_name))
    if local_now.isoweekday() not in weekdays:
        return None
    minutes_now = local_now.hour * 60 + local_now.minute
    for raw in ranges:
        if not isinstance(raw, str) or "-" not in raw:
            continue
        start_s, end_s = raw.split("-", 1)
        try:
            s_h, s_m = (int(x) for x in start_s.split(":", 1))
            e_h, e_m = (int(x) for x in end_s.split(":", 1))
        except ValueError:
            continue
        if (s_h * 60 + s_m) <= minutes_now < (e_h * 60 + e_m):
            return {
                "active": True,
                "window": raw,
                "ends_at": end_s,
                "timezone": tz_name,
                "note": str(aw.get("note") or f"高峰时段 {raw}（{tz_name}）尽量不用").strip(),
            }
    return None


def member_availability(team: dict[str, Any] | None = None, *, path: Path | None = None,
                        now: datetime | None = None,
                        active_pm=_KEEP,
                        cooldowns: dict[str, Any] | None = None,
                        dynamic_low: dict[str, Any] | None = None,
                        dynamic_paused: dict[str, Any] | None = None,
                        quota_cache_path: Path | None = None,
                        official_quotas: Mapping[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Unified read-only availability snapshot for every configured member."""
    resolved_team = load_team() if team is None else team
    current = _now(now)
    need_paused_from_snap = dynamic_paused is None and not _is_test_runner_unisolated(path)
    if cooldowns is None or dynamic_low is None or need_paused_from_snap:
        snapshot = list_cooldowns(path=path, now=current, prune=False)
        if cooldowns is None:
            raw_cd = snapshot.get("active")
            cooldowns = raw_cd if isinstance(raw_cd, dict) else {}
        if dynamic_low is None:
            raw_low = snapshot.get("low_quota")
            dynamic_low = raw_low if isinstance(raw_low, dict) else {}
        if dynamic_paused is None:
            raw_paused = snapshot.get("paused_members")
            dynamic_paused = raw_paused if isinstance(raw_paused, dict) else {}
    paused_map = effective_paused_members(
        resolved_team, path=path, dynamic_paused=dynamic_paused, active_pm=active_pm,
    )
    low_map = effective_low_quota(resolved_team, dynamic_low=dynamic_low)
    exhausted_map, soft_limit_map = _official_quota_states(
        resolved_team,
        path=path,
        now=current,
        quota_cache_path=quota_cache_path,
        official_quotas=official_quotas,
    )
    result: dict[str, dict[str, Any]] = {}
    for ident, cfg in resolved_team["members"].items():
        if not isinstance(cfg, dict):
            continue
        avoid_now = active_avoid_window(cfg, now=current)
        aw_cfg = cfg.get("avoid_windows") if isinstance(cfg.get("avoid_windows"), dict) else None
        base_entry = {
            "id": ident,
            "name": cfg.get("name") or ident,
            "family": cfg.get("family"),
            "avoid_recommended": bool(avoid_now),
            "avoid_window": avoid_now,
            "avoid_windows_schedule": aw_cfg,
        }
        parent = resolve_quota_source(ident, resolved_team)
        if parent is not None:
            base_entry["quota_source"] = parent
        parent_cd = cooldowns.get(parent) if parent is not None else None
        if ident in paused_map:
            p_info = paused_map[ident]
            result[ident] = {
                **base_entry,
                "state": "paused",
                "available": False,
                "available_at": None,
                "reason": p_info["reason"] or None,
                "source": p_info["source"],
            }
        elif isinstance(cooldowns.get(ident), dict):
            cd = cooldowns[ident]
            result[ident] = {
                **base_entry,
                "state": "cooldown",
                "available": False,
                "available_at": cd.get("reset_at"),
                "reason": cd.get("reason") or None,
                "source": "dynamic",
            }
        elif isinstance(parent_cd, dict):
            result[ident] = {
                **base_entry,
                "state": "cooldown",
                "available": False,
                "available_at": parent_cd.get("reset_at"),
                "reason": _shared_quota_reason(resolved_team, parent, "额度冷却中", parent_cd.get("reason")),
                "source": "shared_cooldown",
            }
        elif ident in exhausted_map:
            ex = exhausted_map[ident]
            result[ident] = {
                **base_entry,
                "state": "exhausted",
                "available": False,
                "available_at": ex.get("reset_at"),
                "reason": ex.get("reason"),
                "source": ex.get("source"),
            }
        elif ident in low_map or ident in soft_limit_map:
            low = low_map[ident] if ident in low_map else soft_limit_map[ident]
            reason = low.get("reason") or None
            if avoid_now:
                note = avoid_now["note"]
                reason = f"【高峰时段尽量不用 {avoid_now['window']}】{reason}" if reason and note not in reason else (reason or note)
            result[ident] = {
                **base_entry,
                "state": "low_quota",
                "available": True,
                "available_at": low.get("reset_at"),
                "reason": reason,
                "source": low.get("source"),
            }
        elif avoid_now:
            result[ident] = {
                **base_entry,
                "state": "low_quota",
                "available": True,
                "available_at": avoid_now.get("ends_at"),
                "reason": avoid_now["note"],
                "source": "avoid_window",
            }
        else:
            result[ident] = {
                **base_entry,
                "state": "available",
                "available": True,
                "available_at": None,
                "reason": None,
                "source": None,
            }
    return result


def live_routing(
    team: dict[str, Any] | None = None,
    *,
    availability: dict[str, dict[str, Any]] | None = None,
    path: Path | None = None,
    now: datetime | None = None,
) -> dict[str, dict[str, list[str]]]:
    """Compute real-time channel routing buckets per task_kind from live member availability."""
    resolved_team = load_team() if team is None else team
    avail = (
        member_availability(resolved_team, path=path, now=now)
        if availability is None
        else availability
    )
    routing = resolved_team.get("channel_routing")
    if not isinstance(routing, dict):
        return {}
    result: dict[str, dict[str, list[str]]] = {}
    for kind, channels in routing.items():
        if not isinstance(channels, list):
            continue
        full_quota: list[str] = []
        low_quota: list[str] = []
        unavailable: list[str] = []
        for channel in channels:
            if not isinstance(channel, str) or not channel.strip():
                continue
            try:
                canonical = resolve_member_id(channel, resolved_team)
            except ValueError:
                full_quota.append(channel)
                continue
            state = (avail.get(canonical) or {}).get("state", "available")
            if state == "available":
                full_quota.append(channel)
            elif state == "low_quota":
                low_quota.append(channel)
            else:
                unavailable.append(channel)
        result[kind] = {
            "available": full_quota,
            "low_quota": low_quota,
            "unavailable": unavailable,
        }
    return result


def live_review_candidates(
    team: dict[str, Any] | None = None,
    *,
    availability: dict[str, dict[str, Any]] | None = None,
    path: Path | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return currently dispatchable review_candidates (excluding paused/cooldown) in priority order."""
    resolved_team = load_team() if team is None else team
    avail = (
        member_availability(resolved_team, path=path, now=now)
        if availability is None
        else availability
    )
    candidates = resolved_team.get("review_candidates")
    if not isinstance(candidates, list):
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in candidates:
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            canonical = resolve_member_id(raw, resolved_team)
        except ValueError:
            continue
        if canonical in seen:
            continue
        cap = resolved_team["members"][canonical].get("capabilities")
        if cap is not None and (not cap.get("can_review") or cap.get("max_tier") not in ("S", "A")):
            continue
        seen.add(canonical)
        entry = avail.get(canonical)
        if not isinstance(entry, dict) or not entry.get("available"):
            continue
        result.append(
            {
                "id": canonical,
                "name": entry.get("name") or canonical,
                "family": entry.get("family"),
                "state": entry.get("state"),
                "avoid_recommended": bool(entry.get("avoid_recommended")),
            }
        )
    result.sort(key=lambda item: (1 if item.get("avoid_recommended") else 0))
    return result


def fallback_candidates(
    failed_member: str,
    *,
    task_kind: str | None = None,
    exclude_families: Sequence[str] = (),
    exclude_members: Sequence[str] = (),
    team: dict[str, Any] | None = None,
    availability: dict[str, dict[str, Any]] | None = None,
    path: Path | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return next-in-line dispatchable fallback channels for a failed/cooling member."""
    resolved_team = load_team() if team is None else team
    avail = (
        member_availability(resolved_team, path=path, now=now)
        if availability is None
        else availability
    )
    excluded_ids: set[str] = set()
    for raw in (failed_member, *exclude_members):
        if isinstance(raw, str) and raw.strip():
            try:
                excluded_ids.add(resolve_member_id(raw, resolved_team))
            except ValueError:
                pass
    excluded_fams = {
        fam.strip() for fam in exclude_families if isinstance(fam, str) and fam.strip()
    }
    routing = resolved_team.get("channel_routing")
    channels: list[str] = []
    if isinstance(task_kind, str) and isinstance(routing, dict) and isinstance(routing.get(task_kind), list):
        channels = [c for c in routing[task_kind] if isinstance(c, str) and c.strip()]
    else:
        review_list = resolved_team.get("review_candidates")
        if isinstance(review_list, list):
            channels = [c for c in review_list if isinstance(c, str) and c.strip()]

    full_quota: list[dict[str, Any]] = []
    low_quota: list[dict[str, Any]] = []
    seen_members: set[str] = set()
    for channel in channels:
        try:
            canonical = resolve_member_id(channel, resolved_team)
        except ValueError:
            continue
        if canonical in excluded_ids or canonical in seen_members:
            continue
        seen_members.add(canonical)
        entry = avail.get(canonical)
        if not isinstance(entry, dict) or not entry.get("available"):
            continue
        family = entry.get("family")
        if isinstance(family, str) and family in excluded_fams:
            continue
        item = {
            "channel": channel,
            "member": canonical,
            "name": entry.get("name") or canonical,
            "family": family,
            "state": entry.get("state"),
            "avoid_recommended": bool(entry.get("avoid_recommended")),
        }
        if entry.get("state") == "available" and not entry.get("avoid_recommended"):
            full_quota.append(item)
        else:
            low_quota.append(item)
    low_quota.sort(key=lambda item: (1 if item.get("avoid_recommended") else 0))
    return [*full_quota, *low_quota]


def format_fallback_hint(
    failed_member: str,
    *,
    task_kind: str | None = None,
    exclude_families: Sequence[str] = (),
    exclude_members: Sequence[str] = (),
    team: dict[str, Any] | None = None,
    availability: dict[str, dict[str, Any]] | None = None,
    path: Path | None = None,
    now: datetime | None = None,
) -> str:
    """Format a concise one-line machine fallback suggestion when a member is rate-limited or cooling."""
    try:
        candidates = fallback_candidates(
            failed_member,
            task_kind=task_kind,
            exclude_families=exclude_families,
            exclude_members=exclude_members,
            team=team,
            availability=availability,
            path=path,
            now=now,
        )
    except Exception:
        return ""
    if not candidates:
        return ""
    full = [
        f"{item['channel']}({item['name']}/{item['family']})"
        for item in candidates
        if item.get("state") == "available"
    ]
    low = [
        f"{item['channel']}({item['name']}/{item['family']})"
        for item in candidates
        if item.get("state") == "low_quota"
    ]
    scope = task_kind.strip() if isinstance(task_kind, str) and task_kind.strip() else "同任务"
    if full and low:
        return (
            f"\n[fallback-candidates] {scope} 满血跨家族补位: {', '.join(full)}"
            f" | 低额度备选: {', '.join(low)}"
        )
    if full:
        return f"\n[fallback-candidates] {scope} 满血跨家族补位: {', '.join(full)}"
    return f"\n[fallback-candidates] {scope} 暂无满血候选 | 低额度备选: {', '.join(low)}"


DEFAULT_AUTO_COOLDOWN_MINUTES = 60
_MIN_AUTO_COOLDOWN_MINUTES = 5
_MAX_AUTO_COOLDOWN_DAYS = 7

_QUOTA_EXHAUSTED_PATTERN = re.compile(
    r"\b(?:quota(?:[_\s-]+exhausted|\s+(?:is|has\s+been)\s+exhausted)|out\s+of\s+quota)\b",
    re.IGNORECASE,
)
_NEGATED_QUOTA_PREFIX_RE = re.compile(
    r"(?:^|[\s(\[{,:;])(?:not|no|never|without|cannot|can['’]t|won['’]t|don['’]t|doesn['’]t|didn['’]t|isn['’]t|aren['’]t|wasn['’]t|hasn['’]t|haven['’]t|non[-_])"
    r"(?:\s+(?:a|an|the|this|that|your|our|my|any|account|google|gemini|openai|grok|api|daily|monthly|weekly|usage|model|http(?:/\d(?:\.\d)?)?|status(?:_?code)?|error(?:_?code)?|429:?))*\s*$",
    re.IGNORECASE,
)
_NEGATED_ZH_PREFIX_RE = re.compile(
    r"(?:未曾|并未|尚未|不曾|不再|并非|不是|没有|不存在|暂无|并无|无需|不会|未|没)"
    r"(?:出现|发生|遇到|命中|达到|产生)?\s*$"
)
_QUOTA_EXHAUSTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:http(?:/\d(?:\.\d)?)?\s*(?:status(?:\s*code)?\s*:?\s*)?|(?:http_?)?status(?:_?code)?[\"']?\s*[:=]\s*|\berror(?:_?code)?[\"']?\s*[:=\s]\s*|\bcode[\"']?\s*[:=]\s*)429\b"
        r"[^.\n]{0,80}(?:too\s+many|rate[_\s-]?limit|usage\s+limit|quota|credit|exhausted|exceeded|额度|限流|超限)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:\b(?:http(?:/\d(?:\.\d)?)?\s*429|429\s*(?:[:\-—]\s*)?(?:too\s+many\s+requests|rate[_\s-]?limit(?:ed|\s+exceeded)?|resource[_\s-]?exhausted|quota[_\s-]?(?:exceeded|exhausted)))\b"
        r"|\b429\s*(?:[:\-—]\s*)?(?:额度已用尽|额度不足|触发限流|限流))",
        re.IGNORECASE,
    ),
    re.compile(r"you(?:'|’)ve\s+hit\s+your\s+usage\s+limit", re.IGNORECASE),
    re.compile(
        r"\b(?:"
        r"(?:hit|reached|exceeded)\s+(?:your\s+|the\s+)?usage\s+limit"
        r"|usage[_\s-]+limit(?:\s+(?:is|has\s+been))?[_\s-]+(?:reached|exceeded|exhausted)"
        r"|rate[_\s-]?limit[_\s-]?exceeded"
        r"|quota[_\s-]?exceeded"
        r"|insufficient[_\s-]?quota"
        r"|resource[_\s-]?exhausted"
        r"|too\s+many\s+requests"
        r")\b",
        re.IGNORECASE,
    ),
    _QUOTA_EXHAUSTED_PATTERN,
    re.compile(r"\b(?:insufficient\s+balance|balance\s+is\s+insufficient|out\s+of\s+credits|credits?\s+exhausted|credit\s+limit\s+exceeded)\b", re.IGNORECASE),
    re.compile(r"(?:429\s*额度已用尽|额度已用尽|额度不足|余额不足|超出配额|配额已用尽|触发限流|请求频率超限|调用额度已耗尽)"),
)
_ISO_RESET_RE = re.compile(
    r"\b(20\d{2}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)\b"
)
_REL_EN_RE = re.compile(
    r"(?:try\s+again|retry|reset(?:s)?|available)\s+(?:in|after)\s+"
    r"(?:(\d+)\s*(?:days?|d)\s*)?"
    r"(?:(\d+)\s*(?:hours?|hrs?|h)\s*)?"
    r"(?:(\d+)\s*(?:minutes?|mins?|m)\s*)?"
    r"(?:(\d+)\s*(?:seconds?|secs?|s))?",
    re.IGNORECASE,
)
_REL_ZH_RE = re.compile(
    r"(?:(\d+)\s*小时)?\s*(?:(\d+)\s*分钟)?\s*(?:后|之后)(?:重试|恢复|重置)"
)
_CLOCK_RESET_RE = re.compile(
    r"(?:reset(?:s)?\s+at|try\s+again\s+at|恢复时间|重置时间|预计\s*)[^\d]{0,12}(\d{1,2}:\d{2})(?:\s*(am|pm))?",
    re.IGNORECASE,
)


def _is_test_runner_unisolated(path: Path | None) -> bool:
    if _path(path).resolve() != _DEFAULT_COOLDOWN_FILE.resolve():
        return False
    if _TEST_SUITE_ACTIVE or "pytest" in sys.modules:
        return True
    main_mod = sys.modules.get("__main__")
    if getattr(main_mod, "__package__", None) == "unittest":
        return True
    main_file = getattr(main_mod, "__file__", None)
    if isinstance(main_file, str) and Path(main_file).name.startswith("test_"):
        return True
    return False


def detect_quota_exhaustion(text: str | None) -> str | None:
    """Return a concise matched snippet when text indicates provider 429 / quota exhaustion."""
    if not isinstance(text, str) or not text.strip():
        return None
    if "处于额度冷却期" in text or "已自动登记" in text:
        return None
    for pattern in _QUOTA_EXHAUSTION_PATTERNS:
        for match in pattern.finditer(text):
            prefix = text[max(0, match.start() - 64):match.start()]
            if _NEGATED_QUOTA_PREFIX_RE.search(prefix) or _NEGATED_ZH_PREFIX_RE.search(prefix):
                continue
            snippet = " ".join(match.group(0).split())
            return snippet[:120]
    return None


_TRANSIENT_RATE_LIMIT_RE = re.compile(
    r"(?:http(?:/\d(?:\.\d)?)?\s*429|too[_\s-]+many[_\s-]+requests|rate[_\s-]?limit(?:ed|[_\s-]?exceeded)?|触发限流|请求频率超限)",
    re.IGNORECASE,
)
_HARD_QUOTA_EXHAUSTION_RE = re.compile(
    r"(?:quota[_\s-]?(?:exhausted|exceeded)|insufficient[_\s-]?quota|resource[_\s-]?exhausted|"
    r"usage[_\s-]+limit|credits?[_\s-]?exhausted|insufficient[_\s-]+balance|"
    r"额度已用尽|额度不足|余额不足|配额已用尽|超出配额|调用额度已耗尽)",
    re.IGNORECASE,
)


def extract_reset_at(
    text: str | None,
    *,
    now: datetime | None = None,
    member: str | None = None,
    default_minutes: int = DEFAULT_AUTO_COOLDOWN_MINUTES,
    matched_reason: str | None = None,
) -> datetime:
    """Infer a future reset timestamp from error text, official quota cache, or safe default."""
    current = _now(now)
    min_dt = current + timedelta(minutes=_MIN_AUTO_COOLDOWN_MINUTES)
    max_dt = current + timedelta(days=_MAX_AUTO_COOLDOWN_DAYS)
    raw = text or ""

    # 1. Explicit ISO-8601 future timestamp in provider error
    for match in _ISO_RESET_RE.finditer(raw):
        try:
            parsed = datetime.fromisoformat(match.group(1).replace(" ", "T").replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=current.tzinfo)
            if parsed > current:
                return max(min_dt, min(parsed, max_dt))
        except ValueError:
            continue

    # 2. Explicit relative duration ("try again in 2 hours 15 minutes", "30 分钟后重试")
    rel = _REL_EN_RE.search(raw)
    if rel and any(rel.groups()):
        days, hrs, mins, secs = (int(g or 0) for g in rel.groups())
        delta = timedelta(days=days, hours=hrs, minutes=mins, seconds=secs)
        if delta.total_seconds() > 0:
            return max(min_dt, min(current + delta, max_dt))

    rel_zh = _REL_ZH_RE.search(raw)
    if rel_zh and any(rel_zh.groups()):
        hrs, mins = (int(g or 0) for g in rel_zh.groups())
        delta = timedelta(hours=hrs, minutes=mins)
        if delta.total_seconds() > 0:
            return max(min_dt, min(current + delta, max_dt))

    # 3. Explicit clock time near reset wording ("resets at 17:05", "5:05 PM")
    clock = _CLOCK_RESET_RE.search(raw)
    if clock:
        hhmm, ampm = clock.group(1), (clock.group(2) or "").lower()
        try:
            hh, mm = (int(part) for part in hhmm.split(":"))
            if ampm == "pm" and 1 <= hh < 12:
                hh += 12
            elif ampm == "am" and hh == 12:
                hh = 0
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                candidate = current.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if candidate <= current:
                    candidate += timedelta(days=1)
                return max(min_dt, min(candidate, max_dt))
        except ValueError:
            pass

    # 4. Official provider quota cache reset_at if available and in the future
    if member:
        try:
            from . import provider_quota
            cached = provider_quota.get_cached_quotas().get(member)
            if isinstance(cached, dict):
                ratio = cached.get("remaining_ratio")
                if ratio is None:
                    windows = cached.get("windows") if isinstance(cached.get("windows"), list) else []
                    ratios = [
                        float(w["remaining_ratio"])
                        for w in windows
                        if isinstance(w, dict) and isinstance(w.get("remaining_ratio"), (int, float))
                    ]
                    ratio = min(ratios) if ratios else None
                exhausted = provider_quota.is_entry_exhausted(cached, now=current)
                reason_text = matched_reason if matched_reason is not None else raw
                has_hard_exhaustion = bool(
                    _HARD_QUOTA_EXHAUSTION_RE.search(raw)
                    or _HARD_QUOTA_EXHAUSTION_RE.search(reason_text or "")
                )
                if (
                    not exhausted
                    and not has_hard_exhaustion
                    and isinstance(ratio, (int, float))
                    and ratio > 0.05
                    and _TRANSIENT_RATE_LIMIT_RE.search(reason_text or "")
                ):
                    minutes = max(_MIN_AUTO_COOLDOWN_MINUTES, int(default_minutes))
                    return current + timedelta(minutes=minutes)
                raw_official = cached.get("reset_at")
                if isinstance(raw_official, str) and raw_official.strip():
                    parsed = datetime.fromisoformat(raw_official.replace("Z", "+00:00"))
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=current.tzinfo)
                    if parsed > current:
                        return max(min_dt, min(parsed, max_dt))
        except Exception:
            pass

    # 5. Safe fallback window (default 60 minutes)
    minutes = max(_MIN_AUTO_COOLDOWN_MINUTES, int(default_minutes))
    return current + timedelta(minutes=minutes)


def auto_record_cooldown(
    member: str,
    error_text: str | None,
    *,
    path: Path | None = None,
    now: datetime | None = None,
    team: dict[str, Any] | None = None,
    default_minutes: int = DEFAULT_AUTO_COOLDOWN_MINUTES,
) -> dict[str, Any] | None:
    """Detect provider 429/usage-limit exhaustion and persist a cross-session cooldown."""
    matched = detect_quota_exhaustion(error_text)
    if matched is None:
        return None
    if _is_test_runner_unisolated(path):
        return None
    current = _now(now)
    canonical = _canonical(member, team)
    reset_dt = extract_reset_at(
        error_text, now=current, member=canonical, default_minutes=default_minutes, matched_reason=matched,
    )
    reason = f"自动检测限流/额度耗尽: {matched}"
    return set_cooldown(
        canonical,
        reset_dt,
        reason,
        path=path,
        now=current,
        team=team,
    )


def health_circuits(members, *, now=None, window_sec=900, limit=5):
    from . import budget

    current = _now(now).timestamp()
    attempts = {member: [] for member in members}
    for index, row in enumerate(budget.ledger_snapshot(read_only=True).get("attempts", ())):
        member = row.get("member")
        if member not in attempts or row.get("cached") or row.get("outcome") in (None, "running"):
            continue
        ts = budget._parse_event_ts(row.get("finish_ts") or row.get("ts"))
        if ts is not None and 0 <= current - ts <= window_sec:
            attempts[member].append((ts, row.get("finish_seq") or index, index, row))
    result = {}
    for member, events in attempts.items():
        failures = []
        for _, _, _, row in sorted(events, reverse=True)[:limit]:
            if row.get("outcome") not in ("error", "timeout"):
                break
            failures.append(row.get("error") or row["outcome"])
        result[member] = dict(state="open" if len(failures) >= 3 else "closed",
                              consecutive_failures=len(failures), window_sec=window_sec,
                              last_error=failures[0] if failures else None)
    return result


def health_circuit(member, **kwargs):
    return health_circuits([member], **kwargs)[member]
