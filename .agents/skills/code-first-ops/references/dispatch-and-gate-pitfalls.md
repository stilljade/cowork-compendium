# 中台派单与门禁实操避坑（code-first-ops 参考）

## 1. 同步派单与短回复日志落盘
- **首参名是 `task`，不是 `prompt`**：Python 调用签名为 `dispatch_deepseek(task, cwd=..., author=..., task_kind=..., task_profile=..., task_id=..., terminal=False)`，`timeout_sec` 保持默认 `None`，同步和异步派单都禁止手传超时。
- `dispatch_cli(member, prompt, ...)` 使用通道名和提示词，`dispatch_deepseek(task, ...)` 使用任务文本。短回复可能直接返回，请按任务保存原文。
- **返回纯 `str` 且短回复未必新建 `.log`**：对比调用前后 `state/logs/dispatch-deepseek-*.log` 时，若第二轮闭环复核等短回复未生成新日志文件（`NEW_LOGS: []`），必须直接将返回值 `out` 原文落盘或追加至任务目录 `review-deepseek.md`，切勿误判为调用失败或漏存终轮 `VERDICT: PASS`。

- **会话复用**：跨项目或切换读写模式前确认绑定范围，需新开时使用 `fresh_session=True`。业务返修或自动节流导致模型或思考深度变化时，系统校验绑定后重建会话。单纯环境故障用 `pm reject --category env`，不升档。
- **权限与分工**：只读审阅者需要探针时检查 `supports_ro_bash_probe`。`codex_ro` 不接收 `add_dirs` 或 `allowed_tools`，跨仓材料先打包。Claude 写者仅授予所需工具，并明确禁止接管主会话或再次派单。跨家族复核须覆盖所有实际写者。
- **验收原文**：原生流运行进度见 `state/monitor/`。短回复直接保存完整返回值；长回复核实日志路径后检查末尾是否完整。写入后核对文件权限。上游报错时先核对实际改动和测试证据，保留失败记录。

## 2. `gate check-delivery` 常见拒收避坑
- **`--verify-evidence` 必须是纯净 JSON 对象文件**：不得把 stdout/stderr 混杂前置日志行（如进度提示或文本头）的输出文件直接传入，否则会被判定为非合法 JSON 对象而拒收并记失败尝试；请传入 CLI/测试直接生成的干净 `.json` 报告，包含 `ok: true`、`returncode: 0` 或嵌套的 `tests.returncode: 0`。
- **PM 临时直接接手模式下**：可省略 `--attempt-id`，但仍必须传入真实落盘的 `--author-log`、跨家族只读复核回执 `--review-file` 及必填 `--task-kind`；交付前先确保 `author-log` 与 `review-file` 已同步写入最新产物指纹和闭环修复说明。

## 3. 跨家族闭环复核控轮写法
- 首轮复核提示词明确要求「仅报真实生产/越界/渲染/UI/内存 P0–P1 缺陷并附行号或可复现依据，末尾单独输出 `VERDICT: PASS` 或 `VERDICT: FAIL`」。
- 修复后第 2 轮仅要求逐条核验上轮缺口是否闭环、不再扩大范围，以高信噪比快速收敛。

## 4. 监控与额度
- 同一任务对同一成员的多次派单应串行执行。看到 `queued_for_lock` 时先核对持锁任务，AGY 停滞告警需结合进程与最新进展判断。
- 长文审阅需要完整反馈时，可用 `skip_standard_prompt=True` 避免短回复模板截断结论。Gemini Pi 的简短文案用 `copy`，正式长文用 `document`。
- ChatGPT Web 共享 Codex 额度。执行前查看 `manage.py status --json` 中的 `live_routing.image` 和成员可用性。发生下载故障时先恢复已有结果，避免重复提交。
- **拆分成员与共享额度源统一走映射键**：当同一账号拆分为主会话与独立执行位（如 `antigravity` / `agy_worker`）或配置共享额度源（如 `chatgpt_web` → `codex`）时，凡新增读取 `state/provider_quota_cache.json` 或 `low_quota` 水位的逻辑，必须复用 `quota.py` 的共享/别名映射函数，严禁直接用裸 `member_id` 查缓存键导致自动节流静默失效。
