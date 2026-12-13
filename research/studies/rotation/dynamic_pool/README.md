# 动态池复现指南

[轮动研究入口](../README.md) · [版本、结论与待办](../STATUS.md) · [固定池归档](../legacy/README.md)

## 复跑 E1

从仓库根目录运行。已有相同区间的 `results/quarterly_de/pools.csv` 和 `accounts.csv` 时可跳过第一行。输出目录均相对于 `research/studies/rotation/`，复跑会更新对应研究结果，不会写入看板或账户。

```powershell
.\.conda\python.exe -X utf8 -m research.studies.rotation.dynamic_pool.quarterly
.\.conda\python.exe -X utf8 -m research.studies.rotation.dynamic_pool.liquidity
```

1. [quarterly.py](quarterly.py) 从 `research/data/etf_daily_ad/` 和基金名称缓存准备 A 至 E 六组对照，写入 `results/quarterly_de/`。其中 `pools.csv` 的 E 列是每日检查前的候选，`reason` 对应 B 至 D。另有 `rankings.csv` 正分排名、`accounts.csv` 账户与相对 A 的持仓变化、`summary.csv` 汇总。
2. [liquidity.py](liquidity.py) 复用 E 的季度候选，按每组自己的账户重算排名和买入资格，逐日核对原 E 的净值、持仓、目标和交易状态。写入 `results/liquidity/`。

在 `results/liquidity/summary.csv` 中按 **`variant=E1` 且 `scenario=half_limit`** 查当前研究基准。仅筛选 E1 会同时命中多个情景。`accounts.csv` 记录每日目标和下一日门槛，`trades.csv` 记录每笔已模拟成交的金额和成交量占比，`windows.csv` 记录持仓分歧至重新一致的账户区间。

| 情景 | E1、E2 买入准入 | 模拟成交 |
|---|---|---|
| `half_limit` / `half_vwap` / `half_capacity` | 0.5% | 分别为开盘、次日成交均价、开盘且限当日量 1% |
| `open` / `vwap` / `capacity` | 1% | 同上 |
| `median_guard` / `median_capacity` | 1%，均值和中位数都须达标 | 开盘、开盘且限当日量 1% |

E、E_group 在上述各情景均保留 3000 万元门槛。容量情景中任何一笔超过限制都跳过整批，当天成交量只用于事后撮合。全部情景均检查全天一价且涨跌幅超过 9% 的涨时买入、跌时卖出，以及申报份额超过当日总量的情况。

## 复跑仓位实验

[Issue #5](../STATUS.md#5-组合仓位与回撤) 的[本地脚本](risk.py)需要前两步生成的 `results/quarterly_de/` 和 `results/liquidity/accounts.csv`。不必重跑聚宽。它对开盘、次日均价和容量三种情景逐日核对 E1 基准。

```powershell
.\.conda\python.exe -X utf8 -m research.studies.rotation.dynamic_pool.risk
```

结果保存在 `results/risk/`。在 `summary.csv` 按 `scenario=half_limit`、`end=2026-09-30` 选择全期开盘口径，比较 E1、R1、EQ_cap、R2 和两组固定留现金对照。年化波动按日收益样本标准差乘以 √250，年均双边换手按每日买卖金额绝对值之和除以前收净值再按年折算。

| 情景 | 用途 |
|---|---|
| `half_limit`、`half_vwap`、`half_capacity` | 沿用 E1 的 0.5% 准入及三套成交假设，风险窗口 20 日 |
| `same_signal` | 各组沿用 E1 的每日目标和准入门槛，仅用于仓位归因 |
| `risk_60` | 只把风险估计窗口改为 60 日，仍按 20 日趋势打分 |

`accounts.csv` 记录逐日净值和持仓。仓位实验中的 `next_weights` 表示当日收盘估算的目标，次日只有在成员变化时才配平。`held_weights` 为收盘实际权重。`trades.csv` 为成交明细。`drawdowns.csv` 按各情景 E1 的峰谷日期对齐区间收益。

## 其他对照

```powershell
.\.conda\python.exe -X utf8 -m research.studies.rotation.dynamic_pool.quarterly --history-only
.\.conda\python.exe -X utf8 -m research.studies.rotation.dynamic_pool.attribution
```

第一行单独取消成交额门槛，写入 `results/quarterly_history/`。第二行用 [attribution.py](attribution.py) 读取原 `quarterly_de/` 结果，复核 A、D 及[固定池扩池影响](../legacy/fixed_pool/README.md#保留-a-并扩大候选范围)，在终端输出。早期五组及单项诊断保存在 `results/archive/`，本地结果目录由 Git 忽略。

## 聚宽研究 Notebook

**[Issue #6](../STATUS.md#6-历史名单与聚宽复核) 已收到 [risk_jq.py](risk_jq.py) 的回传，直接[本地复核](#复核聚宽回传)即可。** 若需重新取数，将整份脚本粘贴到聚宽研究 Notebook 的一个单元格执行，需要 `finance.FUND_INVEST_TARGET` 查询权限。脚本自行取数，无需上传本地文件或运行旧版脚本。采用收盘决策、次日开盘日线模拟，未使用策略编辑器撮合。

1. 从 2015 年预热，按上季末历史基金名单和当时生效的指数映射建池。季度查询失败或遇到空池沿用时终止。三组共用候选与正分排名，独立计算净值和持仓。
2. E 采用固定 3000 万元均额门槛，E1 按目标市值占均额 0.5% 准入，R2 在相同准入规则下按波动率倒数分配并以 1% 日波动为目标限制总仓位。三组都做开盘缺价、全天一价及成交量检查。成交量按当日成交额与原价核对份或手。
3. 完整区间为 2016-01-04 至 2026-09-30，预期 43 个季末、2611 个交易日。终端打印截至 2025 年末及全期共六行。下载并回传 **`rotation_risk_jq.zip`**。明细也保存在同名目录。若取数成功后只需重新回放，同一内核可执行 `run_risk(risk_source, 'rotation_risk_jq')`。

| 压缩包内文件 | 核对内容 |
|---|---|
| `summary.csv` | 年度收益、回撤、现金、订单容量，持仓和目标差异天数相对 E1 计算 |
| `pools.csv` | 上季末基金名单、指数标识、分类、均额和 E 候选标记，三组共用 |
| `rankings.csv` | 每日检查买入资格前的正分排名与近 20 日均额 |
| `accounts.csv` | 当日执行目标、实际持仓与权重、收盘估算的次日目标、门槛和权重，成员未变时不配平 |
| `trades.csv` | 实际模拟成交的金额、准入门槛、信号日均额与当日成交量占比 |
| `drawdowns.csv` | 按 E1 的峰谷对齐三组区间收益 |

旧版 [quarterly_jq.py](quarterly_jq.py) 仍可单独复跑 A、A′、B、C、D、E，输出目录为 `rotation_quarterly_de_jq`。仅在修改共享源码后使用[生成器](build_quarterly_jq.py)更新四份脚本。

```powershell
.\.conda\python.exe -X utf8 -m research.studies.rotation.dynamic_pool.build_quarterly_jq
```

固定池 A 在聚宽策略编辑器运行的 [unified.py](../legacy/fixed_pool/unified.py) 已归档。它使用盘中价格，与上述日线研究分开。

## 复核聚宽回传

[review_jq.py](review_jq.py) 从 `results/risk_jq/rotation_risk_jq.zip` 直接读取回传，另需本地日线及上述三轮本地结果。2026-12-13 回传的 SHA-256 为 `025b4d98426a31f19c4d210feb6be1ee2faf396205fa74a57ce6a6cb56e1d728`。压缩包和结果随本地研究目录保存，不入 Git。

```powershell
.\.conda\python.exe -X utf8 -m research.studies.rotation.dynamic_pool.review_jq
```

脚本复算每日准入目标、门槛和两段汇总，再把聚宽季度候选放到本地行情上重放。原包没有全量日线，无法独立重建聚宽的季度相关性、R2 波动率和开盘成交价。交叉回放允许略过本地没有行情且聚宽从未选为目标的候选，缺失代码打印在终端。

同目录的 `pool_diff.csv` 列出每季双方独有的候选，`holdings.csv` 并列本地、聚宽及交叉回放每日持仓，`cross_replay.csv` 给出交叉回放表现和与聚宽的分歧天数。`entry_windows.csv` 记录聚宽 E 与 E1 每次持仓分歧到重新一致的区间。相对收益按两组账户区间净值增长倍数之比减一计算。

## 取消经济类别白名单

[Issue #9](../STATUS.md#9-取消经济类别白名单) 已收到 E1 和 F 的聚宽回传。原包保存在 `results/universe_jq/rotation_universe_jq.zip`，SHA-256 为 `47589b3a3f83a7cbf6e6dc6521d4a8f6be12f9a0787a6f720125f296ee032abf`。已有 #6 和 #9 两份回传即可运行[复核脚本](review_universe.py)，无需重跑聚宽。

```powershell
.\.conda\python.exe -X utf8 -m research.studies.rotation.dynamic_pool.review_universe
```

脚本核对两次 E1 候选、账户和成交，复算 E1、F 每日目标和两段汇总，输出至 `results/universe_jq/`。

- `signal_changes.csv` 固定 E1 每日持仓与净值，只改用 F 排名，分别检查目标基金和跟踪指数集合。
- `windows.csv` 对照两组实际持仓分歧至重新一致的净值变化。
- `daily_pnl.csv` 按建仓信号当季的分类逐日记录 F 的持仓损益，`drawdown_pnl.csv` 只汇总 F 自身最大回撤期间。收盘权重仅保留六位小数，按账户净值减现金分摊市值。每只净损益等于市值变化减有符号成交额和手续费，逐日加总核对账户净值变化。

如需重新取数，聚宽研究 Notebook 直接粘贴 [universe_jq.py](universe_jq.py) 整份运行，需要 finance 权限。无需重跑旧版或上传文件。完成后下载 **`rotation_universe_jq.zip`**。取数范围扩大，每 100 只打印一次进度。如果取日线中途因网络中断，保留当前内核，重新执行脚本最后两行即可复用已取的日线。若只需重新回放，单独执行最后一行。

本地[初测脚本](universe.py)读取 #6 回传 `results/risk_jq/rotation_risk_jq.zip` 中的季末名单和本地日线，写入 `results/universe_local/` 和同名 ZIP。缺行情产品在 `pools.csv` 中标记为 `missing`。

```powershell
.\.conda\python.exe -X utf8 -m research.studies.rotation.dynamic_pool.universe
```

两种数据来源都输出六张表。`pools.csv` 按季给出 E1、F 的候选标记及筛选原因，`original` 表示原分类是否识别该基金，`group` 为同指数映射后可确认的组别。`rankings.csv` 按版本记录正分排名。`accounts.csv` 的 `signal_asof` 是当日收盘信号使用的季末，`ungrouped_targets` 是次日目标里没有组别的数量。`summary.csv` 中 `any_ungrouped` 和 `both_ungrouped` 分别统计至少一只及两只均无组别的信号天数。`trades.csv` 与 `drawdowns.csv` 口径同 #6。

## 波动率准入与排名

[Issue #10](../STATUS.md#10-波动率准入与排名) 的本地复跑沿用 #9 的行情和名单，需先有 `results/universe_local/accounts.csv` 和 `results/universe_local.zip`。第一条命令生成 `results/volatility/` 和同名 ZIP，第二条从两个 ZIP 核对候选、每日对照路径和上日买入条件。

```powershell
.\.conda\python.exe -X utf8 -m research.studies.rotation.dynamic_pool.volatility
.\.conda\python.exe -X utf8 -m research.studies.rotation.dynamic_pool.review_volatility
```

**聚宽已复核，无需重跑。** 原包 `results/volatility_jq/rotation_volatility_jq.zip` 的 SHA-256 为 `0dcab14d8f464a160597003edb15495855fcd6b9c8788402d0c1ef21d3cdcd6c`。若要重新取数，将 [volatility_jq.py](volatility_jq.py) 整份粘贴进研究 Notebook 的一个单元。若 #9 的同一内核仍有 `universe_source`，自动复用名单和日线。新内核会独立取数，需要 finance 权限。保留 #9 和 #10 原包后可运行下列命令。

```powershell
.\.conda\python.exe -X utf8 -m research.studies.rotation.dynamic_pool.review_volatility --jq
```

- `summary.csv` 包含 45 组账户及三个截止日。先选 `scenario=open` 和 `end=2026-09-30`。另有次日均价 `vwap`、单笔成交量 1% 上限 `capacity`、初始 30 万元 `capital_300k`。归因情景 `nav_control` 中的 `V1_at_F` 只借用 F 的每日净值计算准入，`F_at_V1` 反向操作。
- `pools.csv` 保留 #9 季度标记。`rankings.csv` 记录 E1 和 F 并集中正斜率产品的原始分、均额和日波动率。`accounts.csv` 的 `buy_limit`、`next_target` 和 `target_sigma` 均为当日收盘信号，次日执行，成交见 `trades.csv`。
- [复核脚本](review_volatility.py) 比对 #9 成交并复算各截止日汇总。追加 `gated_buys.csv`、`signal_changes.csv`、`windows.csv` 和 `daily_pnl.csv`，可查受限买入、固定 F 状态后的目标变化、F 与 V1 持仓分歧区间和按建仓日归类的逐日损益。`holding_periods.csv` 记录开盘组已清仓的持仓段，按建仓至清仓的交易日间隔计时。聚宽回传只含正分明细，缺少全量原始行情，无法独立复算每只基金的历史波动率。

## 正趋势持仓的换仓价值

[Issue #11](../STATUS.md#11-正趋势持仓的换仓价值) 在本地运行。使用 #10 的 `results/volatility/`、`results/volatility.zip`、`results/volatility_jq/rotation_volatility_jq.zip` 和本地 ETF 日线。无需在平台取数。

```powershell
.\.conda\python.exe -X utf8 -m research.studies.rotation.dynamic_pool.switching
.\.conda\python.exe -X utf8 -m research.studies.rotation.dynamic_pool.retention
```

两条命令独立运行，结果都写入 `results/switching/`。

- [逐笔分析](switching.py) 的 `local_events.csv`、`jq_events.csv` 按清仓标的记录信号日、成交日、分类和已知指标。仅唯一配对时填写换入代码。两份表的收益和相关性都由本地行情计算。对应的 `*_horizons.csv` 按分组与持有期限汇总，`next` 为账户下一次成员变化，收益单位为小数。
- [账户对照](retention.py) 重算本地 F 池正分排名和 V1 准入。输出 `summary.csv`、`accounts.csv`、`trades.csv`、`windows.csv`、`costs.csv`。窗口从持仓分歧前一收盘起至重新同仓或期末。佣金拆分按原账户逐日加回费用，保留后续持仓和成交。`nav_control` 只借用 V1 开盘账户的净值估算门槛。此情景用于归因。
