# 研究版

研究版用于策略实验、历史回测和规则对照。研究结果不写入投资账户。日常建议采用的规则见[账户版策略说明](../docs/ALLOCATION.md)。

## tools

完整入口见 [研究方法与数据工具](tools/README.md)。具体股票池、时间规则与参数留在各 `studies/` 目录；依赖特定研究缓存与参数的脚本随研究目录存放。

## studies

| 目录 | 研究对象 | 当前说明 |
| --- | --- | --- |
| [core\_allocation](studies/core_allocation/) | 长期配置再平衡对照 | 聚宽脚本对照死拿、3/25 带与年度全量再平衡 |
| quality\_momentum | 质量池补仓与持有资格 | [账户版选股规则](studies/quality_momentum/quality_pool.md) · [聚宽回测](studies/quality_momentum/jq/README.md) · [版本对照](studies/quality_momentum/STATUS.md) · [全池生命周期与选股](studies/quality_momentum/experiments/lifecycle/lifecycle.md) |
| [etf](studies/etf/) | 全 ETF 跨资产动量轮动（3 只等权） | 独立新研究，IM\_v1 首轮修订 |
| [rotation](studies/rotation/) | ETF 跨资产趋势轮动 | [账户版轮动规则](studies/rotation/rotation.md) · 动态池 E1（0.5%）· [固定池离线回放](studies/rotation/replay/index.html) 可用浏览器直接打开，使用固定的 16 只基金，独立于账户版标的池。[重建脚本](studies/rotation/build_replay.py) |
| [timing](studies/timing/README.md) | ETF长期配置的持有体验与择时 | 工作台逐标的报告与离线回测复现 |
| [market\_breadth](studies/market_breadth/README.md) | A 股市场观察 · 行业广度 | 单周与滚动四周图表、上涨参与面偏窄后的风险对比 |
| [national\_team](studies/national_team/README.md) | 国家队 ETF 申赎环境监控 | 跟踪宽基 ETF 组级份额变动，提示托底缺席风险 |

## 注意事项

1. 平台示例：research\studies\JQ\_sample.py
2. 平台回测的额外明细用策略脚本生成；质量动量输出决策、成交、收盘权益 CSV，日志注明文件行数和异常。
