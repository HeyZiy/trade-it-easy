# -*- coding: utf-8 -*-
"""质量动量策略参数。"""

# 筛选或订单规则变更时更新，防止同日继续执行旧规则的待选名单和建议。
RULESET_VERSION = "1.2"

# ── 池与轮转（策略概述、持有资格） ──
TOP_N = 6
MIN_ENTRY_BUDGET = 7500.0
MAX_ENTRY_BUDGET = 20000.0
SCALE_HOLDINGS = 8
INDUSTRY_CAP = 2      # 申万一级行业，新仓最多补到同业2只


def entry_budget(total_value: float) -> float:
    """单只新开仓目标预算：max(min(max(V / 6, 7500), 20000), V / 8)。"""
    if total_value <= 0:
        return 0.0
    return max(min(max(total_value / TOP_N, MIN_ENTRY_BUDGET), MAX_ENTRY_BUDGET),
               total_value / SCALE_HOLDINGS)

# ── 一、股票池筛选阈值 ──
ROE_TTM_MIN = 12.0       # TTM扣非归母净利润 / 最新可见期末归母权益 × 100
ADJUSTED_YOY_MIN = 10.0  # 最新单季扣非归母净利润须为正，且同比(%) > 10
PE_MAX = 30.0            # 0 < 采用 PE < 30
PB_MAX = 5.0             # 0 < PB < 5
VOL_LOOKBACK = 61        # 最近 61 根完整收盘形成 60 个收益
VOL60_MAX = 35.0         # 样本标准差(ddof=1) × √250 × 100 < 35
VOL_ANNUAL_DAYS = 250.0

# ── 二、强弱分数 ──
SCORE_CLOSES = 253       # 上一交易日及之前253根收盘
SCORE_SKIP_RECENT = 21   # 跳过最近21个交易日，计分窗口跨231个交易日

# ── 三、买卖与预算 ──
# 佣金费率与最低佣金统一从账户 trade_fees 读取（src.trade_fees）。
SLIPPAGE_SPREAD = 0.002              # 价差参数，买/卖各一半（资金检查用）
LIMIT_PAD = 0.001                    # 元，涨跌停价比较容差

REPORT_PREFIX = "quality_pool_advice"

# 新退出只有质量出池；旧名次退出不再产生。
EXIT_OUT_OF_POOL = "out_of_pool"          # 附 pool_reason：全部已确认失败条件

# 财务可见性：报告期有效且披露日不晚于截止日（T−1）
FINANCIAL_STATEMENT_TYPE_SINGLE = 2           # 合并报表(单季度)
FINANCIAL_STATEMENT_TYPE_SINGLE_ADJUSTED = 3  # 合并报表(单季度调整)
FINANCIAL_STATEMENT_TYPE_CONSOL = 1           # 合并报表
FINANCIAL_STATEMENT_TYPE_CONSOL_ADJUSTED = 4  # 合并报表（累计调整）
