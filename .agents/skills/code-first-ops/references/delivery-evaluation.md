# 交付成本与可验证性试点

本页供 PM 按需查阅。默认行为和入口见 `SKILL.md` 第 0 节，指标口径见 `decision-principles.md`。本试点与旧的 `tasks/decision-pilot/` 十单决策试点相互独立，两个试点按各自条件自动登记，不受本试点停止或排除影响。

## 何时做

- **派单前**用 `manage.py pm decide` 判断执行方式。自动建卡用 `pm start --author auto --mode auto`，按风险、可验证性、实时可用性、独立复核和用户指定档位确定主写与配方。单独执行 `recommend` 只查看历史对照结果。
- **一次性初始化** 本次主 PM 运行一次 `start` 冻结历史基线与开始时间。后续 PM 不重启、不重置，也不需要用户记命令。
- **自动跟进** 每个真实新任务在有非缓存主写后、验收/打回/明确放弃以及用户反馈时运行 `sync`、`report`。只有本次入组（已登记）的任务才 `record`，已知观察必须同次提供 `--evidence`。同一任务由后续流程自动继续观察，缺证据不要求用户填报。

## 常用命令

在仓库根目录执行。将 `before` 设为含时区的截止时间，将 `task_id` 设为已登记的任务编号。先用 `replay` 和 `recommend` 查看历史结果。用 `start` 初始化一次，再用 `sync`、`report` 和 `record` 跟进。需要停用或排除误入任务时才运行 `stop` 或 `exclude`。

```bash
python3 -B .agents/skills/code-first-ops/scripts/delivery_pilot.py replay \
  --before "$before" --task-kind code --task-profile development --format text

python3 -B .agents/skills/code-first-ops/scripts/delivery_pilot.py recommend \
  --task-kind code --task-profile development --mode economy \
  --risk low --verifiability strong --candidates codex --reviewer agy_worker

python3 -B .agents/skills/code-first-ops/scripts/delivery_pilot.py start
python3 -B .agents/skills/code-first-ops/scripts/delivery_pilot.py sync
python3 -B .agents/skills/code-first-ops/scripts/delivery_pilot.py report --format text

python3 -B .agents/skills/code-first-ops/scripts/delivery_pilot.py record \
  --task-id "$task_id" --quota low --pm-effort high --self-correction true --evidence "短脱敏依据"

python3 -B .agents/skills/code-first-ops/scripts/delivery_pilot.py stop \
  --reason "<原因>" --task-id "$task_id" --evidence "<依据>"

python3 -B .agents/skills/code-first-ops/scripts/delivery_pilot.py exclude \
  --task-id "$task_id" --reason "<原因>" --evidence "<依据>"
```

- `replay --before` 只按截止时间截断账本（attempt 事件与验收），不使用试点排除或观察，禁止时间穿越。回放输出保留分组聚合和空值，去掉逐任务明细与身份信息。
- `recommend` 带 `--before` 时按截止时间纳入历史观察与已发生排除，但仍按当下实时可用性、跨家族与实时配方给出建议。观察期只输出建议，不自动切档或改路由。
- `recommend` 的 `--root` 指向非仓库根时是离线隔离：只读该根目录的 `config/team.json` 名册并调用离线推荐，不读宿主额度与配置。目录内没有明确名册时不选候选。生产根才调用实时接口。

发生越权或未经实证的误判时，停止登记并按实际情况加上 `--unauthorized` 或 `--unverified-misjudgment`。

## 记录口径

只有拿到证据才记已知值。没测或未观察就记 `unknown`（或省略），未知不补零。

- **PM 与额度** `--quota` 按任务当时的真实额度状态记 `low/normal/unknown`（如官方探针或冷却证据），不要用所选档位猜额度。受配额约束的任务也要如实登记，避免因配额产生选择偏差。PM 实际参与时记 `--pm-member`、`--pm-model`、`--pm-effort`，PM 输入/输出用 `--pm-input`、`--pm-output` 单独记录，不与主写执行账本混在一起。PM 未参与或缺失留未知。`--evidence` 写简短脱敏依据（最长 500 字）。
- **风险与可验证性** `--risk` 记 `low/high/unknown`，`--verifiability` 记 `strong/weak/unknown`，都要有评估依据。
- **自纠与漏放** `--self-correction` 仅在主写未被打回前自己发现并修正时记 `true`，被打回后的返修不算自纠。`--escaped` 仅在验收后确有缺陷漏出时记 `true`，用户没表态不能当作没问题。
- **人工与费用** `--human` 记 用户 是否实际介入。`--human-minutes`、`--api-usd`、`--quota-pct` 分别记实测人工分钟、API 费用、实扣额度百分点，未测记 `unknown`。
- **阶段与投入** 区分首次主写、复核、验收、用户认可。失败和明确放弃也按同一口径计入投入，不因失败或放弃而排除。

## 十单与复盘

- 按首个非缓存主写登记，最多 10 单。试点、回放、测试、演练、纯审等排除，不按是否通过挑样本。误入任务用 `exclude` 留痕。观察记录使用实际发生时间，不改写历史账本。
- `report` 的 `ready` 仅在 10 单全部达到终局（`passed`、`abandoned`、`escaped`）时为真。人工停止始终覆盖 `ready`。空分母记未知，不补零。
- 人工停止、越权或未取证误判风险时立即停止登记并直报 用户。
- 旧十单决策试点与本试点互不影响，不修改旧记录，也不因本试点状态改变旧流程。
