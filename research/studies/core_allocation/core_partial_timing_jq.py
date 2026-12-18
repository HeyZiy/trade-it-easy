# -*- coding: utf-8 -*-
"""长期配置 + 各标的按比例部分择时（A/B 对照脚本，与 core_allocation_jq 同引擎同成本）。

- 直接复用 core_allocation_jq 的 15 行 ROWS、14:50 检查时点、万 0.5 佣金与 5bp 滑点。
- 每只标的拆成两份：底仓 (1 - TIMING_SHARE) 维持 3/25 再平衡纪律；择时仓 TIMING_SHARE 随趋势开关。
  当 TIMING_SHARE = 0.0 时，行为与 core_allocation_jq (ARM='band') 完全一致。
- 注意：10% 择时下，1.5% 小权重的择时部分仅占总资金 0.15%，建议聚宽回测初始资金设 >= 50 万以减少 100 股整手截断。
"""
from jqdata import *
import builtins as _b
import datetime as _dt
import math

import numpy as np


STRATEGY_VERSION = 'core_partial_timing_v1'
TIMING_SHARE = 0.10              # 每只标的划出多少比例做择时（0.0=纯3/25基线 / 0.10=10% / 0.25 / 1.0）
SIGNAL_MODE = 'DONCHIAN_20_10'   # 'DONCHIAN_20_10'(唐奇安20/10) / 'MA_SCALE'(20/60/120三档均线)
APPLY_TO_BONDS = False           # False=三只债券保持静态配置，不对低波债做趋势折腾

BENCHMARK = '000300.XSHG'
CHECK_TIME = '14:50'
COMMISSION_RATE = 0.00005
MIN_COMMISSION = 0.2
SLIPPAGE = 0.0005
BAND_ABSOLUTE = 0.03
BAND_RELATIVE = 0.25
MIN_TRADE_AMOUNT = 400.0
LOT = 100
WRITE_CSV = False

DONCHIAN_ENTRY = 20
DONCHIAN_EXIT = 10
MA_WINDOWS = (20, 60, 120)

ROWS = [
    {'name': '标普500', 'code': '513500.XSHG', 'live': '159655', 'weight': 0.160, 'bond': False},
    {'name': '纳斯达克', 'code': '513100.XSHG', 'live': '159632', 'weight': 0.040, 'bond': False},
    {'name': '非美·欧洲', 'code': '513030.XSHG', 'live': '006282', 'weight': 0.015, 'bond': False},
    {'name': '非美·日本', 'code': '513800.XSHG', 'live': '513800/007280', 'weight': 0.015, 'bond': False},
    {'name': 'A500', 'code': '510300.XSHG', 'live': '563360', 'weight': 0.085, 'bond': False},
    {'name': '红利', 'code': '515180.XSHG', 'live': '515180', 'weight': 0.070, 'bond': False},
    {'name': '恒生科技', 'code': '513180.XSHG', 'live': '513260', 'weight': 0.050, 'bond': False},
    {'name': '消费', 'code': '159928.XSHE', 'live': '159928', 'weight': 0.040, 'bond': False},
    {'name': '中证1000增强', 'code': '512100.XSHG', 'live': '159680', 'weight': 0.015, 'bond': False},
    {'name': '创业板', 'code': '159915.XSHE', 'live': '159957', 'weight': 0.015, 'bond': False},
    {'name': '黄金', 'code': '518880.XSHG', 'live': '518850', 'weight': 0.050, 'bond': False},
    {'name': '港股创新药', 'code': '513060.XSHG', 'live': '513120', 'weight': 0.030, 'bond': False},
    {'name': '7-10年政金债', 'code': '511260.XSHG', 'live': '017837', 'weight': 0.080, 'bond': True},
    {'name': '1-3年国开债', 'code': '511360.XSHG', 'live': '007169', 'weight': 0.150, 'bond': True},
    {'name': '信用债', 'code': '511030.XSHG', 'live': '000191', 'weight': 0.030, 'bond': True},
]

if not 0.0 <= TIMING_SHARE <= 1.0:
    raise ValueError('TIMING_SHARE 须在 [0, 1]：%.4f' % TIMING_SHARE)
if SIGNAL_MODE not in ('DONCHIAN_20_10', 'MA_SCALE'):
    raise ValueError('未知 SIGNAL_MODE：%s' % SIGNAL_MODE)

BASE_CASH_WEIGHT = 1.0 - _b.sum(row['weight'] for row in ROWS)


def config_line(context):
    return ('TIMING_SHARE=%.0f%% SIGNAL=%s 含债=%s 阈值=%.0fpp/%.0f%% 最小交易额=%.0f '
            '佣金=%.5f 滑点=%.4f 初始资金=%.0f' % (
                TIMING_SHARE * 100, SIGNAL_MODE, APPLY_TO_BONDS,
                BAND_ABSOLUTE * 100, BAND_RELATIVE * 100, MIN_TRADE_AMOUNT,
                COMMISSION_RATE, SLIPPAGE, float(context.portfolio.starting_cash)))


def initialize(context):
    set_option('use_real_price', True)
    set_option('avoid_future_data', True)
    set_benchmark(BENCHMARK)
    set_slippage(PriceRelatedSlippage(SLIPPAGE))
    set_order_cost(OrderCost(open_tax=0, close_tax=0, open_commission=COMMISSION_RATE,
                             close_commission=COMMISSION_RATE, min_commission=MIN_COMMISSION),
                   type='fund')
    log.set_level('order', 'error')
    g.started = False
    g.start_day = None
    g.common_start = None
    g.blocked = None
    g.pending_build = {}
    g.last_scales = {}
    g.timing_switches = 0
    g.equity = []
    g.fills = []
    g.traded_value = 0.0
    g.last_total_value = float(context.portfolio.starting_cash)
    run_daily(run_allocation, time=CHECK_TIME)
    log.info('【核心部分择时】%s %s' % (STRATEGY_VERSION, config_line(context)))


def tradable(cd, code):
    try:
        data = cd[code]
        price = float(data.last_price)
    except Exception:
        return False
    return (not data.paused) and np.isfinite(price) and price > 0


# ========================= 信号计算 =========================
def donchian_scale(highs, lows, last_price, prev_scale,
                   entry_window=DONCHIAN_ENTRY, exit_window=DONCHIAN_EXIT):
    h = np.asarray(highs, dtype=float)
    l = np.asarray(lows, dtype=float)
    if len(h) < entry_window or len(l) < exit_window:
        return prev_scale if prev_scale is not None else 1.0
    if not (math.isfinite(last_price) and last_price > 0):
        return prev_scale if prev_scale is not None else 1.0
    upper_slice = h[-entry_window:]
    lower_slice = l[-exit_window:]
    if not (np.isfinite(upper_slice).all() and np.isfinite(lower_slice).all()):
        return prev_scale if prev_scale is not None else 1.0
    is_on = (prev_scale is not None and prev_scale > 0.5)
    if not is_on:
        return 1.0 if last_price > float(np.max(upper_slice)) else 0.0
    return 0.0 if last_price < float(np.min(lower_slice)) else 1.0


def ma_trend_scale(closes, last_price, windows=MA_WINDOWS):
    c = np.asarray(closes, dtype=float)
    need = _b.max(windows) - 1
    if len(c) < need or not (math.isfinite(last_price) and last_price > 0):
        return 1.0
    prices = np.append(c[-need:], float(last_price))
    if not np.isfinite(prices).all() or np.any(prices <= 0):
        return 1.0
    hits = 0
    for window in windows:
        if last_price > float(np.mean(prices[-window:])):
            hits += 1
    return hits / float(len(windows))


def row_signal_scale(code, last_price, prev_scale, is_bond):
    if TIMING_SHARE <= 0.0 or (is_bond and not APPLY_TO_BONDS):
        return 1.0
    need = DONCHIAN_ENTRY if SIGNAL_MODE == 'DONCHIAN_20_10' else (_b.max(MA_WINDOWS) - 1)
    try:
        history = attribute_history(code, need, '1d', ['high', 'low', 'close'],
                                    skip_paused=True, fq='pre')
    except Exception:
        return prev_scale if prev_scale is not None else 1.0
    if history is None or len(history) < need:
        return prev_scale if prev_scale is not None else 1.0
    if SIGNAL_MODE == 'DONCHIAN_20_10':
        return donchian_scale(history['high'].values[-need:],
                              history['low'].values[-need:],
                              last_price, prev_scale)
    return ma_trend_scale(history['close'].values[-need:], last_price)


def effective_row_weight(base_weight, scale, is_bond):
    if TIMING_SHARE <= 0.0 or (is_bond and not APPLY_TO_BONDS):
        return base_weight
    return base_weight * ((1.0 - TIMING_SHARE) + TIMING_SHARE * scale)


# ========================= 下单与再平衡 =========================
def submit(context, code, qty, reason):
    result = order(code, qty)
    if result is None:
        log.info('委托失败 %s %d份 [%s]' % (code, qty, reason))
        return 0
    filled = int(result.filled)
    if filled <= 0:
        return 0
    price = float(result.price)
    g.traded_value += filled * price
    g.fills.append((context.current_dt.strftime('%Y-%m-%d'), code, 'buy' if qty > 0 else 'sell',
                    filled, price, reason))
    return filled


def try_start(context):
    if g.common_start is None:
        starts = {}
        for row in ROWS:
            try:
                starts[row['code']] = get_security_info(row['code']).start_date
            except Exception as exc:
                raise ValueError('上市日查询失败 %s：%s' % (row['code'], exc))
        g.common_start = _b.max(starts.values())
    if context.current_dt.date() < g.common_start:
        return False
    cd = get_current_data()
    blocked = [row['code'] for row in ROWS if not tradable(cd, row['code'])]
    if blocked:
        if blocked != g.blocked:
            g.blocked = blocked
        return False

    total = float(context.portfolio.total_value)
    for row in ROWS:
        code = row['code']
        price = float(cd[code].last_price)
        scale = row_signal_scale(code, price, None, row['bond'])
        g.last_scales[code] = scale
        target_w = effective_row_weight(row['weight'], scale, row['bond'])
        qty = int((total * target_w / price + 1e-6) // LOT) * LOT
        if qty < LOT:
            continue
        if submit(context, code, qty, '建仓(档位%.2f)' % scale) <= 0:
            g.pending_build[code] = target_w
    g.started = True
    g.start_day = context.current_dt.strftime('%Y-%m-%d')
    log.info('【建仓】%s | 初始现金目标按信号动态确定' % g.start_day)
    return True


def complete_build(context):
    if not g.pending_build:
        return
    cd = get_current_data()
    total = float(context.portfolio.total_value)
    positions = context.portfolio.positions
    for code, weight in list(g.pending_build.items()):
        position = positions[code] if code in positions else None
        current = float(position.value) if position is not None and position.total_amount > 0 else 0.0
        gap = total * weight - current
        if gap < MIN_TRADE_AMOUNT:
            g.pending_build.pop(code, None)
            continue
        if not tradable(cd, code):
            continue
        price = float(cd[code].last_price)
        qty = int((gap / price) // LOT) * LOT
        if qty < LOT:
            g.pending_build.pop(code, None)
            continue
        if qty * price > float(context.portfolio.available_cash):
            continue
        if submit(context, code, qty, '补齐建仓') > 0:
            g.pending_build.pop(code, None)


def rebalance(context):
    cd = get_current_data()
    total = float(context.portfolio.total_value)
    if total <= 0:
        return
    positions = context.portfolio.positions

    # 先对全部行更新当日目标权重，再统一比较现金偏离与个股偏离
    row_states = []
    target_sum = 0.0
    for row in ROWS:
        code = row['code']
        prev_scale = g.last_scales.get(code)
        if tradable(cd, code):
            price = float(cd[code].last_price)
            scale = row_signal_scale(code, price, prev_scale, row['bond'])
        else:
            price = None
            scale = prev_scale if prev_scale is not None else 1.0
        target_w = effective_row_weight(row['weight'], scale, row['bond'])
        target_sum += target_w
        row_states.append((row, price, prev_scale, scale, target_w))

    target_cash = _b.max(0.0, 1.0 - target_sum)
    cash_weight = float(context.portfolio.available_cash) / total
    full = target_cash > 0 and (_b.abs(cash_weight - target_cash) >= BAND_RELATIVE * target_cash)

    plans = []
    for row, price, prev_scale, scale, target_w in row_states:
        code = row['code']
        if code in g.pending_build or price is None:
            continue
        signal_changed = (prev_scale is not None and _b.abs(scale - prev_scale) > 1e-9)
        if signal_changed:
            g.timing_switches += 1
        g.last_scales[code] = scale

        position = positions[code] if code in positions else None
        held = int(position.total_amount) if position is not None else 0
        current = float(position.value) if held > 0 else 0.0
        gap = current - total * target_w
        absolute = _b.abs(gap) / total
        relative = absolute / target_w if target_w > 0 else (1.0 if current >= MIN_TRADE_AMOUNT else 0.0)
        if not full and not signal_changed and not (absolute >= BAND_ABSOLUTE or relative >= BAND_RELATIVE):
            continue
        if _b.abs(gap) < MIN_TRADE_AMOUNT:
            continue
        if gap > 0:
            qty = -int((_b.min(gap / price, float(held)) + 1e-6) // LOT) * LOT
            reason = '择时减仓' if signal_changed else ('卖出 高于目标%.1fpp' % (absolute * 100))
        else:
            qty = int((_b.abs(gap) / price + 1e-6) // LOT) * LOT
            reason = '择时加仓' if signal_changed else ('买入 低于目标%.1fpp' % (absolute * 100))
        if _b.abs(qty) >= LOT:
            plans.append((code, qty, reason))

    for code, qty, reason in [plan for plan in plans if plan[1] < 0]:
        submit(context, code, qty, reason)
    for code, qty, reason in [plan for plan in plans if plan[1] > 0]:
        price = float(cd[code].last_price)
        if qty * price > float(context.portfolio.available_cash):
            continue
        submit(context, code, qty, reason)


def run_allocation(context):
    if not g.started and not try_start(context):
        return
    complete_build(context)
    rebalance(context)


def after_trading_end(context):
    if not g.started:
        return
    total = float(context.portfolio.total_value)
    cash = float(context.portfolio.available_cash)
    g.equity.append((context.current_dt.strftime('%Y-%m-%d'), total, cash))
    invested = total - cash
    exposure = invested / total * 100.0 if total > 0 else 0.0
    prev_total = g.last_total_value if g.last_total_value > 0 else total
    traded = 0.0
    for trade in get_trades().values():
        traded += abs(float(trade.price) * float(trade.amount))
    turnover = traded / (2.0 * prev_total) * 100.0 if prev_total > 0 else 0.0
    g.last_total_value = total
    record(**{'单边换手%': turnover, '实际仓位%': exposure})


def _days(first, second):
    fmt = '%Y-%m-%d'
    return (_dt.datetime.strptime(second, fmt) - _dt.datetime.strptime(first, fmt)).days


def on_strategy_end(context):
    if not g.equity:
        log.info('【核心部分择时】未建仓，无结果；建仓日 %s' % g.common_start)
        return
    dates = [row[0] for row in g.equity]
    values = np.array([row[1] for row in g.equity], dtype=float)
    years = _days(dates[0], dates[-1]) / 365.25
    total_return = values[-1] / values[0] - 1.0
    annual = (values[-1] / values[0]) ** (1.0 / years) - 1.0 if years > 0 else float('nan')
    peaks = np.maximum.accumulate(values)
    max_drawdown = float((values / peaks - 1.0).min())
    daily = values[1:] / values[:-1] - 1.0
    volatility = float(np.std(daily, ddof=1) * np.sqrt(252)) if len(daily) > 1 else float('nan')
    underwater, peak_index, peak_value = 0, 0, values[0]
    for index, value in enumerate(values):
        if value >= peak_value:
            peak_value, peak_index = value, index
        else:
            underwater = _b.max(underwater, _days(dates[peak_index], dates[index]))
    turnover = (g.traded_value / 2.0 / float(values.mean()) / years) if years > 0 else float('nan')

    log.info('【核心部分择时】%s %s' % (STRATEGY_VERSION, config_line(context)))
    log.info('【区间】建仓 %s → %s（%.1f 年，%d 个交易日）'
             % (dates[0], dates[-1], years, len(values)))
    log.info('【收益】期末 %.2f | 累计 %+.2f%% | 年化 %+.2f%%'
             % (values[-1], total_return * 100, annual * 100))
    log.info('【风险】最大回撤 %.2f%% | 最长水下 %d 自然日 | 年化波动 %.2f%%'
             % (max_drawdown * 100, underwater, volatility * 100))
    log.info('【交易】成交 %d 笔（信号切换 %d 次） | 单边年换手 %.2f%% | 累计成交额 %.2f'
             % (len(g.fills), g.timing_switches, turnover * 100, g.traded_value))
    year_end = {}
    for day, value in zip(dates, values):
        year_end[day[:4]] = value
    yearly, previous = [], values[0]
    for year in sorted(year_end):
        yearly.append('%s %+.2f%%' % (year, (year_end[year] / previous - 1.0) * 100))
        previous = year_end[year]
    log.info('【分年】%s' % ' | '.join(yearly))
    if WRITE_CSV:
        write_file('core_partial_timing_equity.csv',
                   '\n'.join(['date,total_value,cash'] + ['%s,%.2f,%.2f' % row for row in g.equity]))
