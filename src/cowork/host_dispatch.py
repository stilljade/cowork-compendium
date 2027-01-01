from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

from . import config, sessions

URL = "http://127.0.0.1:8765/mcp"
_TOOLS = {"dispatch_cli", "start_cli_job", "read_job"}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("中台本地调用拒绝重定向")


def protected_client():
    if sys.platform != "darwin":
        return False
    marked = os.environ.get("COWORK_EGO_CLIENT") == "1"
    from . import browser_policy

    query = ctypes.CDLL("/usr/lib/libsandbox.dylib").sandbox_check
    query.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    if not all(query(os.getpid(), name, 0) == 1 for name in (b"lsopen", b"appleevent-send")):
        if marked:
            raise PermissionError("未确认中台客户端的浏览器限制")
        return False
    proc = subprocess.run(browser_policy.seatbelt(["/usr/bin/true"]), stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if proc.returncode and marked:
        raise PermissionError("当前沙盒与中台浏览器策略不匹配")
    return proc.returncode == 0


def _check_receiver():
    if config.STATE_DIR != config.ROOT / "state":
        raise ValueError("隔离状态目录不能转发到本机中台")
    target = config.STATE_DIR / "cowork_http_mcp.pid"
    if not target.is_file() or target.is_symlink() or target.stat().st_uid != os.getuid():
        raise PermissionError("无法核验中台进程文件")
    pid = int(target.read_text(encoding="ascii").strip())
    if pid <= 1 or pid == os.getpid():
        raise ValueError("中台进程无效或递归调用")
    os.kill(pid, 0)
    return pid


def _request(tool, params):
    if tool not in _TOOLS:
        raise ValueError("非派单接口")
    from . import mcp_server as api

    pid = _check_receiver()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    sid = None

    def rpc(method, args, ident):
        nonlocal sid
        data = {"jsonrpc": "2.0", "method": method, "params": args}
        if ident:
            data["id"] = ident
        response, current = api._post_jsonrpc(opener, URL, data, session_id=sid, timeout=None)
        if sid and sid != current:
            raise ValueError("中台会话变化")
        sid = current
        if ident:
            return api._require_jsonrpc_result(response, ident, method)

    try:
        rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                           "clientInfo": {"name": "cowork-ego-client", "version": "1"}}, 1)
        if not sid:
            raise PermissionError("中台没有建立独立会话")
        rpc("notifications/initialized", {}, None)
        status = api._extract_tool_call_json(rpc("tools/call", {"name": "status", "arguments": {}}, 2))
        rt = status.get("mcp_runtime") or {}
        sha = api._package_sha256(Path(__file__).resolve().parent)
        if (not sha or status.get("ok") is not True or rt.get("pid") != pid or rt.get("stale") is not False
                or rt.get("boot_sha256") != sha or rt.get("disk_sha256") != sha or tool not in rt.get("tools", [])):
            raise PermissionError("中台版本或进程不匹配，未派单")
        reply = rpc("tools/call", {"name": tool, "arguments": params}, 3)
        if reply.get("isError"):
            raise ValueError("中台调用失败，请核对任务状态，勿重复提交")
        if tool == "dispatch_cli":
            parts = [i["text"] for i in reply.get("content", []) if i.get("type") == "text"]
            if len(parts) != 1:
                raise ValueError("中台派单返回格式不符")
            return parts[0]
        return api._extract_tool_call_json(reply)
    finally:
        api._close_mcp_session(opener, URL, sid)


def _argument(value):
    if isinstance(value, os.PathLike):
        return str(Path(value).absolute())
    if isinstance(value, (tuple, list)):
        return [_argument(v) for v in value]
    return value


def forward(tool, values):
    if tool not in ("dispatch_cli", "start_cli_job") or values.get("member") not in ("codex_ro", "codex_rw"):
        raise ValueError("仅接受受管 Codex 派单")
    params = {k: _argument(v) for k,v in values.items() if v is not None}
    unsupported = {"timeout_sec", "_budget_attempt_id", "log_dir", "write_scopes"}
    if tool == "start_cli_job":
        unsupported.add("max_return_chars")
    for field in unsupported:
        if field in params:
            raise ValueError(f"受管派单不支持 {field}，未调用中台")
    for field in ("_background", "transport_debug", "allow_self_cli"):
        if params.pop(field, False) is not False:
            raise ValueError(f"受管派单不支持 {field}，未调用中台")
    identity = sessions.normalize_main_identity(params.get("main_cli"), params.get("main_session_id"))
    identity = identity or sessions.get_active_main()
    if not identity:
        raise ValueError("受管派单缺少主会话")
    pm = config.resolve_active_pm(main_cli=identity[0])
    if pm == "codex" or config.load_team()["pm_by_main_cli"].get(identity[0]) != pm:
        raise ValueError("禁止 PM 自调或跨身份转发")
    params["main_cli"], params["main_session_id"] = identity
    cwd = params.get("cwd", str(config.ROOT))
    if not isinstance(cwd, str) or not cwd.strip() or not Path(cwd).is_dir():
        raise ValueError("工作目录无效")
    params["cwd"] = str(Path(cwd).absolute())
    for field in ("fallback_evidence", "chatgpt_web_evidence"):
        if params.get(field):
            params[field] = str(Path(params[field]).expanduser().absolute())
    if "reviewed_files" in params:
        if not isinstance(params["reviewed_files"], list):
            raise ValueError("复核文件必须为路径列表")
        params["reviewed_files"] = [str(Path(p).expanduser().absolute()) for p in params["reviewed_files"]]
    return _request(tool, params)


def read_job(key, wait_sec, include_result):
    return _request("read_job", {"job_id": key, "wait_sec": max(0, min(int(wait_sec), 10)),
                                 "include_result": include_result})
