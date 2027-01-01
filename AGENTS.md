# 协作入口

先读 `.agents/skills/code-first-ops/SKILL.md`。已派单成员只执行原任务，不接管主会话、不另建卡、不再派单。

主会话开工、恢复、切换项目、派单及验收前运行 `python3 -B tools/workflow_entry.py show --entry <实际入口>`。读取失败停止写入与派单并报告。已安装受管指令时用 `workflow_entry.py check` 核对版本。只读核查不切换 PM。

| 步骤 | 使用 `python3 -B manage.py` |
|---|---|
| 登记 | `sessions claim --main-cli <入口> --session-id <会话编号>` 后用 `status --json` 回读。PM 取自有效的 `COWORK_ACTIVE_PM` 和 `pm_by_main_cli`，无静态兜底。 |
| 决策 | 先用 `pm decide` 判定执行方式。确定性工作走本地脚本。团队由一人主写、跨家族独立只读复核。 |
| 执行 | 复用原任务卡。`run --task-id <编号> --prompt <任务> --dry-run` 预览，核对后去掉预览参数。`current_session` 在当前会话执行并用 `pm finish` 记录，后台任务用 `read_job` 跟踪。 |
| 复核 | `status --task-id <编号>` 查进度与尝试。先过 `gate pre-review`，再审实际稿和增量。缺口用 `pm reject` 记录并复验。 |
| 验收 | PM 实跑代码、复算数据、查看渲染与成片。用 `accept --run-check` 或 `gate check-delivery` 绑定证据。保留复核原文，区分机器检查、PM 验收和用户认可。 |

**交付禁令** 见 SKILL.md 第 0 节。be empirical 用一手证据检验假设。prove empirically 实跑用户路径，列预期、实见、证据与未验证项。

禁止主动设置派单时限。提交、推送、外发、发布和付费须当次明确授权。

获得 npm 发布授权后，除非另有限定，同步创建或更新同版本 GitHub Release。标题和标签均为小写 v 加完整版本号（如 v1.3.1）。按版本差异编写说明，中文在前、英文在后。最新正式版标为 Latest，历史补发与预发布使用 `--latest=false`。回读核对两端版本、正文和 Latest，验证 npx 和全局安装。中断后只补缺失步骤，禁止重复发包。

**浏览器操作** 受管任务统一使用 `ego-browser`，CLI 受限时只用 EGO MCP。两者均不可用时停止浏览器操作并报告。macOS 下，派单、接管和项目验收使用系统沙盒限制浏览器启动。
