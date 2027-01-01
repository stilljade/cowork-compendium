import json
import os
import sys
from pathlib import Path


def _install():
    blocked = {s.casefold() for s in json.loads(Path(__file__).with_name("browsers.json").read_text())}
    blocked.update(("open", "osascript", "xdg-open"))

    def check(event, args):
        if event == "import" and args[0].partition(".")[0] == "playwright":
            raise ImportError("COWORK_EGO_ONLY: 网页测试请用 ego-browser 或 EGO MCP")
        if event not in ("subprocess.Popen", "os.exec", "os.posix_spawn", "os.spawn"):
            return
        exe = args[1 if event == "os.spawn" else 0]
        if not isinstance(exe, (str, bytes, os.PathLike)):
            return
        path = os.fsdecode(exe)
        for name in (path, os.path.realpath(path)):
            if os.path.basename(name).casefold() in blocked:
                raise PermissionError("COWORK_EGO_ONLY: 请用 ego-browser 或 EGO MCP，禁止直接启动浏览器")

    sys.addaudithook(check)


if __name__ == "sitecustomize":
    try:
        _install()
    except Exception as error:
        sys.exit(f"COWORK_EGO_ONLY: {error}")
