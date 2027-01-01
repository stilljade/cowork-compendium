from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
from pathlib import Path

RULE = "网页仅用 ego-browser，受限仅用 EGO MCP，均不可用即停。禁用其他浏览器、Playwright、Puppeteer、Selenium 绕行。"
_RUNTIME = Path(__file__).resolve().with_name("browser_runtime")
_BROWSERS = tuple(json.loads((_RUNTIME / "browsers.json").read_text(encoding="utf-8")))
_SANDBOX = "/usr/bin/sandbox-exec"


def _executable_pattern(name: str) -> str:
    return "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in name)


def _profile() -> str:
    if not {"Google Chrome", "Chromium", "chrome-headless-shell", "chromedriver"}.issubset(_BROWSERS):
        raise ValueError("COWORK_EGO_ONLY: 浏览器列表不完整")
    if not all(re.fullmatch(r"[a-zA-Z0-9 _-]+", name) for name in _BROWSERS):
        raise ValueError("COWORK_EGO_ONLY: 浏览器名称无效")
    names = sorted({s.lower() for s in _BROWSERS})
    patterns = "".join(f' (regex #"/{_executable_pattern(name)}$")' for name in names)
    return (
        '(version 1)(allow default)(deny lsopen)'
        '(deny process-exec (literal "/usr/bin/open") (literal "/usr/bin/osascript")'
        f'{patterns})'
        '(deny appleevent-send)'
    )


_PROFILE = _profile()


def _require_sandbox() -> None:
    if sys.platform != "darwin" or not os.access(_SANDBOX, os.X_OK):
        raise PermissionError("COWORK_EGO_ONLY: 当前系统没有可用的 macOS 浏览器执行限制")


def seatbelt(command: list[str]) -> list[str]:
    _require_sandbox()
    return [_SANDBOX, "-p", _PROFILE, *command]


def _codex_settings(mode: str) -> list[str]:
    base = {"read-only": ":read-only", "workspace-write": ":workspace"}.get(mode)
    if not base:
        raise PermissionError("COWORK_EGO_ONLY: 缺少受限 Codex 权限模式")
    hook = _RUNTIME / "guard.cjs"
    if not all(p.is_file() for p in (hook, _RUNTIME / "sitecustomize.py", _RUNTIME / "browsers.json")):
        raise PermissionError("COWORK_EGO_ONLY: 缺少浏览器限制文件")
    files = {f"/**/{name}.app" for name in _BROWSERS}
    files.update(f"/**/{name}" for name in _BROWSERS)
    files.update(f"/**/Contents/MacOS/{name}" for name in _BROWSERS)
    files.update(("/usr/bin/open", "/usr/bin/osascript", "/**/chrome", "/**/bin/chromium", "/**/bin/firefox"))
    deny = ",".join(json.dumps(name) + '="deny"' for name in sorted(files))
    require = "--require=" + json.dumps(str(hook), ensure_ascii=False)
    pythonpath = os.pathsep.join(filter(None, (str(_RUNTIME), os.environ.get("PYTHONPATH"))))
    settings = [
        'default_permissions="cowork_ego"',
        f'permissions.cowork_ego.extends="{base}"',
        'permissions.cowork_ego.filesystem={' + deny + '}',
        'shell_environment_policy.set.NODE_OPTIONS=' + json.dumps(require, ensure_ascii=False),
        'shell_environment_policy.set.PYTHONPATH=' + json.dumps(pythonpath, ensure_ascii=False),
    ]
    for plugin in ("browser", "chrome", "unified-computer-use", "computer-use"):
        settings.append(f"plugins.{plugin}@openai-bundled.enabled=false")
    for server in ("computer-use", "node_repl", "cua_repl", "chrome-devtools", "playwright", "puppeteer"):
        settings.append(f'mcp_servers.{server}={{enabled=false,command="/usr/bin/false"}}')
    mcp = shutil.which("ego-browser-mcp", path=os.pathsep.join((str(Path.home() / ".local/bin"), os.defpath)))
    if mcp:
        exe, *args = seatbelt([mcp])
        settings.extend([
            'mcp_servers.cowork_ego.command=' + json.dumps(exe),
            'mcp_servers.cowork_ego.args=' + json.dumps(args, ensure_ascii=False),
        ])
    return [part for setting in settings for part in ("-c", setting)]


def _codex(command: list[str], member: str) -> list[str]:
    _require_sandbox()
    args = list(command)
    matches = []
    for i, option in enumerate(args[:-1]):
        if option in ("-s", "--sandbox"):
            mode = args[i + 1]
        elif option == "-c" and args[i + 1].startswith("sandbox_mode="):
            raw = args[i + 1].partition("=")[2]
            if raw not in ('"read-only"', '"workspace-write"'):
                raise PermissionError("COWORK_EGO_ONLY: 无效的 Codex 沙盒配置")
            mode = raw[1:-1]
        else:
            continue
        matches.append((i, mode))
    if len(matches) != 1:
        raise PermissionError("COWORK_EGO_ONLY: 无法确认 Codex 沙盒权限")
    i, mode = matches[0]
    required = "workspace-write" if member == "codex_rw" else "read-only"
    if mode != required:
        raise PermissionError("COWORK_EGO_ONLY: 成员与 Codex 沙盒权限不符")
    args[i:i + 2] = _codex_settings(mode)
    return args


def worker(command: list[str], member: str) -> list[str]:
    if member in ("codex", "codex_ro", "codex_rw") and Path(command[0]).name == "codex":
        return _codex(command, member)
    return seatbelt(command)


def resume(command: str, protocol: str, cwd: str) -> str:
    prefix = f"cd -- {shlex.quote(cwd)} && exec "
    if not command.startswith(prefix):
        raise PermissionError("COWORK_EGO_ONLY: 接管命令格式不受支持")
    args = shlex.split(command[len(prefix):])
    worker(args, protocol)
    return prefix + shlex.join([sys.executable, "-I", "-B", str(Path(__file__).resolve()), protocol, *args])


if __name__ == "__main__":
    guarded = worker(sys.argv[2:], sys.argv[1])
    os.execvp(guarded[0], guarded)
