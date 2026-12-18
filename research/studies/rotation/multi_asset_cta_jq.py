"""聚宽多资产 CTA 简化版：目标波动率风险预算 + 各自趋势门控（无排名赛马）。"""

from jqdata import *
import builtins
import math
import numpy as np


# ========================= 核心参数 =========================
POOL_MODE = 'OLD_5'            # 'OLD_5'(2014前老基零后视) / 'CORE_6'(含纳指+恒科+十年国债)
SIGNAL_MODE = 'MA_SCALE'       # 'MA_SCALE'(20/60/120均线三档) / 'DONCHIAN'(唐奇安20/10通道)
VOL_LOOKBACK = 60              # 年化波动率估算窗口（交易日）
ASSET_TARGET_VOL = 0.035       # 单资产目标波动率预算（无杠杆时约对应组合10%~12%目标波动）
MAX_ASSET_WEIGHT = 0.35        # 单资产权重上限（防止低波债券吸干资金）
REBALANCE_BAND = 0.03          # 权重偏离缓冲带：趋势档位不变且偏离 < 3pp 不调仓
TRADE_TIME = '14:40'

MA_WINDOWS = (20, 60, 120)
DONCHIAN_ENTRY = 20
DONCHIAN_EXIT = 10

COMMISSION = 0.0002
MIN_COMMISSION = 5.0
ROUND_LOT = 100

POOLS = {
    'OLD_5': [
        '510300.XSHG',  # 沪深300（2012-05上市）
        '159915.XSHE',  # 创业板（2011-12上市）
        '513500.XSHG',  # 标普500（2014-01上市）
        '518880.XSHG',  # 黄金（2013-07上市）
        '511010.XSHG',  # 5年国债（2013-03上市）
    ],
    'CORE_6': [
        '510300.XSHG',  # 沪深300
        '159915.XSHE',  # 创业板
        '513100.XSHG',  # 纳指100
        '513180.XSHG',  # 恒生科技（2021-05上市）
        '518880.XSHG',  # 黄金
        '511260.XSHG',  # 十年国债（2017-08上市）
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
    g.strategy = MultiAssetCtaStrategy()
    reset_statistics(context.portfolio.starting_cash)
    schedule_tasks()


def after_code_changed(context):
    unschedule_all()
    log.set_level('order', 'error')
    log.set_level('system', 'error')
    log.set_level('strategy', 'info')
    g.strategy = MultiAssetCtaStrategy()
    reset_statistics(context.portfolio.total_value)
    schedule_tasks()


def schedule_tasks():
    run_daily(trade_handler, time=TRADE_TIME, reference_security='000300.XSHG')
    run_daily(after_market_close, time='after_close')


def reset_statistics(total_value):
    g.holding_stats = {}
    g.holding_days = {}
    g.yearly_performance = {}
    g.stats_last_total_value = float(total_value)


# ========================= 纯计算核（便于离线单测） =========================
def annualized_volatility(prices, lookback=VOL_LOOKBACK):
    """用最近 lookback+1 个价格计算年化对数收益波动率。"""
    arr = np.asarray(prices, dtype=float)
    if len(arr) < lookback + 1:
        return math.nan
    window = arr[-(lookback + 1):]
    if not np.isfinite(window).all() or np.any(window <= 0):
        return math.nan
    log_ret = np.diff(np.log(window))
    if len(log_ret) < 2:
        return math.nan
    vol = float(np.std(log_ret, ddof=1) * math.sqrt(252.0))
    if not math.isfinite(vol) or vol <= 0:
        return math.nan
    return builtins.max(vol, 0.01)


def ma_trend_scale(prices, windows=MA_WINDOWS):
    """多周期均线投票：现价站上几条均线就给几成仓位（0 / 1/3 / 2/3 / 1）。"""
    arr = np.asarray(prices, dtype=float)
    need = builtins.max(windows)
    if len(arr) < need or not np.isfinite(arr[-need:]).all() or np.any(arr[-need:] <= 0):
        return 0.0
    last_price = float(arr[-1])
    hits = 0
    for window in windows:
        ma = float(np.mean(arr[-window:]))
        if last_price > ma:
            hits += 1
    return hits / float(len(windows))


def donchian_trend_scale(prices, is_held, entry_window=DONCHIAN_ENTRY, exit_window=DONCHIAN_EXIT):
    """唐奇安收盘通道：突破前 N 日高点买入，跌破前 M 日低点清仓。"""
    arr = np.asarray(prices, dtype=float)
    need = builtins.max(entry_window, exit_window) + 1
    if len(arr) < need or not np.isfinite(arr[-need:]).all() or np.any(arr[-need:] <= 0):
        return 0.0
    last_price = float(arr[-1])
    prev = arr[:-1]
    if not is_held:
        upper = float(np.max(prev[-entry_window:]))
        return 1.0 if last_price > upper else 0.0
    lower = float(np.min(prev[-exit_window:]))
    return 0.0 if last_price < lower else 1.0


def compute_target_weights(metrics,
                           asset_target_vol=ASSET_TARGET_VOL,
                           max_asset_weight=MAX_ASSET_WEIGHT):
    """按波动率倒数与趋势强度计算目标权重；总和 > 1 时等比缩放，否则余下留现金。"""
    raw = {}
    for code, item in metrics.items():
        vol = item.get('vol', math.nan)
        scale = float(item.get('scale', 0.0))
        if not math.isfinite(vol) or vol <= 0 or scale <= 0:
            raw[code] = 0.0
            continue
        base_weight = builtins.min(max_asset_weight, asset_target_vol / vol)
        raw[code] = base_weight * scale

    total_raw = builtins.sum(raw.values())
    if total_raw > 1.0:
        return {code: weight / total_raw for code, weight in raw.items()}
    return raw


def affordable_shares(cash, price):
    if (not (math.isfinite(cash) and math.isfinite(price))
            or cash <= MIN_COMMISSION or price <= 0):
        return 0
    amount = builtins.min(cash - MIN_COMMISSION, cash / (1 + COMMISSION))
    return int(amount / price / ROUND_LOT) * ROUND_LOT


def _get_quote(quotes, code):
    try:
        return quotes[code]
    except (KeyError, TypeError):
        return None


def is_tradable_buy(quote):
    if quote is None or getattr(quote, 'paused', False):
        return False
    price = float(getattr(quote, 'last_price', 0.0) or 0.0)
    if not math.isfinite(price) or price <= 0:
        return False
    high_limit = float(getattr(quote, 'high_limit', 0.0) or 0.0)
    if math.isfinite(high_limit) and high_limit > 0 and price >= high_limit - 1e-6:
        return False
    return True


def is_tradable_sell(quote):
    if quote is None or getattr(quote, 'paused', False):
        return False
    price = float(getattr(quote, 'last_price', 0.0) or 0.0)
    if not math.isfinite(price) or price <= 0:
        return False
    low_limit = float(getattr(quote, 'low_limit', 0.0) or 0.0)
    if math.isfinite(low_limit) and low_limit > 0 and price <= low_limit + 1e-6:
        return False
    return True


# ========================= 策略主体 =========================
class MultiAssetCtaStrategy:
    def __init__(self, pool_mode=POOL_MODE, signal_mode=SIGNAL_MODE):
        if pool_mode not in POOLS:
            raise ValueError('未知 POOL_MODE: %s' % pool_mode)
        if signal_mode not in ('MA_SCALE', 'DONCHIAN'):
            raise ValueError('未知 SIGNAL_MODE: %s' % signal_mode)
        self.pool_mode = pool_mode
        self.signal_mode = signal_mode
        self.etf_pool = list(POOLS[pool_mode])
        self.last_scales = {}
        self.history_need = builtins.max(
            VOL_LOOKBACK,
            builtins.max(MA_WINDOWS) - 1,
            builtins.max(DONCHIAN_ENTRY, DONCHIAN_EXIT),
        )

    def fetch_prices(self, code, last_price):
        try:
            history = attribute_history(code, self.history_need, '1d', ['close'],
                                        skip_paused=False, fq='pre')
            if history is None or len(history) < self.history_need:
                return None
            closes = np.asarray(history['close'].values[-self.history_need:], dtype=float)
            prices = np.append(closes, float(last_price))
            if not np.isfinite(prices).all() or np.any(prices <= 0):
                return None
            return prices
        except (KeyError, ValueError, TypeError, OverflowError):
            return None

    def evaluate_pool(self, context, quotes):
        portfolio = context.portfolio
        metrics = {}
        for code in self.etf_pool:
            quote = _get_quote(quotes, code)
            if quote is None or getattr(quote, 'paused', False):
                continue
            last_price = float(getattr(quote, 'last_price', 0.0) or 0.0)
            if not math.isfinite(last_price) or last_price <= 0:
                continue
            prices = self.fetch_prices(code, last_price)
            if prices is None:
                continue
            vol = annualized_volatility(prices)
            if not math.isfinite(vol):
                continue
            held_shares = self.position_shares(portfolio, code)
            if self.signal_mode == 'MA_SCALE':
                scale = ma_trend_scale(prices)
            else:
                scale = donchian_trend_scale(prices, is_held=(held_shares > 0))
            metrics[code] = {'vol': vol, 'scale': scale, 'price': last_price}
        return metrics

    def execute_trade(self, context):
        portfolio = context.portfolio
        total_value = float(portfolio.total_value)
        if not math.isfinite(total_value) or total_value <= 0:
            return
        quotes = get_current_data()
        metrics = self.evaluate_pool(context, quotes)
        target_weights = compute_target_weights(metrics)

        # 持仓但因停牌/缺数据不在本轮 metrics 中的，保持不动；确定清仓的优先卖出。
        desired_shares = {}
        for code in self.etf_pool:
            held_shares = self.position_shares(portfolio, code)
            if code not in target_weights:
                continue
            price = metrics[code]['price']
            new_scale = metrics[code]['scale']
            old_scale = self.last_scales.get(code)
            target_w = target_weights[code]
            current_w = (held_shares * price) / total_value

            if target_w <= 0:
                desired_shares[code] = 0
            elif old_scale is not None and abs(new_scale - old_scale) < 1e-9 and abs(target_w - current_w) < REBALANCE_BAND:
                desired_shares[code] = held_shares
            else:
                desired_shares[code] = affordable_shares(total_value * target_w, price)
            self.last_scales[code] = new_scale

        # 1. 先卖后买，释放现金并降低再平衡资金不足风险
        for code in sorted(desired_shares):
            held_shares = self.position_shares(portfolio, code)
            target_sh = desired_shares[code]
            if target_sh >= held_shares:
                continue
            quote = _get_quote(quotes, code)
            if not is_tradable_sell(quote):
                continue
            if target_sh == 0:
                order_target(code, 0)
            else:
                reduction = (held_shares - target_sh) // ROUND_LOT * ROUND_LOT
                if reduction > 0:
                    order_target(code, held_shares - reduction)

        # 2. 再买增仓部分
        for code in sorted(desired_shares):
            held_shares = self.position_shares(portfolio, code)
            target_sh = desired_shares[code]
            if target_sh <= held_shares:
                continue
            quote = _get_quote(quotes, code)
            if not is_tradable_buy(quote):
                continue
            desired_buy = (target_sh - held_shares) // ROUND_LOT * ROUND_LOT
            affordable = affordable_shares(portfolio.available_cash, metrics[code]['price'])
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


# ========================= 副图指标与年度统计 =========================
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


def trade_handler(context):
    g.strategy.execute_trade(context)


def after_market_close(context):
    total = context.portfolio.total_value
    record_execution_metrics(context, getattr(g, 'stats_last_total_value',
                                              context.portfolio.starting_cash))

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
    log.info(" 最终年度收益及持仓统计报告（各年按实际统计区间计算） ")
    for year in sorted(g.holding_stats):
        print_yearly_holding_stats(year)
