# 中台派单与门禁实操避坑（code-first-ops 参考）

## 1. 同步派单与短回复日志落盘
- **首参名是 `task`，不是 `prompt`**：Python 调用签名为 `dispatch_deepseek(task, cwd=..., author=..., task_kind=..., task_profile=..., task_id=..., terminal=False)`，`timeout_sec` 保持默认 `None`，同步和异步派单都禁止手传超时。
- `dispatch_cli(member, prompt, ...)` 使用通道名和提示词，`dispatch_deepseek(task, ...)` 使用任务文本。短回复可能直接返回，请按任务保存原文。
- **返回纯 `str` 且短回复未必新建 `.log`**：对比调用前后 `state/logs/dispatch-deepseek-*.log` 时，若第二轮闭环复核等短回复未生成新日志文件（`NEW_LOGS: []`），必须直接将返回值 `out` 原文落盘或追加至任务目录 `review-deepseek.md`，切勿误判为调用失败或漏存终轮 `VERDICT: APPROVE`。

- **会话复用**：跨项目或切换读写模式前确认绑定范围，需新开时使用 `fresh_session=True`。业务返修或自动节流导致模型或思考深度变化时，系统校验绑定后重建会话。单纯环境故障用 `pm reject --category env`，不升档。
- **权限与分工**：审阅者需要终端探针时先检查 `supports_ro_bash_probe`。`codex_ro` 和 `codex_rw` 均不接受追加目录或工具列表。只读通道会记为审者，Codex 写单使用 `codex_rw`。审查代码用 `task_kind="doc_review"`，支持代码审阅档位的成员可指定 `task_profile="code_review"`。Claude 写者只授权必要工具，明确禁止接管主会话或再次派单。跨家族复核须覆盖所有实际写者。
- **跨仓并行**：将 `cwd` 指向各自目标仓库，跨仓参考材料先打包。会话锁按主 CLI、主会话 ID、工作成员、读写模式和项目根目录区分。仅更换任务编号无法隔离同一把会话锁。
- **验收原文**：原生流运行进度见 `state/monitor/`。短回复直接保存完整返回值；长回复核实日志路径后检查末尾是否完整。写入后核对文件权限。上游报错时先核对实际改动和测试证据，保留失败记录。
- **长复核截断** 复核输出被截断时结论可能在日志末尾，应按返回的真实日志路径复制完整回执再过 `gate check-delivery`，不凭摘要验收。
- **跨目录与网络** 跨相邻目录操作只在授权范围内选最小共同根和路径白名单，涉及网络访问时由获授权宿主补验。
- **冷启动握手重试** AGY 零轮次冷启动握手失败且确认无副作用时可有限退避重试，遇到额度错误、已产生改动或需要人工验证时立即停止重试。
- **构建缓存锁** 沙箱无法获取构建工具的主机缓存锁时按环境限制处理，先做隔离验证再由宿主补齐正式构建，不绕过权限。

## 2. `gate check-delivery` 常见拒收避坑
- **核对派单身份**：多会话并行时，核实当前 PM 和主会话。交付时的任务编号、写者、`--task-kind` 和 `--attempt-id` 须与写单记录一致。
- **多窗口隔离** 并行窗口显式使用本次已确认的 `COWORK_ACTIVE_PM` 与对应日志目录隔离派单和验收，不写死 PM，同步直派使用 `dispatch_deepseek`。
- **验证证据**：`--verify-evidence` 指向纯 JSON 对象文件，日志另存。至少提供一个状态字段。`ok` 须为布尔值，`returncode` 和 `tests.returncode` 须为整数，布尔值不能当作整数。所有已提供字段类型正确后，`ok` 为真或任一退出码为零即可通过。
- **验收重试**：必需文件缺失、验证格式错误、要求的工作区指纹无效或不匹配、误传报错日志或打回复核回执会触发 `GateInputError`。门禁拒收并保留原尝试，修正后可用同一派单编号重试。角色校验失败或验证结果明确失败会记为返修。
- **复核回执**：64 KiB 以内全文检查。更大文件先查开头 32 KiB，未命中再查末尾 32 KiB，跳过尾段开头的残行。以首个可识别的 `VERDICT:` 行为准，忽略大小写并兼容常见 Markdown 修饰。通过用 `APPROVE`，兼容 `APPROVED`、`PASS`、`PASSED`。打回用 `REJECT`，兼容 `REJECTED`、`FAIL`、`FAILED`。旧回执缺少结论行时仍执行其他证据检查。
- **PM 临时直接接手模式下**：可省略 `--attempt-id`，但仍必须传入真实落盘的 `--author-log`、跨家族只读复核回执 `--review-file` 及必填 `--task-kind`；交付前先确保 `author-log` 与 `review-file` 已同步写入最新产物指纹和闭环修复说明。
- **外部仓可信凭证** 在 `<external-repo>` 中运行 `python3 -B "<hub-root>/manage.py" check --json --bind <TASK_ID> <ATTEMPT_ID> --delivery-file <f1> --delivery-file <f2>`，再向 `gate check-delivery` 传入 `--verify-evidence ~/.cowork-verification-v1/<run_id>.json`。手写凭证会触发 `trusted check run_id required`。每个 `--delivery-file` 只接一个路径，逐项重复以覆盖全部文本、代码和 SVG。检查器按 `utf-8-sig` 解码并拒绝空字节，严禁传入 PNG、GIF、MP4 等二进制文件。媒体用作者日志和独立视觉抽检回执佐证。
- **在 `check --bind` 前做 0 秒预检** 在外部仓运行 `PYTHONPATH="<hub-root>/src" python3 -B -c "from cowork import annotation_guard; annotation_guard.check_files('code', ['<f1>', '<f2>'], [])"`。路径列表须与正式检查一致。检查覆盖各文件相对目标仓 `HEAD` 的全部改动，其他会话遗留的未提交注释也可能触发拦截。
- **`pm start` 参数名** 交付物、验收标准和停止条件依次使用 `--deliverable`、`--verify`、`--stop`。误用 `--deliverables`、`--verification` 或 `--acceptance` 会导致建卡失败。

## 3. 跨家族闭环复核控轮写法
- 首轮复核提示词明确要求「仅报真实生产/越界/渲染/UI/内存 P0–P1 缺陷并附行号或可复现依据，末尾单独输出 `VERDICT: APPROVE` 或 `VERDICT: REJECT`」。
- 修复后第 2 轮仅要求逐条核验上轮缺口是否闭环、不再扩大范围，以高信噪比快速收敛。
- **长文盲审分包** 按实测体量分包并保留进度，瞬时故障可有限重试，遇到认证或验证必须停手，复审仅聚焦被退回片段及必要上下文。

## 4. 监控与额度
- **切换成员前**：遇到 429 先刷新供应方额度并核对仍有效的冷却记录，执行 `gate check-skip`。如果备选成员的推理档位或写入能力受限，先说明差异和预计恢复时间，按用户授权执行。
- 同一任务对同一成员的多次派单应串行执行。看到 `queued_for_lock` 时先核对持锁任务，AGY 停滞告警需结合进程与最新进展判断。
- 长文审阅需要完整反馈时，可用 `skip_standard_prompt=True` 避免短回复模板截断结论。Gemini Pi 的简短文案用 `copy`，正式长文用 `document`。
- ChatGPT Web 共享 Codex 额度。执行前查看 `manage.py status --json` 中的 `live_routing.image` 和成员可用性。发生下载故障时先恢复已有结果，避免重复提交。
- **拆分成员与共享额度源统一走映射键**：当同一账号拆分为主会话与独立执行位（如 `antigravity` / `agy_worker`）或配置共享额度源（如 `chatgpt_web` → `codex`）时，凡新增读取 `state/provider_quota_cache.json` 或 `low_quota` 水位的逻辑，必须复用 `quota.py` 的共享/别名映射函数，严禁直接用裸 `member_id` 查缓存键导致自动节流静默失效。
