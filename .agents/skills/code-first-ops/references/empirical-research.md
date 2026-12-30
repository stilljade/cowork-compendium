# 按需实证与最小证伪清单

仅在需求存在原意分歧可能引发返工或越权、证据冲突、跨子系统取舍、评估新机制与边界调整，或用户明确要求用自己的话复述时启用。常规明确的低风险任务直接推进，不强制每项常规任务做实验。

## 1. 单次简短复述与拆解

PM 用自己的话**只简短复述一次**目标与障碍，分开写明**用户的目标**、**用户提出的解法**以及**PM 的建议与待验假设**。不直接照搬预设解法，不在既有授权范围内重复追问，也不向每位执行成员重复复述。证据不足时优先在既有授权内取证，仅在缺少授权或取证结果影响方向取舍时向用户提问。

## 2. 可证伪建议与正反例核验

给出关键建议或改动方案时，必须写明**检查什么**、**观察到什么才通过**、**哪种结果会否决方案**，不能仅写补测试或做复核。动手前用只读探针、真实日志或隔离测试核验正反样本。

- **正例**。选取至少 1 个目标真实样本，确认预期路径按通过判据生效。
- **反例**。选取至少 1 个边界或不触发样本，确认不会误判、不会越界、也不会漏拦。
- **Agent/CLI 故障先抓 Trace 尸检**。遇到漏报、误报或截断中断时，先对真实失败样本采集完整工具调用与收尾 Trace 再设计架构修复，禁止靠臆测堆砌规则词表或擅设隐藏短超时/低步数上限。
- **大规模与断点续跑双实测**。涉及分片、批筛或 `--resume` 的流水线，须在真实大规模样本上验证端到端 `COMPLETE`，并实测中断后续跑的缓存复用率（先持久化冻结分片计划再执行并发单元，防止前置筛查重跑导致下游哈希漂移重复计费）。
- **交互式 TUI 现场验证**。CLI 带有交互菜单或长初始化阶段时，除验证非交互参数外，还须实测交互切换（如语言/配置）即时重绘与冷启动等待过渡提示。

## 3. 证据效力与改前核实

证据效力取决于**同一对象**、**同一时间窗口**与**是否直接观测**，不取决于来源头衔高低。当前目录与当前版本的隔离实跑优于过期探针缓存或异地旧日志，直接读取结构化状态优于关键词猜测或二手转述。证据冲突时先核清对象与时效并如实说明。

修改真实状态前必须先验证目标对象与当前状态，优先选择可逆动作，不在对象与现状未核清时执行不可逆变更。

## 4. 改后回验、未知标记与停手边界

- **改后同口径回验**。修改前保留基线，修改后按同一口径复测对比，如实区分自动覆盖范围与仅手动触发范围。
- **未知不猜测**。证据缺失、无法复现，或用户仅提新增需求、仅给必要授权时，原意认可与缺失指标统一记为未知，零分母指标也记为未知，不凭未报错推断用户认可。
- **停手与停止试点**。遇到越权风险、数据污染或未取证误判影响结论时，保留现场与历史记录并立即上报。前瞻试点若触发越权或未取证误判则执行 `stop` 停止登记并回到常规流程，已有记录保留供补充反馈。停止试点登记不代表停止既有授权内的常规安全修复，回滚仅针对未经确认的越界改动。

## 5. 前瞻十单试点登记示例

对后续符合按需决策触发条件的 10 个真实中台任务，PM 建卡后按现有规则在仓库根目录默认运行非门禁脚本登记到受忽略目录 `tasks/decision-pilot/`，仅记录必要的简短脱敏证据。历史回放、试点搭建与常规业务均不纳入。主动停止或满 10 单后不再登记，且不影响正常交付。

```sh
python3 -B .agents/skills/code-first-ops/scripts/sync_pilots.py --started-at "$started_at"
python3 -B .agents/skills/code-first-ops/scripts/decision_pilot.py update --task-id "$task_id" --confirmed --evidence "用户确认目标拆解符合原意"
python3 -B .agents/skills/code-first-ops/scripts/decision_pilot.py stop --reason "触发停手条件或人工停止"
python3 -B .agents/skills/code-first-ops/scripts/decision_pilot.py report --format text
```

如需记录原意纠偏、新增需求或必要授权，可在 `update` 命令中按实际情况改传 `--intent-corrected`、`--new-requirement` 或 `--necessary-auth`。

将 `started_at` 设为包含时区的试点开始时间。单独登记决策试点可运行 `decision_pilot.py sync --started-at "$started_at"`。联合脚本分别报告两项试点的结果，交付试点未初始化时会返回错误。

## 6. 复现与核对步骤

在仓库根目录运行以下命令，使用隔离账本核对统计、复核人筛选、正文检查和验证凭据。

```sh
python3 -B manage.py doctor
python3 -B -m unittest tests.test_delivery_eval tests.test_delivery_live tests.test_delivery_pilot tests.test_pilot_sync
python3 -B -m unittest tests.test_annotation_guard tests.test_annotation_semantics tests.test_runner_verification tests.test_project_binding tests.test_standard_prompt
python3 -B manage.py check --json
```

- 统计须区分缺失、估算和实测用量。低额度且可用的跨家族成员可以复核，明确不可用的成员必须被排除。
- 交付时逐件检查。缺少正文、混入修改说明、提交手填报告或提交不匹配文件组都须拒绝。保持原稿和账本可核对。
- 在临时目录用独立账本复现失败与通过路径。留存命令、退出码和关键输出。缺少环境时如实标记未验。
- 比较说明文字的必要性时固定任务与模型档位，预先定义验收条件并盲评。证据不足时不得扩大结论。

## 7. 中台代码与脚本验收

先实跑原始失败路径和正常路径，留存输入、预期与实见结果。将对应回归用例纳入完整检查。每份交付物各传一次 `--delivery-file`。

```sh
env -u COWORK_ACTIVE_PM python3 -B manage.py check --json --bind "$task_id" "$attempt_id" --delivery-file "$file"
```

用返回的 `verify_evidence` 路径传给 `gate check-delivery --verify-evidence`，保持任务、派单、文件组和工作区内容一致。凭据过期或内容变化须重跑。手填测试数字、行为报告或编译日志不能充当凭据。签发只证明本机运行了检查，业务目标须另核实。
