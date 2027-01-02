# 变更记录

本文件记录 Co-Work Compendium 的对外可见变更。版本号遵循语义化版本：破坏性架构升级或主要能力迭代为主版本，向后兼容的新增能力为次版本。

## v3.3.0 — 动态 ROI 路由引擎、只读浏览器护栏、控制台与 HUD 升级及全成员无头瘦身

### Added

- 新增动态 ROI 路由引擎（`routing_engine.py`），支持执行模式切换（经济巡航 / 火力全开）、Codex 速度档位与限时自动回退、跨家族合议复核门禁（`council_seats`）以及代码级冻结路径保护（`frozen_guard.py`）。
- 新增零冲突只读浏览器护栏（`browser_policy.py` 与 `browser_runtime/browsers.json`），统一浏览器运行时策略校验。
- 新增真实单轮 `context_tokens` 提取（含完整软链链与 1MB 防护）、会话轮转与 5MB MCP 日志轮转机制。

### Changed

- 重构零构建 Web SSE 控制台（`dashboard.py` / `dashboard.html`），校准缓存命中率、净输入与首过率指标；升级 Swift 6 macOS HUD（`CoWorkPill.swift`），新增执行模式切换、断连指示、唤醒自动重连与精细布局。
- 完成全成员无头瘦身：DeepSeek 36 项精简并设 `risk_escalates_effort=false`，精简 Grok、CodeBuddy、Codex、Gemini Pi 与 AGY 无头启动上下文；同步瘦身 `AGENTS.md` 与 `config/guide.json`，改为按需加载技能文档。
- 将 `pyproject.toml`、`src/cowork/__init__.py`、`CHANGELOG.md`、`README.md` 与 `README.zh-CN.md` 版本号统一升级为 `3.3.0`；全量测试扩展至 931 项通过、0 项跳过（58 个测试文件）。

### Fixed

- 修复 `deepseek_rw` 写能力下限校验与未实测缓存日汇总命中率判定边界（无实测缓存时返回 `None` 并在前端显示 `—`），补齐 `google_flow` 公开标准模型短名映射，统一公开模型预设 `gpt_5_pro` / `_GPT_5_PRO_PRESET` 命名并保持公开仓审计 0 违规。

## v3.2.0 — 并行验证引擎、强键 Swift 缓存、跨任务队列与全链路交付门禁

### Added

- 新增 4 进程 LPT 分片并行验证引擎（`check_engine.py`），支持 `manage.py check --workers 4 --json` 隔离并行执行与 `--workers 1` 串行复现，严格核验测试 ID 全集一致与 0 跳过，并兼容无 `.venv` 系统 Python 与 Python 3.9。
- 新增透明强键 Swift 编译缓存（`swift_cache.py`），零改动冻结 HUD 代码与单测，基于双模式（`-typecheck` / `-O`）7 项强键与 HMAC/二进制摘要校验复用编译产物。
- 新增跨独立任务空闲家族并发队列调度器（`queue_scheduler.py`），支持默认 6 槽并发、APFS 大小写/Unicode/inode 写范围锁、文件路径穿越防护、终态落盘与健康熔断联动。
- 新增高风险 `contract.json` 可选可执行反例门禁（首次写前 `pre_write` 自动拦截 + 交付前 `post_write` 强制核验）与成员滑窗健康熔断（`health_circuit`，900 秒窗口连续 3 次错误/超时触发），并在 CLI、`auto_route` 与 MCP 工具全链路透传 `allow_health_override`。
- 新增 P2 结构化交付契约、正交角色/权限与严格复核版本绑定，以及 P3 L0 预审门禁（`gate pre-review`）和返修原因分流（`pm reject --rework-type`）。

### Changed

- 包元数据、运行时版本、`doctor` 输出与双语 README 徽章统一升级为 `3.2.0`。
- 外部验证目录彻底解耦，移除历史试点脚本依赖；规则墙与协作手册瘦身并保持自动同步零漂移。
- `manage.py accept --run-check` 自动复用 `tools/.venv` 环境；全量测试扩展至 847 项通过、0 项跳过。

### Fixed

- 修复异步派单占槽与写锁冲突误记账触发健康熔断的问题，并将 SQLite 占槽准入前置至 `begin_dispatch` 之前。
- 修复 `write_scopes` 目录被普通文件顶替时 `conflicts()` 抛 `NotADirectoryError` 阻塞其他排队任务的边界缺陷，并为账本错误清理增加异常保护。

## v3.1.0 — 双质量模式、四端无头瘦身、运行中接管与轻量更新提示

### Added

- 新增 `-V` 和 `--version`，顶层及所有子命令的 `--help` 统一使用英文。

- 交互式 `manage.py doctor` 在终端提示新版，结果缓存 24 小时。请求超时（2.5 秒）或离线时静默跳过，1 小时后可重试。`--json` 跳过更新检查，输出保持纯 JSON。设置 `COWORK_NO_UPDATE_CHECK=1` 可关闭检查。

- 新增运行中接管（`resume --stop-running`）和只读围观（`watch`）。HUD 与控制台显示任务模型和推理强度，控制台支持按日期查看历史用量。
- `pm decide` 根据任务风险和可验证性选择执行方式。自动路由支持当前会话主写，交付评估记录首过、返修和成本。
- `check --bind` 用 HMAC 将验测凭据绑定到任务、派单和交付文件组。`gate check-delivery` 核验凭据，`annotation_guard` 检查新增的冗余注解。

### Changed

- 包元数据、运行时版本与 `doctor` 输出统一为 `3.1.0`。

- 桌面入口 `antigravity` 仅担任 PM，独立 CLI 执行位 `agy_worker` 可单独调度。成员支持动态切换，派单锁支持排队。
- 默认使用 `cost_effective`，限时 `high_quality` 仅向关键任务开放顶档。Codex、DeepSeek、Claude 和 Gemini Pi 精简无头启动上下文，交互式 CLI 会话保持原样。
- 默认首页改为[英文](README.md)，另提供[简体中文](README.zh-CN.md)。公开仓审计覆盖两版 README 的相对链接与锚点。全量测试 790 项通过，0 项跳过。

### Fixed

- 修复 Gemini Pi 冷却误判，改进后台进程存活检测、失效任务清理和轮询器退出处理。

## v3.0.0 — 原生 macOS 桌面胶囊 HUD、9 成员插件化中台与四阶段架构大瘦身

### Added

- **原生 macOS 顶部悬浮胶囊 HUD (`src/cowork/pill/CoWorkPill.swift`)**：
  - 纯 Swift 6 + SwiftUI 编译（`-O -warnings-as-errors`，零第三方依赖），支持左右拖拽、呼吸态工作环、PM 皇冠标识、9 CLI 成员标识图标与按额度比例动态收缩的进度环（绿/黄/红/虚线置灰）。
  - 支持折纸飞机曲线派单飞行与完成返航动画、实时状态气泡、展开式 9 成员团队总览卡、单成员详情卡（官方余额/窗口额度、缓存命中率、净输入、24h Tokens 柱状图与 K/M/B 计数及多日冷却 `XdYh` 格式化）。
- **实时 Web SSE 控制台 (`src/cowork/dashboard.py`, `src/cowork/dashboard.html`)**：
  - 零构建单文件 HTML + SSE 推送，支持明暗双主题；实时展示派单流、9 成员健康状态、交付首过率、综合缓存命中率、今日 Token 消耗与日志尾流，并提供一键 `Terminal 接管`。
- **交互式 CLI 发现与首次初始化 (`manage.py init`)**：
  - 支持自动扫描本机已安装 CLI 与推荐跨家族组合，交互勾选加入团队的成员并指定默认 PM；未选中或未安装的成员自动从桌面胶囊 HUD、Web 控制台与 `doctor` 检查中隐藏（支持 `--dry-run` 与非交互 `--members` / `--pm` 参数）。
- **9 CLI + 2 Web 可插拔适配层 (`src/cowork/adapters/`)**：
  - 统一 9 个标准 CLI 成员 ID（`antigravity`、`claude`、`codex`、`deepseek`、`doubao`、`codebuddy`、`aws_quick`、`grok`、`gemini_pi`）及 2 个可选 Web 媒体渠道（`google_flow` / `chatgpt_web`），统一 `WorkerAdapter` 协议与跨家族只读复核门禁。
- **公开仓自动化脱敏强门禁 (`tools/audit_public_repo.py`)**：
  - 新增自动化脱敏与合规审计脚本，提交或发版前自动拦截私域路径、个人凭据、拼音残留 ID、旧仓库归属与死链接回退。
- **官方额度探针、跨会话自动冷却与高峰避让窗口 (`provider_quota.py`, `quota.py`)**：
  - 支持主流 CLI / API 官方额度与余额探针；任意会话撞到 `429 / usage limit` 时自动写入共享冷却文件，阻止其他会话继续盲派。
  - 新增 `avoid_windows` 配置，支持工作日高峰时段软降权（仍可按需显式派单）。
- **一键前置 Terminal 接管 (`manage.py resume` / `terminal.py`)**：
  - 从胶囊或 Web 控制台点击 `接管 ↗` 或执行 `manage.py resume --task-id <ID>` 时，自动使用原生会话 ID 拉起 macOS Terminal 并置顶到最前窗口。
- **v3.0 视觉展示包 (`docs/assets/showcase/`) & 9 枚极简几何成员图标 (`docs/assets/members/`)**：
  - 提供全脱敏独立合成演示服务实机录制的 Hero 总览图、胶囊飞行图、团队总览卡、成员详情卡、暗色 Web 控制台截图、130 帧动态演示 GIF (`pill-demo.gif`) 与 1080p 高清演示视频 (`demo-v3.mp4`)。

### Changed

- **四阶段架构瘦身（净减 7,700+ 行冗余代码）**：
  - **Phase 1**：`CoWorkPill.swift` 移除旧版像素宠物画布、死代码视图与 690 行手工 SVG 解析器，改用 18 行原生 `GeminiStarShape`。
  - **Phase 2**：移除脆弱的旧版交互式 Terminal 自动键入与屏幕抓取引擎（`terminal.py` 精简至 133 行），全面统一到原生非交互流 + 显式前置 `resume` 接管。
  - **Phase 3**：清理 `reviews.py`、`dispatch.py`、`pill/manager.py` 重复逻辑与死函数。
  - **Phase 4**：移除 1,253 行 SQLite 镜像 (`store.py`)，在 `budget.py` 中以线程安全的 `(inode, mtime_ns, size)` + `pre_stat == post_stat` 进程内缓存直读 JSONL 账本。
- **成员 ID 全面专业化与资源路径治理**：
  - 将历史内部拼音代号统一专业化为 `gemini_pi`（Gemini Pi）与 `aws_quick`（AWS Quick），贯穿配置、适配器、门禁、HUD、文档与技能说明。
  - 移除重复的 `tools/vendor/mermaid.min.js`，统一保留 `docs/vendor/mermaid.min.js` 并修复 GitHub Pages 离线/在线图谱资源加载路径。
- **可移植测试夹具**：`tools/restart_cowork_http_mcp.sh` 支持 `COWORK_MCP_PYTHON` 覆盖（生产 MCP 服务默认使用 `tools/.venv/bin/python` 保证依赖隔离，单测中自动注入当前 `sys.executable`），全新克隆无需预装 `tools/.venv` 即可直接跑通全部 **495 项** 单元与集成测试（含脱敏门禁与 Swift 6 编译校验）。

---

## v2.0.0 — Code-First 可执行协作中台与 MCP 桥接

### Added

- 引入 `manage.py` 统一 CLI 与 `src/cowork/` 可执行内核（`config` / `gate` / `pm` / `dispatch` / `router` / `budget` / `sessions` / `quota` / `mcp_server`）。
- 新增 MCP Streamable HTTP / stdio 服务与探活控制脚本（`tools/cowork_mcp.py`、`tools/restart_cowork_http_mcp.sh`）。
- 新增可离线打开的互动团队图谱生成器（`tools/render_compendium_html.py` → `docs/index.html`）与手绘成员图标。
- 新增 `config/team.json` 与 `config/guide.json` 单一事实源及完整单元测试套件。

---

## v1.1.0 — 视觉门禁、活性约定与协作通道

### Added

- `SOP.template.md` 新增 **§6 视觉与交互类任务门禁**（先定锚 → 审实机图 → 后总装；双绿灯终验；含交互与动效证据要求与放行责任）。
- `SOP.template.md` 新增 **§7 协作通道与降噪约定**（控制面/数据面分离、群内消息类型白名单、点对点优先、上下文包复用、压缩不替代原始来源、静默约定归属各自档案）。
- `SOP.template.md` §3「2) 派单」增补 **活性约定与心跳探活**与隔离前置；§3「3) 执行」增补 **熔断与写锁回收**；§3「4) 只读互审」增补 **异构原则**；§3「5) 透明留痕与机检验收」增补 **验收分层**。
- 新增 **`tasks/visual_spec.template.md`**：视觉基线模板。

## v1.0.0 — 首版

### Added

- `SOP.template.md`、`Team.template.md`、`PROJECTS.template.md`、`GLOBAL_RULE.snippet.md`、`tasks/README.md`、`FAQ.md`、`CONTRIBUTING.md`、`LICENSE`（MIT）、`.gitignore`。
