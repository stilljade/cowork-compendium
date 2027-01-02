<div align="center">

# Co-Work Compendium · 共事录

把多份 AI CLI 订阅接入同一条工作流，在原生 Swift 6 macOS HUD 或零构建实时 Web SSE 控制台跟踪每次执行，用代码级交付门禁落实跨模型家族盲审。

[![Version](https://img.shields.io/badge/Version-3.3.0-2563eb)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776ab)](pyproject.toml)
[![macOS HUD](https://img.shields.io/badge/macOS_HUD-Swift_6_Native-f05138)](#视觉画廊)
[![MCP](https://img.shields.io/badge/MCP-Streamable_HTTP_%2F_stdio-475569)](#mcp)
[![Tests](https://img.shields.io/badge/Tests-931_passed-16803c)](tests/)
[![License](https://img.shields.io/badge/License-MIT-475569)](LICENSE)

[English](README.md) · [简体中文](README.zh-CN.md) · [变更记录](CHANGELOG.md) · [互动图谱](docs/index.html) · [常见问题](FAQ.md)

<img src="docs/assets/showcase/pill-demo.gif" width="820" alt="macOS HUD 展示派单、额度和完成状态">

从派单到完成，全程跟踪任务 · [1080p 演示](docs/assets/showcase/demo-v3.mp4) · [最新发布页](https://github.com/stilljade/cowork-compendium/releases/latest)

</div>

## 为什么做共事录

| 痛点 | 代码强制执行的机制 | 实测结果 |
| --- | --- | --- |
| 同家族盲审容易漏掉相同缺陷 | `gate check-role` 校验家族，`gate check-delivery` 核验 `check --bind` 生成的 HMAC 凭据。 | 同家族组合被拒，验测后改动文件会使凭据失效。 |
| 多会话反复撞上 429 | 官方额度探针、共享冷却账本 `state/quota_cooldowns.json` 和 `avoid_windows` | 其他会话能读到冷却状态，并避开配置的高峰时段。 |
| 无头上下文膨胀，常规任务误用顶档 | 动态 ROI 路由（`routing_engine.py`）、执行模式切换、Codex 限时速度档位与全成员无头瘦身 | 精简多端无头启动上下文，瘦身 `AGENTS.md` 与 `config/guide.json` 按需加载，交互式会话零改动。 |
| 后台 Agent 难以观察和干预 | 升级版 Swift 6 macOS HUD、校准指标的实时 Web SSE 控制台、`monitor` 和 `watch` | 实时查看缓存命中率、净输入与首过率，支持执行模式切换、断连提示、唤醒重连或 `manage.py resume --stop-running` 即时接管。 |
| 提示词规范漂移，冗余注释堆积 | 零外部依赖的 Python 标准库内核提供 `pm decide`、`frozen_guard.py`、`council_seats` 与 `annotation_guard`。 | 931 项测试通过，0 项跳过。 |

**无头输入变化** · Codex -16.5% · DeepSeek 约 -39% · Claude -50.7% · Gemini Pi -63.0%。实际省量取决于本机 MCP 服务和技能数量。限时 `high_quality` 仅在 `architecture`、`core_review`、`decision`、`breakthrough` 四类关键任务开放顶档。

## 快速开始

- Python 3.10+ 和 Git
- 安装并登录两个不同模型家族的 CLI，用于独立复核
- 本地服务、控制台和 HUD 需选装 `.[mcp]`
- 仅 HUD 需要 macOS 14+ 和 Swift 6（`swiftc`）

**1. 克隆并选择 CLI。** 向导扫描本机客户端，引导选择团队成员和项目负责人（PM）。

```bash
git clone https://github.com/stilljade/cowork-compendium.git
cd cowork-compendium
python3 -B manage.py init
```

可用 `python3 -B manage.py init --dry-run` 预览，或用 `python3 -B manage.py init --members claude,codex --pm claude` 非交互配置。复核资格按客户端实际配置的模型家族判定。

**2. 检查环境并运行全量测试。**

```bash
python3 -B manage.py doctor --json
python3 -B manage.py check --workers 4 --json
```

P4 默认最多使用 4 个隔离进程（`--workers 4`），按预计耗时从长到短分配测试文件（LPT 分片），并通过强键缓存透明复用 Swift 编译结果。运行 `python3 -B manage.py check --workers 1 --json` 可串行复现失败。

### MCP

**3. 按需启动控制台和 HUD。** MCP 支持 Streamable HTTP 和 stdio。两个界面都依赖 `127.0.0.1:8765` 的本地 HTTP 服务。最后一条命令仅适用于 macOS。

```bash
python3 -m venv tools/.venv
tools/.venv/bin/python -m pip install '.[mcp]'
bash tools/restart_cowork_http_mcp.sh
python3 -B manage.py ui --open
python3 -B manage.py pill start
```

## 核心能力

| 组件 | 能力 |
| --- | --- |
| 原生 Swift 6 macOS HUD | 悬浮胶囊支持执行模式切换、断连指示、唤醒自动重连，显示模型、推理强度与额度。 |
| 零构建 Web SSE 控制台 | 实时推送派单事件与日志，展示校准后的缓存命中率、净输入与首过率。 |
| 适配层 | 9 个可插拔 CLI 适配器（`agy`、`claude`、`codex`、`deepseek`、`doubao`、`codebuddy`、`quick`、`grok`、`pi`）、纯 PM 桌面入口 `antigravity` 和两个可选 Web 媒体渠道 `google_flow`、`chatgpt_web`。 |
| 路由与上下文 | 动态 ROI 路由（`routing_engine.py`）、Codex 限时速度档位、全成员无头瘦身与 5MB MCP 日志轮转。 |
| 浏览器护栏 | 零冲突只读浏览器策略校验（`browser_policy.py` 与 `browser_runtime/browsers.json`）。 |
| 额度 | 按渠道支持情况探测官方额度，自动冷却并避开高峰。 |
| 会话控制 | `watch` 只读围观、会话轮转、运行中即时接管，或一键前置 Terminal 接管。 |
| Code-First 门禁 | `pm decide` 路由、`council_seats` 跨家族合议、冻结路径保护（`frozen_guard.py`）、HMAC 绑定验测与反冗余注解门禁。 |

## 适用人群

**适合** 已订阅多个 AI CLI、希望在本地统一追踪执行、复核和验测记录的独立开发者与工程师。

**不适合** 只在单个 IDE 中工作，或需要云端多租户 SaaS 平台的用户。

## 视觉画廊

<table>
  <tr>
    <td colspan="2" align="center" valign="top">
      <strong>全局概览</strong><br>
      <img src="docs/assets/showcase/hero-overview.png" alt="全局概览" width="100%">
    </td>
  </tr>
  <tr>
    <td colspan="2" align="center" valign="top">
      <strong>派单动画</strong><br>
      <img src="docs/assets/showcase/pill-flight.png" alt="派单动画" width="100%">
    </td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top">
      <strong>团队额度</strong><br>
      <img src="docs/assets/showcase/pill-team.png" alt="团队额度" width="100%">
    </td>
    <td width="50%" align="center" valign="top">
      <strong>成员用量</strong><br>
      <img src="docs/assets/showcase/pill-member.png" alt="成员用量" width="100%">
    </td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top">
      <strong>实时控制台</strong><br>
      <img src="docs/assets/showcase/web-dashboard.png" alt="实时控制台" width="100%">
    </td>
    <td width="50%" align="center" valign="top">
      <strong>互动图谱</strong><br>
      <img src="docs/assets/showcase/docs-compendium.png" alt="互动图谱" width="100%">
    </td>
  </tr>
</table>

## 进阶用法

### 完整团队协作闭环

| 命令 | 用途 |
| --- | --- |
| `run` | 预览或执行任务。提供类型、档位、目标、范围、产物、验收与停止条件即可在执行时建卡。 |
| `status --task-id` | 查看单个任务的尝试记录和正在运行的派单。 |
| `accept --run-check` | 检查已复核的文件，按契约绑定主写和复核尝试，记录验收结果。 |

在已启用独立 AGY 执行位的 Codex 会话中，将 `SESSION_ID` 设为当前会话编号。示例任务是为中文 README 链接添加回归测试。

```bash
task=readme-links
file=tests/test_public_audit.py
python3 -B manage.py sessions claim --main-cli codex --session-id "${SESSION_ID:?}"
python3 -B manage.py status --json
python3 -B manage.py pm decide --task-kind code --task-profile core_review --risk high --verifiability strong --json
python3 -B manage.py pm start --task-id "$task" --mode auto --reviewer agy_worker \
  --task-kind code --task-profile core_review --risk high --verifiability strong \
  --goal "Detect broken Chinese README links" --scope "$file" \
  --deliverable "Regression test" --verify "python3 -B manage.py check --json" --stop "No commits"
python3 -B manage.py gate check-role --author codex --reviewer agy_worker
python3 -B manage.py quota mode --member codex --mode high_quality --duration 30m
python3 -B manage.py run --task-id "$task" --prompt "Test missing files and anchors" --dry-run
python3 -B manage.py run --task-id "$task" --prompt "Test missing files and anchors"
python3 -B manage.py status --task-id "$task" --json
```

返回 `current_session` 时在当前会话执行。若有后台任务，可先只读查看。仅在需要停止后台执行并接管受支持的原生会话时运行最后一条。

```bash
python3 -B manage.py monitor --active --json
python3 -B manage.py watch --task-id "$task" --once
python3 -B manage.py resume --task-id "$task" --stop-running
```

将 `attempt` 设为看板返回的主写 `attempt_id`。实现成功后保存 `tasks/$task/author.log`，再标记主写完成。

```bash
python3 -B manage.py pm finish --task-id "$task" --attempt-id "${attempt:?}" --outcome ok
python3 -B manage.py gate pre-review --task-dir "tasks/$task" --task-id "$task" \
  --author-log "tasks/$task/author.log" --delivery-file "$file"
```

新任务的 `contract.json` 记录分工、项目目录和验收要求。预审通过后，用 MCP `start_cli_job` 发起独立只读复核。

| 参数 | 本例取值 |
| --- | --- |
| `member` / `role` | `agy_ro` / `reviewer` |
| `task_kind` / `task_profile` | `doc_review` / `core_review` |
| `task_id` / `reviewed_attempt_id` | 原任务编号和主写尝试编号 |
| `reviewed_files` | 下方检查使用的同一组文件 |
| `prompt` | 核对实际文件和增量，给出明确的 `VERDICT` |

用 `read_job` 取得复核原文，保存到 `tasks/$task/review.md`。仅在复核明确通过（如 `VERDICT: PASS`）后继续。执行前将 `review_attempt` 设为复核派单编号。

```bash
python3 -B manage.py accept --run-check --task-id "$task" --attempt-id "$attempt" \
  --reviewer-attempt-id "${review_attempt:?}" --author-log "tasks/$task/author.log" \
  --review-file "tasks/$task/review.md" --delivery-file "$file" --json
```

加 `--dry-run` 预览验收，不写入验收记录。文件清单或内容变化后须重新复核。同指纹的签名检查结果可在原检查签发后一小时内复用。设 `COWORK_NO_VERIFY_REUSE=1` 强制重测。

用 `pm reject --rework-type` 区分局部修复 `local_fix`、补证 `missing_evidence`、推理不足 `reasoning` 和环境故障 `env`。连续两次业务返修后自动重试被阻断。局部复审用 `review_scope=local_fix`，先独立通读全部增量，再核销上轮缺口。高风险或 `review_scope=expanded` 会启用新复核会话。

## 仓库目录结构

```text
manage.py
config/
  team.json
  guide.json
  deepseek_patches/headless_slim.yml
src/cowork/
  adapters/
    agy.py       claude.py   codex.py
    deepseek.py  doubao.py   codebuddy.py
    quick.py     grok.py     pi.py
  browser_runtime/browsers.json
  annotation_guard.py
  auto_route.py
  browser_policy.py
  check_engine.py
  contract.py
  frozen_guard.py
  queue_scheduler.py
  routing_engine.py
  swift_cache.py
  update_check.py
  verification.py
  dashboard.py
  dashboard.html
  pill/CoWorkPill.swift
tools/
  workflow_entry.py
  audit_public_repo.py
  render_compendium_html.py
tests/                         931 项测试
```

## 文档与模板

- 在 GitHub 选择 `Watch → Custom → Releases` 订阅更新。交互式 `manage.py doctor` 每 24 小时轻量检查一次新版，可用 `COWORK_NO_UPDATE_CHECK=1` 关闭。
- [功能索引](references/feature-map.md) · [互动图谱](docs/index.html) · [常见问题](FAQ.md) · [变更记录](CHANGELOG.md)
- [工作流程](SOP.template.md) · [团队](Team.template.md) · [项目](PROJECTS.template.md) · [全局规则](GLOBAL_RULE.snippet.md)

**脱敏说明。** 截图、动图和视频均使用模拟数据。分享前请移除本机路径、凭据、私有项目和真实余额，并运行 `python3 -B tools/audit_public_repo.py --json`。

## 许可证

[MIT](LICENSE)
