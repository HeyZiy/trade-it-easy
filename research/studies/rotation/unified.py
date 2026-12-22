"""聚宽跨资产轮动研究版采用 20 日等权对数斜率（可选 × R²），严格正值准入。"""

from jqdata import *
import builtins
import math
import numpy as np

LOOKBACK_DAYS = 20
TARGET_COUNT = 2
POOL_MODE = 'A'          # 可选: 'BASE'(原16只) / 'A'(精简宏观跨资产12只) / 'B'(银河8分类扩池32只)
USE_R2_PENALTY = True    # True: slope * R²；False: 纯对数回归斜率（与账户版一致）
COMMISSION = 0.0002
MIN_COMMISSION = 5.0
ROUND_LOT = 100

POOLS = {
    'BASE': [
        # 国内权益
        '510300.XSHG',  # 沪深300（中国宽基）
        '159915.XSHE',  # 创业板（国内成长）
        '515180.XSHG',  # 中证红利（国内价值/防御）
        '512100.XSHG',  # 中证1000（国内小盘规模维度）
        '588000.XSHG',  # 科创50（科创板代表）
        # 海外权益
        '513500.XSHG',  # 标普500（海外宽基）
        '513100.XSHG',  # 纳指100（海外科技）
        '159920.XSHE',  # 恒生ETF（港股宽基）
        '513520.XSHG',  # 日经225（日本权益）
        '159561.XSHE',  # 德国ETF嘉实
        # 商品
        '518880.XSHG',  # 黄金（避险+通胀）
        '159980.XSHE',  # 有色金属期货ETF（工业金属）
        '159985.XSHE',  # 豆粕期货ETF（农产品）
        # 利率与转债
        '511220.XSHG',  # 城投债ETF海富通
        '511380.XSHG',  # 可转债ETF博时
        '501018.XSHG',  # 南方原油：QDII-FOF-LOF
    ],
    'A': [
        # 国内权益（大盘 / 成长 / 小盘 / 红利各一代表）
        '510300.XSHG',  # 沪深300
        '159915.XSHE',  # 创业板
        '512100.XSHG',  # 中证1000
        '515180.XSHG',  # 中证红利
        # 海外权益（美 / 港 / 欧，剔除 2024 新基 159561 改用 513030）
        '513100.XSHG',  # 纳指100
        '159920.XSHE',  # 恒生ETF
        '513030.XSHG',  # 德国ETF华安（2014上市）
        # 商品（清退高溢价/停牌风险 LOF 501018）
        '518880.XSHG',  # 黄金
        '159980.XSHE',  # 有色金属期货
        '159985.XSHE',  # 豆粕期货
        # 债券（用长久期纯利率十年国债替代短信用城投债）
        '511260.XSHG',  # 十年国债
        '511380.XSHG',  # 可转债
    ],
    'B': [
        # 1. 宽基ETF
        '510300.XSHG',  # 沪深300
        '510500.XSHG',  # 中证500
        '512100.XSHG',  # 中证1000
        '159915.XSHE',  # 创业板
        '588000.XSHG',  # 科创50
        # 2. 策略ETF
        '515180.XSHG',  # 中证红利
        '512890.XSHG',  # 红利低波
        # 3. 行业ETF（金融/消费/医药/科技/制造/周期）
        '512800.XSHG',  # 银行
        '512880.XSHG',  # 证券
        '159928.XSHE',  # 消费
        '159938.XSHE',  # 医药
        '512480.XSHG',  # 半导体
        '512660.XSHG',  # 军工
        '515220.XSHG',  # 煤炭
        '512400.XSHG',  # 有色金属（股票）
        # 4. 主题ETF
        '159819.XSHE',  # 人工智能
        '515880.XSHG',  # 通信
        '515790.XSHG',  # 光伏
        '562500.XSHG',  # 机器人
        # 5. 境外ETF
        '513500.XSHG',  # 标普500
        '513100.XSHG',  # 纳指100
        '159920.XSHE',  # 恒生ETF
        '513180.XSHG',  # 恒生科技
        '513520.XSHG',  # 日经225
        '513030.XSHG',  # 德国ETF华安
        # 6. 黄金ETF
        '518880.XSHG',  # 黄金
        # 7. 商品ETF
        '159980.XSHE',  # 有色金属期货
        '159985.XSHE',  # 豆粕期货
        '159981.XSHE',  # 能源化工期货
        # 8. 债券ETF
        '511260.XSHG',  # 十年国债
        '511220.XSHG',  # 城投债
        '511380.XSHG',  # 可转债
    ],
}


def initialize(context):
    set_benchmark('000300.XSHG')
    set_option('use_real_price', True)
    set_option('avoid_future_data', True)
    set_order_cost(OrderCost(open_tax=0, close_tax=0,
                             open_commission=COMMISSION, close_commission=COMMISSION,
                             close_today_commission=COMMISSION,
                             min_commission=MIN_COMMISSION), type='fund')
    set_slippage(FixedSlippage(0))
    g.strategy = EtfRotationStrategy()
    reset_statistics(context.portfolio.starting_cash)
    schedule_tasks()


def after_code_changed(context):
    unschedule_all()
    log.set_level('order', 'error')
    log.set_level('system', 'error')
    log.set_level('strategy', 'info')
    g.strategy = EtfRotationStrategy()
    reset_statistics(context.portfolio.total_value)
    schedule_tasks()


def schedule_tasks():
    run_daily(trade_handler, time='14:40', reference_security='000300.XSHG')
    run_daily(after_market_close, time='after_close')


def reset_statistics(total_value):
    g.holding_stats = {}
    g.holding_days = {}
    g.yearly_performance = {}
    g.stats_last_total_value = float(total_value)


def equal_weight_trend_score(prices, use_r2_penalty=None):
    if use_r2_penalty is None:
        use_r2_penalty = USE_R2_PENALTY
    log_prices = np.log(prices)
    relative_log = log_prices - log_prices[0]
    days = np.arange(len(prices), dtype=float)
    centered_days = days - days.mean()
    centered_y = relative_log - relative_log.mean()
    sxx = float(np.dot(centered_days, centered_days))
    syy = float(np.dot(centered_y, centered_y))
    if sxx <= 0 or syy <= 0:
        return 0.0
    sxy = float(np.dot(centered_days, centered_y))
    slope = sxy / sxx
    if not use_r2_penalty:
        return float(slope)
    r_squared = builtins.min(1.0, (sxy * sxy) / (sxx * syy))
    return float(slope * r_squared)


def affordable_shares(cash, price):
    if (not (math.isfinite(cash) and math.isfinite(price))
            or cash <= MIN_COMMISSION or price <= 0):
        return 0
    amount = builtins.min(cash - MIN_COMMISSION, cash / (1 + COMMISSION))
    return int(amount / price / ROUND_LOT) * ROUND_LOT


class EtfRotationStrategy:
    def __init__(self, pool_mode=POOL_MODE, use_r2_penalty=None):
        if pool_mode not in POOLS:
            raise ValueError('未知 POOL_MODE: %s' % pool_mode)
        self.pool_mode = pool_mode
        self.use_r2_penalty = USE_R2_PENALTY if use_r2_penalty is None else bool(use_r2_penalty)
        self.etf_pool = list(POOLS[pool_mode])

    def calculate_momentum_score(self, code, last_price):
        try:
            history = attribute_history(code, LOOKBACK_DAYS, '1d', ['close'],
                                        skip_paused=False, fq='pre')
            if history is None or len(history) < LOOKBACK_DAYS:
                return np.nan
            closes = np.asarray(history['close'].values[-LOOKBACK_DAYS:], dtype=float)
            prices = np.append(closes, float(last_price))
            if not np.isfinite(prices).all() or np.any(prices <= 0):
                return np.nan
            return equal_weight_trend_score(prices, use_r2_penalty=self.use_r2_penalty)
        except (KeyError, ValueError, TypeError, OverflowError):
            return np.nan

    def rank_and_filter(self, quotes):
        scores = {}
        for code in self.etf_pool:
            score = self.calculate_momentum_score(code, quotes[code].last_price)
            if math.isfinite(score) and score > 0:
                scores[code] = score
        return sorted(scores, key=lambda code: (-scores[code], code))

    def execute_trade(self, context):
        portfolio = context.portfolio
        quotes = get_current_data()
        targets = self.rank_and_filter(quotes)[:TARGET_COUNT]
        held = {code for code, position in portfolio.positions.items()
                if position.total_amount > 0}
        target_set = set(targets)
        if held == target_set:
            return
        exits = held - target_set
        for code in sorted(exits):
            order_target(code, 0)
        if not targets or builtins.any(self.position_shares(portfolio, code) for code in exits):
            return

        allocation = portfolio.total_value / TARGET_COUNT
        target_shares = {code: affordable_shares(allocation, quotes[code].last_price)
                         for code in targets}
        for code, shares in target_shares.items():
            held_shares = self.position_shares(portfolio, code)
            reduction = (held_shares - shares) // ROUND_LOT * ROUND_LOT
            if reduction > 0:
                order_target(code, held_shares - reduction)

        for code, shares in target_shares.items():
            held_shares = self.position_shares(portfolio, code)
            desired_buy = (shares - held_shares) // ROUND_LOT * ROUND_LOT
            affordable = affordable_shares(portfolio.available_cash, quotes[code].last_price)
            quantity = builtins.min(desired_buy, affordable)
            if quantity > 0:
                order(code, quantity)

    @staticmethod
    def position_shares(portfolio, code):
        position = portfolio.positions.get(code)
        return position.total_amount if position else 0

    def get_stock_name(self, code):
        info = get_security_info(code)
        return info.display_name if info else code


def record_execution_metrics(context, previous_value):
    """单边换手=(当日买入+卖出成交额)/(2×前次收盘净值)，不含费用。"""
    turnover = float('nan')
    exposure = float('nan')
    try:
        previous_value = float(previous_value)
        if not math.isfinite(previous_value) or previous_value <= 0:
            raise ValueError('前次收盘净值无效')
        traded = 0.0
        for trade in get_trades().values():
            price = float(trade.price)
            amount = abs(float(trade.amount))
            if not math.isfinite(price) or price <= 0 or not math.isfinite(amount):
                raise ValueError('实际成交价格或数量无效')
            traded += price * amount
        if not math.isfinite(traded):
            raise ValueError('实际成交额无效')
        turnover = traded / (2.0 * previous_value) * 100.0
    except Exception as error:
        log.error('[副图换手缺失] %s' % error)
    try:
        total = float(context.portfolio.total_value)
        if not math.isfinite(total) or total <= 0:
            raise ValueError('账户净值无效')
        invested = 0.0
        for position in context.portfolio.positions.values():
            if position.total_amount <= 0:
                continue
            value = float(position.value)
            if not math.isfinite(value) or value < 0:
                raise ValueError('实际持仓市值无效')
            invested += value
        if not math.isfinite(invested):
            raise ValueError('实际持仓总市值无效')
        exposure = invested / total * 100.0
    except Exception as error:
        log.error('[副图仓位缺失] %s' % error)
    record(**{'单边换手%': turnover, '实际仓位%': exposure})


# ========================= 调度入口 =========================
def trade_handler(context):
    g.strategy.execute_trade(context)

def after_market_close(context):
    total = context.portfolio.total_value
    record_execution_metrics(context, getattr(g, 'stats_last_total_value',
                                              context.portfolio.starting_cash))

    # 各自然年独立累计；跨年后的首个交易日输出上一年，避免年末休市漏报。
    year = context.current_dt.year
    if year not in g.holding_stats:
        if g.holding_stats:
            print_yearly_holding_stats(sorted(g.holding_stats)[-1])
        g.holding_stats[year] = {}

    year_stats = g.holding_stats[year]
    held = [code for code, position in context.portfolio.positions.items()
            if position.total_amount > 0]
    if held:
        g.holding_days[year] = g.holding_days.get(year, 0) + 1
        for code in held:
            year_stats[code] = year_stats.get(code, 0) + 1

    # 首年以初始资金为基准，此后以上一年最后记录的收盘净值为基准，
    # 包含新年首个交易日的收益；空仓日也照常记录账户净值。
    today = context.current_dt.date()
    if year not in g.yearly_performance:
        g.yearly_performance[year] = {
            'start_value': getattr(g, 'stats_last_total_value', None),
            'start_date': today,
        }
    g.yearly_performance[year]['end_value'] = float(total)
    g.yearly_performance[year]['end_date'] = today
    g.stats_last_total_value = float(total)


def print_yearly_holding_stats(year):
    """每只标的按实持天数统计；以非空仓日为分母，比例之和可大于 100%。"""
    year_stats = g.holding_stats[year]
    total_days = g.holding_days.get(year, 0)
    log.info("=" * 60)
    performance = getattr(g, 'yearly_performance', {}).get(year)
    if performance and performance['start_value'] is not None and performance['start_value'] > 0:
        start_value = performance['start_value']
        end_value = performance['end_value']
        yearly_return = (end_value / start_value - 1) * 100
        profit = end_value - start_value
        log.info(f"{year}年账户收益（{performance['start_date']} 至 {performance['end_date']}）")
        log.info(f"  年度收益率: {yearly_return:+.2f}% | 收益额: {profit:+,.2f}元")
        log.info(f"  期初资产: {start_value:,.2f}元 | 期末资产: {end_value:,.2f}元")
    else:
        log.info(f"{year}年账户收益: 暂无完整净值记录，需重新回测")
    log.info(f"{year}年持仓统计（持仓总天数: {total_days}天）")
    if total_days > 0:
        sorted_holdings = sorted(year_stats.items(), key=lambda x: x[1], reverse=True)
        for code, days in sorted_holdings:
            pct = days / total_days * 100
            name = g.strategy.get_stock_name(code)
            log.info(f"  {name}({code}): {days}天 ({pct:.1f}%)")
    else:
        log.info("  本年度无持仓")
    log.info("=" * 60)

def on_strategy_end(context):
    """回测结束时逐年打印统计，首尾不足整年的按实际回测区间统计。"""
    if not hasattr(g, 'holding_stats') or not g.holding_stats:
        return
    log.info("")
    log.info(f" 最终年度收益及持仓统计报告（POOL_MODE={g.strategy.pool_mode}, USE_R2_PENALTY={g.strategy.use_r2_penalty}） ")
    for year in sorted(g.holding_stats):
        print_yearly_holding_stats(year)
