"""Pi (gemini_pi) CLI protocol adapter."""

from __future__ import annotations

import json
import os
import queue
import re
import shlex
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..config import expand_path
from . import base
from .base import (
    ProviderAdapter,
    build_cli_command_pipeline,
    squash_text,
    strict_resume_error,
)

PI_UNSUPPORTED_NATIVE_TOOL_ERRORS = frozenset({
    "UNSUPPORTED_NATIVE_TOOL_REPORT",
    "UNSUPPORTED_NATIVE_TOOL_EVENT",
})
PI_RECOVERABLE_ERRORS = frozenset({
    "NATIVE_CONNECTION_FAILED",
    "NATIVE_STREAM_RESET",
    "NATIVE_STREAM_CLOSED_EARLY",
    "NATIVE_FRAME_REJECTED",
}) | PI_UNSUPPORTED_NATIVE_TOOL_ERRORS
PI_CONTINUE_PROMPT = "上轮连接中断。请根据同一会话中的原任务和已有结果从断点继续，先核对进度，避免重复已完成的操作。"
PI_NATIVE_TOOL_CONTINUE_PROMPT = (
    "上一轮触发了不受支持的原生工具。请不要调用内置网页搜索或代码执行等原生工具，"
    "仅使用本地文件与 bash 工具，按同一会话中的原任务和已有结果继续完成当前任务。"
)
PI_PURE_TEXT_SYSTEM_PROMPT = "严格按用户要求直接输出完整正文，不调用任何工具。"
PI_READONLY_TOOLS = "read,grep,find,ls"
_PI_TOOL_NAME_RE = re.compile(r"^[+A-Za-z0-9_.*:/-]+$")
_PI_TOOLS_OPTIONS = ("--tools", "-t")
_PI_NO_TOOLS_OPTIONS = ("--no-tools", "-nt")
_PI_NO_CONTEXT_OPTIONS = ("--no-context-files", "-nc")
_PI_SYSTEM_PROMPT_OPTIONS = ("--system-prompt",)
_PI_READONLY_TASK_KINDS = frozenset({"doc_review", "second_opinion"})


def pi_session_messages(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict) and event.get("type") == "message":
                    message = event.get("message")
                    if isinstance(message, dict):
                        rows.append(message)
    except OSError:
        return []
    return rows


def pi_message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = [
        str(block.get("text") or "")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    return "\n".join(part for part in parts if part.strip()).strip()


def pi_message_has_tool_call(message: dict[str, Any]) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "toolCall" for block in content
    )


def _find_pi_session_file(
    session_id: str,
    entry: dict[str, Any] | None = None,
    *,
    sessions=None,
) -> Path | None:
    return PiAdapter().find_session_file(session_id, entry, sessions=sessions)


def pi_resume_file(session_id: str, entry: dict[str, Any], cwd: str, *, sessions=None) -> Path:
    path = _find_pi_session_file(session_id, entry, sessions=sessions)
    if path is None:
        raise ValueError(strict_resume_error(session_id, "找不到 Pi 会话文件"))
    # Pi can initialize an empty file even when using --session with a path.
    try:
        with path.open(encoding="utf-8") as handle:
            header = json.loads(handle.readline(65536))
    except (OSError, ValueError) as exc:
        raise ValueError(strict_resume_error(session_id, "Pi 会话文件头不可读")) from exc
    if not isinstance(header, dict) or header.get("type") != "session" or header.get("id") != session_id:
        raise ValueError(strict_resume_error(session_id, "Pi 会话文件头的 session_id 不匹配"))
    source_cwd = header.get("cwd")
    if source_cwd is not None and (
        not isinstance(source_cwd, str) or Path(source_cwd).resolve() != Path(cwd).resolve()
    ):
        raise ValueError(strict_resume_error(session_id, f"Pi 会话文件的 cwd 不匹配: {source_cwd}"))
    return path


def pi_recovery_code(error: str | None) -> str | None:
    if not error:
        return None
    code = error.strip().removeprefix("Native response failed verification: ")
    if code.startswith("[") and code.endswith("]"):
        code = code[1:-1]
    return code if code in PI_RECOVERABLE_ERRORS else None


def pi_recovery_prompt(code: str) -> str:
    if code in PI_UNSUPPORTED_NATIVE_TOOL_ERRORS:
        return PI_NATIVE_TOOL_CONTINUE_PROMPT
    return PI_CONTINUE_PROMPT


def headless_slim_flags(base_args: Sequence[str] = (), flags: Sequence[str] = ()) -> list[str]:
    options = set(base_args) | set(flags)
    return [
        flag for flag, alias in (
            ("--no-mcp", None),
            ("--no-skills", "-ns"),
            ("--no-prompt-templates", "-np"),
            ("--no-themes", None),
        )
        if flag not in options and alias not in options
    ]


def _has_option(args: Sequence[Any], names: Sequence[str]) -> bool:
    for arg in args:
        if not isinstance(arg, str):
            continue
        key = arg.partition("=")[0]
        if arg in names or (key.startswith("--") and key in names):
            return True
    return False


def _validate_pi_allowed_tools(allowed_tools: Sequence[str] | None) -> list[str] | None:
    if allowed_tools is None:
        return None
    if isinstance(allowed_tools, (str, bytes)) or not isinstance(allowed_tools, Sequence):
        raise ValueError("allowed_tools 必须是序列")
    items: list[str] = []
    for tool in allowed_tools:
        if not isinstance(tool, str):
            raise ValueError("allowed_tools 必须包含字符串")
        if (
            not tool.strip()
            or tool.lstrip().startswith("-")
            or not _PI_TOOL_NAME_RE.fullmatch(tool)
        ):
            raise ValueError(f"allowed_tools 包含无效值: {tool!r}")
        items.append(tool)
    return items


def _normalize_kind(task_kind: str | None) -> str:
    return task_kind.strip().lower() if isinstance(task_kind, str) else ""


def _is_pi_pure_text(task_kind: str | None, allowed_tools: Sequence[str] | None) -> bool:
    if allowed_tools is not None and len(allowed_tools) > 0:
        return False
    return _normalize_kind(task_kind) == "novel_writing" or (
        allowed_tools is not None and len(allowed_tools) == 0
    )


def _pi_mode_flags(
    existing_args: Sequence[str],
    *,
    task_kind: str | None,
    allowed_tools: Sequence[str] | None,
) -> list[str]:
    kind = _normalize_kind(task_kind)
    if _is_pi_pure_text(kind, allowed_tools):
        flags: list[str] = []
        if not _has_option(existing_args, _PI_NO_TOOLS_OPTIONS) and not _has_option(
            existing_args, _PI_TOOLS_OPTIONS
        ):
            flags.append("--no-tools")
        if not _has_option(existing_args, _PI_NO_CONTEXT_OPTIONS):
            flags.append("--no-context-files")
        if not _has_option(existing_args, _PI_SYSTEM_PROMPT_OPTIONS):
            flags.extend(["--system-prompt", PI_PURE_TEXT_SYSTEM_PROMPT])
        return flags
    if allowed_tools is None and kind in _PI_READONLY_TASK_KINDS:
        if not _has_option(existing_args, (*_PI_TOOLS_OPTIONS, *_PI_NO_TOOLS_OPTIONS)):
            return ["--tools", PI_READONLY_TOOLS]
    return []


def _nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0:
        return None
    return int(value)


def _pick_usage(usage: Mapping[str, Any], *keys: str) -> int | None:
    for key in keys:
        value = _nonneg_int(usage.get(key))
        if value is not None:
            return value
    return None


def _pi_assistant_usage_messages(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    for event in events:
        kind = event.get("type")
        if kind == "message_end":
            message = event.get("message")
            if isinstance(message, dict) and message.get("role") == "assistant":
                current.append(message)
        elif kind == "agent_end":
            run_messages = event.get("messages")
            agent_end = (
                [
                    item for item in run_messages
                    if isinstance(item, dict) and item.get("role") == "assistant"
                ]
                if isinstance(run_messages, list)
                else []
            )
            if current:
                messages.extend(current)
            elif agent_end:
                messages.extend(agent_end)
            current = []
    if current:
        messages.extend(current)
    return messages


def _pi_rpc_usage(
    events: Sequence[Mapping[str, Any]],
    parsed_usage: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    messages = _pi_assistant_usage_messages(events)
    input_tokens = 0
    output_tokens = 0
    cache_read = 0
    cache_write = 0
    total_tokens = 0
    have_total = False
    found = False
    for message in messages:
        usage = message.get("usage")
        if not isinstance(usage, Mapping):
            continue
        values = {
            "input": _pick_usage(usage, "input", "input_tokens", "inputTokens"),
            "output": _pick_usage(usage, "output", "output_tokens", "outputTokens"),
            "cache_read": _pick_usage(
                usage,
                "cacheRead",
                "cacheReadTokens",
                "cache_read_input_tokens",
                "cached_input_tokens",
            ),
            "cache_write": _pick_usage(
                usage,
                "cacheWrite",
                "cacheWriteTokens",
                "cache_write_input_tokens",
                "cache_creation_input_tokens",
            ),
            "total": _pick_usage(usage, "totalTokens", "total_tokens"),
        }
        if any(value is not None for value in values.values()):
            found = True
        input_tokens += values["input"] or 0
        output_tokens += values["output"] or 0
        cache_read += values["cache_read"] or 0
        cache_write += values["cache_write"] or 0
        if values["total"] is not None:
            total_tokens += values["total"]
            have_total = True
    if not found and isinstance(parsed_usage, Mapping):
        input_tokens = _pick_usage(parsed_usage, "input_tokens", "inputTokens") or 0
        output_tokens = _pick_usage(parsed_usage, "output_tokens", "outputTokens") or 0
        cache_read = _pick_usage(
            parsed_usage,
            "cache_read_input_tokens",
            "cached_input_tokens",
            "cacheRead",
        ) or 0
        cache_write = _pick_usage(
            parsed_usage,
            "cache_write_input_tokens",
            "cache_creation_input_tokens",
        ) or 0
        total = _pick_usage(parsed_usage, "total_tokens", "totalTokens")
        if total is not None:
            total_tokens = total
            have_total = True
        found = any(
            key in parsed_usage
            for key in (
                "input_tokens", "inputTokens", "output_tokens", "outputTokens",
                "cache_read_input_tokens", "cached_input_tokens", "cacheRead",
            )
        )
    if not found:
        return None
    if not have_total:
        total_tokens = input_tokens + output_tokens + cache_read + cache_write
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_input_tokens": cache_read,
        "cache_write_input_tokens": cache_write,
        "total_tokens": total_tokens,
        "_input_excludes_cache": True,
    }


def _pi_rpc_error_text(event: Mapping[str, Any]) -> str | None:
    kind = event.get("type")
    if kind == "error":
        raw = event.get("error")
        text = base.extract_event_text(raw)
        if not text:
            text = base.extract_event_text(event.get("message")) or base.extract_event_text(event)
        if text:
            return text.strip()
        if isinstance(raw, Mapping):
            for key in ("status", "code", "errorMessage", "message"):
                value = raw.get(key)
                if value is not None:
                    return str(value)
        return "error"
    if kind == "auto_retry_end" and event.get("success") is False:
        for key in ("finalError", "errorMessage", "error"):
            value = event.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _pi_final_phase_events(events: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    boundary = -1
    for index, event in enumerate(events):
        if event.get("type") == "agent_end" and event.get("willRetry") is True:
            boundary = index
    return list(events[boundary + 1:]) if boundary >= 0 else list(events)


def _pi_rpc_session_id(
    events: Sequence[Mapping[str, Any]],
    parsed: Mapping[str, Any] | None,
    session_hint: str | None,
) -> str | None:
    sessions_mod = base.sessions_module
    if isinstance(parsed, Mapping):
        sid = parsed.get("session_id")
        if sessions_mod.is_valid_session_id(sid):
            return sid
    if sessions_mod.is_valid_session_id(session_hint):
        return session_hint
    for event in reversed(events):
        sid = base.extract_session_id(event, allow_session_type_id=True, sessions=sessions_mod)
        if sessions_mod.is_valid_session_id(sid):
            return sid
    return None


class PiRpcSession:
    STDERR_LIMIT = 8192
    SHUTDOWN_GRACE_SEC = 2.0

    def __init__(
        self,
        command: Sequence[str],
        *,
        cwd: str | Path | None = None,
        env: Mapping[str, str] | None = None,
        default_timeout_sec: float | None = None,
    ) -> None:
        self.command = [str(part) for part in command]
        self.cwd = str(cwd) if cwd is not None else None
        self.env = dict(env) if env is not None else None
        self.default_timeout_sec = default_timeout_sec
        self._proc: subprocess.Popen | None = None
        self._frames: queue.Queue[str | None] = queue.Queue()
        self._stderr = bytearray()
        self._stderr_lock = threading.Lock()
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._started = False
        self._closed = False
        self._request_seq = 0
        self._prompt_lock = threading.Lock()
        self._session_id: str | None = None

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def stderr_text(self) -> str:
        with self._stderr_lock:
            return bytes(self._stderr).decode("utf-8", errors="replace")

    def __enter__(self) -> PiRpcSession:
        if not self._started:
            self._start()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False

    def _start(self) -> PiRpcSession:
        if self._started:
            return self
        self._proc = subprocess.Popen(
            self.command,
            cwd=self.cwd,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            bufsize=0,
        )
        self._started = True
        self._closed = False
        self._stdout_thread = threading.Thread(
            target=self._read_stdout,
            name="cowork-pi-rpc-stdout",
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr,
            name="cowork-pi-rpc-stderr",
            daemon=True,
        )
        self._stdout_thread.start()
        self._stderr_thread.start()
        return self

    def _read_stdout(self) -> None:
        proc = self._proc
        stream = proc.stdout if proc is not None else None
        if stream is None:
            self._frames.put(None)
            return
        buffer = bytearray()
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                buffer.extend(chunk)
                while True:
                    index = buffer.find(b"\n")
                    if index < 0:
                        break
                    raw = bytes(buffer[:index])
                    del buffer[:index + 1]
                    if raw.endswith(b"\r"):
                        raw = raw[:-1]
                    self._frames.put(raw.decode("utf-8", errors="replace"))
        except (OSError, ValueError):
            pass
        finally:
            if buffer:
                raw = bytes(buffer)
                if raw.endswith(b"\r"):
                    raw = raw[:-1]
                self._frames.put(raw.decode("utf-8", errors="replace"))
            self._frames.put(None)
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def _drain_stderr(self) -> None:
        proc = self._proc
        stream = proc.stderr if proc is not None else None
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                with self._stderr_lock:
                    self._stderr.extend(chunk)
                    overflow = len(self._stderr) - self.STDERR_LIMIT
                    if overflow > 0:
                        del self._stderr[:overflow]
        except (OSError, ValueError):
            pass

    def _write_command(self, payload: Mapping[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise RuntimeError("Pi RPC 会话未启动")
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        view = memoryview(data)
        while view:
            written = proc.stdin.write(view)
            if not written:
                raise RuntimeError("Pi RPC stdin 写入失败")
            view = view[written:]
        proc.stdin.flush()

    def _pop_frame(self, deadline: float | None) -> tuple[str, str | None]:
        if deadline is None:
            item = self._frames.get()
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout", None
            try:
                item = self._frames.get(timeout=remaining)
            except queue.Empty:
                return "timeout", None
        if item is None:
            return "eof", None
        return "frame", item

    def _result(
        self,
        *,
        ok: bool,
        text: str,
        usage: dict[str, Any] | None,
        error: str | None,
        stop_reason: str | None,
        session_id: str | None,
    ) -> dict[str, Any]:
        return {
            "ok": ok,
            "text": text,
            "usage": usage,
            "error": error,
            "stop_reason": stop_reason,
            "session_id": session_id,
        }

    def _finalize_events(
        self,
        events: list[dict[str, Any]],
        session_hint: str | None,
        *,
        ok: bool,
        error: str | None = None,
    ) -> dict[str, Any]:
        raw_text = "\n".join(json.dumps(event, ensure_ascii=True) for event in events)
        parsed = base.sessions_module.parse_pi_output(raw_text, session_hint) if events else {
            "session_id": session_hint, "text": "", "usage": None, "error": None,
        }
        messages = _pi_assistant_usage_messages(events)
        stop_reason = None
        for message in reversed(messages):
            value = message.get("stopReason", message.get("stop_reason"))
            if isinstance(value, str) and value:
                stop_reason = value
                break
        final_events = _pi_final_phase_events(events)
        final_raw = "\n".join(json.dumps(event, ensure_ascii=True) for event in final_events)
        final_parsed = base.sessions_module.parse_pi_output(final_raw, session_hint) if final_events else {
            "session_id": session_hint, "text": "", "usage": None, "error": None,
        }
        final_error = error if error is not None else final_parsed.get("error")
        if final_error is None:
            for event in final_events:
                candidate = _pi_rpc_error_text(event)
                if candidate:
                    final_error = candidate
        settled = next(
            (event for event in reversed(events) if event.get("type") == "agent_settled"),
            None,
        )
        if (
            isinstance(settled, Mapping)
            and settled.get("aborted") is True
            and final_error in (None, "aborted")
        ):
            final_error = "pi rpc aborted"
        usage = _pi_rpc_usage(events, parsed.get("usage"))
        session_id = _pi_rpc_session_id(events, parsed, session_hint or self._session_id)
        text = ""
        for message in reversed(messages):
            candidate = base.content_text(message.get("content")).strip()
            if candidate:
                text = candidate
                break
        if base.sessions_module.is_valid_session_id(session_id):
            self._session_id = session_id
        return self._result(
            ok=ok and not final_error,
            text=text,
            usage=usage,
            error=final_error,
            stop_reason=stop_reason,
            session_id=session_id,
        )

    def prompt(self, message: str, *, timeout_sec: float | None = None) -> dict[str, Any]:
        if not isinstance(message, str) or not message.strip():
            raise ValueError("prompt 必须是非空字符串")
        if timeout_sec is not None and (
            isinstance(timeout_sec, bool)
            or not isinstance(timeout_sec, (int, float))
            or timeout_sec <= 0
        ):
            raise ValueError("timeout_sec 必须为正数或 None")
        with self._prompt_lock:
            if self._closed:
                raise RuntimeError("Pi RPC 会话已关闭")
            if not self._started:
                self._start()
            timeout = self.default_timeout_sec if timeout_sec is None else timeout_sec
            deadline = None if timeout is None else time.monotonic() + float(timeout)
            self._request_seq += 1
            req_id = f"cowork-pi-rpc-{self._request_seq}"
            try:
                self._write_command({"id": req_id, "type": "prompt", "message": message})
            except (OSError, ValueError, RuntimeError) as exc:
                return self._result(
                    ok=False,
                    text="",
                    usage=None,
                    error=str(exc),
                    stop_reason=None,
                    session_id=None,
                )
            events: list[dict[str, Any]] = []
            response_seen = False
            agent_settled_seen = False
            session_hint: str | None = self._session_id
            while True:
                kind, frame = self._pop_frame(deadline)
                if kind == "timeout":
                    self.close()
                    return self._finalize_events(
                        events,
                        session_hint,
                        ok=False,
                        error=f"pi rpc prompt timeout>{timeout}s",
                    )
                if kind == "eof":
                    code = None
                    if self._proc is not None:
                        try:
                            code = self._proc.wait(timeout=0.2)
                        except subprocess.TimeoutExpired:
                            code = self._proc.poll()
                    suffix = self.stderr_text.strip()
                    error = f"pi rpc exited code={code}" + (f": {suffix}" if suffix else "")
                    return self._finalize_events(
                        events, session_hint, ok=False, error=error,
                    )
                if not frame or not frame.strip():
                    continue
                try:
                    record = json.loads(frame)
                except (json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(record, dict):
                    continue
                record_type = record.get("type")
                if (
                    record_type == "response"
                    and record.get("id") == req_id
                    and record.get("command") == "prompt"
                ):
                    response_seen = True
                    if record.get("success") is not True:
                        error = record.get("error")
                        return self._finalize_events(
                            events,
                            session_hint,
                            ok=False,
                            error=str(error) if error else "pi rpc prompt failed",
                        )
                    data = record.get("data")
                    if isinstance(data, dict):
                        sid = data.get("sessionId") or data.get("session_id")
                        if base.sessions_module.is_valid_session_id(sid):
                            session_hint = sid
                        if data.get("disposition") == "handled":
                            return self._finalize_events(
                                events, session_hint, ok=True,
                            )
                    if agent_settled_seen:
                        return self._finalize_events(events, session_hint, ok=True)
                    continue
                if record_type == "response":
                    continue
                events.append(record)
                if record_type == "agent_settled":
                    agent_settled_seen = True
                    if response_seen:
                        return self._finalize_events(events, session_hint, ok=True)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.terminate()
                except (ProcessLookupError, OSError):
                    pass
            try:
                proc.wait(timeout=self.SHUTDOWN_GRACE_SEC)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        proc.kill()
                    except (ProcessLookupError, OSError):
                        pass
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except (OSError, ValueError):
                pass
        for thread in (self._stdout_thread, self._stderr_thread):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=1.0)
        self._proc = None


class PiAdapter(ProviderAdapter):
    protocol = "pi"
    session_glob_pattern = ".pi/agent/sessions/*/*_{session_id}.jsonl"
    needs_fresh_session_id = True
    uses_output_file = False
    appends_session_suffix = True
    persists_failed_session_id = True
    supports_auto_recovery = True
    requires_resume_file = True
    uses_parsed_context_tokens = True
    uses_pi_session_key = True

    def assemble_command(
        self,
        *,
        executable: str,
        base_args: list[str],
        flags: list[str],
        session_flags: list[str],
        prompt: str,
        session_protocol: str | None = None,
    ) -> list[str]:
        return super().assemble_command(
            executable=executable,
            base_args=base_args,
            flags=headless_slim_flags(base_args, flags) + list(flags),
            session_flags=session_flags,
            prompt=prompt,
            session_protocol=session_protocol,
        )

    def build_headless_command(
        self,
        member: str,
        prompt: str,
        executable: str,
        model: str | None = None,
        effort: str | None = None,
        *,
        spec: dict,
        task_kind: str | None = None,
        session: dict | None = None,
        add_dirs=None,
        allowed_tools=None,
        attach_paths=None,
        task_profile: str | None = None,
        difficulty: str | None = None,
        risk: str | None = None,
        long_context: bool = False,
        reasoning_insufficient: bool = False,
        same_hypothesis_failures: int = 0,
        sessions=None,
        expand_path_fn=None,
    ) -> tuple[list[str], dict]:
        kwargs = {}
        if expand_path_fn is not None:
            kwargs["expand_path_fn"] = expand_path_fn
        command, meta = build_cli_command_pipeline(
            self, member, prompt, executable, model, effort,
            spec=spec, task_kind=task_kind, session=session,
            add_dirs=add_dirs, allowed_tools=allowed_tools,
            attach_paths=attach_paths,
            task_profile=task_profile, difficulty=difficulty, risk=risk,
            long_context=long_context, reasoning_insufficient=reasoning_insufficient,
            same_hypothesis_failures=same_hypothesis_failures,
            sessions=sessions, **kwargs,
        )
        extra = _pi_mode_flags(
            command[1:-1], task_kind=task_kind, allowed_tools=allowed_tools,
        )
        if extra:
            command = [*command[:-1], *extra, command[-1]]
        return command, meta

    def build_rpc_command(
        self,
        member: str = "gemini_pi",
        executable: str = "pi",
        model: str | None = None,
        effort: str | None = None,
        *,
        spec: dict,
        task_kind: str | None = None,
        allowed_tools=None,
        add_dirs=None,
        attach_paths=None,
        task_profile: str | None = None,
        difficulty: str | None = None,
        risk: str | None = None,
        long_context: bool = False,
        reasoning_insufficient: bool = False,
        same_hypothesis_failures: int = 0,
        no_session: bool = True,
        session_id: str | None = None,
        session_file: str | Path | None = None,
        sessions=None,
        expand_path_fn=None,
    ) -> tuple[list[str], dict]:
        if not isinstance(no_session, bool):
            raise ValueError("no_session 必须为布尔值")
        kwargs = {}
        if expand_path_fn is not None:
            kwargs["expand_path_fn"] = expand_path_fn
        command, meta = build_cli_command_pipeline(
            self, member, "rpc", executable, model, effort,
            spec=spec, task_kind=task_kind, session=None,
            add_dirs=add_dirs, allowed_tools=allowed_tools,
            attach_paths=attach_paths,
            task_profile=task_profile, difficulty=difficulty, risk=risk,
            long_context=long_context, reasoning_insufficient=reasoning_insufficient,
            same_hypothesis_failures=same_hypothesis_failures,
            sessions=sessions, **kwargs,
        )
        command = list(command[:-1])
        extra = _pi_mode_flags(
            command[1:], task_kind=task_kind, allowed_tools=allowed_tools,
        )
        command.extend(extra)
        command.extend(["--mode", "rpc"])
        if session_file is not None:
            command.extend(["--session", str(session_file)])
        elif session_id is not None:
            (sessions or base.sessions_module).validate_session_id(session_id)
            command.extend(["--session-id", session_id])
        elif no_session:
            command.append("--no-session")
        return command, meta

    def build_scope_flags(
        self,
        *,
        spec: dict,
        member: str,
        add_dirs: Sequence[str | Path] | None,
        allowed_tools: Sequence[str] | None,
        expand_path_fn=expand_path,
    ) -> list[str]:
        for name, values in (("add_dirs", add_dirs), ("allowed_tools", allowed_tools)):
            if values is not None and (
                isinstance(values, (str, bytes)) or not isinstance(values, Sequence)
            ):
                raise ValueError(f"{name} 必须是序列")
        if add_dirs:
            raise ValueError(f"成员 {member} 不支持 add_dirs")
        if spec.get("member_id") not in (None, "gemini_pi"):
            if allowed_tools:
                raise ValueError(f"成员 {member} 不支持 add_dirs 或 allowed_tools")
            return []
        items = _validate_pi_allowed_tools(allowed_tools)
        if not items:
            return []
        base_args = list(spec.get("base_args") or ())
        if _has_option(base_args, _PI_TOOLS_OPTIONS):
            return []
        return ["--tools", ",".join(items)]

    def session_parts(self, *, session, spec, base_args, sessions=None):
        sessions_mod = sessions or base.sessions_module
        resume_id = session.get("resume_session_id")
        session_id = resume_id if resume_id is not None else session.get("new_session_id")
        if session_id is None:
            raise ValueError("pi 会话绑定缺少 new_session_id")
        sessions_mod.validate_session_id(
            session_id,
            "resume_session_id" if resume_id is not None else "new_session_id",
        )
        resume_file = session.get("resume_file")
        # --session-id will create an empty session when the ID is missing.
        session_flags = ["--mode", "json", "--print"]
        session_flags.extend(["--session", resume_file] if resume_file else ["--session-id", session_id])
        return base_args, [], session_flags

    def build_interactive_command(
        self, *, executable, meta, cwd, session_id, resume=False, resume_file=None,
    ) -> str:
        if not executable:
            raise ValueError("未找到 pi 可执行文件，无法打开交互式终端")
        model = meta.get("model")
        effort = meta.get("effective_effort")
        args = [str(executable), "--approve"]
        args.extend(["--session", str(resume_file)] if resume_file else ["--session-id", session_id])
        if isinstance(model, str) and model and model != "gemini-flash":
            args.extend(["--provider", "gemini-app", "--model", model])
        if isinstance(effort, str) and effort and model != "gemini-flash":
            args.extend(["--thinking", effort])
        return f"cd -- {shlex.quote(cwd)} && exec {shlex.join(args)}"

    def find_session_file(
        self,
        session_id: str,
        entry: dict[str, Any] | None = None,
        *,
        sessions=None,
    ) -> Path | None:
        (sessions or base.sessions_module).validate_session_id(session_id)
        matches = []
        for path in self._session_candidates(session_id, entry):
            if not path.name.endswith(f"_{session_id}.jsonl"):
                continue
            try:
                if path.is_file():
                    matches.append(path.resolve())
            except OSError:
                continue
        if len(set(matches)) > 1:
            raise ValueError(strict_resume_error(session_id, "找到多个 Pi 会话文件"))
        return matches[0] if matches else None

    def find_resume_file(
        self,
        session_id: str,
        entry: dict[str, Any] | None = None,
        cwd: str | None = None,
        *,
        sessions=None,
    ) -> Path:
        return pi_resume_file(
            session_id, entry or {}, cwd if cwd is not None else ".", sessions=sessions,
        )

    def parse_headless_output(self, stdout_text, *, output_file=None, sessions=None):
        module = sessions or base.sessions_module
        return module.parse_pi_output(stdout_text)

    def extract_session_id(self, obj: dict[str, Any], *, sessions: Any = None) -> str | None:
        return base.extract_session_id(obj, allow_session_type_id=True, sessions=sessions)

    def summarize_event(self, obj: dict[str, Any]) -> str | None:
        kind = str(obj.get("type") or "")
        if kind == "session":
            return "session started"
        if kind in ("message_update", "message_start", "message_end", "turn_end", "message"):
            message = obj.get("message") if isinstance(obj.get("message"), dict) else obj
            text = base.extract_event_text(message)
            if kind == "message_end":
                stop_reason = message.get("stopReason")
                if stop_reason in ("error", "aborted"):
                    detail = message.get("errorMessage") or stop_reason
                    return f"message {stop_reason}: {detail}"
            if text:
                return text
            if isinstance(message, dict) and message.get("role"):
                return f"message {message.get('role')}"
        if kind in ("tool_execution_start", "tool_execution_end", "tool_call"):
            name = obj.get("toolName") or obj.get("tool_name") or obj.get("name")
            if isinstance(name, str) and name:
                args = obj.get("args")
                if isinstance(args, str) and args.strip():
                    return f"tool:{name} {args.strip()}"
                return f"tool:{name}"
        if kind == "agent_end":
            messages = obj.get("messages")
            if isinstance(messages, list):
                for item in reversed(messages):
                    if isinstance(item, dict) and item.get("role") == "assistant":
                        text = base.extract_event_text(item)
                        if text:
                            return text
            return "agent_end"
        if kind in ("error", "auto_retry_start"):
            return base.extract_event_text(obj.get("error")) or base.extract_event_text(obj) or kind
        text = base.extract_event_text(obj)
        if text:
            return text
        if kind and kind not in ("message_update",):
            return kind
        return None

    def parse_timeout_output(self, stdout, *, output_file=None, sessions=None):
        if not isinstance(stdout, str):
            return {}
        return self.parse_headless_output(
            stdout, output_file=output_file, sessions=sessions,
        )

def build_headless_command(*args, **kwargs):
    return PiAdapter().build_headless_command(*args, **kwargs)
