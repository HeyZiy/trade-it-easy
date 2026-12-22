# -*- coding: utf-8 -*-
"""长期配置研究版（core）在聚宽对照长期持有、3/25 带和年度再平衡。

- 配比取自服务器上的账户版配置，共 14 行（全球非美一行按欧洲/日本拆成两行），权重合计 84.5%，其余 15.5% 留现金（现金零收益）。
- 每行只取一只场内代表；优先用账户版标的或同指数 ETF，历史不足时用同市场同风格的 ETF 代理。
- 首个建仓日按代表标的上市日自动推后，此前的交易日空仓；指标只统计建仓日之后。
- 成本：ETF 佣金万 0.5、最低 0.2 元、无印花税，滑点 PriceRelatedSlippage(0.0005)。
- band 组沿用账户版再平衡规则，绝对偏离 >=3pp 或相对偏离 >=25%，且缺口 >=400 元才出指令，整手成交。
- ARM 改一行切换：hold 死拿 / band 3-25 带 / annual 每年首个交易日全量再平衡。
"""
from jqdata import *
import builtins as _b
import datetime as _dt

import numpy as np


STRATEGY_VERSION = 'core_allocation_v1'
ARM = 'band'
BENCHMARK = '000300.XSHG'
CHECK_TIME = '14:50'
COMMISSION_RATE = 0.00005
MIN_COMMISSION = 0.2
SLIPPAGE = 0.0005
BAND_ABSOLUTE = 0.03
BAND_RELATIVE = 0.25
MIN_TRADE_AMOUNT = 400.0
LOT = 100
WRITE_CSV = True

ROWS = [
    {'name': '标普500', 'code': '513500.XSHG', 'live': '159655', 'weight': 0.160},
    {'name': '纳斯达克', 'code': '513100.XSHG', 'live': '159632', 'weight': 0.040},
    {'name': '非美·欧洲', 'code': '513030.XSHG', 'live': '006282', 'weight': 0.015},
    {'name': '非美·日本', 'code': '513800.XSHG', 'live': '513800/007280', 'weight': 0.015},
    {'name': 'A500', 'code': '510300.XSHG', 'live': '563360', 'weight': 0.085},
    {'name': '红利', 'code': '515180.XSHG', 'live': '515180', 'weight': 0.070},
    {'name': '恒生科技', 'code': '513180.XSHG', 'live': '513260', 'weight': 0.050},
    {'name': '消费', 'code': '159928.XSHE', 'live': '159928', 'weight': 0.040},
    {'name': '中证1000增强', 'code': '512100.XSHG', 'live': '159680', 'weight': 0.015},
    {'name': '创业板', 'code': '159915.XSHE', 'live': '159957', 'weight': 0.015},
    {'name': '黄金', 'code': '518880.XSHG', 'live': '518850', 'weight': 0.050},
    {'name': '港股创新药', 'code': '513060.XSHG', 'live': '513120', 'weight': 0.030},
    {'name': '7-10年政金债', 'code': '511260.XSHG', 'live': '017837', 'weight': 0.080},
    {'name': '1-3年国开债', 'code': '511360.XSHG', 'live': '007169', 'weight': 0.150},
    {'name': '信用债', 'code': '511030.XSHG', 'live': '000191', 'weight': 0.030},
]
CASH_WEIGHT = 1.0 - _b.sum(row['weight'] for row in ROWS)
if not 0.0 <= CASH_WEIGHT <= 1.0:
    raise ValueError('权重合计超出 0~100%%：%.4f' % (1.0 - CASH_WEIGHT))
if ARM not in ('hold', 'band', 'annual'):
    raise ValueError('未知 ARM：%s' % ARM)


def config_line(context):
    """配置摘要行；初始资金取平台账户实际值，避免与回测设置不一致。"""
    return ('ARM=%s 阈值=%.0fpp/%.0f%% 最小交易额=%.0f 佣金=%.5f 最低佣金=%.2f 滑点=%.4f '
            '初始资金=%.0f 检查时点=%s' % (ARM, BAND_ABSOLUTE * 100, BAND_RELATIVE * 100,
                                       MIN_TRADE_AMOUNT, COMMISSION_RATE, MIN_COMMISSION,
                                       SLIPPAGE, float(context.portfolio.starting_cash), CHECK_TIME))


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
    g.last_annual_year = None
    g.equity = []
    g.fills = []
    g.traded_value = 0.0
    run_daily(run_allocation, time=CHECK_TIME)
    log.info('【长期配置回测】%s %s' % (STRATEGY_VERSION, config_line(context)))
    log.info('【配比】%s | 现金 %.1f%%' % (' | '.join(
        '%s %.1f%%→%s' % (row['name'], row['weight'] * 100, row['code']) for row in ROWS),
        CASH_WEIGHT * 100))


def tradable(cd, code):
    try:
        data = cd[code]
        price = float(data.last_price)
    except Exception:
        return False
    return (not data.paused) and np.isfinite(price) and price > 0


def submit(context, code, qty, reason):
    """提交整手委托并按实际成交记账；返回成交份数。"""
    result = order(code, qty)
    if result is None:
        log.info('委托失败 %s %d份 [%s]' % (code, qty, reason))
        return 0
    filled = int(result.filled)
    if filled <= 0:
        log.info('委托零成交 %s %d份 [%s]' % (code, qty, reason))
        return 0
    price = float(result.price)
    g.traded_value += filled * price
    g.fills.append((context.current_dt.strftime('%Y-%m-%d'), code, 'buy' if qty > 0 else 'sell',
                    filled, price, reason))
    return filled


def try_start(context):
    """按代表标的上市日推后建仓，全部可交易才一次性建到目标权重。"""
    if g.common_start is None:
        starts = {}
        for row in ROWS:
            try:
                starts[row['code']] = get_security_info(row['code']).start_date
            except Exception as exc:
                raise ValueError('上市日查询失败 %s：%s' % (row['code'], exc))
        g.common_start = _b.max(starts.values())
        latest = sorted(starts.items(), key=lambda item: item[1])[-1]
        log.info('【建仓日】最晚上市 %s %s，建仓不早于 %s'
                 % (latest[0], latest[1], g.common_start))
    if context.current_dt.date() < g.common_start:
        return False
    cd = get_current_data()
    blocked = [row['code'] for row in ROWS if not tradable(cd, row['code'])]
    if blocked:
        if blocked != g.blocked:
            g.blocked = blocked
            log.info('建仓推迟，当日不可交易：%s' % blocked)
        return False
    total = float(context.portfolio.total_value)
    for row in ROWS:
        price = float(cd[row['code']].last_price)
        qty = int(total * row['weight'] / price // LOT) * LOT
        if qty < LOT:
            log.info('建仓跳过 %s：目标 %.0f 元不足一手（%d 份约 %.0f 元），资金留作现金'
                     % (row['code'], total * row['weight'], LOT, LOT * price))
            continue
        if submit(context, row['code'], qty, '建仓') <= 0:
            g.pending_build[row['code']] = row['weight']
    g.started = True
    g.start_day = context.current_dt.strftime('%Y-%m-%d')
    g.last_annual_year = context.current_dt.year
    log.info('【建仓】%s 按目标权重买入，现金目标 %.1f%%，未成交待补 %s'
             % (g.start_day, CASH_WEIGHT * 100, sorted(g.pending_build) or '无'))
    return True


def complete_build(context):
    """建仓日未成交的行在随后交易日补齐，避免 hold 臂永久缺腿。"""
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
            log.info('【补齐建仓】%s 缺口低于最小交易额，移出待补' % code)
            continue
        if not tradable(cd, code):
            continue
        price = float(cd[code].last_price)
        qty = int((gap / price) // LOT) * LOT
        if qty < LOT:
            g.pending_build.pop(code, None)
            log.info('【补齐建仓】%s 缺口 %.0f 元不足一手，放弃补齐' % (code, gap))
            continue
        if qty * price > float(context.portfolio.available_cash):
            continue
        if submit(context, code, qty, '补齐建仓') > 0:
            g.pending_build.pop(code, None)
            log.info('【补齐建仓】%s 完成，剩余待补 %s' % (code, sorted(g.pending_build) or '无'))


def rebalance(context, full):
    """band 臂按 3/25 带触发；annual 臂忽略带宽，全量回到目标权重。先卖后买。"""
    cd = get_current_data()
    total = float(context.portfolio.total_value)
    if total <= 0:
        return
    plans = []
    positions = context.portfolio.positions
    for row in ROWS:
        code = row['code']
        if code in g.pending_build:
            continue
        position = positions[code] if code in positions else None
        held = int(position.total_amount) if position is not None else 0
        current = float(position.value) if held > 0 else 0.0
        gap = current - total * row['weight']
        absolute = _b.abs(gap) / total
        relative = absolute / row['weight'] if row['weight'] > 0 else 0.0
        if not full and not (absolute >= BAND_ABSOLUTE or relative >= BAND_RELATIVE):
            continue
        if _b.abs(gap) < MIN_TRADE_AMOUNT or not tradable(cd, code):
            continue
        price = float(cd[code].last_price)
        if gap > 0:
            qty = -int(_b.min(int(gap / price), held) // LOT) * LOT
            reason = '卖出 高于目标%.1fpp' % (absolute * 100)
        else:
            qty = int((_b.abs(gap) / price) // LOT) * LOT
            reason = '买入 低于目标%.1fpp' % (absolute * 100)
        if _b.abs(qty) >= LOT:
            plans.append((code, qty, reason))
    for code, qty, reason in [plan for plan in plans if plan[1] < 0]:
        submit(context, code, qty, reason)
    for code, qty, reason in [plan for plan in plans if plan[1] > 0]:
        price = float(cd[code].last_price)
        if qty * price > float(context.portfolio.available_cash):
            log.info('现金不足跳过买入 %s %d份' % (code, qty))
            continue
        submit(context, code, qty, reason)


def run_allocation(context):
    if not g.started and not try_start(context):
        return
    complete_build(context)
    if ARM == 'hold':
        return
    if ARM == 'band':
        total = float(context.portfolio.total_value)
        cash_weight = float(context.portfolio.available_cash) / total if total > 0 else 0.0
        # 现金是残差、不能单独交易；现金破带时全量再平衡，让其余行把现金带回目标。
        rebalance(context, full=_b.abs(cash_weight - CASH_WEIGHT) >= BAND_RELATIVE * CASH_WEIGHT)
    elif ARM == 'annual':
        if context.current_dt.year != g.last_annual_year:
            rebalance(context, full=True)
            g.last_annual_year = context.current_dt.year
    else:
        raise ValueError('未知 ARM：%s' % ARM)


def after_trading_end(context):
    if g.started:
        g.equity.append((context.current_dt.strftime('%Y-%m-%d'),
                          float(context.portfolio.total_value),
                          float(context.portfolio.available_cash)))


def _days(first, second):
    fmt = '%Y-%m-%d'
    return (_dt.datetime.strptime(second, fmt) - _dt.datetime.strptime(first, fmt)).days


def on_strategy_end(context):
    if not g.equity:
        log.info('【长期配置回测】未建仓，无结果；建仓日 %s' % g.common_start)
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

    log.info('【长期配置回测】%s %s' % (STRATEGY_VERSION, config_line(context)))
    log.info('【区间】建仓 %s → %s（%.1f 年，%d 个交易日）'
             % (dates[0], dates[-1], years, len(values)))
    log.info('【收益】期末 %.2f | 累计 %+.2f%% | 年化 %+.2f%%'
             % (values[-1], total_return * 100, annual * 100))
    log.info('【风险】最大回撤 %.2f%% | 最长水下 %d 自然日 | 年化波动 %.2f%%'
             % (max_drawdown * 100, underwater, volatility * 100))
    log.info('【交易】成交 %d 笔 | 单边年换手 %.2f%% | 累计成交额 %.2f'
             % (len(g.fills), turnover * 100, g.traded_value))
    log.info('【现金】期末占比 %.2f%%（目标 %.2f%%）'
             % (g.equity[-1][2] / values[-1] * 100, CASH_WEIGHT * 100))
    year_end = {}
    for day, value in zip(dates, values):
        year_end[day[:4]] = value
    yearly, previous = [], values[0]
    for year in sorted(year_end):
        yearly.append('%s %+.2f%%' % (year, (year_end[year] / previous - 1.0) * 100))
        previous = year_end[year]
    log.info('【分年】%s' % ' | '.join(yearly))
    total = float(context.portfolio.total_value)
    positions = context.portfolio.positions
    holdings = []
    for row in ROWS:
        position = positions[row['code']] if row['code'] in positions else None
        weight = float(position.value) / total * 100 if position is not None else 0.0
        holdings.append('%s %.2f%%（目标 %.1f%%）' % (row['name'], weight, row['weight'] * 100))
    log.info('【期末持仓】%s' % ' | '.join(holdings))
    if g.pending_build:
        log.info('【未补齐】建仓未成交且至今未补：%s' % sorted(g.pending_build))
    if WRITE_CSV:
        write_file('core_allocation_%s_equity.csv' % ARM,
                   '\n'.join(['date,total_value,cash'] + ['%s,%.2f,%.2f' % row for row in g.equity]))
        write_file('core_allocation_%s_fills.csv' % ARM,
                   '\n'.join(['date,code,side,shares,price,reason'] +
                             ['%s,%s,%s,%d,%.4f,%s' % row for row in g.fills]))
