---
name: code-first-ops
description: >-
  Use for managed projects and team tasks. Read the client workflow, claim the
  main session and run pm decide. Route authors and independent reviewers,
  check live quotas, and verify the actual delivery with manage.py.
---

# Code-First 多 Agent 协作门禁与路由规范

## 0. 开工路由

**禁令** 禁止新增解释性注解，保留类型、@装饰器与必要指令。成稿不夹旁注，证据单放。可判定规则用代码硬拦，检查失败或异常即阻断，AI 不得豁免。独立复核实际稿与增量，发现违规即打回。难以编码的设计取舍经盲测有证才保留。be empirical 用一手证据检验假设。prove empirically 在授权内实跑用户路径，给出预期、实见与证据。编译不能代替验收。用 --delivery-file 指向每份实际交付物。

1. **先判模式** 主会话以实际入口运行 `tools/workflow_entry.py show --entry <入口>`。只有局部、可逆、低风险且易验收的单一功能可用 `--isolated`。核心、跨模块、图像、视频、公开或付费任务走团队。有歧义先查一手材料，见[决策原则](references/decision-principles.md)。
2. **入口选择** 主会话用 `sessions claim` 登记并回读 `status --json`，运行 `pm decide --task-kind <类型> --task-profile <档位> --risk low|high|unknown --verifiability strong|weak|unknown --json`。桌面端用 antigravity，仅任 PM 时启用。独立执行位用 agy。
3. **主写和复核** ChatGPT 和 Codex 由 Codex 兼任 PM 和主写，禁止自调。委派用 `--delegate`。其他 PM 紧急接手要提交原因和证据。团队用 `pm start --mode auto --reviewer <跨家族成员>` 指定任务、决策参数、目标、范围、产物、验收和停止条件。沿用同一 task_id。先核对实时可用性，只能因暂停或冷却经 `gate check-skip` 跳过，工具故障先复现修复。通过 `gate check-delivery` 才能交付。

## 1. 团队路由

<!-- AUTO-GENERATED:TEAM_ROUTING:START -->
`python3 -B tools/sync_code_first_skill.py` 根据 `config/team.json` 生成。实时查 `manage.py guide --json`。

| 分工 | 配置 |
|---|---|
| Tier-1 核心成员 | `antigravity`（Antigravity / `gemini`）、`claude`（Claude / `gpt`）、`codex`（Codex / `gpt`）、`deepseek`（DeepSeek / `deepseek`）、`google_flow`（Google Flow / `gemini`）、`gemini_pi`（Gemini Pi / `gemini`）、`agy_worker`（AGY / `gemini`）、`chatgpt_web`（ChatGPT Web / `gpt`） |
| Tier-2 外围可插拔成员 | `aws_quick`（AWS Quick / `aws_quick`）、`grok`（Grok / `grok`）、`doubao`（Doubao / `doubao`）、`codebuddy`（CodeBuddy / `tencent`） |
| 暂停 | 无 |
| 低额度预警成员 | 无 |
| 主会话 PM 可直接接手（仍须跨家族复核） | `codex`（Codex，入口 `chatgpt`/`codex`） |
| 复核顺位 | `codex`、`agy_worker`、`aws_quick`、`doubao`、`grok`、`deepseek`、`codebuddy`、`claude` |
| 网页 | `google_flow`（默认 `imagen-4` / `high`，自动封顶 `high`，`Fast` 关；分档：`image_draft`→`imagen-3`/`medium`、`video_default`→`veo-3-flash`/`medium`）；`chatgpt_web`（默认 `gpt-5` / `medium`，自动封顶 `high`，`Fast` 关；分档：`image_complex`→`gpt-5-pro`/`medium`、`image_draft`→`gpt-5`/`low`、`video_fallback`→`gpt-5`/`medium`） |

| task_kind | channel_routing |
|---|---|
| deterministic | local_script |
| research | gemini_pi → agy_ro → codex_ro → aws_quick → doubao_ro → grok_ro → codebuddy_ro → deepseek_ro → claude |
| planning | agy_ro → codex_ro → aws_quick → gemini_pi → doubao_ro → grok_ro → deepseek_ro → claude |
| writing | gemini_pi → agy_ro → aws_quick → doubao_ro → codex_ro → grok_ro → codebuddy_ro → claude |
| novel_writing | gemini_pi → agy_ro → doubao_ro → aws_quick → grok_ro → claude |
| doc_review, second_opinion | codex_ro → agy_ro → aws_quick → doubao_ro → grok_ro → deepseek_ro → claude |
| code | codex_rw → agy_rw → gemini_pi → doubao_rw → grok_rw → deepseek_rw → codebuddy_rw → claude |
| script | codebuddy_rw → agy_rw → codex_rw → doubao_rw → gemini_pi → grok_rw → deepseek_rw → claude |
| image | chatgpt_web → google_flow |
| video | google_flow → chatgpt_web |

- 不调度硬边界 仅允许在成员 `paused`（已停用） 或 `cooldown`（额度耗尽冷却中） 时不调度；遇工具/超时/脚本异常一律先定位修复，禁止绕开成员
- **共享额度联动（`quota_source`）**：`chatgpt_web`（ChatGPT Web）→ `codex`（Codex）
- 零超时硬边界（`forbid_caller_timeout_sec`）已全局禁止调用方传入 `timeout_sec`
<!-- AUTO-GENERATED:TEAM_ROUTING:END -->

## 2. 执行与交付

- 规则写入配置和运行时校验，修改团队配置后重新生成上表。用 `pack-context` 提供最小切片。只通过 cowork.dispatch 或 MCP 派单，显式传 task_kind、task_profile、task_id 和角色，不手填模型、深度和时限。默认非交互。Claude 写入显式授予最小工具集。DeepSeek 主写仅限工作区内 code/script，专用接口恒只读。网页图像与视频遇登录或人工验证立即停止并报告，禁止擅自降级。
- `monitor --active` 查进度，`resume --task-id <编号> --dry-run` 核对接管目标。stopped 仅是阶段结果。`pm board` 查尝试，`pm export-thread` 导出记录，`route --report` 看用量，`cleanup --dry-run` 预览清理。
- 派审前运行 `gate pre-review --task-dir <目录> --author-log <日志> --delivery-file <文件>`。任务卡、日志、复核文件须独立非空，交付物逐件传入。复核指定 role=reviewer、reviewed_attempt_id、reviewed_files。局部复审用 review_scope=local_fix，先独立检查完整增量再核销缺口。高风险或 expanded 新开会话。
- `pm reject --task-id <编号> --attempt-id <主写派单> --reason <缺口> --rework-type local_fix|missing_evidence|reasoning|env`。局部修复、补证和环境问题优先复用有效档位，推理不足升档。连续两次业务返修停止并重新分析。
- `accept` 传任务编号、主写及复核派单编号、日志、复核文件和全部交付物。代码与脚本用 `--run-check`，或用 `check --json --bind <任务> <派单> --delivery-file <文件>` 获取 `--verify-evidence`。同指纹复用不延长原凭据一小时期限。强制重测设 `COWORK_NO_VERIFY_REUSE=1`。图片与视频用 `gate check-delivery` 另传 `--web-receipt`。见[派单与门禁](references/dispatch-and-gate-pitfalls.md)。
