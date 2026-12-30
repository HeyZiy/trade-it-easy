# 质量动量 · 聚宽回测

复核账户选股规则用[扣非 V1.2 基线](pool_rotation_adjusted_v1_2.py)。只比较动量排名时，四组共用 `jq/build/momentum_signal.py`。参见[账户规则与预算差异](../quality_pool.md#聚宽回测)及[研究台账](../STATUS.md)。

**统一参数**：日频，2016-01-04 至 2026-09-01，初始资金 100 万元，基准中证 800。将独立脚本全文复制到聚宽，滑点和手续费由脚本设置。

## 扣非 V1.2 同池动量对照

在仓库根目录运行以下命令，生成 `research/studies/quality_momentum/jq/build/momentum_signal.py`。

```powershell
.\.conda\python.exe -X utf8 -m research.studies.quality_momentum.experiments.entry.build_gated_momentum
```

[生成器](../experiments/entry/build_gated_momentum.py)直接读取扣非 V1.2。复制到聚宽一次，每次只改 `MOMENTUM_MODE`。各组都要求 253 根有效收盘，排名前过滤 `vol60 >= 35%` 的股票，排名后检查 MA20。仅替换动量打分和综合分同分时的动量排序。合格旧仓不因排名变化卖出。

| `MOMENTUM_MODE` | 动量原值（t 为下单前最后一个已知收盘日） |
|---|---|
| `12_1` | `P[t−21] / P[t−252] − 1`，基线 |
| `6_1` | `P[t−21] / P[t−126] − 1`，与基线同样跳过最近 21 个交易日 |
| `6_0` | `P[t] / P[t−126] − 1`，不跳过最近一个月 |
| `slope120_r2` | 最近 120 根复权收盘价取自然对数，对交易日序号做带截距的等权线性回归，日斜率乘 R²。平价记零，不按正负过滤 |

输出前缀为 `quality_momentum_adjusted_v1_2_mom_<模式>_`。`decisions.csv` 中 `momentum_pct`、`mom_6_1_pct`、`mom_6_0_pct` 分别是 12-1、6-1、6-0 涨幅（百分数）。`slope120`、`r120`、`r2_120` 记录回归结果，`momentum_mode` 和 `momentum_input` 记录所选模式与实际排名原值。若要复核有符号相关系数，将 `MOMENTUM_MODE` 设为 `'slope120_r'`；下跌趋势也会得正分，导出与 R² 分开。

## 导出与核对

回测结束后从聚宽「研究」私有文件根目录取文件，按原名保存到 `research/studies/quality_momentum/results/jq/`。`[QM]` 日志列出各文件行数及异常复核信息。

| 文件后缀 | 内容 |
|---|---|
| `decisions.csv` | 参与排名的股票、五项原值与分数、`vol60` 与 MA20 状态、买单提交/跳过原因及旧仓退出原因 |
| `trades.csv` | 平台实际逐笔成交 |
| `equity.csv` | 每个交易日的收盘权益、现金与持仓只数 |
| `pe_coverage.csv` | 常态 PE 覆盖情况及相对 TTM PE 30 倍门槛的候选变化 |
| `paths.csv` | 每笔成交的成交价及其后 120 个交易日收盘价，用于评估入场动量衰减与退出假阳性 |

V1.2 另有 `adjusted_coverage.csv` 和 `roe_coverage.csv`。先按模式前缀区分各组，再按日期和代码关联成交与决策。基线与对照均检查新买时扣非 ROE > 12%、单季扣非为正且同比 > 10%、`vol60 < 35%` 与 MA20 通过。`12_1` 对 `6_1` 检验回看期，`6_1` 对 `6_0` 检验是否跳过最近 21 日。

## 其他实验入口

下表路径相对 `research/studies/quality_momentum/`。`jq/build/` 只存可重建的单文件，Git 忽略该目录和 CSV。将示例命令中的 `entry.build_gated_momentum` 换成对应模块即可。

| 用途 | 生成器 | `jq/build/` 文件 |
|---|---|---|
| 同池动量排名 | [entry.build_gated_momentum](../experiments/entry/build_gated_momentum.py) | `momentum_signal.py` |
| 放开波动率门槛的动量对照，不能混作同池实验 | [entry.build_momentum_only](../experiments/entry/build_momentum_only.py) | `pool_rotation_adjusted_v1_2_momentum_only.py` |
| 高低点连续下移 | [entry.build_declining_ranges](../experiments/entry/build_declining_ranges.py) | `pool_rotation_adjusted_v1_2_declining_ranges.py` |
| [V0 生命周期采集](../experiments/lifecycle/lifecycle.md)，不下单 | [lifecycle.build_lifecycle](../experiments/lifecycle/build_lifecycle.py) | `study_lifecycle_jq.py` |

### 扣非 V1.2 风险调整动量对照

[独立聚宽脚本](pool_rotation_adjusted_v1_2_risk_momentum.py)沿用上述设置。只把动量排名及综合分同分时的动量排序改为 12-1 涨幅除以同期年化波动率。跳过最近 21 根收盘后，以 231 个日收益的样本标准差乘 √250 计算分母，零波动按动量 0 排名。保留排名前的 `vol60 < 35%` 门槛、原权重与全榜顺延。

输出前缀为 `quality_momentum_adjusted_v1_2_risk_momentum_`。`decisions.csv` 保留原始涨幅 `momentum_pct` 和入场波动率 `vol60`，新增同期年化波动率 `momentum_vol_pct`（百分数）和比值 `risk_momentum`。与 V1.2 对照年化和最大回撤，再按成交和决策核查替换股票及大额盈利回合。

### 扣非 V1.2 混合评分对照

[独立聚宽脚本](pool_rotation_adjusted_v1_2_hybrid.py)与上面的扣非 V1.2 基线同区间、同资金运行。只改变五项分数的生成方式，保持三组等权、持有资格、停牌与波动率过滤、MA20、行业上限和全榜顺延。以下固定尺度为本次实验设定。

| 指标 | 0 分 | 25 分 | 50 分 | 75 分 | 100 分 |
|---|---:|---:|---:|---:|---:|
| 12-1 动量在沪深主板的百分位 | 0% | 25% | 50% | 75% | 100% |
| 扣非 ROE_TTM | 12% | 15% | 20% | 25% | 35% |
| 单季扣非同比 | 10% | 15% | 25% | 50% | 100% |
| 盈利收益率对应的采用 PE | 30 倍 | 20 倍 | 15 倍 | 12 倍 | 10 倍 |
| PB | 5 倍 | 4 倍 | 3 倍 | 2 倍 | 1 倍 |

四项基本面分在表内线性插值，越界取端点分数。PE 一行按 `1 / pe_used` 插值，沿用常态 PE 优先、缺失回退 TTM 的规则。综合分同分时依次按原始动量降序、代码升序。

有补位需求时，分批取执行日沪深主板截至 T−1 的 253 根收盘价。剔除最近 21 根后，其余 232 根价格均为正且有限的股票参与动量排名，包括未过质量、停牌、波动率或 MA20 检查的股票。动量由强到弱取平均并列名次 `r`，共 `N` 只，得分为 `100 × (N − r) / (N − 1)`。只有一只时给 50 分。任一批次缺列或交易日期不符时暂停当日补位。

导出前缀为 `quality_momentum_adjusted_v1_2_hybrid_`。`decisions.csv` 中 `momentum_rank` 仍是入榜候选内的动量顺位，新增 `momentum_market_rank` 和 `momentum_market_n` 记录主板名次和有效样本数。与修复后的 V1.2 比较年化、最大回撤和实际成交，核查首个分歧日、换入换出股票及大额盈利回合。

## 历史对照

[归母同比五因子 V0](history/pool_rotation_five_factor.py)是生命周期采集的基线。[双闸门开关](history/pool_rotation_no_gates.py)用于拆分波动率与 MA20 的影响。其余历史脚本见 `history/`。

### 单季扣非同比对照

各脚本独立运行，参数同上。V1、V2 与五因子顺延基线对照，V1.1 与扣非 V1 对照，V1.2 与 V1.1 对照，V4 与扣非 V2 对照，V5 与扣非 V4 对照。除 V1.2 仅把 ROE_TTM 换为扣非口径外，常态 PE、ROE 的其余计算口径和两个入场闸门均不变。

| 脚本 | 利润增长规则 | 文件前缀 |
|---|---|---|
| [扣非 V1](history/pool_rotation_adjusted_v1.py) | 入池要求扣非同比 > 10%，按扣非同比评分，持仓降至 10% 及以下退出。归母同比仅记录 | `quality_momentum_adjusted_v1_` |
| [扣非 V1.1](history/pool_rotation_adjusted_v1_1.py) | 在 V1 基础上要求单季扣非归母 > 0；扣非归母非正或扣非同比降至 10% 及以下退出。其余同 V1 | `quality_momentum_adjusted_v1_1_` |
| [扣非 V1.2](pool_rotation_adjusted_v1_2.py) | 在 V1.1 基础上把 ROE_TTM 换为最近连续四季 `indicator.adjusted_profit` 之和 ÷ 最新可见归母权益。入池和持仓均要求扣非 ROE > 12%，排名同用扣非 ROE。**账户版** | `quality_momentum_adjusted_v1_2_` |
| [扣非 V2](history/pool_rotation_adjusted_v2.py) | 沿用归母同比资格、排名和退出规则。通过 MA20 后只检查新买候选，扣非同比 ≤ 0 或未知则跳过并顺延 | `quality_momentum_adjusted_v2_` |
| [扣非 V4](history/pool_rotation_adjusted_v4.py) | 保留 V2 的买入和退出门槛，归母同比的 1/6 权重全部转给 ROE。动量和 ROE 各占 1/3，常态 PE 和 PB 各占 1/6 | `quality_momentum_adjusted_v4_` |
| [扣非 V5](history/pool_rotation_adjusted_v5.py) | 保留 V4 四项评分。入池要求扣非同比 > 10%，持仓降至 10% 及以下退出。通过 MA20 后仅对新买候选要求归母同比 > 0，否则顺延 | `quality_momentum_adjusted_v5_` |

沿用旧版增长口径实验的聚宽 `indicator.adjusted_profit` 单季金额，按 T−1 可见的最新财报匹配上年同季，差额除以上年同季绝对值。同期为零或缺少任一期时视为未知，禁止新买，单凭未知不触发持仓退出。`get_history_fundamentals(interval='1q')` 对该字段返回单季值，已用平安银行 2023 年四个季度核对。该字段与账户版扣非归母金额的一致性待核对。

各版在上述五类文件外另存 `adjusted_coverage.csv`，记录查询范围、请求数、缺失数、同比非正数和超过 10% 的数量；V1.1 另记 `profit_nonpositive`（当期扣非归母非正数）。V1、V1.1、V1.2、V5 区分持仓复核与全市场筛选，V2、V4 仅统计补位候选。`decisions.csv` 的 `parent_yoy`、`adjusted_yoy` 单位均为百分数；V1.1 另记当期 `adjusted_profit`。`quality_pass` 表示该版排名前的财务及 ST 资格。V2、V4 未检查的股票扣非列留空，实际拦截原因见 `adjusted_missing` 或 `adjusted_nonpositive`。V5 新买拦截原因见 `parent_missing` 或 `parent_nonpositive`，扣非不达标退出记为 `adjusted_growth_low`。V4、V5 的 `growth_score` 列始终留空。V1.2 的 `decisions.csv` 同时记录 `roe_ttm`（扣非）与 `roe_parent`（归母），归母 ROE 不参与预筛。补位日的 `roe_coverage.csv` 在相同的 ST、估值、成长与盈利条件下比较非持仓股票的两种 ROE 资格。仅归母达标计入 `dropped`，仅扣非达标计入 `added`。缺失视为该口径未通过，扣非缺失另计入 `deduct_missing`。

### 行业相对估值对照

[归母五因子脚本](history/pool_rotation_five_factor.py)顶部的 `VALUATION_VERSION` 控制补位排序。每次回测选一个版本，两个闸门均保持开启，日期和资金沿用上文。已有同区间顺延基线可直接复用。三版买卖资格、行业上限、交易成本和估值组总权重均不变。

| 版本 | PE、PB 各自采用的名次 | 文件前缀 |
|---|---|---|
| 0 | 候选池内按原值从低到高 | `quality_momentum_five_factor_equal_groups_fill_vacancies_` |
| 1 | 候选池内按行业溢价率从低到高 | `quality_momentum_industry_v1_` |
| 2 | 上述两种名次各占一半 | `quality_momentum_industry_v2_` |

行业溢价率 = 个股估值 ÷ 同行业估值中位数 − 1。行业样本取 T−1 全市场股票，包含候选自身和未通过质量筛选的同行。PE 沿用常态 PE，缺失时取 TTM。PE、PB 各自只统计正且有限的数值。申万二级不足 15 只时回退一级，一级仍不足时该项沿用原名次。相对名次只在有溢价率的候选间计算，再按百分位映射回原候选池。有效候选不足两只时沿用原名次。

V1、V2 的 decisions 表额外记录 pe、pb 各自的行业层级、行业代码、样本数、中位数、溢价率（0.2 表示溢价 20%）、原值分和相对分。pe_score 和 pb_score 是实际参与合成的分数。先核对补仓日样本覆盖和日志中的「补仓数据暂停」，再比较年化、最大回撤和换手。

### 个股历史估值分位

在[归母五因子脚本](history/pool_rotation_five_factor.py)中设置 `VALUATION_VERSION = 3`，输出前缀为 `quality_momentum_history_v3_`。V3 沿用 V0 排序，仅检查通过 MA20 的非持仓候选。个股五年 TTM PE 分位超过 90% 时跳过，继续顺延补位。旧仓退出、行业上限、打分和成本不变。分位用 TTM PE 近似同花顺图示，未确认其底层算法。

取 T−1 当天 PE，与 T−1 所在月之前 60 个完整月的最后交易日 PE 比较，仅用有限正值。历史分位为低于当前值的样本数加相等样本数的一半，再除以有效样本数。历史不足 36 个月或当日 PE 无效时放行，整张快照异常则暂停当日补位并记录错误。

核对 `decisions.csv` 的 `pe_months`、`pe_history_pct`、`pe_blocked` 和 `reason=history_pe`。分位按 0 至 1 记录。若日志提示 `history_pe` 数据异常，先核对缺失日期再比较绩效。
