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

1. **先判模式** 主会话开工、恢复或切换项目时运行 `python3 -B tools/workflow_entry.py show --entry <入口>`，派单和验收前复查版本。只读检查和已派单成员不得替换活动 PM。确定性工作走本地脚本。局部、可逆、低风险且易验收的单一功能可以单人执行。核心链路、跨模块开发、图像、视频、公开内容和付费任务须团队执行并跨家族独立复核。

   遇到歧义、证据冲突或方案取舍，先读原始材料，用自己的话简短重述一次目标与障碍。区分需求、建议和假设，为每种解释找能区分的证据。说明检查对象、通过条件和否决条件。授权内的明确工作直接推进，只有需要价值判断、缺少必要信息或授权时才询问。修改真实状态前核对对象和现状，修改后按同一口径复验。连续两次尝试未奏效，先检验共同前提。详见 [决策原则](references/decision-principles.md) 和 [实证方法](references/empirical-research.md)。

2. **入口选择** 用 `python3 -B manage.py sessions claim --main-cli <入口> --session-id <会话编号>` 登记，运行 `python3 -B manage.py status --json` 回读。用 `python3 -B manage.py pm decide --task-kind <类型> --task-profile <档位> --risk low|high|unknown --verifiability strong|weak|unknown --json` 获取执行方式。仅核实范围局部、可逆且不涉及核心、外发或付费时传 `--isolated`。Antigravity 桌面端登记 `antigravity`，仅担任 PM 时启用。独立 AGY 使用 `agy` 入口和 `agy_worker` 执行位。

3. **主写和复核** ChatGPT 和 Codex 入口默认由 Codex 在当前会话主写，禁止再次调用自身 CLI。团队用 `pm start --mode auto --reviewer <跨家族成员>` 沿用判定参数并传入 `--task-id`、`--goal`、`--scope`、`--deliverable`、`--verify`、`--stop`。省略作者按入口选择，明确委派他人时传 `--delegate` 或指定作者。其他 PM 紧急接手时须提交原因和证据。DeepSeek 使用 `deepseek_ro` 复核，`deepseek_rw` 仅限工作区内的 code 和 script 任务。

4. **选择渠道** 以第 1 节受管区块和实时状态为准。派单前用 `pack-context` 准备必要切片。图像与视频按各自配置的网页渠道执行，遇认证或人工验证立即停止并报告，禁止擅自降级。图片、视频、确定性任务与纯审任务不使用自动主写路由。

5. **执行任务** 用 `pm run --task-id <编号> --prompt <任务> --dry-run` 预览自动卡，去掉 `--dry-run` 执行。`current_session` 由当前会话完成，用 `pm finish --task-id <编号> --attempt-id <派单编号> --outcome ok|error` 记录结果，独立复核另行完成。其他通道用 `read_job` 跟踪。手动分派用 `dispatch_cli` 或 `start_cli_job`，沿用原任务编号。

6. **排障与返修** 用 `pm board --task-id <编号>` 检查每次尝试。工具或脚本出错先复现和修复。仅在暂停或冷却时用 `gate check-skip` 核实跳过。低额度或避峰期间仍可由实时可用的跨家族成员复核，`available=false` 时禁止选用。PM 亲自实跑代码、复算数据、查看实际渲染或成片。未达标用 `pm reject --task-id <编号> --attempt-id <派单编号> --reason <缺口>` 记录并返修，必要时传 `--reviewer`。通过后用 `gate check-delivery` 核对原任务与派单编号。区分机器检查、PM 验收和用户认可。

7. **监控与接管** 非交互派单将进度写入 `state/monitor/`。用 `manage.py monitor --active --json` 查用量和进度，`monitor --follow` 持续刷新。用 `resume --task-id <编号> --dry-run` 核对原生会话后再接管。

8. **任务记录与成本** 建卡只写 `brief.md`。用 `pm export-thread --task-id <编号>` 导出尝试、用量及复核意见，`route --report --json` 查看首过率、返修次数和净输入，`cleanup --dry-run` 预览清理范围。决策试点按 [实证方法](references/empirical-research.md) 登记十个符合条件的真实任务，脱敏记录保存在 `tasks/decision-pilot/`。

9. **交付成本与可验证性试点** 另在 `tasks/delivery-pilot/` 保存记录。由 PM 运行一次 `start` 固定基线。首次非缓存主写、验收、打回、放弃与用户反馈后运行 `sync` 和 `report`。仅已登记任务可 `record`，已知观察须附 `--evidence`。按首个非缓存主写计十单，排除试点搭建、回放、测试与纯审。十单全部结束后再复盘。返修单独记录，未测留未知。遇越权或缺少证据造成误判的风险时停止登记并报告。详见 [交付评估](references/delivery-evaluation.md)。

## 1. 团队协作硬门禁（机器真源：`config/team.json`）

<!-- AUTO-GENERATED:TEAM_ROUTING:START -->
> 本区块由 `python3 -B tools/sync_code_first_skill.py` 从 `config/team.json` 自动生成，请勿手工修改；运行时真源以 `manage.py guide --json` / `config/team.json` 为准。

- **实时 PM 判定**：无静态兜底；完全由当前主会话入口（`sessions claim` / `COWORK_ACTIVE_PM`）按 `pm_by_main_cli` 动态确定
- **支持只读终端探针审阅（supports_ro_bash_probe）**：claude, codex, deepseek, grok, doubao, codebuddy；**静态纯审（无 Bash 探针）**：gemini_pi, aws_quick, agy_worker
- **配置成员**：`antigravity`（Antigravity / `gemini`）、`claude`（Claude / `gpt`）、`codex`（Codex / `gpt`）、`deepseek`（DeepSeek / `deepseek`）、`google_flow`（Google Flow / `gemini`）、`gemini_pi`（Gemini Pi / `gemini`）、`aws_quick`（AWS Quick / `aws_quick`）、`grok`（Grok / `grok`）、`doubao`（Doubao / `doubao`）、`codebuddy`（CodeBuddy / `tencent`）、`agy_worker`（AGY / `gemini`）、`chatgpt_web`（ChatGPT Web / `gpt`）
- **仅担任 PM 时启用** `antigravity`（Antigravity）
- **Tier-1 核心成员**：`antigravity`（Antigravity / `gemini`）、`claude`（Claude / `gpt`）、`codex`（Codex / `gpt`）、`deepseek`（DeepSeek / `deepseek`）、`google_flow`（Google Flow / `gemini`）、`gemini_pi`（Gemini Pi / `gemini`）、`agy_worker`（AGY / `gemini`）、`chatgpt_web`（ChatGPT Web / `gpt`）
- **Tier-2 外围可插拔成员**：`aws_quick`（AWS Quick / `aws_quick`）、`grok`（Grok / `grok`）、`doubao`（Doubao / `doubao`）、`codebuddy`（CodeBuddy / `tencent`）
- **当前暂停成员**：无
- **低额度预警成员**：无
- **主会话 PM 可直接接手（仍须跨家族复核）**：`codex`（Codex，入口 `chatgpt`/`codex`）
- **不调度硬边界（`fix_on_error` / `gate check-skip`）**：仅允许在成员 `paused`（已停用） 或 `cooldown`（额度耗尽冷却中） 时不调度；遇工具/超时/脚本异常一律先定位修复，禁止绕开成员
- **审阅候选（`review_candidates`）**：`codex`、`agy_worker`、`aws_quick`、`doubao`、`grok`、`deepseek`、`codebuddy`、`claude`
- **零超时硬边界（`forbid_caller_timeout_sec`）**：已全局禁止调用方传入 `timeout_sec`（`dispatch_cli` / `dispatch_deepseek` / `start_cli_job` / `start_deepseek_job` 传入非 `None` 的 `timeout_sec` 将直接 fail-closed 报错拦截，一律保持默认 `None` 让成员自然跑完）
- **共享额度联动（`quota_source`）**：`chatgpt_web`（ChatGPT Web）→ `codex`（Codex）
- **网页渠道模型与思考深度**：`google_flow`（默认 `imagen-4` / `high`，自动封顶 `high`，`Fast` 关；分档：`image_draft`→`imagen-3`/`medium`、`video_default`→`veo-3-flash`/`medium`）；`chatgpt_web`（默认 `gpt-5` / `medium`，自动封顶 `high`，`Fast` 关；分档：`image_complex`→`gpt-5-pro`/`medium`、`image_draft`→`gpt-5`/`low`、`video_fallback`→`gpt-5`/`medium`）

| `task_kind` | 路由通道（`channel_routing`） |
| --- | --- |
| `deterministic` | `local_script` |
| `research` | `gemini_pi`, `agy_ro`, `codex_ro`, `aws_quick`, `doubao_ro`, `grok_ro`, `codebuddy_ro`, `deepseek_ro`, `claude` |
| `planning` | `agy_ro`, `codex_ro`, `aws_quick`, `gemini_pi`, `doubao_ro`, `grok_ro`, `deepseek_ro`, `claude` |
| `writing` | `gemini_pi`, `agy_ro`, `aws_quick`, `doubao_ro`, `codex_ro`, `grok_ro`, `codebuddy_ro`, `claude` |
| `novel_writing` | `gemini_pi`, `agy_ro`, `doubao_ro`, `aws_quick`, `grok_ro`, `claude` |
| `doc_review` | `codex_ro`, `agy_ro`, `aws_quick`, `doubao_ro`, `grok_ro`, `deepseek_ro`, `claude` |
| `second_opinion` | `codex_ro`, `agy_ro`, `aws_quick`, `doubao_ro`, `grok_ro`, `deepseek_ro`, `claude` |
| `code` | `codex_rw`, `agy_rw`, `gemini_pi`, `doubao_rw`, `grok_rw`, `deepseek_rw`, `codebuddy_rw`, `claude` |
| `script` | `codebuddy_rw`, `agy_rw`, `codex_rw`, `doubao_rw`, `gemini_pi`, `grok_rw`, `deepseek_rw`, `claude` |
| `image` | `chatgpt_web`, `google_flow` |
| `video` | `google_flow`, `chatgpt_web` |
<!-- AUTO-GENERATED:TEAM_ROUTING:END -->

1. **派单前校验角色与跨家族边界**：
   ```bash
   python3 -B manage.py gate check-role --author claude --reviewer deepseek
   ```
2. **任务分流**：当前实时 PM 判定规则、成员状态与各 `task_kind` 路由通道统一以上方自动同步区块为准（运行时以 `manage.py guide --json` 为准）。`research` / `planning` / `writing` / `doc_review` / `second_opinion` 使用本地 CLI，无需 Web 回执。同家族成员严禁互审（如 `gemini` 家族成员 `antigravity` / `agy_worker` / `gemini_pi` 产出须由非 `gemini` 家族成员独立审查，`gpt` 家族 `claude` / `codex` 同理）。遇登录失效或人机验证立即停手报告用户，图片与视频任务均禁止擅自降级。
3. **交付证据** 任务卡、作者日志、复核文件须为独立非空常规文件。可选的 `thread.md` 也须符合相同要求。正文、代码和脚本逐项传 `--delivery-file`，图片和视频另传 `--web-receipt`。代码与脚本按以下顺序运行。

   ```bash
   python3 -B manage.py check --json --bind "$task_id" "$attempt_id" --delivery-file "$file"
   python3 -B manage.py gate check-delivery \
     --task-dir "$task_dir" --author "$author" --reviewer "$reviewer" \
     --author-log "$author_log" --review-file "$review_file" \
     --task-kind code --task-id "$task_id" --attempt-id "$attempt_id" \
     --delivery-file "$file" --verify-evidence "$verify_evidence"
   ```

   - `verify_evidence` 使用检查返回的凭据路径。多个文件逐一追加相同参数，任务编号、派单编号、文件组和工作区版本须一致。凭据一小时后失效，内容变化须重跑。拒绝手填报告。脚本使用 `--task-kind script`。
   - 运行时 PM 由 `resolve_active_pm()` 解析，禁止伪造 `--pm` 绕过授权。使用常驻 MCP 服务时，更新代码后在授权内运行 `bash tools/restart_cowork_http_mcp.sh`，再用 `python3 -B manage.py doctor --json` 核对服务状态。
   - MCP 派单使用 `dispatch_cli` / `dispatch_deepseek`，长任务使用 `start_cli_job` / `start_deepseek_job` 配合 `read_job`；派单时按接口要求传入 `reviewer` / `author` 与 `task_kind`，在启动前完成门禁校验。
   - 全部派单参数、日志落盘与门禁核验避坑见 `references/dispatch-and-gate-pitfalls.md`。

## 2. 团队 CLI 动态配档与工程避坑（真源：`config/team.json`）

- **Code-First 铁律（规则进代码，不靠文档人治）**：凡新增或调整协作规则（配档、PM 真源、成员启停、`channel_routing`、门禁条件），必须优先落入 `config/team.json` 与 `src/cowork/` 运行时强校验；修改 `config/team.json` 后必跑 `python3 -B tools/sync_code_first_skill.py` 同步受管区块（`tests/test_skill_sync.py` 会在 `manage.py check` 中拦截漂移）。
- **任务配档**：按 `manage.py status --json` 选择可用成员。非 PM 派单须指定 `task_profile`，不手传 `model`、`effort` 或 `timeout_sec`。以 `config/team.json` 的任务配方为准。低额度时仅调整适用的写者档位，保留审阅与关键任务的质量档位。AGY 执行位使用 `agy_worker`，桌面主会话使用 `antigravity`。
- **品质模式** 默认使用 `cost_effective`，成员自动档位最高为 `high`。定时开启 `high_quality` 后，仅 `architecture`、`core_review`、`decision`、`breakthrough` 四项预设允许 Codex、DeepSeek 使用 `max`，Claude、AGY 使用 `xhigh`。手动指定、风险、难度和返修均不能突破限制。到期自动恢复默认模式。
- **无头派单** Codex 关闭插件、记忆、应用、计算机与浏览器功能、钩子及已启用的 MCP 服务。Claude 默认追加 `--safe-mode --permission-mode dontAsk`，保留显式权限模式。DeepSeek 在档位补丁之后加载同目录下的 `headless_slim.yml`，仅接受非符号链接的常规文件。Gemini Pi 追加 `--no-mcp --no-skills --no-prompt-templates --no-themes`，保留扩展和上下文文件。交互模式不追加这些参数。
- **启停与返修**：`manage.py member status` 查看开关，`member off` 暂停，`member on` 恢复。纯环境故障用 `pm reject --category env`，业务返修用默认 `business`。写者再派单时按 `escalation_ladder` 自动升档。
- **可选推理深度补丁与参数规范**：使用支持推理深度配置补丁的适配器（如 `config/deepseek_patches/`）时，由 `cowork.dispatch` 统一按档位注入启动参数，避免手工拼接命令行参数顺序出错；列表类 Prompt 首行应加引导语，避免以 `-` 开头被参数解析拦截。
- **严禁绕开 `cowork.dispatch` 手拼裸 CLI**：无论是否挂载 `cowork` MCP，所有团队派单（如 `agy_rw` / `agy_ro` / `codex_rw` / `codex_ro` / `gemini_pi` / `aws_quick` / `doubao_rw` / `grok_rw` / `codebuddy_rw` / `deepseek_rw` / `deepseek_ro`）一律通过 `PYTHONPATH=src python3 -B -c "from cowork.dispatch import dispatch_cli, dispatch_deepseek ..."`（或 MCP 等价工具）执行，默认 `terminal=False` 走原生非交互流（真只读沙箱、100% 真实 usage 与 monitor 事件、不弹窗）并必传 `task_id`（自动记录 `pm board`、绑定会话并满足 `gate check-delivery` 追溯）；仅需人工介入时显式 `terminal=True` 或用 `manage.py resume` 前置接管。注意写者传通道名而非裸命令名，严禁手拼裸 CLI 绕过调度与记账。
- **`claude` 写单必传最小 `allowed_tools`**：`config/team.json` 中 `claude` 默认 `base_args` 不授予写文件或跑测试权限；派发写码或改文件任务时须显式传最小工具集（如 `["Read", "Write", "Edit", "Glob", "Grep", "Bash(python3:*)", "Bash(pytest:*)"]`，默认不放行 `git` 防误提交），否则会因未授权空跑。
- **外部材料与跨仓切片先落盘**：写者或审者需要读取外部文档或跨仓库代码 diff 时，由 PM 先打包最小切片落盘至任务目录，再派发只读核验，避免全仓盲搜浪费 token，并通过 `manage.py monitor --json` 追踪进度与用量。
- **多子单「多写 1 审」并行提速**：当任务包含 2 个及以上文件边界完全互不重叠的子模块时，可按单写者隔离严格切分文件集合，由实时可用的写者并行各自修改分配文件，完成后统一交与所有写者均跨家族的只读审者进行独立终审。
- **大单拆分防超时与单测兼容**：单次改动涉及较多新文件或长脚本时优先按模块拆单，避免在最高推理档位单次塞入全部需求导致超时；本仓 `manage.py check` 使用 Python 标准库 `unittest` 发现机制，新增单元测试须继承 `unittest.TestCase` 以同时兼容 `manage.py check` 与 `pytest`。
- **原生非交互流与模型降级排查**：派发 CLI 默认 `terminal=False` 走原生非交互流（若 `config/team.json` 中 `policies.require_visible_terminal` 设为 `true` 则仍会拦截无头派单）。若 `gemini_pi` 报 `[MODEL_DOWNGRADE_REJECTED]`，提示用户检查并关闭对应客户端的自动模型切换（Auto model selection）选项。
- **跨类写入门禁边界**：如 `deepseek_rw` 默认仅放行 `code` / `script` 类型任务，跨类写入须显式满足门禁要求或拆分为只读审阅。
- **重大取舍优先跨家族合议**：发起重大架构或方向取舍合议前，先以 `manage.py status --json` 核对所有活跃成员实时状态与冷却窗口，不沿用过期记忆；当多个异构家族成员均可用时，优先组织三方跨家族合议降低共同盲区。
- **`dispatch_cli` 返回值、`task_profile` 与配额耗尽处理**：`cowork.dispatch.dispatch_cli` / `dispatch_deepseek` 返回纯字符串 `str`（非 `dict`，勿调用 `.get()`）；常规调用统一通过 `config/team.json` 的 `task_profile` 路由模型与档位。若成员返回真实配额耗尽（触发 `cooldown`），须如实上报并由用户确认补位方案，保持 `author` 与 `reviewer` 严格跨家族过 `gate check-delivery`（先 `pm reject` 缺陷轮次，再传最终通过轮次的精确 `attempt_id`）。
- **跨家族 Review 控轮省 token 纪律**：派发只读复核时，Prompt 须明确限定「仅报告真实生产、安全或回归 S1/S2 缺陷并附真实证据或运行复现，不构造假想边界吹毛求疵」；缺陷修复后的复核轮次仅核验上轮缺口是否闭环，不再扩大范围，以高信噪比 1–2 轮收敛。
