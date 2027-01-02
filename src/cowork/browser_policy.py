from __future__ import annotations

import json
import re
import shlex
import shutil
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    tomllib = None

RULE = "网页操作与测试只用 ego-browser，CLI 受限仅用 EGO MCP。禁止 Playwright、Puppeteer、Selenium 或系统命令绕行，禁止直启 Chrome。EGO 均不可用就停止并报告。"
_RUNTIME = Path(__file__).resolve().with_name("browser_runtime")
_CODEX_PLUGINS = ("browser", "chrome", "unified-computer-use", "computer-use")
_BROWSER_SERVERS = ("computer-use", "node_repl", "cua_repl", "chrome-devtools", "playwright", "puppeteer")


def _parse_toml_string(setting: str) -> str:
    if tomllib is not None:
        return str(tomllib.loads("mode=" + setting)["mode"])
    raw = setting.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        return str(json.loads(raw))
    if len(raw) >= 2 and raw[0] == raw[-1] == "'":
        return raw[1:-1]
    raise ValueError(f"unsupported TOML string literal: {setting!r}")


def _load_browsers() -> tuple[str, ...]:
    names = json.loads((_RUNTIME / "browsers.json").read_text(encoding="utf-8"))
    if (not isinstance(names, list)
            or not all(isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9 _-]+", name) for name in names)
            or not {"Google Chrome", "Chromium", "chrome-headless-shell", "chromedriver"}.issubset(names)):
        raise ValueError("COWORK_EGO_ONLY: 浏览器列表无效")
    return tuple(names)


_BROWSERS = _load_browsers()


def _ego_mcp() -> str | None:
    local = Path.home() / ".local/bin/ego-browser-mcp"
    return shutil.which("ego-browser-mcp") or shutil.which(str(local))


def _codex_settings() -> list[str]:
    settings = [f"plugins.{name}@openai-bundled.enabled=false" for name in _CODEX_PLUGINS]
    settings.extend(f'mcp_servers.{name}={{enabled=false,command="/usr/bin/false"}}' for name in _BROWSER_SERVERS)
    if mcp := _ego_mcp():
        settings.extend(["mcp_servers.cowork_ego.command=" + json.dumps(mcp),
                         "mcp_servers.cowork_ego.args=[]"])
    return [part for setting in settings for part in ("-c", setting)]


def _codex(command: list[str], member: str) -> list[str]:
    modes = []
    args = iter(command[1:])
    for token in args:
        if token == "--":
            break
        flag, eq, value = token.partition("=")
        if (flag in ("--yolo", "--full-auto", "--approve-for-me", "--profile", "--permission-profile",
                     "--dangerously-bypass-approvals-and-sandbox", "--sandbox-state-json")
                or token.startswith(("-p", "-P"))):
            raise PermissionError("COWORK_EGO_ONLY: Codex 权限选项冲突")
        if flag in ("-s", "--sandbox", "-c", "--config"):
            value = value if eq else next(args, "")
        elif token.startswith(("-s", "-c")) and not token.startswith("--"):
            flag, value = token[:2], token[2:]
        else:
            continue
        if flag in ("-s", "--sandbox"):
            modes.append(value)
            continue
        key, sep, setting = value.partition("=")
        key = key.strip().strip("\"'")
        if not sep or not re.fullmatch(r"[\w.@-]+", key):
            raise PermissionError("COWORK_EGO_ONLY: Codex 配置格式无效")
        if key == "sandbox_mode":
            modes.append(_parse_toml_string(setting))
        elif key.split(".")[0] in {"default_permissions", "permissions", "plugins", "mcp_servers"}:
            parts = key.split(".")
            if not (parts[0] == "mcp_servers" and len(parts) == 3 and parts[2] == "enabled" and setting.strip() == "false"):
                raise PermissionError("COWORK_EGO_ONLY: Codex 配置冲突")
    required = {"codex_ro": "read-only", "codex_rw": "workspace-write"}.get(member)
    if (len(modes) != 1 or modes[0] not in ("read-only", "workspace-write")
            or (required and modes[0] != required)):
        raise PermissionError("COWORK_EGO_ONLY: 无法确认 Codex 沙盒权限")
    return [command[0], *_codex_settings(), *command[1:]]


def worker(command: list[str], member: str) -> list[str]:
    if not command:
        raise ValueError("missing worker command")
    executable = Path(command[0]).name
    if member in ("codex", "codex_ro", "codex_rw") and executable == "codex":
        return _codex(command, member)
    if executable == "claude" and member.startswith("claude"):
        if any(arg == "--chrome" or arg.startswith("--chrome=") for arg in command[1:]):
            raise PermissionError("COWORK_EGO_ONLY: Claude Chrome 禁用")
        if "--no-chrome" not in command[1:]:
            return [command[0], "--no-chrome", *command[1:]]
    return list(command)


def resume(command: str, protocol: str, cwd: str) -> str:
    prefix = f"cd -- {shlex.quote(cwd)} && exec "
    if not command.startswith(prefix):
        raise PermissionError("COWORK_EGO_ONLY: 接管命令格式不受支持")
    tail = command[len(prefix):]
    args = shlex.split(tail)
    if not args or shlex.join(args) != tail:
        raise PermissionError("COWORK_EGO_ONLY: 接管命令格式不受支持")
    if protocol == "codex" and Path(args[0]).name != "codex":
        raise PermissionError("COWORK_EGO_ONLY: Codex 接管入口无效")
    return prefix + shlex.join(worker(args, protocol))
