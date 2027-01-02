"""Config-driven CLI and DeepSeek dispatcher with integrated gate enforcement.

Scope: keep existing behavior stable and fix bugs. Leave heavyweight scheduling
features to native platforms; prioritize verification CLI and repository guardrails.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Callable, Sequence

from .config import DEEPSEEK_PATCH_DIR, ROOT, STATE_DIR, expand_path, load_team, resolve_active_pm, resolve_member_id
from .gate import _check_role, check_dispatch, check_role, evidence, get_kinds, nonempty
from .taxonomy import (
    EFFORT_ORDER,
    TaskKind,
    effort_rank,
    resolve_effort_with_clamp,
    validate_model_capability,
    validate_prompt_budget,
)
from . import annotation_guard, browser_policy, budget, monitor, quota, routing_engine, sessions, terminal as terminal_io
terminal = terminal_io
from .adapters import (
    base as adapter_base,
    agy as agy_adapter,
    claude as claude_adapter,
    codex as codex_adapter,
    deepseek as deepseek_adapter,
    pi as pi_adapter,
    quick as quick_adapter,
    get_adapter,
)

PiRpcSession = pi_adapter.PiRpcSession
_PI_RPC_SESSION_CLASS = PiRpcSession

logger = logging.getLogger("cowork.dispatch")

_REAL_SUBPROCESS_RUN = subprocess.run

DEFAULT_CWD = str(ROOT)
DEFAULT_MAX_RETURN_CHARS = 1500
DEFAULT_CONTEXT_MAX_CHARS = 28000
WRITE_MEMBERS = frozenset({"claude", "claude_adb", "codex_rw", "deepseek_rw", "agy_rw", "grok_rw", "doubao_rw", "codebuddy_rw"})
READ_ONLY_MEMBERS = frozenset({"codex_ro", "deepseek", "deepseek_ro", "agy_ro", "grok_ro", "doubao_ro", "codebuddy_ro", "codebuddy"})
READ_ONLY_KINDS = frozenset({TaskKind.DOC_REVIEW.value, TaskKind.SECOND_OPINION.value})
DEEPSEEK_CHANNELS = frozenset({"deepseek_ro", "deepseek_rw"})
_DEEPSEEK_CHANNEL_MODES = {"deepseek_ro": "read-only", "deepseek_rw": "workspace-write"}
_DEEPSEEK_WRITE_TASK_KINDS_FALLBACK = frozenset({TaskKind.CODE.value, TaskKind.SCRIPT.value})
_PI_UNSUPPORTED_NATIVE_TOOL_ERRORS = pi_adapter.PI_UNSUPPORTED_NATIVE_TOOL_ERRORS
_PI_RECOVERABLE_ERRORS = pi_adapter.PI_RECOVERABLE_ERRORS
_PI_CONTINUE_PROMPT = pi_adapter.PI_CONTINUE_PROMPT
_PI_NATIVE_TOOL_CONTINUE_PROMPT = pi_adapter.PI_NATIVE_TOOL_CONTINUE_PROMPT
_ANNOTATION_CONSTRAINT_MARKER = "【交付禁令】禁止新增解释性注解"
_ANNOTATION_CONSTRAINT = (
    "\n\n" + _ANNOTATION_CONSTRAINT_MARKER +
    "。保留类型、装饰器和必要指令。成稿不夹带旁注或修改说明，证据另存。"
    "可判定规则用代码硬拦，检查失败不得放行。"
    "be empirical 用一手证据检验假设。"
    "prove empirically 在授权内实跑用户路径，给出预期、实见和证据。"
    "编译不能代替验收。修复要有反例，未验证须明示。复核发现违规即打回。"
    "发 npm 时同步 GitHub Release，标 v 版本号，中英双语，最新正式版标 Latest。"
    + browser_policy.RULE
)


def _validate_context_files(context_files: Sequence[str] | None) -> list[str]:
    if context_files is None:
        return []
    if isinstance(context_files, (str, bytes)) or not isinstance(context_files, Sequence):
        raise ValueError("context_files 必须是字符串序列")
    cleaned: list[str] = []
    for item in context_files:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("context_files 每项必须是非空字符串")
        cleaned.append(item.strip())
    return cleaned


_RO_SESSION_ROTATE_INPUT_TOKENS = 600_000
_RW_SESSION_ROTATE_CONTEXT_TOKENS = 180_000
_RW_SESSION_ROTATE_INPUT_TOKENS = 2_500_000
_PI_SESSION_ROTATE_CONTEXT_TOKENS = 250_000


def _append_review_diff_stat(
    prompt: str,
    *,
    role: str | None,
    context_files: Sequence[str] | None,
    include_diff: bool,
    skip_standard_prompt: bool,
    cwd: str,
    task_id: str | None = None,
) -> str:
    if (
        not task_id
        or role != "reviewer"
        or context_files
        or include_diff
        or skip_standard_prompt
        or "git diff --stat" in prompt
    ):
        return prompt
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    try:
        res = _REAL_SUBPROCESS_RUN(
            ["git", "-C", cwd, "diff", "--stat"],
            capture_output=True,
            text=True,
            timeout=3,
            env=env,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return prompt
    if res.returncode != 0:
        return prompt
    raw = (res.stdout or "").strip()
    if not raw:
        return prompt
    lines = raw.splitlines()
    if len(lines) > 40:
        raw = "\n".join(lines[:40]) + "\n..."
    if len(raw) > 2000:
        raw = raw[:2000].rstrip() + "\n..."
    return f"{prompt}\n\n## git diff --stat\n```\n{raw}\n```"


def _build_packed_prompt(
    prompt: str,
    *,
    context_files: Sequence[str] | None = None,
    include_diff: bool = False,
    cwd: str = DEFAULT_CWD,
    max_chars: int = DEFAULT_CONTEXT_MAX_CHARS,
) -> str:
    files = _validate_context_files(context_files)
    if not files and not include_diff:
        return prompt
    from .cli import pack_context
    packed = pack_context(
        goal=prompt,
        files=files,
        include_diff=bool(include_diff),
        max_chars=max_chars,
        root=Path(cwd),
    )
    return packed["content"]


def _resolve_max_return_chars(override: int | None, team: dict[str, Any] | None) -> int:
    if override is not None:
        if type(override) is not int or override < 0:
            raise ValueError("max_return_chars 必须是非负整数")
        return override
    limits = (team or {}).get("dispatch_limits")
    if isinstance(limits, dict) and limits.get("max_return_chars") is not None:
        val = limits["max_return_chars"]
        if type(val) is int and val >= 0:
            return val
    return DEFAULT_MAX_RETURN_CHARS


def _spill_long_output(
    text: str,
    *,
    label: str,
    max_chars: int,
    log_dir: Path | None = None,
) -> str:
    """Persist oversized CLI output to disk and return a compact summary to protect caller context."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    safe_label = re.sub(r"[^a-zA-Z0-9_-]+", "_", label).strip("_") or "cli"
    base_dir = Path(log_dir) if log_dir is not None else (STATE_DIR / "logs")
    if base_dir.is_symlink():
        raise ValueError(f"日志目录不能是软链: {base_dir}")
    base_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    log_path = base_dir / f"dispatch-{safe_label}-{stamp}-{os.getpid()}-{uuid.uuid4().hex[:6]}.log"
    if log_path.is_symlink():
        raise ValueError(f"日志路径不能是软链: {log_path}")
    log_path.write_text(text, encoding="utf-8")
    notice = (
        f"\n...\n[已截断：原始输出共 {len(text)} 字符，完整日志已落盘：{log_path}；按需定向 read_file 查看]"
    )
    if max_chars <= len(notice):
        short_notice = f"[已截断:{len(text)}字,日志:{log_path}]"
        return short_notice[:max_chars]
    head_budget = max_chars - len(notice)
    head = text[:head_budget].rstrip()
    return head + notice


def apply_standard_prompt(
    member: str,
    prompt: str,
    *,
    task_kind: str | None = None,
    read_only: bool | None = None,
    skip_standard_prompt: bool = False,
    no_tools: bool | None = None,
    team: dict[str, Any] | None = None,
) -> str:
    """Prepend or normalize the Code-First complex-task prompt from team.json."""
    if not isinstance(prompt, str) or not prompt.strip():
        return prompt
    if skip_standard_prompt:
        logger.info("standard_prompt member=%s task_kind=%s skipped=true", member, task_kind)
        return prompt
    data = load_team() if team is None else team
    cfg = ((data.get("dispatch_prompts") or {}).get("complex_task_prefix") or {})
    exempt = set()
    if isinstance(cfg, dict):
        exempt = {str(x).strip() for x in (cfg.get("exempt_prompts") or ()) if isinstance(x, str)}
    if prompt.strip() in exempt:
        return prompt
    try:
        canonical = resolve_member_id(member, data)
    except ValueError:
        canonical = None
    extra_prefix = None
    extra_prefixes = (data.get("dispatch_prompts") or {}).get("member_prefixes")
    if isinstance(extra_prefixes, dict):
        candidate = extra_prefixes.get(member)
        if not isinstance(candidate, str) and canonical:
            candidate = extra_prefixes.get(canonical)
        if isinstance(candidate, str):
            candidate = candidate.strip()
            if candidate and not candidate.lstrip().startswith("-"):
                extra_prefix = candidate
    norm_kind = task_kind.strip().lower() if isinstance(task_kind, str) else ""
    skip_member_prefix = (norm_kind == "novel_writing") if no_tools is None else bool(no_tools)
    if canonical == "gemini_pi" and skip_member_prefix:
        extra_prefix = None
    desired_prefix = None
    mode = None
    rw_prefix = None
    ro_prefix = None
    if isinstance(cfg, dict) and cfg.get("enabled") is True and canonical is not None:
        allowed_members = cfg.get("members") or ()
        if isinstance(allowed_members, list) and canonical in allowed_members:
            allowed_kinds_raw = cfg.get("task_kinds") or ()
            if isinstance(allowed_kinds_raw, list):
                allowed_kinds = {str(k).strip().lower() for k in allowed_kinds_raw}
                if norm_kind in allowed_kinds:
                    rw_prefix = cfg.get("read_write_prefix")
                    ro_prefix = cfg.get("read_only_prefix")
                    if (not isinstance(rw_prefix, str) or not rw_prefix.strip() or rw_prefix.lstrip().startswith("-")
                            or not isinstance(ro_prefix, str) or not ro_prefix.strip() or ro_prefix.lstrip().startswith("-")):
                        raise ValueError("dispatch_prompts.complex_task_prefix 配置非法：前缀缺失或以 '-' 开头")
                    effective_ro = (
                        read_only
                        if read_only is not None
                        else (member in READ_ONLY_MEMBERS or norm_kind in READ_ONLY_KINDS)
                    )
                    desired_prefix = ro_prefix if effective_ro else rw_prefix
                    mode = "read_only" if effective_ro else "read_write"
    if desired_prefix is None:
        if extra_prefix and not prompt.lstrip().startswith(extra_prefix):
            return extra_prefix + "\n\n" + prompt
        return prompt
    body = prompt
    saw_standard = False
    prefixes = tuple(p for p in (extra_prefix, rw_prefix, ro_prefix) if isinstance(p, str) and p)
    changed = True
    while changed:
        changed = False
        for prefix in prefixes:
            if body.startswith(prefix):
                body = body[len(prefix):]
                if body.startswith("\n\n"):
                    body = body[2:]
                if prefix in (rw_prefix, ro_prefix):
                    saw_standard = True
                changed = True
                break
    marker = cfg.get("dedup_marker")
    if isinstance(marker, str) and marker and marker in body and not saw_standard:
        logger.warning("standard_prompt member=%s task_kind=%s mode=%s action=marker_present_skipped", member, norm_kind, mode)
        if extra_prefix and not body.lstrip().startswith(extra_prefix):
            return extra_prefix + "\n\n" + body
        return body
    logger.info("standard_prompt member=%s task_kind=%s mode=%s action=injected", member, norm_kind, mode)
    if extra_prefix and not body.lstrip().startswith(extra_prefix):
        return desired_prefix + extra_prefix + ("\n\n" + body if body else "")
    return desired_prefix + body


def _append_annotation_constraint(prompt, *, task_kind=None, team=None):
    if not isinstance(prompt, str) or not prompt.strip():
        return prompt
    norm_kind = task_kind.strip().lower() if isinstance(task_kind, str) else ""
    if norm_kind == "deterministic":
        return prompt
    data = load_team() if team is None else team
    cfg = ((data.get("dispatch_prompts") or {}).get("complex_task_prefix") or {})
    exempt_raw = cfg.get("exempt_prompts") if isinstance(cfg, dict) else None
    exempt = set()
    if isinstance(exempt_raw, (list, tuple)):
        exempt = {str(item).strip() for item in exempt_raw if isinstance(item, str)}
    if prompt.strip() in exempt or prompt.rstrip().endswith(_ANNOTATION_CONSTRAINT):
        return prompt
    return prompt + _ANNOTATION_CONSTRAINT


def _annotation_output_error(text, *, member=None, task_kind=None, team=None):
    norm_kind = task_kind.strip().lower() if isinstance(task_kind, str) else ""
    if norm_kind not in ("writing", "novel_writing") or not isinstance(text, str):
        return None
    try:
        data = load_team() if team is None else team
        cfg = ((data.get("dispatch_prompts") or {}).get("complex_task_prefix") or {})
        exempt_raw = cfg.get("exempt_prompts") if isinstance(cfg, dict) else None
        exempt = set()
        if isinstance(exempt_raw, (list, tuple)):
            exempt = {str(item).strip() for item in exempt_raw if isinstance(item, str)}
        if text.strip() in exempt:
            return None
        issue = next(annotation_guard._prose(text), None)
    except Exception:
        return f"[ERROR] {member or '模型'} 交付文本注解检查执行失败，已阻断输出"
    if issue is None:
        return None
    return f"[ERROR] {member or '模型'} 交付文本第{issue[0]}行命中禁止新增{issue[1]}，已阻断输出"


def _append_review_verdict_constraint(prompt: str, *, role: str | None = None) -> str:
    if role != "reviewer":
        return prompt
    if prompt.strip() == "仅回复 GEMINI_BRIDGE_OK":
        return prompt
    if "VERDICT: APPROVE" in prompt and "VERDICT: REQUEST_CHANGES" in prompt:
        return prompt
    from . import gate as _gate

    return prompt + _gate.REVIEW_VERDICT_INSTRUCTION


def _finalize_dispatch_prompt(
    member,
    prompt,
    *,
    task_kind=None,
    read_only=None,
    skip_standard_prompt=False,
    no_tools: bool | None = None,
    role: str | None = None,
    team=None,
):
    effective = apply_standard_prompt(
        member,
        prompt,
        task_kind=task_kind,
        read_only=read_only,
        skip_standard_prompt=skip_standard_prompt,
        no_tools=no_tools,
        team=team,
    )
    effective = _append_review_verdict_constraint(effective, role=role)
    return _append_annotation_constraint(effective, task_kind=task_kind, team=team)


def _cli_specs(team: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    raw_data = load_team() if team is None else team
    data = quota.apply_member_modes(raw_data)
    specs: dict[str, dict[str, Any]] = {}
    for ident, member in data["members"].items():
        cli_cfg = member.get("cli")
        if not isinstance(cli_cfg, dict):
            continue
        if ident == "deepseek":
            continue
        active_mode = member.get("_active_member_mode")
        mode_extra = {"member_mode": str(active_mode)} if active_mode else {}
        if member.get("_auto_economy_reason"):
            mode_extra["auto_economy_reason"] = member["_auto_economy_reason"]
        exe = expand_path(cli_cfg.get("default_path")) or cli_cfg["executable"]
        variants = cli_cfg.get("variants") or {}
        if "base_args" in cli_cfg:
            specs[ident] = {
                "member_id": ident,
                "executable": cli_cfg["executable"],
                "default_path": exe,
                "base_args": list(cli_cfg["base_args"]),
                "cli_cfg": cli_cfg,
                **mode_extra,
            }
        for variant_name, variant_args in variants.items():
            specs[variant_name] = {
                "member_id": ident,
                "executable": cli_cfg["executable"],
                "default_path": exe,
                "base_args": list(variant_args),
                "cli_cfg": cli_cfg,
                **mode_extra,
            }
    return specs


def _effective_timeout_sec(spec: dict[str, Any], timeout_sec: int | None) -> int | None:
    return timeout_sec


def _signal_process_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.send_signal(sig)
        except (ProcessLookupError, OSError):
            pass


def _process_group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _run_command(
    command: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    timeout_sec: int | float | None,
    terminal: bool = False,
    terminal_label: str = "worker",
    input_text: str | None = None,
    on_stdout_line: Callable[[str], None] | None = None,
    on_process_start: Callable[[int], None] | None = None,
) -> subprocess.CompletedProcess:
    """Run a CLI command in its own process group and clean up the whole tree on timeout."""
    command = browser_policy.worker(command, terminal_label)
    if on_stdout_line is not None:
        if subprocess.run is _REAL_SUBPROCESS_RUN:
            return _run_streaming_command(
                command,
                cwd=cwd,
                env=env,
                timeout_sec=timeout_sec,
                input_text=input_text,
                on_stdout_line=on_stdout_line,
                on_process_start=on_process_start,
            )
        kwargs: dict[str, Any] = {
            "cwd": cwd,
            "env": env,
            "capture_output": True,
            "text": True,
        }
        if input_text is not None:
            kwargs["input"] = input_text
        else:
            kwargs["stdin"] = subprocess.DEVNULL
        if timeout_sec is not None:
            kwargs["timeout"] = timeout_sec
        res = subprocess.run(command, **kwargs)
        stdout = res.stdout
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        for raw_line in (stdout or "").splitlines():
            try:
                on_stdout_line(raw_line)
            except Exception as exc:
                logger.warning("on_stdout_line replay callback failed: %s", exc)
        return res
    if timeout_sec is None:
        kwargs = {
            "cwd": cwd,
            "env": env,
            "capture_output": True,
            "text": True,
        }
        if input_text is not None:
            kwargs["input"] = input_text
        else:
            kwargs["stdin"] = subprocess.DEVNULL
        return subprocess.run(command, **kwargs)
    if input_text is not None:
        return _run_streaming_command(
            command,
            cwd=cwd,
            env=env,
            timeout_sec=timeout_sec,
            input_text=input_text,
            on_stdout_line=None,
            on_process_start=on_process_start,
        )
    proc = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    if on_process_start is not None and isinstance(proc.pid, int) and proc.pid > 0:
        try:
            on_process_start(proc.pid)
        except Exception as exc:
            logger.warning("on_process_start callback failed: %s", exc)
    try:
        stdout, stderr = proc.communicate(timeout=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        _signal_process_group(proc, signal.SIGTERM)
        try:
            stdout, stderr = proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            _signal_process_group(proc, signal.SIGKILL)
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                stdout, stderr = proc.communicate()
        if isinstance(stdout, bytes):
            stdout = stdout.decode(errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        raise subprocess.TimeoutExpired(
            command,
            timeout_sec,
            output=stdout or "",
            stderr=stderr or "",
        ) from exc
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


def _run_streaming_command(
    command: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    timeout_sec: int | float | None,
    input_text: str | None,
    on_stdout_line: Callable[[str], None] | None,
    on_process_start: Callable[[int], None] | None = None,
) -> subprocess.CompletedProcess:
    """Run with real-time line callbacks while draining both pipes and killing the group on timeout."""
    proc = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    if on_process_start is not None and isinstance(proc.pid, int) and proc.pid > 0:
        try:
            on_process_start(proc.pid)
        except Exception as exc:
            logger.warning("on_process_start callback failed: %s", exc)
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    def _read_stream(stream, chunks: list[str], callback: Callable[[str], None] | None) -> None:
        try:
            for raw in iter(stream.readline, ""):
                chunks.append(raw)
                if callback is not None:
                    line = raw.rstrip("\r\n")
                    try:
                        callback(line)
                    except Exception as exc:
                        logger.warning("on_stdout_line callback failed: %s", exc)
        except (OSError, ValueError) as exc:
            logger.debug("stream reader stopped: %s", exc)
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _write_stdin() -> None:
        try:
            if proc.stdin is not None and input_text is not None:
                proc.stdin.write(input_text)
                proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass

    out_thread = threading.Thread(
        target=_read_stream,
        args=(proc.stdout, stdout_chunks, on_stdout_line),
        daemon=True,
    )
    err_thread = threading.Thread(
        target=_read_stream,
        args=(proc.stderr, stderr_chunks, None),
        daemon=True,
    )
    in_thread = (
        threading.Thread(target=_write_stdin, daemon=True)
        if input_text is not None else None
    )
    out_thread.start()
    err_thread.start()
    if in_thread is not None:
        in_thread.start()
    timed_out = False
    try:
        if timeout_sec is None:
            proc.wait()
        else:
            proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        timed_out = True
        _signal_process_group(proc, signal.SIGTERM)
        grace_deadline = time.monotonic() + 0.5
        while time.monotonic() < grace_deadline:
            leader_exited = proc.poll() is not None
            readers_alive = out_thread.is_alive() or err_thread.is_alive()
            group_alive = _process_group_alive(proc.pid)
            if leader_exited and not readers_alive and not group_alive:
                break
            time.sleep(0.05)
        leader_exited = proc.poll() is not None
        readers_alive = out_thread.is_alive() or err_thread.is_alive()
        group_alive = _process_group_alive(proc.pid)
        if not (leader_exited and not readers_alive and not group_alive):
            _signal_process_group(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
            out_thread.join(timeout=2)
            err_thread.join(timeout=2)
    finally:
        if in_thread is not None:
            in_thread.join(timeout=2)
        out_thread.join(timeout=5)
        err_thread.join(timeout=5)
        for stream, thread in ((proc.stdout, out_thread), (proc.stderr, err_thread)):
            if thread.is_alive() and stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
    stdout = "".join(stdout_chunks)
    stderr = "".join(stderr_chunks)
    if timed_out:
        raise subprocess.TimeoutExpired(
            command,
            timeout_sec,
            output=stdout,
            stderr=stderr,
        )
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


def _deepseek_spec(team: dict[str, Any] | None = None) -> dict[str, Any]:
    data = load_team() if team is None else team
    return deepseek_adapter.deepseek_spec(data)


def _deepseek_channel_permission_mode(channel: str, team: dict[str, Any] | None = None) -> str:
    if channel not in _DEEPSEEK_CHANNEL_MODES:
        raise ValueError(f"不支持的 DeepSeek 通道: {channel!r}")
    data = load_team() if team is None else team
    return deepseek_adapter.deepseek_channel_permission_mode(channel, data)


def _deepseek_write_task_kinds(team: dict[str, Any]) -> frozenset[str]:
    return deepseek_adapter.deepseek_write_task_kinds(team)


def subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    extra_paths = [
        os.path.expanduser("~/.local/bin"),
        "/usr/local/bin",
        "/opt/homebrew/bin",
    ]
    existing = [p for p in env.get("PATH", "").split(":") if p]
    ordered: list[str] = []
    for p in (*extra_paths, *existing):
        if p and p not in ordered:
            ordered.append(p)
    env["PATH"] = ":".join(ordered)
    return env


def _is_agy_ide_shim(path: str) -> bool:
    try:
        with open(path, "rb") as handle:
            head = handle.read(4096)
    except OSError:
        return False
    if not head.startswith(b"#!"):
        return False
    text = head.decode("utf-8", errors="ignore")
    return (
        "open -a Antigravity" in text
        or 'open -a "Antigravity' in text
        or "open -a 'Antigravity" in text
        or "ELECTRON_RUN_AS_NODE=1" in text
        or 'ELECTRON_RUN_AS_NODE="1"' in text
        or "ELECTRON_RUN_AS_NODE='1'" in text
    )


def resolve_bin(name: str, env_override: str | None = None, default_path: str | None = None) -> str | None:
    if env_override and os.environ.get(env_override):
        candidate = os.environ[env_override]
        if os.path.exists(candidate):
            return candidate
    expanded = expand_path(default_path)
    if expanded and os.path.isfile(expanded) and os.access(expanded, os.X_OK):
        if not (name == "agy" and _is_agy_ide_shim(expanded)):
            return expanded
    search_path = subprocess_env()["PATH"]
    if name == "agy":
        seen: set[str] = set()
        for folder in search_path.split(os.pathsep):
            if not folder or folder in seen:
                continue
            seen.add(folder)
            candidate = os.path.join(folder, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                if not _is_agy_ide_shim(candidate):
                    return candidate
        return None
    return shutil.which(name, path=search_path)



def _attempt_role(
    member: str | None,
    *,
    task_kind: str | None = None,
    source: str | None = None,
    reviewer: str | None = None,
) -> str:
    if (task_kind in ("research", "planning", "writing", "novel_writing")
            and reviewer and source not in ("dispatch_deepseek", "codex_review")):
        return "author"
    if (
        member in READ_ONLY_MEMBERS or member == "aws_quick"
        or task_kind in ("doc_review", "second_opinion")
        or source in ("dispatch_deepseek", "codex_review")
    ):
        return "reviewer"
    return "author"


def dispatch_role(member, task_kind, reviewer, source, role, allowed_tools=None):
    if role not in (None, "author", "reviewer"):
        raise ValueError("invalid role")
    resolved = role or _attempt_role(member, task_kind=task_kind, reviewer=reviewer, source=source)
    if resolved == "reviewer" and member in ("claude", "claude_adb"):
        claude_adapter.validate_review_tools(member, allowed_tools)
    if (resolved == "author" and task_kind in ("code", "script")
            and sessions.worker_access(member) == "read-only"):
        raise ValueError("code/script author requires workspace-write")
    return resolved


def _budget_begin(
    member: str,
    team: dict[str, Any],
    *,
    prompt: str,
    meta: dict[str, Any],
    task_kind: str | None = None,
    task_profile: str | None = None,
    source: str = "dispatch_cli",
    task_id: str | None = None,
    session_id: str | None = None,
    attempt_id: str | None = None,
    role: str | None = None,
    reviewed_attempt_id: str | None = None,
    reviewed_files: Sequence[str | Path] | None = None,
) -> str:
    if attempt_id is not None:
        if not isinstance(attempt_id, str) or not attempt_id:
            raise ValueError("attempt_id 必须是非空字符串")
        return attempt_id
    return budget.begin_dispatch(
        member=member,
        worker=member,
        team=team,
        model=meta.get("model"),
        requested_effort=meta.get("effort_requested") or meta.get("effective_effort"),
        effective_effort=meta.get("effective_effort"),
        effort_clamped=meta.get("effort_clamped"),
        route_reason=meta.get("route_reason"),
        task_kind=task_kind,
        task_profile=task_profile,
        task_id=task_id,
        session_id=session_id,
        prompt_text=prompt,
        source=source,
        access=meta.get("permission_mode") or sessions.worker_access(member),
        role=role, reviewed_attempt_id=reviewed_attempt_id, reviewed_files=reviewed_files,
    )


def _budget_finish(
    attempt_id: str | None,
    *,
    outcome: str,
    output: str = "",
    duration_ms: float | None = None,
    usage: dict[str, Any] | None = None,
    error: str | None = None,
    session_id: str | None = None,
) -> None:
    if not attempt_id:
        return
    try:
        budget.finish_dispatch(
            attempt_id,
            outcome=outcome,
            output_chars=len(output) if isinstance(output, str) else 0,
            output_text=output if isinstance(output, str) else None,
            usage=usage,
            duration_ms=duration_ms,
            error=error,
            session_id=session_id,
        )
    except Exception as exc:
        logger.warning("budget finish failed attempt=%s err=%s", attempt_id, exc)


def _outcome_from_text(text: Any) -> str:
    if isinstance(text, str):
        stripped = text.lstrip()
        if stripped.startswith("[ERROR]"):
            return "error"
        if stripped.startswith("[STOPPED]"):
            return "stopped"
    return "ok"


def _monitor_call(action: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return action(*args, **kwargs)
    except Exception as exc:
        logger.warning("monitor %s failed: %s", getattr(action, "__name__", action), exc)
        return None


def _stream_monitor_handler(
    attempt_id: str,
    protocol: str | None,
    discovered: dict[str, str | None],
    *,
    on_stdout_line: Callable[[str], None] | None = None,
) -> Callable[[str], None]:
    def handle(line: str) -> None:
        if on_stdout_line is not None:
            try:
                on_stdout_line(line)
            except Exception as exc:
                logger.warning("on_stdout_line forwarding failed: %s", exc)
        if not protocol:
            return
        summary, session_id = monitor.summarize_stream_line(protocol, line)
        if session_id and discovered.get("session_id") != session_id:
            discovered["session_id"] = session_id
            _monitor_call(monitor.record_run_session, attempt_id, session_id)
        if summary:
            _monitor_call(
                monitor.record_run_progress,
                attempt_id,
                summary=summary,
                session_id=session_id or discovered.get("session_id"),
            )
    return handle


FORBID_CALLER_TIMEOUT_ERROR = (
    "中台策略 forbid_caller_timeout_sec=true 已全局禁用人为超时上限："
    "严禁传入 timeout_sec，请省略该参数（保持 None）让成员自然跑完"
)


def _check_timeout_policy(
    team: dict[str, Any] | None,
    timeout_sec: Any,
    *,
    invalid_message: str = "timeout_sec 必须为正整数或 None（不限超时）",
) -> None:
    policies = (team or {}).get("policies")
    forbid = policies.get("forbid_caller_timeout_sec", False) if isinstance(policies, dict) else False
    if forbid is True and timeout_sec is not None:
        raise ValueError(FORBID_CALLER_TIMEOUT_ERROR)
    if timeout_sec is not None and (type(timeout_sec) is not int or timeout_sec <= 0):
        raise ValueError(invalid_message)


def _check_terminal_policy(team: dict[str, Any], member: str, terminal: bool) -> None:
    del team, member
    if not isinstance(terminal, bool):
        raise ValueError("terminal 必须为布尔值")
    if terminal:
        raise ValueError(
            "旧交互式终端自动打字派单模式已移除；请默认使用原生无头派单（terminal=False），"
            "需人工插手时执行 python3 -B manage.py resume --task-id <任务编号> 或在胶囊点「接管 ↗」"
        )


def _adapter_for_cli_spec(spec: dict[str, Any]) -> Any:
    protocol = sessions.protocol_for(spec)
    if protocol is None:
        protocol = {
            "codex": "codex",
            "claude": "claude",
            "gemini_pi": "pi",
            "antigravity": "agy",
            "agy_worker": "agy",
            "aws_quick": "quick",
            "grok": "grok",
            "doubao": "doubao",
            "codebuddy": "codebuddy",
        }.get(spec.get("member_id") or "")
    if protocol is None:
        raise ValueError(f"不支持的成员协议: {spec.get('member_id')!r}")
    return get_adapter(protocol)


def build_cli_command(
    member: str,
    prompt: str,
    executable: str,
    model: str | None = None,
    effort: str | None = None,
    *,
    task_kind: str | None = None,
    team: dict[str, Any] | None = None,
    _specs: dict[str, dict[str, Any]] | None = None,
    role: str | None = None,
    add_dirs: Sequence[str | Path] | None = None,
    allowed_tools: Sequence[str] | None = None,
    attach_paths: Sequence[str | Path] | None = None,
    session: dict[str, Any] | None = None,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
) -> tuple[list[str], dict[str, str]]:
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt 必须是非空字符串，且不能仅包含空白字符")
    if prompt.lstrip().startswith("-"):
        raise ValueError("prompt 不能以 '-' 开头（忽略前导空白），以防注入 CLI 选项")
    specs = _specs if _specs is not None else _cli_specs(team)
    if member not in specs:
        raise ValueError(f"不支持的成员: {member}")
    spec = specs[member]
    if role is not None:
        spec = dict(spec, role=role)
    adapter = _adapter_for_cli_spec(spec)
    command, meta = adapter.build_headless_command(
        member, prompt, executable, model, effort,
        spec=spec, task_kind=task_kind, session=session,
        add_dirs=add_dirs, allowed_tools=allowed_tools,
        attach_paths=attach_paths,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
        sessions=sessions, expand_path_fn=expand_path,
    )
    for key in ("member_mode", "auto_economy_reason"):
        if spec.get(key):
            meta[key] = str(spec[key])
    meta.update(spec.get("rework_meta", {}))
    return command, meta



def build_deepseek_command(
    executable: str,
    effort: str | None = None,
    *,
    task_kind: str | None = None,
    patch_dir: Path | None = None,
    team: dict[str, Any] | None = None,
    permission_mode: str = "read-only",
    main_cli: str | None = None,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
) -> tuple[list[str], dict[str, str]]:
    data_team = team if team is not None else quota.apply_member_modes(load_team())
    command, meta = deepseek_adapter.build_deepseek_command(
        executable, effort, task_kind=task_kind, patch_dir=patch_dir, team=data_team,
        permission_mode=permission_mode, main_cli=main_cli,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
    )
    entry = data_team["members"]["deepseek"]
    if entry.get("_active_member_mode"):
        meta["member_mode"] = entry["_active_member_mode"]
    if entry.get("_auto_economy_reason"):
        meta["auto_economy_reason"] = entry["_auto_economy_reason"]
    return command, meta



def _deepseek_headless_command(executable: str, meta: dict[str, Any]) -> list[str]:
    return deepseek_adapter.deepseek_headless_command(executable, meta)



def _resolve_channel_fallback_reason(
    task_kind: str,
    fallback_reason: str | None,
    channel_fallback_reason: str | None,
) -> str | None:
    if fallback_reason == "auth_or_captcha" or channel_fallback_reason == "auth_or_captcha":
        return "auth_or_captcha"
    if channel_fallback_reason is not None:
        return channel_fallback_reason
    if task_kind in get_kinds("web_first"):
        return fallback_reason
    return None


def enforce_dispatch_gates(
    member: str,
    *,
    permission_mode: str | None = None,
    reviewer: str | None = None,
    task_kind: str | None = None,
    platform: str = "generic",
    fallback_reason: str | None = None,
    fallback_evidence: str | Path | None = None,
    channel_fallback_reason: str | None = None,
    chatgpt_web_evidence: str | Path | None = None,
    team: dict[str, Any] | None = None,
    allow_self_cli: bool = False,
    entry: str | None = None,
) -> None:
    """Enforce role and Web-first dispatch gates before spawning a subprocess."""
    if not isinstance(task_kind, str) or not task_kind.strip():
        raise ValueError("派单必须显式指定 task_kind")
    data = load_team() if team is None else team
    canonical = resolve_member_id(member, data)
    if entry is None:
        active = sessions.get_active_main()
        entry = active[0] if active else ""
    active_pm = resolve_active_pm(data, main_cli=entry)
    if canonical == active_pm and (
        active_pm == "gemini_pi"
        or data.get("policies", {}).get("pm_direct_author_by_main_cli", {}).get(entry) == active_pm
    ):
        raise ValueError("PM self-CLI dispatch is blocked; execute in current session")
    if canonical == active_pm and (not nonempty(fallback_reason) or not evidence(fallback_evidence)):
        raise ValueError("PM author requires a nonempty fallback reason and evidence file")
    if (
        canonical == active_pm
        and (data.get("policies") or {}).get("block_pm_self_cli_dispatch") is True
        and not allow_self_cli
    ):
        raise ValueError(
            "PM self-CLI dispatch is blocked to avoid double quota consumption; "
            "execute in current session or pass allow_self_cli=True"
        )
    if (member in WRITE_MEMBERS and task_kind != TaskKind.RESEARCH.value and reviewer is None
            and not (member == "claude" and permission_mode == "read-only")):
        raise ValueError("写入类派单必须指定跨家族 reviewer")
    if reviewer is not None:
        _check_role(
            entry=entry, pm=active_pm,
            author=canonical,
            reviewer=reviewer,
            fallback_reason=fallback_reason,
            fallback_evidence=fallback_evidence,
            team=data,
        )
    check_dispatch(
        task_kind=task_kind,
        channel="local_cli",
        platform=platform,
        fallback_reason=_resolve_channel_fallback_reason(task_kind, fallback_reason, channel_fallback_reason),
        chatgpt_web_evidence=chatgpt_web_evidence,
    )


def probe_team(team: dict[str, Any] | None = None) -> dict[str, Any]:
    data = load_team() if team is None else team
    binaries: dict[str, str | None] = {}
    for ident, member in data["members"].items():
        cli_cfg = member.get("cli")
        if not isinstance(cli_cfg, dict):
            continue
        exe_name = cli_cfg["executable"]
        binaries[exe_name] = resolve_bin(exe_name, default_path=cli_cfg.get("default_path"))
    binaries["adb"] = resolve_bin("adb")
    binaries["ego-browser"] = resolve_bin("ego-browser")
    deepseek_bin = binaries.get("deepseek")
    return {
        "binaries": binaries,
        "deepseek": {"ok": deepseek_bin is not None, "executable": deepseek_bin},
        "default_cwd": DEFAULT_CWD,
    }




def _transport_summary(stderr: str) -> str:
    return codex_adapter.transport_summary(stderr)



def _validate_deepseek_channel(
    member: str,
    prompt: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    reviewer: str | None = None,
    task_kind: str | None = None,
    platform: str = "generic",
    fallback_reason: str | None = None,
    fallback_evidence: str | Path | None = None,
    channel_fallback_reason: str | None = None,
    chatgpt_web_evidence: str | Path | None = None,
    add_dirs: Sequence[str | Path] | None = None,
    allowed_tools: Sequence[str] | None = None,
    attach_paths: Sequence[str | Path] | None = None,
    allow_self_cli: bool = False,
    entry: str,
    team: dict[str, Any],
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
) -> tuple[list[str], dict[str, str]]:
    if member not in DEEPSEEK_CHANNELS:
        raise ValueError(f"不支持的 DeepSeek 通道: {member!r}")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt 必须是非空字符串，且不能仅包含空白字符")
    if prompt.lstrip().startswith("-"):
        raise ValueError("prompt 不能以 '-' 开头（忽略前导空白），以防注入 CLI 选项")
    if resolve_member_id(member, team) != "deepseek":
        raise ValueError(f"DeepSeek 通道必须映射到真实成员 deepseek: {member!r}")
    mode = _deepseek_channel_permission_mode(member, team)
    if add_dirs is not None:
        if isinstance(add_dirs, (str, bytes)) or not isinstance(add_dirs, Sequence):
            raise ValueError("add_dirs 必须是序列")
        if len(add_dirs) > 0:
            raise ValueError(f"成员 {member} 不支持追加目录（add_dirs）")
    if allowed_tools is not None:
        if isinstance(allowed_tools, (str, bytes)) or not isinstance(allowed_tools, Sequence):
            raise ValueError("allowed_tools 必须是序列")
        if len(allowed_tools) > 0:
            raise ValueError(f"成员 {member} 不支持 add_dirs 或 allowed_tools")
    if attach_paths is not None:
        if isinstance(attach_paths, (str, bytes)) or not isinstance(attach_paths, Sequence):
            raise ValueError("attach_paths 必须是路径序列")
        if len(attach_paths) > 0:
            raise ValueError("成员协议 'deepseek' 不支持 attach_paths 附件上传")
    if not isinstance(task_kind, str) or not task_kind.strip():
        raise ValueError("派单必须显式指定 task_kind")
    if mode == "workspace-write":
        allowed_kinds = _deepseek_write_task_kinds(team)
        if task_kind not in allowed_kinds:
            raise ValueError(
                f"{member} 仅允许明确实施任务 {sorted(allowed_kinds)} 使用 workspace-write，"
                f"拒绝 {task_kind!r}"
            )
    cli_cfg = ((team.get("members") or {}).get("deepseek") or {}).get("cli") or {}
    command, meta = build_deepseek_command(
        cli_cfg.get("executable", "deepseek"),
        effort,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
        task_kind=task_kind,
        team=team,
        permission_mode=mode, main_cli=entry,
    )
    if model is not None:
        raise ValueError(f"成员 {member} 的模型已固定，不允许动态指定 model，请使用 task_profile")
    validate_prompt_budget(meta["model"], prompt)
    enforce_dispatch_gates(
        member,
        reviewer=reviewer,
        task_kind=task_kind,
        platform=platform,
        fallback_reason=fallback_reason,
        fallback_evidence=fallback_evidence,
        channel_fallback_reason=channel_fallback_reason,
        chatgpt_web_evidence=chatgpt_web_evidence,
        team=team,
        entry=entry,
        allow_self_cli=allow_self_cli,
    )
    return command, meta


def _is_env_reject_event(event: dict[str, Any]) -> bool:
    return routing_engine.is_env(event)


class HealthCircuitOpen(ValueError):
    pass


def _check_health(member, override):
    if type(override) is not bool:
        raise ValueError("allow_health_override 必须为布尔值")
    if not override and quota.health_circuit(member)["state"] == "open":
        raise HealthCircuitOpen(f"health_circuit_open: {member} 连续失败，请 PM 先查根因，修复后用 allow_health_override=True 验证")


class ReworkCircuitOpen(ValueError):
    pass


def _rework_history(task_id, member_id):
    if not task_id:
        return 0, None
    snapshot = budget.ledger_snapshot(task_id=task_id)
    reviewers = {a.get("attempt_id") for a in snapshot.get("attempts", ())
                 if budget.infer_attempt_role(a) == "reviewer"}
    seen = set()
    latest = None
    rejects = 0
    for event in reversed(snapshot["acceptances"]):
        aid = event.get("source_attempt_id")
        if event.get("task_id") != task_id or not aid or aid in reviewers or aid in seen:
            continue
        if event.get("member") != member_id or event.get("outcome") == "passed":
            break
        if event.get("outcome") != "failed":
            continue
        seen.add(aid)
        kind = routing_engine.rework_type(event)
        latest = latest or kind
        if kind != "env":
            rejects += 1
    return rejects, latest


def _rework_reject_count(task_id: str | None, member_id: str) -> int:
    return _rework_history(task_id, member_id)[0]


_REVIEW_PREFIX = "[复核反偏见规则] 先独立通读本次全量 diff 排查新引入回归与安全边界，再逐项核销上轮缺口；禁止默认沿用上轮结论。"


def review_policy(role, risk, scope, fresh, prompt):
    if scope not in (None, "local_fix", "expanded"):
        raise ValueError("invalid review_scope")
    if not isinstance(fresh, bool):
        raise ValueError("fresh_session 必须为布尔值")
    if role == "reviewer":
        fresh = fresh or risk == "high" or scope == "expanded"
        if scope == "local_fix" and not fresh and isinstance(prompt, str) and prompt.strip():
            if not prompt.lstrip().startswith(("-", _REVIEW_PREFIX)):
                prompt = _REVIEW_PREFIX + "\n" + prompt
    return fresh, prompt


def validate_cli_dispatch(
    member: str,
    prompt: str,
    *,
    allow_health_override: bool = False,
    role: str | None = None,
    timeout_sec: int | None = None,
    model: str | None = None,
    effort: str | None = None,
    reviewer: str | None = None,
    task_kind: str | None = None,
    platform: str = "generic",
    fallback_reason: str | None = None,
    fallback_evidence: str | Path | None = None,
    channel_fallback_reason: str | None = None,
    chatgpt_web_evidence: str | Path | None = None,
    add_dirs: Sequence[str | Path] | None = None,
    allowed_tools: Sequence[str | Path] | None = None,
    attach_paths: Sequence[str | Path] | None = None,
    allow_self_cli: bool = False,
    context_files: Sequence[str] | None = None,
    include_diff: bool = False,
    main_cli: str | None = None,
    main_session_id: str | None = None,
    _entry: str | None = None,
    terminal: bool = False,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
    allow_rework_override: bool = False,
    fresh_session: bool = False,
    task_id: str | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], list[str], dict[str, str]]:
    team = quota.apply_member_modes(load_team())
    _check_terminal_policy(team, member, terminal)
    _check_timeout_policy(team, timeout_sec)
    _validate_context_files(context_files)
    if not isinstance(fresh_session, bool):
        raise ValueError("fresh_session 必须为布尔值")
    task_id = sessions.normalize_task_id(task_id)
    identity = sessions.normalize_main_identity(main_cli, main_session_id)
    if _entry is None:
        identity = identity or sessions.get_active_main()
    entry = identity[0] if identity else (_entry or "")
    specs = {} if member in DEEPSEEK_CHANNELS else _cli_specs(team)
    if member not in DEEPSEEK_CHANNELS and member not in specs:
        raise ValueError(f"不支持的成员: {member}")
    member_id = "deepseek" if member in DEEPSEEK_CHANNELS else specs[member]["member_id"]
    _check_health(member_id, allow_health_override)
    role = dispatch_role(member, task_kind, reviewer, "dispatch_cli", role, allowed_tools)
    profile = task_profile if task_profile and task_profile != "local" else None
    if role == "reviewer":
        routing_engine.require_capability(team, member_id, task_kind, profile, reviewer=True)
    else:
        effective_profile = profile if profile is not None else routing_engine.default_profile_for_kind(task_kind)
        if effective_profile is not None and (profile is None or not task_kind):
            routing_engine.require_capability(team, member_id, task_kind, effective_profile)
        if reviewer:
            reviewer_id = resolve_member_id(reviewer, team)
            routing_engine.require_capability(team, reviewer_id, task_kind, profile, reviewer=True)
    route_meta = {}
    is_pm = member_id == resolve_active_pm(team, main_cli=entry, required=False)
    if type(allow_rework_override) is not bool:
        raise ValueError("allow_rework_override 必须为布尔值")
    if type(same_hypothesis_failures) is not int or same_hypothesis_failures < 0:
        raise ValueError("same_hypothesis_failures 必须为非负整数")
    rejects, latest = _rework_history(task_id, member_id) if role == "author" else (0, None)
    failures = max(rejects, same_hypothesis_failures)
    if failures >= 2:
        if not allow_rework_override:
            suggestion = "无可用异构接替成员"
            if task_id:
                try:
                    states = quota.member_availability(team)
                    for key, circuit in quota.health_circuits(states).items():
                        states[key]["health_circuit"] = circuit
                    plan = routing_engine.plan_rework(
                        task_id, budget.ledger_snapshot(read_only=True), team,
                        pm=resolve_active_pm(team, main_cli=entry, required=False), states=states, force_circuit=True,
                        now=quota._now(None), windows=quota._read_cached_quota_windows())
                    if plan and plan.get("suggested_author"):
                        suggestion = f"建议 pm handoff --task-id {task_id} --author {plan['suggested_author']}"
                except (KeyError, TypeError, ValueError, OSError) as exc:
                    suggestion = f"接替建议不可用 {exc}"
            raise ReworkCircuitOpen(
                f"rework_circuit_open: {task_id}/{member_id} 连续业务返修或同一假设失败 {failures} 次，请 PM 介入，{suggestion}")
        route_meta.update(rework_override=True, rework_reject_count=rejects)
        same_hypothesis_failures = 0
    if latest and not is_pm:
        route_meta["rework_reject_count"] = rejects
        if latest == "env":
            reasoning_insufficient = False
            route_meta["rework_strategy"] = "reroute_same_tier"
        elif failures >= 2 or latest in ("local_fix", "missing_evidence"):
            reasoning_insufficient = False
            if not fresh_session:
                route_meta["rework_strategy"] = "warm_same_tier"
                previous = sessions.get_task_session(task_id, worker=member, role=role)
                if previous:
                    entry_cfg = team["members"][member_id]
                    cfg = entry_cfg["cli"]
                    tier = (previous.get("model"), previous.get("effort"))
                    if not adapter_base.can_reuse_tier(
                        cfg, tier, member_id=member_id, member_mode=entry_cfg.get("_active_member_mode"),
                        task_kind=task_kind, task_profile=task_profile, long_context=long_context,
                    ):
                        route_meta["rework_strategy"] = "rebuild"
                    elif member in DEEPSEEK_CHANNELS:
                        deepseek = dict(entry_cfg, cli=dict(cfg, _warm_tier=tier))
                        team = dict(team, members=dict(team["members"], deepseek=deepseek))
                    else:
                        specs[member]["cli_cfg"] = dict(cfg, _warm_tier=tier)
        else:
            same_hypothesis_failures = rejects
            reasoning_insufficient = True
            route_meta.update(rework_escalated=True, rework_strategy="escalate", route_reason=f"rework:{rejects}")
    if member in DEEPSEEK_CHANNELS:
        if role == "author" and profile:
            routing_engine.require_capability(team, member_id, task_kind, profile)
        command, meta = _validate_deepseek_channel(
            member,
            prompt,
            model=model,
            effort=effort,
            reviewer=reviewer,
            task_profile=task_profile, difficulty=difficulty, risk=risk,
            long_context=long_context, reasoning_insufficient=reasoning_insufficient,
            same_hypothesis_failures=same_hypothesis_failures,
            task_kind=task_kind,
            platform=platform,
            fallback_reason=fallback_reason,
            fallback_evidence=fallback_evidence,
            channel_fallback_reason=channel_fallback_reason,
            chatgpt_web_evidence=chatgpt_web_evidence,
            add_dirs=add_dirs,
            allowed_tools=allowed_tools,
            attach_paths=attach_paths,
            allow_self_cli=allow_self_cli,
            entry=entry,
            team=team,
        )
        deepseek_cli = team["members"]["deepseek"]["cli"]
        specs = {
            member: {
                "member_id": "deepseek",
                "executable": deepseek_cli["executable"],
                "default_path": expand_path(deepseek_cli.get("default_path")) or deepseek_cli["executable"],
                "base_args": [],
                "cli_cfg": deepseek_cli,
            }
        }
        meta.update(route_meta)
        return team, specs, command, meta
    specs[member]["role"] = role
    if route_meta:
        specs[member]["rework_meta"] = route_meta
    if is_pm:
        # An authorized PM fallback is not a worker assignment, including on resume.
        cfg = dict(specs[member]["cli_cfg"], model_by_task_kind={}, effort_by_task_kind={})
        specs[member] = dict(specs[member], cli_cfg=cfg, is_pm=True)
    else:
        # Native resume rebuilds the command using these same per-request specs.
        specs[member]["worker_options"] = dict(
            task_profile=task_profile, difficulty=difficulty, risk=risk,
            long_context=long_context, reasoning_insufficient=reasoning_insufficient,
            same_hypothesis_failures=same_hypothesis_failures,
        )
    if terminal and sessions.protocol_for(specs[member]) == "quick":
        raise ValueError(
            "AWS Quick（quick）仅支持原生非交互流（terminal=False），不支持交互式终端"
        )
    command, meta = build_cli_command(
        member,
        prompt,
        specs[member]["executable"],
        model,
        effort,
        task_kind=task_kind,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
        team=team,
        _specs=specs,
        add_dirs=add_dirs,
        allowed_tools=allowed_tools,
        attach_paths=attach_paths,
    )
    enforce_dispatch_gates(
        member,
        permission_mode=meta.get("permission_mode"),
        reviewer=reviewer,
        task_kind=task_kind,
        platform=platform,
        fallback_reason=fallback_reason,
        fallback_evidence=fallback_evidence,
        channel_fallback_reason=channel_fallback_reason,
        chatgpt_web_evidence=chatgpt_web_evidence,
        team=team,
        entry=entry,
        allow_self_cli=allow_self_cli,
    )
    if role == "author" and profile:
        routing_engine.require_capability(team, member_id, task_kind, profile)
    if specs[member]["member_id"] == "gemini_pi" and sessions.normalize_task_id(task_id) is None:
        raise ValueError(
            "Gemini Pi派单必须传 task_id（同一任务续调用同一 task_id；新任务换新 task_id，默认新建会话）"
        )
    return team, specs, command, meta


def _strict_resume_error(session_id: str, reason: str) -> str:
    return f"任务会话 {session_id} 续接失败：{reason}；如需另起，请传 fresh_session=True"


def _pi_recovery_code(error: str | None) -> str | None:
    return pi_adapter.pi_recovery_code(error)



def _pi_recovery_prompt(code: str) -> str:
    return pi_adapter.pi_recovery_prompt(code)



def _dispatch_bound_cli(
    *,
    member: str,
    spec: dict[str, Any],
    specs: dict[str, dict[str, Any]],
    team: dict[str, Any],
    meta: dict[str, str],
    effective_prompt: str,
    executable: str,
    cwd: str,
    timeout_sec: int | None,
    model: str | None,
    effort: str | None,
    task_kind: str | None,
    transport_debug: bool,
    add_dirs: Sequence[str | Path] | None,
    allowed_tools: Sequence[str] | None,
    attach_paths: Sequence[str | Path] | None = None,
    env: dict[str, str],
    effective_max_chars: int,
    log_dir: Path | None,
    main_identity: tuple[str, str] | None,
    protocol: str,
    terminal: bool = False,
    fresh_session: bool = False,
    task_id: str | None = None,
    allow_cache: bool = False,
    task_profile: str | None = None,
    reviewer: str | None = None,
    attempt_id: str | None = None,
    role: str | None = None,
    raw_prompt: str | None = None,
    on_lock_wait: Callable[[dict[str, Any]], None] | None = None,
    on_lock_acquired: Callable[[], None] | None = None,
) -> tuple[str, dict[str, Any] | None, str | None]:
    monitor_attempt = attempt_id or f"local-{uuid.uuid4().hex[:12]}"
    started = time.perf_counter()
    try:
        normalized_task = sessions.normalize_task_id(task_id)
    except ValueError:
        normalized_task = task_id
    discovered: dict[str, str | None] = {"session_id": None}
    role = role or _attempt_role(member, task_kind=task_kind, reviewer=reviewer, source="dispatch_cli_bound")
    spec = dict(spec, role=role)
    _monitor_call(
        monitor.record_run_start,
        monitor_attempt,
        task_id=normalized_task,
        member=member,
        protocol=protocol,
        worker=spec.get("member_id") or member,
        role=role,
        model=meta.get("model"),
        effort=meta.get("effective_effort"),
        mode=sessions.worker_mode(member, spec),
        cwd=cwd,
        pid=os.getpid(),
    )
    handler = _stream_monitor_handler(
        monitor_attempt, protocol, discovered,
    )
    def _record_bound_pid(child_pid: int) -> None:
        _monitor_call(monitor.record_run_pid, monitor_attempt, child_pid)

    def _record_bound_session(sid: str) -> None:
        if discovered.get("session_id") == sid:
            return
        discovered["session_id"] = sid
        _monitor_call(monitor.record_run_session, monitor_attempt, sid)

    def _takeover_session() -> tuple[bool, str | None]:
        if not _monitor_call(monitor.is_run_takeover, monitor_attempt):
            return False, None
        # AGY can expose the conversation only through the PID-specific log.
        sid = discovered.get("session_id") or (monitor.get_run(monitor_attempt) or {}).get("session_id")
        return True, sid

    def _record_lock_wait(details: dict[str, Any]) -> None:
        _monitor_call(monitor.record_run_queued, monitor_attempt, **details)
        if on_lock_wait is not None:
            on_lock_wait(details)

    def _record_lock_acquired() -> None:
        _monitor_call(monitor.record_run_lock_acquired, monitor_attempt)
        if on_lock_acquired is not None:
            on_lock_acquired()

    try:
        result, dispatch_usage = _dispatch_bound_cli_impl(
            member=member,
            spec=spec,
            specs=specs,
            team=team,
            meta=meta,
            effective_prompt=effective_prompt,
            executable=executable,
            cwd=cwd,
            timeout_sec=timeout_sec,
            model=model,
            effort=effort,
            task_kind=task_kind,
            transport_debug=transport_debug,
            add_dirs=add_dirs,
            allowed_tools=allowed_tools,
            attach_paths=attach_paths,
            env=env,
            effective_max_chars=effective_max_chars,
            log_dir=log_dir,
            main_identity=main_identity,
            protocol=protocol,
            terminal=terminal,
            fresh_session=fresh_session,
            task_id=task_id,
            allow_cache=allow_cache,
            task_profile=task_profile,
            reviewer=reviewer,
            raw_prompt=raw_prompt,
            on_stdout_line=handler,
            on_process_start=_record_bound_pid,
            on_session=_record_bound_session,
            takeover_session=_takeover_session,
            on_lock_wait=_record_lock_wait,
            on_lock_acquired=_record_lock_acquired,
        )
    except BaseException as exc:
        _monitor_call(
            monitor.record_run_end,
            monitor_attempt,
            outcome="error",
            duration_ms=(time.perf_counter() - started) * 1000,
            session_id=discovered.get("session_id"),
            error=repr(exc)[:500],
        )
        raise
    session_id = discovered.get("session_id")
    outcome = _outcome_from_text(result)
    error = None
    if outcome not in ("ok", "stopped") and isinstance(result, str):
        error = result[:500]
    _monitor_call(
        monitor.record_run_end,
        monitor_attempt,
        outcome=outcome,
        duration_ms=(time.perf_counter() - started) * 1000,
        session_id=session_id,
        usage=dispatch_usage,
        error=error,
    )
    return result, dispatch_usage, session_id


def _select_dispatch_task_session(
    task_id: str, *, worker: str, worker_member: str, protocol: str, mode: str,
    cwd: str, meta: dict[str, Any], role: str = "", task_kind: str | None = None,
) -> dict[str, Any] | None:
    rebuild = meta.get("rework_strategy") == "rebuild"
    automatic_route = bool(rebuild or meta.get("rework_escalated") or meta.get("auto_economy_reason"))
    model, effort = meta.get("model"), meta.get("effective_effort")
    # Validate the binding scope and session ID before considering a route change.
    record = sessions.select_task_session(
        task_id, worker=worker, worker_member=worker_member, protocol=protocol,
        mode=mode, cwd=cwd, model=model, effort=effort, keep_terminal_route=automatic_route, role=role,
    )
    if automatic_route and record is not None and (record.get("model"), record.get("effort")) != (model, effort):
        # AGY can resume an existing session across directories. Rebuilding it requires the same cwd.
        if protocol == "agy" and record.get("cwd") != str(Path(cwd).expanduser().resolve()):
            raise ValueError(f"任务 {task_id} 的 {worker} cwd 不匹配；如需另起，请传 fresh_session=True")
        reason = "rework_escalated" if meta.get("rework_escalated") else "auto_economy"
        meta["session_rebuilt_reason"] = "rework_tier_changed" if rebuild else reason
        logger.info(
            "Rebuilding task session task_id=%s worker=%s reason=%s model/effort=%s/%s -> %s/%s",
            task_id, worker, reason, record.get("model"), record.get("effort"), model, effort,
        )
        return None
    if record is not None:
        usage = record.get("last_usage")
        raw_ctx = record.get("context_tokens")
        if type(raw_ctx) in (int, float):
            measured_context = raw_ctx
        elif isinstance(usage, dict):
            measured_context = sessions.explicit_context_tokens(usage) or 0
        else:
            measured_context = 0
        total_input = 0
        if isinstance(usage, dict):
            raw_input = usage.get("input_tokens")
            if type(raw_input) not in (int, float):
                raw_input = usage.get("inputTokens")
            total_input = raw_input if type(raw_input) in (int, float) else 0
            excludes_cache = usage.get("_input_excludes_cache") is True
            sep_cache_keys = (
                "cache_read_input_tokens",
                "cache_read_tokens",
                "cacheReadTokens",
                "cacheRead",
            )
            if excludes_cache or any(type(usage.get(k)) in (int, float) for k in sep_cache_keys):
                for k in sep_cache_keys:
                    raw_cache = usage.get(k)
                    if type(raw_cache) in (int, float):
                        total_input += raw_cache
            if excludes_cache:
                raw_cached = usage.get("cached_input_tokens")
                if type(raw_cached) in (int, float):
                    total_input += raw_cached
        pi_context_tokens = measured_context if measured_context else (
            sessions.estimate_context_tokens(usage) if isinstance(usage, dict) else 0
        )
        if protocol == "pi" and task_kind != "novel_writing" and pi_context_tokens >= _PI_SESSION_ROTATE_CONTEXT_TOKENS:
            meta["session_rebuilt_reason"] = "pi_session_context_high"
            logger.info(
                "Rotating pi task session task_id=%s worker=%s context=%s",
                task_id, worker, pi_context_tokens,
            )
            return None
        if mode == "workspace-write" and not (protocol == "pi" and task_kind == "novel_writing") and (
            measured_context >= _RW_SESSION_ROTATE_CONTEXT_TOKENS
            or total_input >= _RW_SESSION_ROTATE_INPUT_TOKENS
        ):
            meta["session_rebuilt_reason"] = "rw_session_usage_high"
            logger.info(
                "Rotating workspace-write task session task_id=%s worker=%s context=%s input=%s",
                task_id, worker, measured_context, total_input,
            )
            return None
        if mode == "read-only" and isinstance(usage, dict) and total_input >= _RO_SESSION_ROTATE_INPUT_TOKENS:
            meta["session_rebuilt_reason"] = "ro_session_usage_high"
            logger.info(
                "Rotating read-only task session task_id=%s worker=%s input=%s",
                task_id, worker, total_input,
            )
            return None
    return record


def _dispatch_bound_cli_impl(
    *,
    member: str,
    spec: dict[str, Any],
    specs: dict[str, dict[str, Any]],
    team: dict[str, Any],
    meta: dict[str, str],
    effective_prompt: str,
    executable: str,
    cwd: str,
    timeout_sec: int | None,
    model: str | None,
    effort: str | None,
    task_kind: str | None,
    transport_debug: bool,
    add_dirs: Sequence[str | Path] | None,
    allowed_tools: Sequence[str] | None,
    attach_paths: Sequence[str | Path] | None = None,
    env: dict[str, str],
    effective_max_chars: int,
    log_dir: Path | None,
    main_identity: tuple[str, str] | None,
    protocol: str,
    terminal: bool = False,
    fresh_session: bool = False,
    task_id: str | None = None,
    allow_cache: bool = False,
    task_profile: str | None = None,
    reviewer: str | None = None,
    raw_prompt: str | None = None,
    on_stdout_line: Callable[[str], None] | None = None,
    on_process_start: Callable[[int], None] | None = None,
    on_session: Callable[[str], None] | None = None,
    takeover_session: Callable[[], tuple[bool, str | None]] | None = None,
    on_lock_wait: Callable[[dict[str, Any]], None] | None = None,
    on_lock_acquired: Callable[[], None] | None = None,
) -> tuple[str, dict[str, Any] | None]:
    normalized_task_id = sessions.normalize_task_id(task_id)
    if not isinstance(fresh_session, bool):
        raise ValueError("fresh_session 必须为布尔值")
    key, scope = sessions.binding_scope(main_identity, member, spec, cwd) if main_identity else (None, {})
    mode = sessions.worker_mode(member, spec)
    role = spec.get("role") or ""
    worker_member = spec.get("member_id") or member
    try:
        adapter = get_adapter(protocol)
        with ExitStack() as locks:
            locks.enter_context(sessions.task_dispatch_lock(normalized_task_id, member))
            if key is not None and normalized_task_id is None:
                locks.enter_context(sessions.session_lock(
                    key, task_id=None, member=member,
                    on_wait=on_lock_wait, on_acquired=on_lock_acquired,
                ))
            task_record = None
            if normalized_task_id is not None and not fresh_session:
                task_record = _select_dispatch_task_session(
                    normalized_task_id, worker=member, worker_member=worker_member, protocol=protocol,
                    mode=mode, cwd=cwd, meta=meta, role=role, task_kind=task_kind,
                )
            record = sessions.get_binding(key, scope) if key is not None else None
            resume_id = record.get("session_id") if record and record.get("status") != "invalid" else None
            rebuilt_reason = "fresh_session" if fresh_session else meta.get("session_rebuilt_reason")
            resume_file = None
            if task_record is not None:
                resume_id = task_record["session_id"]
                locks.enter_context(sessions.dispatch_session_lock(
                    protocol, resume_id, task_id=normalized_task_id, member=member,
                ))
                if adapter.requires_resume_file:
                    resume_file = adapter.find_resume_file(
                        resume_id, task_record, cwd=cwd, sessions=sessions,
                    )
            elif rebuilt_reason:
                resume_id = None
            elif record and sessions.is_valid_session_id(resume_id):
                bound_task = record.get("last_task_id")
                if normalized_task_id != bound_task and (normalized_task_id is not None or record.get("task_indexed")):
                    rebuilt_reason = f"task_id_changed:{bound_task or 'unset'}->{normalized_task_id or 'unset'}"
                    resume_id = None
                elif normalized_task_id and role and not record.get("role") and any(
                    row.get("role") for row in sessions.list_task_sessions(task_id=normalized_task_id, worker=member)
                ):
                    rebuilt_reason = "legacy_role_conflict"
                    resume_id = None
            current_resume = resume_id if sessions.is_valid_session_id(resume_id) else None
            if current_resume is not None and task_record is None:
                locks.enter_context(sessions.dispatch_session_lock(
                    protocol, current_resume, task_id=normalized_task_id, member=member,
                ))
                if role and not record.get("role") and sessions.get_binding(key, scope) != record:
                    current_resume = None
            if current_resume and on_session:
                on_session(current_resume)
            recover_pi = bool(adapter.supports_auto_recovery)
            recovery_code = None
            failed_pi_usage = None

            def persist(
                session_id: str, *, status: str = "completed",
                parsed: dict[str, Any] | None = None, error: str | None = None,
            ) -> None:
                parsed = parsed or {}
                usage = parsed.get("usage")
                if on_session:
                    on_session(session_id)
                measured_context = parsed.get("context_tokens")
                if not adapter.uses_parsed_context_tokens:
                    measured_context = sessions.explicit_context_tokens(usage)
                if normalized_task_id is not None:
                    path = resume_file if session_id == current_resume else None
                    if adapter.requires_resume_file and path is None:
                        path = adapter.find_session_file(session_id, None, sessions=sessions)
                    note = rebuilt_reason
                    if task_record is not None:
                        adopted = main_identity and task_record.get("owner_main") != {
                            "main_cli": main_identity[0], "main_session_id": main_identity[1],
                        }
                        note = "adopted" if adopted and status == "completed" else "resumed"
                    if recovery_code:
                        note = f"{note}; auto_resume:{recovery_code}" if note else f"auto_resume:{recovery_code}"
                    if status == "stopped":
                        note = "takeover_stopped"
                    sessions.record_task_session(
                        normalized_task_id, member=member, worker_member=worker_member,
                        protocol=protocol, mode=mode, cwd=cwd, session_id=session_id, role=role,
                        model=meta.get("model"), effort=meta.get("effective_effort"), status=status,
                        session_file=str(path) if path else None, prompt_chars=last_prompt_chars,
                        owner_main=main_identity if status == "completed" else None,
                        context_tokens=measured_context, error=error, note=note, usage=usage,
                    )
                if key is None:
                    return
                if status == "completed":
                    sessions.update_success(
                        key, scope, session_id, usage=usage, rebuilt_reason=rebuilt_reason,
                        task_id=normalized_task_id, clear_task_id=normalized_task_id is None,
                        context_tokens=measured_context, task_indexed=normalized_task_id is not None,
                    )
                elif task_record is None:
                    sessions.remember_session(
                        key, scope, session_id, error=error, rebuilt_reason=rebuilt_reason,
                        task_id=normalized_task_id, clear_task_id=normalized_task_id is None,
                        task_indexed=normalized_task_id is not None,
                    )

            def failed_resume(reason: str, parsed: dict[str, Any] | None = None):
                persist(current_resume, status="error", parsed=parsed if recover_pi else None, error=reason)
                parsed_sid = (parsed or {}).get("session_id")
                if on_session is not None and protocol in ("codex", "agy") and sessions.is_valid_session_id(parsed_sid):
                    on_session(parsed_sid)
                return f"[ERROR] {_strict_resume_error(current_resume, reason)}", (parsed or {}).get("usage")

            last_prompt_chars = len(effective_prompt)
            deadline = time.monotonic() + timeout_sec if recover_pi and timeout_sec is not None else None
            for attempt in range(2):
                fresh_id = str(uuid.uuid4()) if adapter.needs_fresh_session_id and not current_resume else None
                if fresh_id and on_session:
                    on_session(fresh_id)
                with tempfile.TemporaryDirectory(prefix="cowork-session-") as tmpdir:
                    output_file = str(Path(tmpdir) / "output.txt") if adapter.uses_output_file else None
                    session_spec = {
                        "protocol": protocol,
                        "resume_session_id": current_resume,
                        "resume_file": str(resume_file) if resume_file else None,
                        "new_session_id": fresh_id,
                        "output_file": output_file,
                    }
                    dispatch_prompt = (
                        _pi_recovery_prompt(recovery_code)
                        if recovery_code
                        else (raw_prompt if current_resume and raw_prompt is not None else effective_prompt)
                    )
                    last_prompt_chars = len(dispatch_prompt)
                    command, _ = build_cli_command(
                        member,
                        dispatch_prompt,
                        executable,
                        model,
                        effort,
                        task_kind=task_kind,
                        team=team,
                        _specs=specs,
                        add_dirs=add_dirs,
                        allowed_tools=allowed_tools,
                        attach_paths=attach_paths,
                        session=session_spec,
                    )
                    logger.info(
                        "dispatch_cli member=%s model=%s effort=%s cwd=%s session_key=%s protocol=%s resume=%s",
                        member,
                        meta["model"],
                        meta["effort"],
                        cwd,
                        key,
                        protocol,
                        bool(current_resume),
                    )
                    try:
                        run_timeout = timeout_sec
                        if recovery_code and deadline is not None:
                            run_timeout = deadline - time.monotonic()
                            if run_timeout <= 0:
                                raise subprocess.TimeoutExpired(command, timeout_sec)
                        res = _run_command(
                            command,
                            cwd=cwd,
                            env=env,
                            timeout_sec=run_timeout,
                            terminal=terminal,
                            terminal_label=member,
                            on_stdout_line=on_stdout_line,
                            on_process_start=on_process_start,
                        )
                    except subprocess.TimeoutExpired as exc:
                        reason = f"执行超时（>{timeout_sec}s）"
                        partial = adapter.parse_timeout_output(
                            exc.stdout, output_file=output_file, sessions=sessions,
                        )
                        if failed_pi_usage:
                            partial["usage"] = sessions.pi_usage([
                                {"usage": failed_pi_usage}, {"usage": partial.get("usage")},
                            ])
                        if task_record is not None:
                            return failed_resume(reason, partial)
                        session_hint = current_resume or fresh_id
                        if sessions.is_valid_session_id(session_hint):
                            persist(session_hint, status="timeout", parsed=partial, error=f"timeout>{timeout_sec}s")
                            reason += f"\n[session_id: {session_hint}]"
                        return f"[ERROR] {member} {reason}", partial.get("usage")
                    except Exception as exc:
                        if task_record is not None or recovery_code:
                            return failed_resume(f"启动 {member} 失败: {exc!r}", {"usage": failed_pi_usage})
                        return f"[ERROR] 启动 {member} 失败: {exc!r}", None
                    # A worker may handle SIGTERM gracefully and return zero.
                    if takeover_session is not None:
                        stopped, sid = takeover_session()
                        if stopped:
                            sid = sid or current_resume or fresh_id
                            if sessions.is_valid_session_id(sid):
                                persist(sid, status="stopped")
                            return f"[STOPPED] {member} 已停止后台，交由 Terminal 接管", failed_pi_usage
                    pi_error = None
                    if recover_pi:
                        parsed = adapter.parse_headless_output(
                            res.stdout, output_file=output_file, sessions=sessions,
                        )
                        pi_error = parsed.get("error")
                        if recover_pi and not pi_error and res.returncode > 0 and _pi_recovery_code(res.stderr):
                            pi_error = res.stderr.strip()
                        code = _pi_recovery_code(pi_error)
                        expected_sid = current_resume or fresh_id
                        parsed_sid = parsed.get("session_id")
                        if recover_pi and code and attempt == 0 and res.returncode >= 0 and (
                            parsed_sid in (None, expected_sid) and (deadline is None or time.monotonic() < deadline)
                        ):
                            try:
                                if current_resume is None:
                                    locks.enter_context(sessions.dispatch_session_lock(
                                        protocol, expected_sid, task_id=normalized_task_id, member=member,
                                    ))
                                path = _pi_resume_file(expected_sid, task_record or {}, cwd)
                                last_user = next((
                                    message for message in reversed(_pi_session_messages(path))
                                    if message.get("role") == "user"
                                ), {})
                                if not _prompt_matches(_pi_message_text(last_user), _squash_text(dispatch_prompt)):
                                    raise ValueError("Pi 会话未记录当前派单提示")
                            except (ValueError, OSError) as exc:
                                logger.warning("Pi recovery skipped task_id=%s code=%s reason=%s", normalized_task_id, code, exc)
                            else:
                                current_resume, resume_file = expected_sid, path
                                recovery_code, failed_pi_usage = code, parsed.get("usage")
                                logger.info("Pi auto resume task_id=%s session=%s code=%s", normalized_task_id, current_resume, code)
                                continue
                        if failed_pi_usage:
                            parsed["usage"] = sessions.pi_usage([
                                {"usage": failed_pi_usage}, {"usage": parsed.get("usage")},
                            ])
                        if recovery_code and res.returncode == 0 and not pi_error and not parsed_sid:
                            return failed_resume("worker 未返回可核验的 session_id", parsed)
                        if recovery_code and parsed_sid not in (None, expected_sid):
                            return failed_resume(f"返回不同 session_id: {parsed_sid}", parsed)
                        if recover_pi and pi_error:
                            if current_resume is not None and parsed_sid not in (None, current_resume):
                                return failed_resume(f"返回不同 session_id: {parsed_sid}", parsed)
                            persist(expected_sid, status="error", parsed=parsed, error=pi_error)
                            reason = _strict_resume_error(expected_sid, pi_error) if current_resume else pi_error
                            err_msg = _maybe_auto_cooldown(
                                member,
                                f"[ERROR] {member} {reason}\n[session_id: {expected_sid}]",
                                team=team,
                                raw_texts=_structured_cooldown_texts(
                                    protocol, res.stdout, res.stderr, pi_error=pi_error,
                                ),
                                include_error_output=False,
                                task_kind=task_kind,
                                reviewer=reviewer,
                            )
                            return err_msg, parsed.get("usage")
                    if res.returncode == 0:
                        if not recover_pi:
                            parsed = adapter.parse_headless_output(
                                res.stdout, output_file=output_file, sessions=sessions,
                            )
                        parsed_sid = parsed.get("session_id")
                        if task_record is not None:
                            if parsed_sid and parsed_sid != current_resume:
                                return failed_resume(f"返回不同 session_id: {parsed_sid}", parsed)
                            if parsed.get("error"):
                                err_msg, err_usage = failed_resume(parsed["error"], parsed)
                                err_msg = _maybe_auto_cooldown(
                                    member, err_msg, team=team,
                                    raw_texts=_structured_cooldown_texts(
                                        protocol, res.stdout, res.stderr, parsed_error=parsed.get("error"),
                                    ),
                                    include_error_output=False,
                                    task_kind=task_kind,
                                    reviewer=reviewer,
                                )
                                return err_msg, err_usage
                            if not parsed_sid:
                                return failed_resume("worker 未返回可核验的 session_id", parsed)
                        if parsed.get("error"):
                            if on_session is not None and protocol in ("codex", "agy") and sessions.is_valid_session_id(parsed_sid):
                                on_session(parsed_sid)
                            err_msg = _maybe_auto_cooldown(
                                member,
                                f"[ERROR] {member} {parsed['error']}",
                                team=team,
                                raw_texts=_structured_cooldown_texts(
                                    protocol, res.stdout, res.stderr, parsed_error=parsed.get("error"),
                                ),
                                include_error_output=False,
                                task_kind=task_kind,
                                reviewer=reviewer,
                            )
                            return err_msg, parsed.get("usage")
                        out = str(parsed.get("text") or "").strip() or "(执行完成，无标准输出)"
                        guard_error = _annotation_output_error(
                            out, member=member, task_kind=task_kind, team=team,
                        )
                        session_id = parsed_sid or current_resume or fresh_id
                        if guard_error:
                            if sessions.is_valid_session_id(session_id):
                                persist(session_id, status="error", parsed=parsed, error=guard_error)
                            return guard_error, parsed.get("usage")
                        if sessions.is_valid_session_id(session_id):
                            persist(session_id, parsed=parsed)
                        elif normalized_task_id is not None:
                            return f"[ERROR] {member} 未返回会话 ID，无法登记任务会话", parsed.get("usage")
                        if adapter.appends_session_suffix and sessions.is_valid_session_id(session_id):
                            out = f"{out}\n\n[session_id: {session_id}]"
                        return (
                            _spill_long_output(out, label=member, max_chars=effective_max_chars, log_dir=log_dir),
                            parsed.get("usage"),
                        )
                    if task_record is not None or recovery_code:
                        reason = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()[:300]
                        err_msg, err_usage = failed_resume(f"exit={res.returncode} {reason}".strip(), parsed if recovery_code else None)
                        err_msg = _maybe_auto_cooldown(
                            member,
                            err_msg,
                            team=team,
                            raw_texts=_structured_cooldown_texts(
                                protocol, res.stdout, res.stderr, pi_error=pi_error,
                            ),
                            include_error_output=False,
                            task_kind=task_kind,
                            reviewer=reviewer,
                        )
                        return err_msg, err_usage
                    if (
                        current_resume
                        and attempt == 0
                        and sessions.is_resume_failure(res.returncode, res.stdout, res.stderr)
                    ):
                        reason = (
                            ((res.stderr or "") + "\n" + (res.stdout or "")).strip()[:300]
                            or f"exit={res.returncode}"
                        )
                        if key is not None:
                            sessions.mark_invalid(key, reason, rebuilt_reason=rebuilt_reason, scope=scope)
                        logger.warning(
                            "dispatch_cli session resume failed; rebuilding key=%s member=%s reason=%s",
                            key,
                            member,
                            reason,
                        )
                        current_resume = None
                        rebuilt_reason = "resume_failed: " + reason
                        continue
                    failed_session_id = current_resume or fresh_id
                    if adapter.persists_failed_session_id and sessions.is_valid_session_id(failed_session_id):
                        persist(failed_session_id, status="error", error=f"exit={res.returncode}")
                    if transport_debug:
                        err_out = (
                            f"[ERROR] {member} exit={res.returncode}\n"
                            + _transport_summary(res.stderr)
                        )
                    else:
                        err_out = (
                            f"[ERROR] {member} exit={res.returncode}\n"
                            f"--- STDOUT ---\n{res.stdout}\n--- STDERR ---\n{res.stderr}"
                        )
                    spilled = _spill_long_output(
                        err_out,
                        label=f"{member}-err",
                        max_chars=effective_max_chars,
                        log_dir=log_dir,
                    )
                    spilled = _maybe_auto_cooldown(
                        member,
                        spilled,
                        team=team,
                        raw_texts=_structured_cooldown_texts(
                            protocol, res.stdout, res.stderr, pi_error=pi_error,
                        ),
                        include_error_output=False,
                        task_kind=task_kind,
                        reviewer=reviewer,
                    )
                    return spilled, None
            return f"[ERROR] {member} 会话续接失败并已重建后仍失败", None
    except (ValueError, OSError) as exc:
        return f"[ERROR] 会话绑定失败: {exc}", None




def _fallback_hint_for_dispatch(
    member: str,
    *,
    team: dict[str, Any] | None,
    task_kind: str | None = None,
    reviewer: str | None = None,
    author: str | None = None,
) -> str:
    """Compute cross-family fallback channels excluding counterpart role's family."""
    resolved_team = load_team() if team is None else team
    exclude_members: list[str] = []
    exclude_families: list[str] = []
    for counterpart in (reviewer, author):
        if isinstance(counterpart, str) and counterpart.strip():
            try:
                cid = resolve_member_id(counterpart, resolved_team)
                exclude_members.append(cid)
                fam = (resolved_team.get("members", {}).get(cid) or {}).get("family")
                if isinstance(fam, str) and fam.strip():
                    exclude_families.append(fam)
            except ValueError:
                pass
    return quota.format_fallback_hint(
        member,
        task_kind=task_kind,
        exclude_families=exclude_families,
        exclude_members=exclude_members,
        team=resolved_team,
    )


_PI_RESET_AT_RE = re.compile(
    r"^(?:20\d{2}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"
    r"|\d{1,2}:\d{2}(?:\s*(?:am|pm))?)$",
    re.IGNORECASE,
)
_PI_RETRY_DURATION_RE = re.compile(
    r"^(?:\d+\s*(?:days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\s*)+$",
    re.IGNORECASE,
)


_PI_RESET_KEYS = ("reset_at", "resetAt", "resets_at", "resetsAt", "reset")
_PI_RETRY_KEYS = ("retry_after", "retryAfter", "retry_after_seconds", "retryAfterSeconds", "retryDelay")


def _pi_trusted_reset_hint(mapping: dict[str, Any], *, _allow_details: bool = True) -> str | None:
    for key in (*_PI_RESET_KEYS, *_PI_RETRY_KEYS):
        val = mapping.get(key)
        if key in _PI_RETRY_KEYS and isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            return f"Try again in {int(val)} seconds"
        if isinstance(val, str) and (raw := val.strip()):
            if key in _PI_RETRY_KEYS and raw.isdigit() and int(raw) > 0:
                return f"Try again in {raw} seconds"
            if _PI_RESET_AT_RE.fullmatch(raw):
                return f"Resets at {raw}"
            if _PI_RETRY_DURATION_RE.fullmatch(raw):
                return f"Try again in {raw}"
    if _allow_details and isinstance(details := mapping.get("details"), list):
        for item in details:
            if isinstance(item, dict) and (hint := _pi_trusted_reset_hint(item, _allow_details=False)):
                return hint
    return None


def _pi_terminal_error_text(event: dict[str, Any]) -> str | None:
    if event.get("type") != "error":
        return None
    status_parts: list[str] = []
    messages: list[str] = []
    reset_hint: str | None = None
    raw_error = event.get("error")
    if isinstance(raw_error, str) and raw_error.strip():
        messages.append(raw_error.strip())
    elif isinstance(raw_error, dict):
        nested = raw_error.get("error")
        dicts = [raw_error, nested] if isinstance(nested, dict) else [raw_error]
        for obj in dicts:
            status_val = next(
                (obj.get(k) for k in ("status", "code", "statusCode") if obj.get(k) is not None),
                None,
            )
            if not isinstance(status_val, bool) and status_val in (429, "429") and "status=429" not in status_parts:
                status_parts.append("status=429")
            elif (
                isinstance(status_val, str)
                and status_val.strip().upper() == "RESOURCE_EXHAUSTED"
                and "RESOURCE_EXHAUSTED" not in status_parts
            ):
                status_parts.append("RESOURCE_EXHAUSTED")
            for key in ("errorMessage", "message"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip() and val.strip() not in messages:
                    messages.append(val.strip())
            reset_hint = reset_hint or _pi_trusted_reset_hint(obj)
        if isinstance(nested, str) and nested.strip() and nested.strip() not in messages:
            messages.append(nested.strip())
    if not messages:
        for key in ("errorMessage", "message"):
            val = event.get(key)
            if isinstance(val, str) and val.strip():
                messages.append(val.strip())
                break
    parts = [*status_parts, *messages]
    if not parts:
        return None
    reset_hint = reset_hint or _pi_trusted_reset_hint(event)
    if reset_hint:
        parts.append(reset_hint)
    return " ".join(parts)


def _pi_cooldown_texts(
    stdout: str | None,
    stderr: str | None,
    *,
    pi_error: str | None = None,
) -> tuple[str | None, ...]:
    """Return only trusted provider error texts for Pi/gemini_pi cooldown checks."""
    if pi_error and pi_error not in ("error", "aborted"):
        return (pi_error, stderr)
    stdout_text = stdout or ""
    if not stdout_text:
        return (pi_error, stderr) if pi_error else (stderr,)
    events = sessions._parse_json_events(stdout_text)
    if not events:
        return (pi_error, stdout_text, stderr) if pi_error else (stdout_text, stderr)
    terminal_error = _pi_terminal_error_text(events[-1])
    if terminal_error:
        return (terminal_error, stderr)
    return (pi_error, stderr) if pi_error else (stderr,)


_NON_ERROR_EVENT_TYPES = frozenset({
    "tool_result", "tool_use", "tool_call", "tool", "user", "system",
    "progress", "assistant", "step_start", "step_end", "turn_start", "turn_end", "thinking",
})
_NON_ERROR_EVENT_ROLES = frozenset({"tool", "user"})
_ERROR_DICT_SCALAR_KEYS = (
    "status", "code", "statusCode", "type", "message", "errorMessage", "detail", "reason",
)


def _extract_error_dict_text(obj: dict[str, Any], *, _depth: int = 0) -> list[str]:
    if _depth > 4:
        return []
    parts: list[str] = []
    for key in _ERROR_DICT_SCALAR_KEYS:
        val = obj.get(key)
        if isinstance(val, bool) or val is None:
            continue
        if isinstance(val, (str, int, float)):
            text = str(val).strip()
            if text and text not in parts:
                parts.append(text)
    nested = obj.get("error")
    if isinstance(nested, dict):
        for item in _extract_error_dict_text(nested, _depth=_depth + 1):
            if item not in parts:
                parts.append(item)
    elif isinstance(nested, str) and nested.strip() and nested.strip() not in parts:
        parts.append(nested.strip())
    return parts


def _extract_event_text_fields(event: dict[str, Any]) -> list[str]:
    extras: list[str] = []
    for key in ("message", "result", "text"):
        val = event.get(key)
        if isinstance(val, str):
            text = val.strip()
            if text and text not in extras:
                extras.append(text)
    return extras


def _extract_event_error_fragment(event: dict[str, Any]) -> str | None:
    if not isinstance(event, dict):
        return None
    raw_type = event.get("type")
    ev_type = raw_type.strip().lower() if isinstance(raw_type, str) else ""
    raw_role = event.get("role")
    ev_role = raw_role.strip().lower() if isinstance(raw_role, str) else ""
    if ev_type in _NON_ERROR_EVENT_TYPES or ev_role in _NON_ERROR_EVENT_ROLES:
        return None
    if ev_type == "final":
        reason = event.get("reason")
        parts: list[str] = []
        if isinstance(reason, dict):
            if reason.get("kind") == "completed":
                return None
            parts.extend(_extract_error_dict_text(reason))
        elif isinstance(reason, str):
            text = reason.strip()
            if not text or text.lower() == "completed":
                return None
            parts.append(text)
        else:
            return None
        for item in _extract_event_text_fields(event):
            if item not in parts:
                parts.append(item)
        return " ".join(parts) if parts else None
    if ev_type in ("error", "failed", "turn.failed") or event.get("is_error") is True:
        parts = _extract_error_dict_text(event)
        for item in _extract_event_text_fields(event):
            if item not in parts:
                parts.append(item)
        return " ".join(parts) if parts else None
    err = event.get("error")
    if isinstance(err, dict):
        parts = _extract_error_dict_text(err)
        return " ".join(parts) if parts else None
    if isinstance(err, str) and err.strip():
        return err.strip()
    return None


def _structured_cooldown_texts(
    protocol: str | None,
    stdout: str | None,
    stderr: str | None,
    *,
    parsed_error: str | None = None,
    pi_error: str | None = None,
) -> tuple[str | None, ...]:
    if protocol == "pi":
        return _pi_cooldown_texts(stdout, stderr, pi_error=pi_error)
    if protocol in ("grok", "claude", "codex", "agy", "codebuddy", "deepseek"):
        parts: list[str] = []
        if isinstance(parsed_error, str) and parsed_error.strip():
            parts.append(parsed_error.strip())
        stdout_text = stdout or ""
        for raw_line in stdout_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                parts.append(line)
                continue
            if isinstance(obj, dict):
                fragment = _extract_event_error_fragment(obj)
                if fragment:
                    parts.append(fragment)
        if isinstance(stderr, str) and stderr.strip():
            parts.append(stderr.strip())
        return tuple(parts)
    return (parsed_error, stdout, stderr)


def _normalize_deepseek_rw_file_modes(cwd: str, *, started_at: float | None = None) -> None:
    import stat

    root = Path(cwd)
    try:
        proc = subprocess.Popen(
            ["git", "-C", str(root), "status", "--porcelain", "-uall", "-z"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"),
        )
        raw, _ = proc.communicate(timeout=10)
    except Exception:
        return
    if proc.returncode != 0 or not raw:
        return
    entries = raw.split(b"\x00")
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4 or entry[2:3] != b" ":
            continue
        status = entry[:2]
        rel_bytes = entry[3:]
        if b"R" in status or b"C" in status:
            i += 1
        if not rel_bytes:
            continue
        rel_text = os.fsdecode(rel_bytes)
        rel_path = Path(rel_text)
        if rel_path.is_absolute() or ".." in rel_path.parts or not rel_path.parts:
            continue
        if any(part in (".git", "state") for part in rel_path.parts[:-1]) or rel_path.parts[0] in (".git", "state"):
            continue
        name_lower = rel_path.name.lower()
        if (
            name_lower.startswith(".env")
            or name_lower.endswith((".pem", ".key", ".p12", ".jks"))
            or name_lower.startswith(("id_rsa", "id_ed25519"))
            or any(token in name_lower for token in ("token", "secret", "credential", "password"))
        ):
            continue
        target = root / rel_path
        try:
            st = os.lstat(target)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600:
            continue
        if started_at is not None and st.st_mtime < started_at - 1.0:
            continue
        try:
            os.chmod(target, 0o644)
        except OSError:
            pass


def _maybe_auto_cooldown(
    member: str,
    error_output: str,
    *,
    team: dict[str, Any] | None,
    raw_texts: Sequence[str | None] = (),
    include_error_output: bool = True,
    task_kind: str | None = None,
    reviewer: str | None = None,
    author: str | None = None,
) -> str:
    """Auto-record a cross-session cooldown when a failed dispatch hits 429 / usage limit."""
    candidates = (error_output, *raw_texts) if include_error_output else raw_texts
    parts = [part for part in candidates if isinstance(part, str) and part.strip()]
    if not parts:
        return error_output
    combined = "\n".join(parts)
    try:
        recorded = quota.auto_record_cooldown(member, combined, team=team)
    except Exception as exc:
        logger.warning("auto_cooldown failed member=%s err=%s", member, exc)
        return error_output
    if not recorded:
        return error_output
    logger.warning(
        "auto_cooldown recorded member=%s reset_at=%s reason=%s",
        recorded["member"],
        recorded["reset_at"],
        recorded["reason"],
    )
    notice = (
        f"\n[auto-cooldown: 已自动登记 {recorded['member']} 冷却至 {recorded['reset_at']}，"
        "跨会话派单将立即拦截]"
    )
    fallback = _fallback_hint_for_dispatch(
        recorded["member"],
        team=team,
        task_kind=task_kind,
        reviewer=reviewer,
        author=author,
    )
    return error_output + notice + fallback


def _maybe_record_auto_cooldown(member, error_output, **kwargs):
    return _maybe_auto_cooldown(member, error_output, **kwargs)


def _pi_session_messages(path: Path) -> list[dict[str, Any]]:
    return pi_adapter.pi_session_messages(path)



def _pi_message_text(message: dict[str, Any]) -> str:
    return pi_adapter.pi_message_text(message)



def _pi_message_has_tool_call(message: dict[str, Any]) -> bool:
    return pi_adapter.pi_message_has_tool_call(message)



def _content_text(content: Any) -> str:
    return adapter_base.content_text(content)



def _jsonl_rows(path: Path) -> list[dict[str, Any]]:
    return adapter_base.jsonl_rows(path)




def _interactive_command(
    protocol: str,
    *,
    executable: str | None,
    meta: dict[str, Any],
    cwd: str,
    session_id: str,
    resume: bool = False,
    resume_file: Path | None = None,
) -> str:
    try:
        adapter = get_adapter(protocol)
    except ValueError as exc:
        raise ValueError(f"不支持交互终端协议的成员: {protocol!r}") from exc
    if protocol == "pi":
        pi_bin = resolve_bin("pi", default_path="~/.local/bin/pi") or shutil.which("pi")
        if not pi_bin:
            raise ValueError("未找到 pi 可执行文件，无法打开交互式终端")
        executable = str(pi_bin)
    elif protocol == "deepseek" and not executable:
        executable = resolve_bin("deepseek", default_path="/usr/local/bin/deepseek") or "deepseek"
    return adapter.build_interactive_command(
        executable=executable, meta=meta, cwd=cwd, session_id=session_id,
        resume=resume, resume_file=resume_file,
    )



def _find_task_session_file(protocol: str, session_id: str, entry: dict[str, Any] | None = None) -> Path | None:
    sessions.validate_session_id(session_id)
    try:
        adapter = get_adapter(protocol)
    except ValueError:
        if isinstance(entry, dict) and isinstance(entry.get("session_file"), str) and entry["session_file"]:
            path = Path(entry["session_file"])
            try:
                return path.resolve() if path.is_file() else None
            except OSError:
                return None
        return None
    return adapter.find_session_file(session_id, entry, sessions=sessions)



def _agy_resume_file(session_id: str) -> Path:
    return agy_adapter.agy_resume_file(session_id, sessions=sessions)



def _pi_resume_file(session_id: str, entry: dict[str, Any], cwd: str) -> Path:
    return pi_adapter.pi_resume_file(session_id, entry, cwd, sessions=sessions)



def _squash_text(text: Any) -> str:
    return adapter_base.squash_text(text)



def _prompt_matches(text: Any, prompt_squash: str) -> bool:
    return adapter_base.prompt_matches(text, prompt_squash)




def _dispatch_deepseek_headless(
    member: str,
    command: list[str],
    instruction: str,
    *,
    cwd: str,
    timeout_sec: int | None,
    team: dict[str, Any],
    meta: dict[str, str],
    task_kind: str | None,
    task_profile: str | None,
    task_id: str | None,
    fresh_session: bool,
    allow_cache: bool = False,
    effective_max_chars: int,
    log_dir: Path | None,
    source: str,
    budget_attempt_id: str | None,
    role: str | None = None,
    reviewed_attempt_id: str | None = None,
    reviewed_files: Sequence[str | Path] | None = None,
    main_identity: tuple[str, str] | None = None,
    reviewer: str | None = None,
    author: str | None = None,
    raw_prompt: str | None = None,
    on_stdout_line: Callable[[str], None] | None = None,
) -> str:
    try:
        if not isinstance(fresh_session, bool):
            raise ValueError("fresh_session 必须为布尔值")
        task_id = sessions.normalize_task_id(task_id)
        mode = meta["permission_mode"]
        role = dispatch_role(member, task_kind, reviewer, source, role)
        with ExitStack() as locks:
            locks.enter_context(sessions.task_dispatch_lock(task_id, member))
            resume_id = None
            if task_id is not None and not fresh_session:
                record = _select_dispatch_task_session(
                    task_id, worker=member, worker_member="deepseek", protocol="deepseek",
                    mode=mode, cwd=cwd, meta=meta, role=role, task_kind=task_kind,
                )
                if record is not None:
                    resume_id = record["session_id"]
                    locks.enter_context(sessions.dispatch_session_lock(
                        "deepseek", resume_id, task_id=task_id, member=member,
                    ))
                    # The launcher must consume --patch before any headless app options.
                    permission_index = command.index("--permission-mode")
                    command[permission_index:permission_index] = ["--session-id", resume_id]

            rebuilt_reason = "fresh_session" if fresh_session else meta.get("session_rebuilt_reason")
            attempt_id = _budget_begin(
                member, team, prompt=instruction, meta=meta,
                task_kind=task_kind, task_profile=task_profile, source=source,
                task_id=task_id, attempt_id=budget_attempt_id,
                role=role, reviewed_attempt_id=reviewed_attempt_id, reviewed_files=reviewed_files,
            )
            started = time.perf_counter()
            started_wall = time.time()
            discovered: dict[str, str | None] = {"session_id": resume_id}
            _monitor_call(
                monitor.record_run_start,
                attempt_id,
                task_id=task_id,
                member=member,
                worker="deepseek",
                protocol="deepseek",
                role=role,
                model=meta.get("model"),
                effort=meta.get("effective_effort"),
                mode=mode,
                cwd=cwd,
                pid=os.getpid(),
                session_id=resume_id,
            )
            stream_handler = _stream_monitor_handler(
                attempt_id, "deepseek", discovered, on_stdout_line=on_stdout_line,
            )
            def _record_deepseek_pid(child_pid: int) -> None:
                _monitor_call(monitor.record_run_pid, attempt_id, child_pid)
            stdout = ""
            final_text = ""
            unknown_session = False
            annotation_blocked = False
            run_instruction = raw_prompt if resume_id and raw_prompt is not None else instruction
            try:
                result = _run_command(
                    command,
                    cwd=cwd,
                    env=subprocess_env(),
                    timeout_sec=timeout_sec,
                    input_text=run_instruction,
                    on_stdout_line=stream_handler,
                    on_process_start=_record_deepseek_pid,
                )
                stdout = result.stdout
                if _monitor_call(monitor.is_run_takeover, attempt_id):
                    outcome, error = "stopped", None
                    final_text = f"[STOPPED] {member} 已停止后台，交由 Terminal 接管"
                else:
                    _, final_text = _extract_deepseek_final_text(stdout, result.returncode)
                    guard_error = _annotation_output_error(
                        final_text, member=member, task_kind=task_kind, team=team,
                    )
                    if guard_error:
                        annotation_blocked = True
                        outcome, error, final_text = "error", guard_error, guard_error
                    elif result.returncode == 0:
                        outcome = _outcome_from_text(final_text)
                        error = None if outcome == "ok" else final_text
                    else:
                        outcome, error = "error", final_text
                if resume_id and error and (stderr := (result.stderr or "").strip()):
                    error = f"{error} {stderr[:300]}"
                    unknown_session = sessions.is_resume_failure(result.returncode, None, stderr)
            except subprocess.TimeoutExpired as exc:
                stdout = exc.stdout
                outcome, error = "timeout", f"timeout>{timeout_sec}s"
                final_text = f"[ERROR] DeepSeek 执行超时（>{timeout_sec}s）"
            except OSError as exc:
                outcome, error = "error", repr(exc)
                final_text = f"[ERROR] 启动 {command[0]} 失败: {exc}"
            except Exception as exc:
                outcome, error = "error", repr(exc)
                final_text = f"[ERROR] 启动 {command[0]} 失败: {exc!r}"

            ids, usage = sessions.parse_deepseek_session_output(stdout)
            monitor_session_id = discovered.get("session_id") or resume_id
            if ids and len(ids) == 1:
                monitor_session_id = next(iter(ids))
            if task_id is not None:
                session_id = resume_id
                if outcome == "stopped":
                    session_id = resume_id or monitor_session_id
                elif len(ids) > 1 or (resume_id and ids and ids != {resume_id}):
                    outcome, error = "error", "DeepSeek 返回的 sessionId 不一致"
                    final_text = f"[ERROR] {error}"
                    usage = {}
                elif ids:
                    session_id = next(iter(ids))
                elif outcome == "ok":
                    outcome, error = "error", "DeepSeek 未返回可核验的 sessionId，无法登记任务会话"
                    final_text = f"[ERROR] {error}"
                if resume_id and outcome not in ("ok", "stopped"):
                    final_text = f"[ERROR] {_strict_resume_error(resume_id, error or final_text)}"
                if session_id is not None:
                    try:
                        path = _find_task_session_file("deepseek", session_id)
                        status = "completed" if outcome == "ok" else outcome
                        if unknown_session and not ids:
                            status = "invalid"
                        sessions.record_task_session(
                            task_id, member=member, protocol="deepseek", worker_member="deepseek",
                            mode=mode, cwd=cwd, session_id=session_id, role=role, status=status,
                            model=meta["model"], effort=meta["effective_effort"],
                            session_file=str(path) if path else None, prompt_chars=len(run_instruction),
                            usage=usage or None, context_tokens=sessions.explicit_context_tokens(usage),
                            error=error, note="takeover_stopped" if outcome == "stopped" else (
                                "resumed" if resume_id else rebuilt_reason
                            ),
                            owner_main=main_identity,
                        )
                        monitor_session_id = session_id
                    except (ValueError, OSError) as exc:
                        if outcome == "ok":
                            outcome = "error"
                        error = f"DeepSeek 任务会话 {session_id} 登记失败: {exc}"
                        final_text = f"{final_text}\n[ERROR] {error}" if final_text.startswith("[ERROR]") else f"[ERROR] {error}"

            _budget_finish(
                attempt_id, outcome=outcome, output=final_text,
                duration_ms=(time.perf_counter() - started) * 1000, error=error,
                usage=usage or None,
                session_id=monitor_session_id,
            )
            _monitor_call(
                monitor.record_run_end,
                attempt_id,
                outcome=outcome,
                duration_ms=(time.perf_counter() - started) * 1000,
                session_id=monitor_session_id,
                usage=usage or None,
                error=error,
            )
            spilled = _spill_long_output(
                final_text, label=member, max_chars=effective_max_chars, log_dir=log_dir,
            )
            if mode == "workspace-write" and outcome != "stopped":
                _normalize_deepseek_rw_file_modes(cwd, started_at=started_wall)
            if outcome == "error" and not annotation_blocked:
                spilled = _maybe_auto_cooldown(
                    "deepseek", spilled, team=team,
                    raw_texts=_structured_cooldown_texts(
                        "deepseek", stdout, None, parsed_error=error,
                    ),
                    include_error_output=False,
                    task_kind=task_kind,
                    reviewer=reviewer,
                    author=author,
                )
            return spilled
    except (ValueError, OSError) as exc:
        return f"[ERROR] {exc}"




def _prepare_deepseek_execution(
    team: dict[str, Any],
    raw_prompt: str,
    *,
    task_kind: str | None,
    read_only: bool,
    skip_standard_prompt: bool,
    reviewer: str | None = None,
    author: str | None = None,
    role: str | None = None,
    before_finalize: Callable[[str], str] | None = None,
) -> tuple[str | None, str | None, str | None]:
    try:
        quota.check_available("deepseek", team=team)
    except ValueError as exc:
        hint = _fallback_hint_for_dispatch(
            "deepseek", team=team, task_kind=task_kind, reviewer=reviewer, author=author,
        )
        return None, None, f"[ERROR] {exc}{hint}"
    spec = _deepseek_spec(team)
    executable = resolve_bin(spec["executable"], default_path=spec["default_path"])
    if not executable:
        return None, None, "[ERROR] 未找到 deepseek 可执行文件"
    if before_finalize is not None:
        raw_prompt = before_finalize(raw_prompt)
    instruction = _deepseek_instruction(raw_prompt)
    try:
        instruction = _finalize_dispatch_prompt(
            "deepseek",
            instruction,
            task_kind=task_kind,
            read_only=read_only,
            skip_standard_prompt=skip_standard_prompt,
            role=role,
            team=team,
        )
    except ValueError as exc:
        return None, None, f"[ERROR] {exc}"
    return executable, instruction, None


def _dispatch_deepseek_channel(
    member: str,
    prompt: str,
    *,
    allow_health_override: bool = False,
    cwd: str,
    timeout_sec: int | None,
    model: str | None,
    effort: str | None,
    reviewer: str | None,
    task_kind: str | None,
    platform: str,
    fallback_reason: str | None,
    fallback_evidence: str | Path | None,
    channel_fallback_reason: str | None,
    chatgpt_web_evidence: str | Path | None,
    add_dirs: Sequence[str | Path] | None,
    allowed_tools: Sequence[str] | None,
    attach_paths: Sequence[str | Path] | None = None,
    skip_standard_prompt: bool,
    allow_self_cli: bool,
    max_return_chars: int | None,
    log_dir: Path | None,
    context_files: Sequence[str] | None,
    include_diff: bool,
    main_cli: str | None,
    main_session_id: str | None,
    main_identity: tuple[str, str] | None = None,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
    allow_rework_override: bool = False,
    fresh_session: bool = False,
    allow_cache: bool = False,
    task_id: str | None = None,
    role: str | None = None,
    reviewed_attempt_id: str | None = None,
    reviewed_files: Sequence[str | Path] | None = None,
    _budget_attempt_id: str | None = None,
) -> str:
    try:
        team, _specs, _command, meta = validate_cli_dispatch(
            member,
            prompt, role=role, allow_rework_override=allow_rework_override,
            task_id=task_id,
            fresh_session=fresh_session,
            allow_health_override=allow_health_override,
            terminal=False,
            timeout_sec=timeout_sec,
            model=model,
            effort=effort,
            reviewer=reviewer,
            task_profile=task_profile, difficulty=difficulty, risk=risk,
            long_context=long_context, reasoning_insufficient=reasoning_insufficient,
            same_hypothesis_failures=same_hypothesis_failures,
            task_kind=task_kind,
            platform=platform,
            fallback_reason=fallback_reason,
            fallback_evidence=fallback_evidence,
            channel_fallback_reason=channel_fallback_reason,
            chatgpt_web_evidence=chatgpt_web_evidence,
            add_dirs=add_dirs,
            allowed_tools=allowed_tools,
            attach_paths=attach_paths,
            allow_self_cli=allow_self_cli,
            context_files=context_files,
            include_diff=include_diff,
            main_cli=main_cli,
            main_session_id=main_session_id,
        )
        effective_max_chars = _resolve_max_return_chars(max_return_chars, team)
        packed_prompt = _build_packed_prompt(
            prompt,
            context_files=context_files,
            include_diff=include_diff,
            cwd=cwd,
        )
    except (ReworkCircuitOpen, HealthCircuitOpen):
        raise
    except ValueError as exc:
        return f"[ERROR] {exc}"

    mode = _deepseek_channel_permission_mode(member, team)
    deepseek_raw_prompt = packed_prompt

    def _append_diff_stat(candidate: str) -> str:
        nonlocal deepseek_raw_prompt
        if not task_id:
            return candidate
        updated = _append_review_diff_stat(
            candidate,
            role=role,
            context_files=context_files,
            include_diff=include_diff,
            skip_standard_prompt=skip_standard_prompt,
            cwd=cwd,
            task_id=task_id,
        )
        deepseek_raw_prompt = updated
        return updated

    executable, instruction, err = _prepare_deepseek_execution(
        team, packed_prompt, task_kind=task_kind, read_only=(mode == "read-only"),
        skip_standard_prompt=skip_standard_prompt, reviewer=reviewer, role=role,
        before_finalize=_append_diff_stat,
    )
    if err is not None:
        return err
    assert executable is not None and instruction is not None
    try:
        validate_prompt_budget(meta["model"], instruction)
    except ValueError as exc:
        return f"[ERROR] {exc}"

    command = _deepseek_headless_command(executable, meta)
    logger.info(
        "dispatch_cli member=%s model=%s effort=%s mode=%s cwd=%s",
        member,
        meta["model"],
        meta["effort"],
        mode,
        cwd,
    )
    return _dispatch_deepseek_headless(
        member, command, instruction, cwd=cwd, timeout_sec=timeout_sec,
        team=team, meta=meta, task_kind=task_kind, task_profile=task_profile,
        task_id=task_id, fresh_session=fresh_session, allow_cache=allow_cache,
        effective_max_chars=effective_max_chars, log_dir=log_dir,
        role=role, reviewed_attempt_id=reviewed_attempt_id, reviewed_files=reviewed_files,
        source="dispatch_cli_deepseek", budget_attempt_id=_budget_attempt_id,
        main_identity=main_identity,
        reviewer=reviewer,
        raw_prompt=deepseek_raw_prompt,
    )


def dispatch_cli(
    member: str,
    prompt: str,
    cwd: str = DEFAULT_CWD,
    timeout_sec: int | None = None,
    model: str | None = None,
    effort: str | None = None,
    *,
    allow_health_override: bool = False,
    transport_debug: bool = False,
    reviewer: str | None = None,
    task_kind: str | None = None,
    platform: str = "generic",
    fallback_reason: str | None = None,
    fallback_evidence: str | Path | None = None,
    channel_fallback_reason: str | None = None,
    chatgpt_web_evidence: str | Path | None = None,
    add_dirs: Sequence[str | Path] | None = None,
    allowed_tools: Sequence[str] | None = None,
    attach_paths: Sequence[str | Path] | None = None,
    skip_standard_prompt: bool = False,
    allow_cache: bool = False,
    terminal: bool = False,
    allow_self_cli: bool = False,
    max_return_chars: int | None = None,
    log_dir: Path | None = None,
    context_files: Sequence[str] | None = None,
    include_diff: bool = False,
    main_cli: str | None = None,
    main_session_id: str | None = None,
    _background: bool = False,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
    allow_rework_override: bool = False,
    fresh_session: bool = False,
    task_id: str | None = None,
    role: str | None = None,
    review_scope: str | None = None,
    reviewed_attempt_id: str | None = None,
    reviewed_files: Sequence[str | Path] | None = None,
    _budget_attempt_id: str | None = None,
) -> str:
    role = dispatch_role(member, task_kind, reviewer, "dispatch_cli", role, allowed_tools)
    try:
        fresh_session, prompt = review_policy(role, risk, review_scope, fresh_session, prompt)
    except ValueError as exc:
        return f"[ERROR] {exc}"
    if member in DEEPSEEK_CHANNELS and terminal is False:
        try:
            explicit_main_identity = sessions.normalize_main_identity(main_cli, main_session_id)
            deepseek_main_identity = explicit_main_identity or (
                None if _background else sessions.get_active_main()
            )
        except ValueError as exc:
            return f"[ERROR] {exc}"
        return _dispatch_deepseek_channel(
            member,
            prompt,
            allow_health_override=allow_health_override,
            cwd=cwd,
            timeout_sec=timeout_sec,
            model=model,
            effort=effort,
            reviewer=reviewer,
            task_profile=task_profile, difficulty=difficulty, risk=risk,
            long_context=long_context, reasoning_insufficient=reasoning_insufficient,
            same_hypothesis_failures=same_hypothesis_failures,
            task_kind=task_kind,
            platform=platform,
            fallback_reason=fallback_reason,
            fallback_evidence=fallback_evidence,
            channel_fallback_reason=channel_fallback_reason,
            chatgpt_web_evidence=chatgpt_web_evidence,
            add_dirs=add_dirs,
            allowed_tools=allowed_tools,
            attach_paths=attach_paths,
            skip_standard_prompt=skip_standard_prompt,
            allow_self_cli=allow_self_cli,
            max_return_chars=max_return_chars,
            log_dir=log_dir,
            context_files=context_files,
            include_diff=include_diff,
            main_cli=main_cli,
            main_session_id=main_session_id,
            main_identity=deepseek_main_identity,
            allow_rework_override=allow_rework_override,
            fresh_session=fresh_session,
            allow_cache=allow_cache,
            task_id=task_id,
            role=role, reviewed_attempt_id=reviewed_attempt_id, reviewed_files=reviewed_files,
            _budget_attempt_id=_budget_attempt_id,
        )
    try:
        explicit_main_identity = sessions.normalize_main_identity(main_cli, main_session_id)
        main_identity = explicit_main_identity or (None if _background else sessions.get_active_main())
        team, specs, command, meta = validate_cli_dispatch(
            member, prompt, role=role, allow_rework_override=allow_rework_override,
            _entry=main_identity[0] if main_identity else "",
            allow_health_override=allow_health_override,
            terminal=terminal,
            timeout_sec=timeout_sec,
            model=model,
            effort=effort,
            task_profile=task_profile, difficulty=difficulty, risk=risk,
            long_context=long_context, reasoning_insufficient=reasoning_insufficient,
            same_hypothesis_failures=same_hypothesis_failures,
            fresh_session=fresh_session,
            task_id=task_id,
            reviewer=reviewer,
            task_kind=task_kind,
            platform=platform,
            fallback_reason=fallback_reason,
            fallback_evidence=fallback_evidence,
            channel_fallback_reason=channel_fallback_reason,
            chatgpt_web_evidence=chatgpt_web_evidence,
            add_dirs=add_dirs,
            allowed_tools=allowed_tools,
            attach_paths=attach_paths,
            allow_self_cli=allow_self_cli,
            context_files=context_files,
            include_diff=include_diff,
            main_cli=main_cli,
            main_session_id=main_session_id,
        )
        effective_max_chars = _resolve_max_return_chars(max_return_chars, team)
        prompt = _build_packed_prompt(
            prompt,
            context_files=context_files,
            include_diff=include_diff,
            cwd=cwd,
        )
    except (ReworkCircuitOpen, HealthCircuitOpen):
        raise
    except (ValueError, OSError) as exc:
        return f"[ERROR] {exc}"

    spec = specs[member]
    timeout_sec = _effective_timeout_sec(spec, timeout_sec)
    try:
        quota.check_available(member, team=team)
    except ValueError as exc:
        hint = _fallback_hint_for_dispatch(member, team=team, task_kind=task_kind, reviewer=reviewer)
        return f"[ERROR] {exc}{hint}"
    executable = resolve_bin(spec["executable"], default_path=spec["default_path"])
    if not executable:
        return f"[ERROR] 未找到可执行文件: {spec['default_path']}"
    if task_id:
        prompt = _append_review_diff_stat(
            prompt,
            role=role,
            context_files=context_files,
            include_diff=include_diff,
            skip_standard_prompt=skip_standard_prompt,
            cwd=cwd,
            task_id=task_id,
        )
    raw_prompt = prompt
    try:
        no_tools = (
            pi_adapter._is_pi_pure_text(task_kind, allowed_tools)
            if resolve_member_id(member, team) == "gemini_pi"
            else None
        )
        effective_prompt = _finalize_dispatch_prompt(
            member,
            prompt,
            task_kind=task_kind,
            read_only=True if meta.get("permission_mode") == "read-only" else None,
            skip_standard_prompt=skip_standard_prompt,
            no_tools=no_tools,
            role=role,
            team=team,
        )
    except ValueError as exc:
        return f"[ERROR] {exc}"
    if effective_prompt.lstrip().startswith("-"):
        return "[ERROR] 注入后的 prompt 不能以 '-' 开头"
    if effective_prompt != prompt:
        model_id = meta.get("model_id") or meta.get("model")
        if isinstance(model_id, str) and model_id:
            try:
                validate_prompt_budget(model_id, effective_prompt)
            except ValueError as exc:
                return f"[ERROR] {exc}"
    _adapter_for_cli_spec(spec).update_command_prompt(
        command, executable=executable, prompt=effective_prompt,
    )
    prompt = effective_prompt
    env = subprocess_env()
    if transport_debug and member == "codex_ro":
        env["RUST_LOG"] = ("warn,codex_api=debug,reqwest::connect=debug,"
                           "codex_models_manager=debug,codex_core::client=debug")
    if explicit_main_identity is not None and not _background:
        try:
            sessions.set_active_main(explicit_main_identity)
        except (ValueError, OSError) as exc:
            return f"[ERROR] 写入活动主会话失败: {exc}"
    protocol = sessions.protocol_for(spec)
    if protocol is not None and (main_identity is not None or task_id is not None):
        try:
            attempt_id = _budget_begin(
                member, team, prompt=effective_prompt, meta=meta,
                task_kind=task_kind, task_profile=task_profile, source="dispatch_cli_bound",
                task_id=task_id, attempt_id=_budget_attempt_id,
                role=role, reviewed_attempt_id=reviewed_attempt_id, reviewed_files=reviewed_files,
            )
        except (ValueError, OSError) as exc:
            return f"[ERROR] {exc}"
        started = time.perf_counter()
        result, dispatch_usage, bound_session_id = _dispatch_bound_cli(
            member=member,
            spec=spec,
            specs=specs,
            team=team,
            meta=meta,
            effective_prompt=effective_prompt,
            raw_prompt=raw_prompt,
            executable=executable,
            cwd=cwd,
            timeout_sec=timeout_sec,
            model=model,
            effort=effort,
            task_kind=task_kind,
            transport_debug=transport_debug,
            add_dirs=add_dirs,
            allowed_tools=allowed_tools,
            attach_paths=attach_paths,
            env=env,
            effective_max_chars=effective_max_chars,
            log_dir=log_dir,
            main_identity=main_identity,
            protocol=protocol,
            terminal=terminal,
            fresh_session=fresh_session,
            task_id=task_id,
            allow_cache=allow_cache,
            task_profile=task_profile,
            reviewer=reviewer, role=role,
            attempt_id=attempt_id,
        )
        _budget_finish(
            attempt_id,
            outcome=_outcome_from_text(result),
            output=result,
            duration_ms=(time.perf_counter() - started) * 1000,
            usage=dispatch_usage,
            session_id=bound_session_id,
        )
        return result
    if main_identity is not None and protocol is None:
        logger.warning("dispatch_cli member=%s has no session binding protocol; using one-shot", member)
    logger.info("dispatch_cli member=%s model=%s effort=%s cwd=%s", member, meta["model"], meta["effort"], cwd)
    try:
        attempt_id = _budget_begin(
            member, team, prompt=effective_prompt, meta=meta,
            task_kind=task_kind, task_profile=task_profile, source="dispatch_cli",
            task_id=task_id, attempt_id=_budget_attempt_id,
            role=role, reviewed_attempt_id=reviewed_attempt_id, reviewed_files=reviewed_files,
        )
    except (ValueError, OSError) as exc:
        return f"[ERROR] {exc}"
    started = time.perf_counter()
    one_shot_protocol = sessions.protocol_for(spec)
    discovered: dict[str, str | None] = {"session_id": None}
    _monitor_call(
        monitor.record_run_start,
        attempt_id,
        task_id=sessions.normalize_task_id(task_id),
        member=member,
        protocol=one_shot_protocol,
        worker=spec.get("member_id") or member,
        role=role,
        model=meta.get("model"),
        effort=meta.get("effective_effort"),
        mode=sessions.worker_mode(member, spec),
        cwd=cwd,
        pid=os.getpid(),
    )
    stream_handler = _stream_monitor_handler(
        attempt_id, one_shot_protocol, discovered,
    )
    def _record_oneshot_pid(child_pid: int) -> None:
        _monitor_call(monitor.record_run_pid, attempt_id, child_pid)

    def finish_monitor(outcome: str, *, error: str | None = None) -> None:
        _monitor_call(
            monitor.record_run_end,
            attempt_id,
            outcome=outcome,
            duration_ms=(time.perf_counter() - started) * 1000,
            session_id=discovered.get("session_id"),
            error=error,
        )

    try:
        res = _run_command(
            command,
            cwd=cwd,
            env=env,
            timeout_sec=timeout_sec,
            terminal=terminal,
            terminal_label=member,
            on_stdout_line=stream_handler,
            on_process_start=_record_oneshot_pid,
        )
    except subprocess.TimeoutExpired as exc:
        _budget_finish(
            attempt_id, outcome="timeout",
            duration_ms=(time.perf_counter() - started) * 1000,
            error=f"timeout>{timeout_sec}s",
            session_id=discovered.get("session_id"),
        )
        finish_monitor("timeout", error=f"timeout>{timeout_sec}s")
        message = f"[ERROR] {member} 执行超时（>{timeout_sec}s）"
        if member != "codex_ro":
            return message
        return codex_adapter.format_timeout_message(
            member, timeout_sec, exc.stderr or "", prompt,
            transport_debug=transport_debug, transport_summary_fn=_transport_summary,
        )
    except Exception as exc:
        _budget_finish(
            attempt_id, outcome="error",
            duration_ms=(time.perf_counter() - started) * 1000,
            error=repr(exc),
            session_id=discovered.get("session_id"),
        )
        finish_monitor("error", error=repr(exc))
        return f"[ERROR] 启动 {member} 失败: {exc!r}"

    usage = None
    if one_shot_protocol in ("codex", "agy"):
        parsed = _adapter_for_cli_spec(spec).parse_headless_output(res.stdout, sessions=sessions)
        discovered["session_id"] = parsed.get("session_id") or discovered.get("session_id")
        usage = parsed.get("usage")
    if res.returncode == 0:
        out = res.stdout.strip() or "(执行完成，无标准输出)"
        guard_error = _annotation_output_error(
            out, member=member, task_kind=task_kind, team=team,
        )
        if guard_error:
            _budget_finish(
                attempt_id, outcome="error", output=guard_error,
                duration_ms=(time.perf_counter() - started) * 1000,
                error=guard_error, usage=usage, session_id=discovered.get("session_id"),
            )
            finish_monitor("error", error=guard_error)
            return guard_error
        _budget_finish(
            attempt_id, outcome="ok", output=out,
            usage=usage, session_id=discovered.get("session_id"),
            duration_ms=(time.perf_counter() - started) * 1000,
        )
        finish_monitor("ok")
        return _spill_long_output(out, label=member, max_chars=effective_max_chars, log_dir=log_dir)
    if transport_debug:
        err_out = f"[ERROR] {member} exit={res.returncode}\n" + _transport_summary(res.stderr)
    else:
        err_out = f"[ERROR] {member} exit={res.returncode}\n--- STDOUT ---\n{res.stdout}\n--- STDERR ---\n{res.stderr}"
    _budget_finish(
        attempt_id, outcome="error", output=res.stdout,
        duration_ms=(time.perf_counter() - started) * 1000,
        error=f"exit={res.returncode}", usage=usage, session_id=discovered.get("session_id"),
    )
    finish_monitor("error", error=f"exit={res.returncode}")
    spilled = _spill_long_output(err_out, label=f"{member}-err", max_chars=effective_max_chars, log_dir=log_dir)
    one_shot_pi_err = (
        sessions.parse_pi_output(res.stdout).get("error")
        if one_shot_protocol == "pi"
        else None
    )
    return _maybe_auto_cooldown(
        member,
        spilled,
        team=team,
        raw_texts=_structured_cooldown_texts(
            one_shot_protocol, res.stdout, res.stderr, pi_error=one_shot_pi_err,
        ),
        include_error_output=False,
        task_kind=task_kind,
        reviewer=reviewer,
    )


class _PiRpcDispatchSession:
    def __init__(
        self,
        session: Any,
        *,
        team: dict[str, Any],
        meta: dict[str, Any],
        task_kind: str,
        task_profile: str | None,
        task_id: str | None,
        role: str | None,
        reviewer: str | None,
    ) -> None:
        self.session = session
        self.team = team
        self.meta = meta
        self.task_kind = task_kind
        self.task_profile = task_profile
        self.task_id = task_id
        self.role = role
        self.reviewer = reviewer
        self._turn = 0
        self._session_id: str | None = None

    @property
    def turn(self) -> int:
        return self._turn

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def pid(self) -> int | None:
        return getattr(self.session, "pid", None)

    @property
    def stderr_text(self) -> str:
        value = getattr(self.session, "stderr_text", "")
        return value if isinstance(value, str) else ""

    def close(self) -> None:
        close = getattr(self.session, "close", None)
        if callable(close):
            close()

    def send(
        self,
        prompt: str,
        *,
        tag: str | None = None,
        log_dir: Path | None = None,
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt 必须是非空字符串")
        quota.check_available("gemini_pi", team=self.team)
        self._turn += 1
        turn = self._turn
        started = time.perf_counter()
        attempt_id = _budget_begin(
            "gemini_pi",
            self.team,
            prompt=prompt,
            meta=self.meta,
            task_kind=self.task_kind,
            task_profile=self.task_profile,
            source="dispatch_pi_rpc",
            task_id=self.task_id,
            session_id=self._session_id,
            role=self.role,
        )
        raw_result: dict[str, Any]
        try:
            raw_result = self.session.prompt(prompt, timeout_sec=timeout_sec)
            if not isinstance(raw_result, dict):
                raw_result = {
                    "ok": False,
                    "text": "",
                    "usage": None,
                    "error": "pi rpc 返回无效结果",
                    "session_id": None,
                }
        except Exception as exc:
            raw_result = {
                "ok": False,
                "text": "",
                "usage": None,
                "error": repr(exc),
                "session_id": self._session_id,
            }
        duration_ms = (time.perf_counter() - started) * 1000
        text = raw_result.get("text")
        text = text if isinstance(text, str) else ""
        usage = raw_result.get("usage")
        usage = dict(usage) if isinstance(usage, dict) else None
        error = raw_result.get("error")
        error = error.strip() if isinstance(error, str) and error.strip() else None
        ok = bool(raw_result.get("ok", error is None))
        if not ok and error is None:
            error = "pi rpc 执行失败"
        if error is not None:
            ok = False
        session_id = raw_result.get("session_id")
        if not sessions.is_valid_session_id(session_id):
            session_id = self._session_id
        if sessions.is_valid_session_id(session_id):
            self._session_id = session_id
        if not ok:
            adjusted = _maybe_record_auto_cooldown(
                "gemini_pi",
                error or "pi rpc 执行失败",
                team=self.team,
                raw_texts=(error, self.stderr_text, text),
                include_error_output=False,
                task_kind=self.task_kind,
                reviewer=self.reviewer,
            )
            if isinstance(adjusted, str) and adjusted.strip():
                error = adjusted
        if not ok:
            outcome = "timeout" if error and "timeout" in error.lower() else "error"
        else:
            outcome = _outcome_from_text(text)
        if log_dir is not None:
            try:
                target_dir = Path(log_dir)
                target_dir.mkdir(parents=True, exist_ok=True)
                label = tag if isinstance(tag, str) and tag.strip() else f"turn-{turn}"
                safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", label).strip("_") or f"turn-{turn}"
                (target_dir / f"dispatch-gemini_pi-rpc-{safe}-{turn}.log").write_text(
                    text, encoding="utf-8",
                )
            except OSError:
                pass
        _budget_finish(
            attempt_id,
            outcome=outcome,
            output=text,
            duration_ms=duration_ms,
            usage=usage,
            error=error,
            session_id=session_id,
        )
        return {
            "ok": ok,
            "text": text,
            "usage": usage,
            "error": error,
            "session_id": session_id,
            "turn": turn,
            "duration_ms": duration_ms,
        }


@contextmanager
def open_pi_rpc_session(
    cwd: str = DEFAULT_CWD,
    task_id: str | None = None,
    task_kind: str | None = None,
    *,
    task_profile: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    reviewer: str | None = None,
    role: str | None = None,
    risk: str | None = None,
    difficulty: str | None = None,
    allowed_tools: Sequence[str] | None = None,
    no_session: bool = True,
    main_cli: str | None = None,
    main_session_id: str | None = None,
    allow_health_override: bool = False,
    fallback_reason: str | None = None,
    fallback_evidence: str | Path | None = None,
):
    resolved_role = dispatch_role(
        "gemini_pi", task_kind, reviewer, "dispatch_cli", role, allowed_tools,
    )
    team, specs, _validated_command, meta = validate_cli_dispatch(
        "gemini_pi",
        "open_pi_rpc_session",
        role=resolved_role,
        allow_health_override=allow_health_override,
        model=model,
        effort=effort,
        reviewer=reviewer,
        task_kind=task_kind,
        fallback_reason=fallback_reason,
        fallback_evidence=fallback_evidence,
        allowed_tools=allowed_tools,
        main_cli=main_cli,
        main_session_id=main_session_id,
        task_profile=task_profile,
        difficulty=difficulty,
        risk=risk,
        task_id=task_id,
        terminal=False,
    )
    spec = specs["gemini_pi"]
    quota.check_available("gemini_pi", team=team)
    executable = resolve_bin(
        spec.get("executable", "gemini_pi"),
        default_path=spec.get("default_path"),
    )
    if not executable:
        raise ValueError(f"未找到可执行文件: {spec.get('default_path', spec.get('executable'))}")
    adapter = get_adapter("pi")
    rpc_command, rpc_meta = adapter.build_rpc_command(
        "gemini_pi",
        executable,
        model,
        effort,
        spec=spec,
        task_kind=task_kind,
        allowed_tools=allowed_tools,
        task_profile=task_profile,
        difficulty=difficulty,
        risk=risk,
        no_session=no_session,
        sessions=sessions,
        expand_path_fn=expand_path,
    )
    session_meta = dict(meta)
    session_meta.update(rpc_meta)
    env = subprocess_env()
    session_cls = PiRpcSession
    if (
        session_cls is _PI_RPC_SESSION_CLASS
        and pi_adapter.PiRpcSession is not _PI_RPC_SESSION_CLASS
    ):
        session_cls = pi_adapter.PiRpcSession
    with session_cls(rpc_command, cwd=cwd, env=env) as rpc_session:
        yield _PiRpcDispatchSession(
            rpc_session,
            team=team,
            meta=session_meta,
            task_kind=task_kind,
            task_profile=task_profile,
            task_id=task_id,
            role=resolved_role,
            reviewer=reviewer,
        )


def _deepseek_instruction(task: str) -> str:
    return deepseek_adapter.deepseek_instruction(task)



def _extract_deepseek_final_text(raw_stdout: str, returncode: int) -> tuple[bool, str]:
    return deepseek_adapter.extract_deepseek_final_text(raw_stdout, returncode)



def validate_deepseek_dispatch(
    task: str,
    *,
    allow_health_override: bool = False,
    role: str | None = None,
    timeout_sec: int | None = None,
    effort: str | None = None,
    patch_dir: Path | None = None,
    author: str | None = None,
    task_kind: str | None = None,
    platform: str = "generic",
    fallback_reason: str | None = None,
    fallback_evidence: str | Path | None = None,
    channel_fallback_reason: str | None = None,
    chatgpt_web_evidence: str | Path | None = None,
    context_files: Sequence[str] | None = None,
    include_diff: bool = False,
    terminal: bool = False,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
) -> tuple[str, dict[str, Any]]:
    data = quota.apply_member_modes(load_team())
    _check_health("deepseek", allow_health_override)
    _check_terminal_policy(data, "deepseek", terminal)
    _check_timeout_policy(
        data,
        timeout_sec,
        invalid_message="DeepSeek 超时必须为正整数或 None（不限超时）",
    )
    _validate_context_files(context_files)
    instruction = task.strip() if isinstance(task, str) else ""
    if not instruction:
        raise ValueError("DeepSeek 任务不能为空")
    if not isinstance(task_kind, str) or not task_kind.strip():
        raise ValueError("DeepSeek 派单必须显式指定 task_kind")
    effective_profile = task_profile or routing_engine.default_profile_for_kind(task_kind)
    routing_engine.require_capability(data, "deepseek", task_kind, effective_profile, reviewer=role != "author")
    _, meta = build_deepseek_command(
        "", effort, task_kind=task_kind, patch_dir=patch_dir, team=data,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
    )
    if role != "author" and task_kind != TaskKind.RESEARCH.value and author is None:
        raise ValueError("DeepSeek 非 research 派单必须显式指定 author 以核验跨家族审阅")
    if author is not None:
        check_role(
            author=resolve_member_id(author, data),
            reviewer="deepseek",
            task_kind=task_kind,
            task_profile=task_profile,
            fallback_reason=fallback_reason,
            fallback_evidence=fallback_evidence,
            team=data,
        )
    check_dispatch(
        task_kind=task_kind,
        channel="local_cli",
        platform=platform,
        fallback_reason=_resolve_channel_fallback_reason(task_kind, fallback_reason, channel_fallback_reason),
        chatgpt_web_evidence=chatgpt_web_evidence,
    )
    validate_prompt_budget(meta["model"], instruction)
    return instruction, data


def dispatch_deepseek(
    task: str,
    cwd: str = DEFAULT_CWD,
    timeout_sec: int | None = None,
    effort: str | None = None,
    *,
    allow_health_override: bool = False,
    patch_dir: Path | None = None,
    author: str | None = None,
    task_kind: str | None = None,
    platform: str = "generic",
    fallback_reason: str | None = None,
    fallback_evidence: str | Path | None = None,
    channel_fallback_reason: str | None = None,
    chatgpt_web_evidence: str | Path | None = None,
    skip_standard_prompt: bool = False,
    terminal: bool = False,
    allow_cache: bool = False,
    fresh_session: bool = False,
    task_id: str | None = None,
    max_return_chars: int | None = None,
    log_dir: Path | None = None,
    context_files: Sequence[str] | None = None,
    include_diff: bool = False,
    task_profile: str | None = None,
    difficulty: str | None = None,
    risk: str | None = None,
    long_context: bool = False,
    reasoning_insufficient: bool = False,
    same_hypothesis_failures: int = 0,
    role: str | None = None,
    review_scope: str | None = None,
    reviewed_attempt_id: str | None = None,
    reviewed_files: Sequence[str | Path] | None = None,
    _budget_attempt_id: str | None = None,
) -> str:
    role = dispatch_role("deepseek", task_kind, None, "dispatch_deepseek", role)
    try:
        fresh_session, task = review_policy(role, risk, review_scope, fresh_session, task)
    except ValueError as exc:
        return f"[ERROR] {exc}"
    try:
        instruction, data = validate_deepseek_dispatch(
            task, role=role,
            allow_health_override=allow_health_override,
            terminal=terminal,
            timeout_sec=timeout_sec,
            effort=effort,
            patch_dir=patch_dir,
            author=author,
            task_profile=task_profile, difficulty=difficulty, risk=risk,
            long_context=long_context, reasoning_insufficient=reasoning_insufficient,
            same_hypothesis_failures=same_hypothesis_failures,
            task_kind=task_kind,
            platform=platform,
            fallback_reason=fallback_reason,
            fallback_evidence=fallback_evidence,
            channel_fallback_reason=channel_fallback_reason,
            chatgpt_web_evidence=chatgpt_web_evidence,
            context_files=context_files,
            include_diff=include_diff,
        )
        effective_max_chars = _resolve_max_return_chars(max_return_chars, data)
        packed_prompt = _build_packed_prompt(
            instruction,
            context_files=context_files,
            include_diff=include_diff,
            cwd=cwd,
        )
    except HealthCircuitOpen:
        raise
    except ValueError as exc:
        return f"[ERROR] {exc}"

    executable, instruction, err = _prepare_deepseek_execution(
        data, packed_prompt, task_kind=task_kind, read_only=True,
        skip_standard_prompt=skip_standard_prompt, author=author, role=role,
    )
    if err is not None:
        return err
    assert executable is not None and instruction is not None

    command, meta = build_deepseek_command(
        executable,
        effort,
        task_profile=task_profile, difficulty=difficulty, risk=risk,
        long_context=long_context, reasoning_insufficient=reasoning_insufficient,
        same_hypothesis_failures=same_hypothesis_failures,
        task_kind=task_kind,
        patch_dir=patch_dir,
        team=data,
        permission_mode="read-only",
    )
    try:
        validate_prompt_budget(meta["model"], instruction)
    except ValueError as exc:
        return f"[ERROR] {exc}"
    logger.info("dispatch_deepseek model=%s effort=%s cwd=%s", meta["model"], meta["effort"], cwd)
    return _dispatch_deepseek_headless(
        "deepseek", command, instruction, cwd=cwd, timeout_sec=timeout_sec,
        team=data, meta=meta, task_kind=task_kind, task_profile=task_profile,
        task_id=task_id, fresh_session=fresh_session, allow_cache=allow_cache,
        effective_max_chars=effective_max_chars, log_dir=log_dir,
        role=role, reviewed_attempt_id=reviewed_attempt_id, reviewed_files=reviewed_files,
        source="dispatch_deepseek", budget_attempt_id=_budget_attempt_id,
        main_identity=sessions.get_active_main(),
        author=author,
        raw_prompt=packed_prompt,
    )


def run_ego_browser(
    args: Sequence[str],
    stdin_text: str | None = None,
    cwd: str = DEFAULT_CWD,
    timeout_sec: int = 120,
) -> str:
    if isinstance(args, (str, bytes)) or not args or not all(isinstance(a, str) and a for a in args):
        return "[ERROR] ego-browser 参数必须为非空字符串列表"
    if timeout_sec <= 0:
        return "[ERROR] ego-browser 超时必须大于 0 秒"

    executable = resolve_bin("ego-browser")
    if not executable:
        return "[ERROR] 未找到 ego-browser 可执行文件"

    cmd = [executable, *args]
    logger.info("run_ego_browser args=%s cwd=%s", list(args), cwd)
    try:
        result = subprocess.run(
            cmd,
            cwd=cwd,
            env=subprocess_env(),
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired:
        return f"[ERROR] ego-browser 执行超时（>{timeout_sec}s）"
    except OSError as exc:
        return f"[ERROR] 启动 ego-browser 失败: {exc}"

    if result.returncode == 0:
        return (result.stdout or "").strip() or (result.stderr or "").strip() or "(ego-browser 执行完成，无输出)"
    return f"[ERROR] ego-browser exit={result.returncode}\n--- STDOUT ---\n{result.stdout}\n--- STDERR ---\n{result.stderr}"
