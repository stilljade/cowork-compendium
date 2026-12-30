# 协作入口

进入本仓库先读 `.agents/skills/code-first-ops/SKILL.md`。主会话开始、恢复或切换项目时，运行 `python3 -B tools/workflow_entry.py show --entry <实际入口>` 读取当前规则和入口映射。派单和验收前核对版本。读取失败时停止写入与派单，报告错误。已派单成员只执行原任务，禁止抢占主会话、另建卡或再次派单。

- 主会话运行 `python3 -B manage.py sessions claim --main-cli <入口> --session-id <会话编号>`，用 `python3 -B manage.py status --json` 核对。PM 由 `pm_by_main_cli` 和有效的 `COWORK_ACTIVE_PM` 解析，无静态默认值。已配置本机受管指令时用 `python3 -B tools/workflow_entry.py check` 检查同步状态。
- 先明确目标、证据和验收标准。执行 `python3 -B manage.py pm decide --task-kind <类型> --task-profile <档位> --risk <风险> --verifiability <可验证性> --json`。仅对已确认局部、可逆、低风险、易验证且不涉及核心、付费或外发的工作使用 `--isolated`。确定性工作使用本地脚本。
- ChatGPT 与 Codex 入口由 Codex 在当前会话兼任 PM 和主写，严禁自调 CLI。Antigravity 桌面端受 `pm_only_members` 约束，仅担任 PM 时启用。独立 AGY 执行位使用 `agy_worker`。DeepSeek 的 `deepseek` 和 `ds` 入口均映射到 DeepSeek。其他入口的 PM 紧急接手须凭 `fallback_reason` 与 `fallback_evidence` 通过门禁。
- 团队实行一人主写、跨家族独立只读复核。已有任务卡直接续用。新卡用 `manage.py pm start --mode auto` 指定类型、档位、风险、可验证性、复核人及目标、范围、产物、验收标准和停止条件。省略作者时按入口选择主写，明确委派时传 `--delegate`。以 `config/team.json` 和实时可用性为准，临时限额由 `quota` 管理。
- 自动卡用 `manage.py pm run --task-id <编号> --prompt <任务> --dry-run` 预览，确认参数无误后去掉 `--dry-run`。返回 `current_session` 时在当前会话执行，用 `pm finish` 记录结果。其他通道用 `read_job` 跟踪。所有步骤沿用同一任务编号，禁止主动设置派单时限。
- 用 `manage.py pm board --task-id <编号>` 核对每次尝试。工具、脚本或协议出错先复现并修复，仅当成员已暂停或额度冷却时才可用 `gate check-skip` 确认跳过。通过 `monitor` 查看进度，`resume` 接管会话，`cleanup --dry-run` 预览清理范围。
- PM 亲自核对实际交付物。数据要复算，代码要实测，图像、视频和文档要检查最终渲染。未达标时运行 `pm reject --task-id <编号> --attempt-id <派单编号> --reason <具体缺口>`，把返修意见带入下一轮。保留原文和复核依据。
- **交付禁令** 见 SKILL.md 第 0 节。禁止新增解释性注解，证据单放。be empirical 用一手证据检验假设。prove empirically 实跑用户路径，给出预期、实见和证据。
- `pm start` 只生成 `brief.md`。交付另需作者日志和跨家族复核文件。正文、代码与脚本逐件传 `--delivery-file`。代码与脚本先用 `manage.py check --json --bind <任务编号> <派单编号> --delivery-file <文件>` 取得凭据。用 `gate check-delivery` 核对任务、派单和文件组，按要求传 `--verify-evidence` 或 `--web-receipt`。检查失败或异常即阻断。
- `pm export-thread` 可导出尝试与复核记录，`route --report` 查看首过率、返修轮次及净输入。区分机器检查、PM 验收和用户认可。提交、推送、外发、发布与付费均须当次明确授权。
