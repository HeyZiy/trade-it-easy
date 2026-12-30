# 研究版

研究版用于策略实验、历史回测和规则对照。研究结果不写入投资账户。日常建议采用的规则见[账户版策略说明](../docs/ALLOCATION.md)。

## tools

完整入口见 [研究方法与数据工具](tools/README.md)。

| 目录                                                              | 用途                       |
| --------------------------------------------------------------- | ------------------------ |
| [market\_regimes](tools/market_regimes/README.md)               | 指数月/周趋势状态与收益区间归因         |
| [factor\_analysis](tools/factor_analysis/README.md)             | 公共因子计算、研究流程、报告及可选 SDK 扩展 |
| [etf\_data](tools/etf_data/README.md)                           | ETF 本地行情缓存、复权信号价与数据质量检查  |
| [fundamental\_analysis](tools/fundamental_analysis/README.md)   | 基本面九类指标的时序计算             |
| [technical\_analysis](tools/technical_analysis/README.md)       | 技术指标时序计算及显式行情准备          |
| [announcement\_analysis](tools/announcement_analysis/README.md) | 公告筛选、原文下载与文本提取           |

factor\_analysis 提供可调用函数和聚宽代码生成器；具体股票池、时间规则与参数留在 studies。趋势研究中的 tools 依赖该研究的缓存与参数，仍跟随研究目录。

## studies

| 目录                                                | 研究对象                 | 当前说明                                                                                                                                       |
| ------------------------------------------------- | -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| quality\_momentum                                 | 质量池补仓与持有资格          | [账户版选股规则](studies/quality_momentum/quality_pool.md) · [聚宽回测](studies/quality_momentum/jq/README.md) · [版本对照](studies/quality_momentum/STATUS.md) · [全池生命周期与选股](studies/quality_momentum/experiments/lifecycle/lifecycle.md) |
| [etf](studies/etf/)        | 全 ETF 跨资产动量轮动（3 只等权） | 独立新研究，IM\_v1 首轮修订                                                                                                                          |
| [rotation](studies/rotation/)                     | ETF 跨资产趋势轮动 | [账户版轮动规则](studies/rotation/rotation.md) · 动态池 E1（0.5%）· [固定池离线回放](studies/rotation/replay/index.html) 可用浏览器直接打开，使用固定的 16 只基金，独立于账户版标的池。[重建脚本](studies/rotation/build_replay.py) |
| [timing](studies/timing/README.md)                | ETF长期配置的持有体验与择时      | 工作台逐标的报告与离线回测复现                                                                                                                            |
| [market_breadth](studies/market_breadth/README.md) | A 股市场观察 · 行业广度 | 单周与滚动四周图表、上涨参与面偏窄后的风险对比 |

## 注意事项

1. 平台示例：research\studies\JQ\_sample.py
2. 平台回测的额外明细用策略脚本生成；质量动量输出决策、成交、收盘权益 CSV，日志注明文件行数和异常。
