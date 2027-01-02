# 中台派单与门禁实操避坑（code-first-ops 参考）

## 1. 派单参数、DeepSeek 通道与日志落盘
- **必传参数与自调拦截**：`dispatch_cli` / `dispatch_deepseek` 必传 `task_kind`；写入/主写成员执行非 `research` 任务必指定跨家族 `reviewer`；`dispatch_deepseek` / `start_deepseek_job` 执行非 `research` 任务必传原作者 `author`。默认禁止 PM 通过 CLI 子进程自调（`block_pm_self_cli_dispatch: true`，如禁自调 `agy --print` 防同池双扣；当前会话主写走 `check-role` 授权）。
- **DeepSeek 显式通道与无头命令**：成员 ID `deepseek`，变体 `deepseek_ro` / `deepseek_rw`，命令为 `deepseek --profile headless --patch config/deepseek_patches/<level>.yml --permission-mode <read-only|workspace-write> --json -`。`dispatch_deepseek` / `start_deepseek_job` 与 `deepseek_ro` 恒只读不提权；`deepseek_rw` 仅限 `code` / `script` 且须传跨家族 `reviewer`，经真实 `deepseek` 身份、PM 与配额门禁后使用 `workspace-write`，不追加目录。
- **最小切片、异步与标准化复核/等待**：派单给本地 CLI 前默认传 `context_files` / `include_diff=True` 或先跑 `manage.py pack-context` 打包最小行号切片，严禁无切片让冷启动 CLI 全仓扫描。同步派单超 `dispatch_limits.max_return_chars`（默认 1500 字）自动落盘 `state/logs/`；跨家族复核统一走 `manage.py pm review --task-id <id> --files <...>`（自动绑定作者最新尝试与 `VERDICT:` 契约），后台等待统一走 `manage.py wait --job-id <id> --no-result --json`（禁定时盲等），原复核人冷却/暂停时用 `manage.py pm handoff --task-id <id> --reviewer <新复核人>` 单独换审者，验收前确保 `--delivery-file` 与 `pm review --files` 清单一致。
- **复杂任务标准前缀**：仅对 `doc_review` / `second_opinion` 自动前置标准复述与控长前缀（`planning` / `code` / `script` / `writing` 默认豁免以省额度；高频小范围定向 `doc_review` 可显式传 `skip_standard_prompt=True`），可写/只读模板以 `config/team.json` 的 `complex_task_prefix` 为准，只读主审严禁越权改文件。
- **首参不对称**：`dispatch_deepseek(task, ...)` 首参是 `task`，`dispatch_cli(member, prompt, ...)` 第二参是 `prompt`；两者均禁传 `timeout_sec`。
- **短回复与长日志**：`<=1500` 字可能不新建 `state/logs/dispatch-*.log`，先核实存在再引用，否则直接把返回值写入 `review_*.md`。超长输出截断会丢末尾 `VERDICT:`，提取完整日志正则用 `完整日志已落盘：(.+?\.log)`（兼容路径空格）。
- **`codex_ro` / `codex_rw` 与 `deepseek_rw` 边界**：`codex_ro`/`codex_rw` 不支持 `add_dirs` 或 `allowed_tools`；跨兄弟目录可将 `cwd` 设为公共父目录并锁定白名单。`codex_rw` 沙箱断网且无 `~/.gradle` 锁，联网校验与 Gradle 构建由宿主机 PM 接力。`deepseek_rw` 落盘的 `0600` 常规文件已由 `dispatch.py` 自动修正为 `0644`（排除凭据）。
- **返修与自动切档重建**：仅当自动路由实际改变 `(model, effort)` 时才重建任务会话，此时新会话看不到 R1 历史，Prompt 须内联完整打回意见与精确行号。
- **防 `claude` 二次代派与 PM 漂移**：`config/team.json` 已为 `claude` 自动注入禁 `sessions claim` 与二次代派前缀；纯前端/Node 任务仍可按需收紧 `allowed_tools`。若仍发生漂移，立即重新 `sessions claim` 并切第 3 家族复核。
- **尾帧上游 `502` 收口**：`claude` 已落盘代码后仅尾帧回包报 `502`，先核改动与回归再决定是否收口，严禁盲目丢弃重跑。
- **原创技术规格措辞**：向 `codex_rw` 派发参考/复刻类开发单用客观技术规格描述，避免写“1:1 抄袭/复刻某成品”。

## 2. 无头 `agy` 与并发隔离
- **无头 `agy_rw` / `agy_ro` 禁区**：禁调外部 MCP（如 `mcp_agy-fast_*`），禁读 `.git/` 与已删路径；跨目录传 `add_dirs`。被拒无输出时查本地会话 DB 的 `steps` 表定位。
- **冷启动瞬断重试**：`agy_rw` 同时满足 `[ERROR]` + `"num_turns":0` + 瞬态握手标记（`invalid model selection` / `Eligibility check failed` / `loadCodeAssist` / `: EOF` / `connection reset`）时可退避 10s 重试最多 3–4 次；`num_turns > 0` 或额度耗尽严禁重试。
- **跨仓并行与锁隔离**：`session_lock` 按 `[main_cli, main_session_id, worker, mode, project_root]` 隔离。操作外部仓时把 `cwd` 设为目标仓根目录、中台放入 `add_dirs`。多窗并行调 `dispatch_deepseek` / `gate check-delivery` 时首次即显式透传 `COWORK_ACTIVE_PM` 与 `--main-cli` / `--main-session-id`，防切窗误记失败。
- **多 CLI 全通道真机探针**：改模型/思考档或无头参数后须逐一实跑受影响的本机真实 CLI（确认上游接受顶档、不破坏文件工具与续接、无隐藏副作用如 `agy --disable-slash-commands` 会使 `--mode plan` 失效）。

## 3. 门禁实操与视觉通道
- **外部仓 `check --bind` 前预检**：`--delivery-file` 为可重复单值选项且禁传二进制文件（如 PNG/GIF/MP4）。耗时全测前先跑 `annotation_guard.check_files('code', [...], [])` 0 秒预检。
- **`terminal=False` 归档作者日志**：不写 `dispatch-*.log` 时从 `state/monitor/runs.json` 与 `live.log` 按 `attempt_id` 抽取为独立常规文件 `author_<member>.log`。
- **长文深审解除 600 字模板**：超长 `doc_review` 传 `skip_standard_prompt=True`，并在 Prompt 首段写明解除字数上限。多窗批审按成员开并行泳道、单成员内串行；`deepseek` adapter 已自动拦截 `</｜DSML｜` 截断残片并返回错误触发重跑。
- **Google Flow / `ego-browser`**：用英文构图起手 + 双引号锁简体中文渲染词更稳。生图后下载超时严禁重试提交（防重复扣点），从页面 `<canvas>` 导出。`ego-browser nodejs` 须经 stdin 传参，勿传文件路径。
- **跨会话接力**：调 `ConversationService/CreateConversation` 须显式传 `model` 与 `projectId`，首条指令先 `sessions claim`；新/改脚本交接前先跑 `ast.parse` 与 `--help`。
