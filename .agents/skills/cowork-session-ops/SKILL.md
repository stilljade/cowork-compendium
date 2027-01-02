---
name: cowork-session-ops
description: 共事录主会话声明、worker 会话绑定键、历史任务检索续接、terminal=False 非交互沙箱与 monitor/resume 一键接管手册。
---

# 共事录会话绑定、监控与一键接管

## 1. 主会话声明与绑定键
- 首次派单前运行 `python3 -B manage.py sessions claim --main-cli <cli> --session-id <id>`（或在派单时同时传 `main_cli` 与 `main_session_id`；只传其一视为无效参数）。DeepSeek 可用 `$DEEPSEEK_SESSION_ID`，Codex / Claude / Antigravity 使用稳定会话 ID，同一主会话内保持同值。
- 中台记住当前活动主会话后，同主会话后续派单可省略上述两参；切换主会话时必须重新 claim（或带新参数）覆盖。
- **绑定键**：`(main_cli, main_session_id, worker, mode, project_root)`。同一主会话在同一项目反复派给同一 worker 时复用原生会话；只读/可写按变体分槽（如 `codex_ro` / `codex_rw`、`deepseek_ro` / `deepseek_rw`、`grok_ro` / `grok_rw`），同一绑定串行执行。
- 绑定与 usage 落盘 `state/sessions/bindings.json`；休眠绑定按最后使用时间满 **14 天** 自动清理。

## 2. 历史任务查询与原生续接
- 查询旧任务与会话：
  `python3 -B manage.py sessions tasks [--task-id <id>] [--search <kw>] [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--limit N] [--json]`
  （`--since` / `--until` 按上海时间更新日期筛选且含当天，筛选条件可组合；`--search` 忽略大小写匹配任务 ID 或简报标题。）
- 续接参数：传入 `dispatch_cli(..., task_id=<id>, fresh_session=False)` 按原生 session ID 严格续接；`fresh_session=True` 强制新建；新 `task_id` 默认新建；续接失败时保留原任务会话并报告错误。
- 已接入原生续接的 CLI：Codex（`exec resume <sid>`）、Claude（`--resume <sid>`）、Gemini Pi（Pi `--session`）、AGY（`agy --conversation`）、Grok（`--resume <sid>`）、DeepSeek（`--session-id <sid>`）。Gemini Pi 与 agy 的绑定派单结果末尾附 `[session_id: <id>]`；未接入原生续接的 worker 按一次性派单处理。
- 超时与压缩：中台默认不设总超时与最短超时（调用方常规派单禁手传 `timeout_sec`，显式正整数原样生效），长任务优先走异步 `start_cli_job` / `start_deepseek_job` + `read_job`。上下文 token 仅作观测，压缩由 worker CLI 原生处理。

## 3. 默认非交互流与原生沙箱（`terminal=False`）
- `dispatch_cli` / `dispatch_deepseek` / `start_cli_job` / `start_deepseek_job` 默认 `terminal=False`，不再每次弹出可见终端。
- 启动前校验原生沙箱：`codex_ro` 为 `read-only`、`codex_rw` 为 `workspace-write` 且禁用内置浏览器插件；`deepseek_ro` / `dispatch_deepseek` 固定 `--permission-mode read-only`、`deepseek_rw` 为 `workspace-write`。
- 全量真实 usage 写入 `state/monitor/events.jsonl`、`live.log` 与 `runs.json`。仅在显式传 `terminal=True` 时走交互终端；若 `config/team.json` 将 `policies.require_visible_terminal` 显式改回 `true`，门禁会拦截 `terminal=False`。

## 4. 实时监控与单窗接管（`monitor` / `resume`）
- 绑定与缓存基线：`manage.py sessions status --json`、`manage.py sessions usage --json`。
- 活跃/最近派单监控：`manage.py monitor [--follow] [--active] [--limit 20] [--interval 1.0] [--json]`（查看状态、成员/角色/模式、耗时、进度、真实 token 与缓存率、接管命令）。
- 原生单窗接管：`manage.py resume --task-id <id> [--member <m>] [--dry-run] [--json]`。校验原生会话文件/ID 后，在单个 macOS Terminal 窗口执行对应原生接管命令：`codex resume <sid>`、`deepseek --profile headless --permission-mode <read-only|workspace-write> --session-id <sid> -`、`pi --approve --session <file>`、`claude --resume <sid>`、`agy --resume <sid>`、`grok --resume <sid>`。
