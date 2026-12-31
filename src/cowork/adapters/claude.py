"""Claude Code CLI protocol adapter."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Sequence

from ..config import expand_path
from . import base
from .base import (
    ProviderAdapter,
    build_cli_command_pipeline,
)


_REVIEW_TOOLS = frozenset({
    "Read", "Glob", "Grep", "LSP", "WebFetch", "WebSearch", "ToolSearch",
    "Bash(pwd)", "Bash(ls)", "Bash(git status)", "Bash(git diff)", "Bash(git log)",
})


def validate_review_tools(member: str, allowed_tools: Sequence[str] | None) -> None:
    if member != "claude":
        raise ValueError(f"{member} 不支持只读复核")
    if allowed_tools is not None and (
            isinstance(allowed_tools, (str, bytes)) or not isinstance(allowed_tools, Sequence)
            or any(not isinstance(tool, str) or tool not in _REVIEW_TOOLS for tool in allowed_tools)):
        raise ValueError("Claude reviewer 的 allowed_tools 只能包含只读工具")


def _review_args(args: Sequence[str]) -> list[str]:
    result = []
    options = iter(args)
    for arg in options:
        if arg == "--permission-mode":
            next(options, None)
        elif not arg.startswith("--permission-mode="):
            result.append(arg)
    result.extend(["--permission-mode", "plan"])
    if not any(arg.partition("=")[0] in ("--disallowedTools", "--disallowed-tools") for arg in result):
        result.extend(["--disallowedTools", "Write,Edit,NotebookEdit"])
    return result


def build_scope_flags(
    *,
    spec: dict,
    member: str,
    add_dirs: Sequence[str | Path] | None,
    allowed_tools: Sequence[str] | None,
    expand_path_fn=expand_path,
) -> list[str]:
    for name, values in (("add_dirs", add_dirs), ("allowed_tools", allowed_tools)):
        if values is not None and (isinstance(values, (str, bytes)) or not isinstance(values, Sequence)):
            raise ValueError(f"{name} 必须是序列")
    if (add_dirs or allowed_tools) and spec["member_id"] != "claude":
        raise ValueError(f"成员 {member} 不支持 add_dirs 或 allowed_tools")

    def validate(value: str, name: str) -> str:
        if not value.strip() or value.lstrip().startswith("-") or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
            raise ValueError(f"{name} 包含无效值: {value!r}")
        return value

    flags: list[str] = []
    for directory in add_dirs or ():
        if not isinstance(directory, (str, Path)):
            raise ValueError("add_dirs 必须包含字符串或 Path")
        raw = validate(str(directory), "add_dirs")
        expanded = validate(str(expand_path_fn(raw)), "add_dirs")
        flags.extend(["--add-dir", expanded])
    if allowed_tools:
        if any(arg == "--allowedTools" or arg.startswith("--allowedTools=") for arg in spec["base_args"]):
            raise ValueError("base_args 已包含 --allowedTools")
        tools = []
        for tool in allowed_tools:
            if not isinstance(tool, str):
                raise ValueError("allowed_tools 必须包含字符串")
            tools.append(validate(tool, "allowed_tools"))
        flags.extend(["--allowedTools", ",".join(tools)])
    return flags


def claude_session_parts(session: dict, *, sessions=None) -> list[str]:
    sessions_mod = sessions or base.sessions_module
    resume_id = session.get("resume_session_id")
    if resume_id is not None:
        sessions_mod.validate_session_id(resume_id, "resume_session_id")
        return ["--resume", resume_id, "--output-format", "json"]
    new_id = session.get("new_session_id")
    if new_id is None:
        raise ValueError("claude 会话绑定缺少 new_session_id")
    sessions_mod.validate_session_id(new_id, "new_session_id")
    return ["--session-id", new_id, "--output-format", "json"]


def headless_slim_flags(base_args: Sequence[str] = (), flags: Sequence[str] = ()) -> list[str]:
    options = {arg.partition("=")[0] for arg in (*base_args, *flags)}
    slim = []
    if "--safe-mode" not in options:
        slim.append("--safe-mode")
    if "--permission-mode" not in options:
        slim.extend(["--permission-mode", "dontAsk"])
    return slim


class ClaudeAdapter(ProviderAdapter):
    protocol = "claude"
    session_glob_pattern = ".claude/projects/*/{session_id}.jsonl"
    needs_fresh_session_id = True
    uses_output_file = False
    appends_session_suffix = False
    persists_failed_session_id = True
    supports_auto_recovery = False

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
        role: str | None = None,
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
        reviewing = (role or spec.get("role")) == "reviewer"
        if reviewing:
            validate_review_tools(member, allowed_tools)
            spec = dict(spec, base_args=_review_args(spec["base_args"]))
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
        if reviewing:
            meta["permission_mode"] = "read-only"
        return command, meta

    def build_scope_flags(self, *, spec, member, add_dirs, allowed_tools, expand_path_fn=expand_path):
        return build_scope_flags(
            spec=spec, member=member, add_dirs=add_dirs, allowed_tools=allowed_tools,
            expand_path_fn=expand_path_fn,
        )

    def session_parts(self, *, session, spec, base_args, sessions=None):
        flags = claude_session_parts(session, sessions=sessions)
        return base_args, [], flags

    def build_interactive_command(
        self, *, executable, meta, cwd, session_id, resume=False, resume_file=None,
    ) -> str:
        args = [str(executable or "claude")]
        model = meta.get("model")
        effort = meta.get("effective_effort")
        if isinstance(model, str) and model:
            args.extend(["--model", model])
        if isinstance(effort, str) and effort:
            args.extend(["--effort", effort])
        if resume:
            args.extend(["--resume", session_id])
        else:
            args.extend(["--session-id", session_id])
        return f"cd -- {shlex.quote(cwd)} && exec {shlex.join(args)}"

    def parse_headless_output(self, stdout_text, *, output_file=None, sessions=None):
        module = sessions or base.sessions_module
        return module.parse_claude_output(stdout_text)

    def summarize_event(self, obj: dict) -> str | None:
        kind = str(obj.get("type") or "")
        if kind == "stream_event":
            event = obj.get("event")
            if isinstance(event, dict):
                text = base.extract_event_text(event)
                if text:
                    return text
                nested_type = event.get("type")
                if isinstance(nested_type, str) and nested_type:
                    return nested_type
        if kind == "assistant":
            message = obj.get("message") if isinstance(obj.get("message"), dict) else obj
            content = message.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict):
                        if block.get("type") == "tool_use" and isinstance(block.get("name"), str):
                            return f"tool:{block['name']}"
                        text = base.extract_event_text(block)
                        if text:
                            return text
            text = base.extract_event_text(message)
            if text:
                return text
        if kind == "result":
            if obj.get("is_error"):
                return base.extract_event_text(obj.get("result")) or "error"
            return base.extract_event_text(obj.get("result")) or base.extract_event_text(obj.get("text")) or "result"
        if kind == "system":
            subtype = obj.get("subtype")
            return f"system:{subtype}" if subtype else "system"
        if kind in ("user", "tool_result"):
            text = base.extract_event_text(obj)
            if text:
                return text
        if kind == "error":
            return base.extract_event_text(obj.get("error")) or base.extract_event_text(obj.get("message")) or "error"
        return base.extract_event_text(obj) or kind or None

def build_headless_command(*args, **kwargs):
    return ClaudeAdapter().build_headless_command(*args, **kwargs)
