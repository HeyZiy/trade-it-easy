# -*- coding: utf-8 -*-
"""质量动量聚宽回测：同池随机补位对照，每次独立平台回测使用一个固定种子。
回测：日频，2016-01-04 至 2026-09-01，100 万元，中证 800。
"""
from jqdata import *
from jqfactor import get_factor_values
import builtins as _b
import math as _math

import numpy as np
import pandas as pd


RANDOM_SEED = 1
MAX_HOLDINGS = 6
INDUSTRY_CAP = 2
ROE_MIN = 12.0
GROWTH_MIN = 10.0
GROWTH_FIELD = 'inc_net_profit_to_shareholders_year_on_year'
PE_MAX = 30.0
PB_MAX = 5.0
VOLATILITY_MAX = 35.0
VOLATILITY_CLOSES = 61
MOMENTUM_CLOSES = 253
SKIP_RECENT_CLOSES = 21
TREND_CLOSES = 20
COMMISSION = 0.00025
MIN_COMMISSION = 5.0
SLIPPAGE_SPREAD = 0.002
LIMIT_PAD = 0.001
AUDIT_COLUMNS = {
    'decisions': ('date', 'asof', 'code', 'parent_yoy', 'parent_pass',
                  'parent_rank', 'parent_ma20_pass', 'decision', 'reason'),
    'trades': ('date', 'time', 'trade_id', 'order_id', 'code', 'side', 'shares', 'price'),
    'equity': ('date', 'equity', 'cash', 'positions'),
}


def initialize(context):
    set_option('use_real_price', True)
    set_option('avoid_future_data', True)
    set_benchmark('000906.XSHG')
    set_slippage(PriceRelatedSlippage(SLIPPAGE_SPREAD))
    log.set_level('order', 'error')
    g.exit_pending = {}
    g.entry_plan = None
    g.last_signal_day = g.last_execution_day = g.sell_tax = None
    g.audit_decisions = {}
    g.audit_rows = {'trades': [], 'equity': []}
    g.audit_day = None
    g.audit_errors = set()
    _set_costs(context)
    run_daily(on_signal, time='08:00')
    run_daily(on_open, time='09:31')


def _set_costs(context):
    tax = 0.0005 if pd.Timestamp(context.current_dt) >= pd.Timestamp('2023-08-28') else 0.001
    if tax != g.sell_tax:
        set_order_cost(OrderCost(open_tax=0, close_tax=tax, open_commission=COMMISSION,
                                 close_commission=COMMISSION, min_commission=MIN_COMMISSION), type='stock')
        g.sell_tax = tax


def _held(context):
    return {code for code, pos in context.portfolio.positions.items()
            if pos.total_amount + _b.getattr(pos, 'locked_amount', 0) > 0}


def _report_date(value):
    if pd.isna(value):
        return pd.NaT
    text = _b.str(value).strip().lower()
    try:
        if _b.len(text) == 6 and text[:4].isdigit() and text[4] == 'q' and text[5] in '1234':
            return pd.Period(text, freq='Q').end_time.normalize()
        date = pd.Timestamp(value).normalize()
        return date if date.is_quarter_end else pd.NaT
    except (TypeError, ValueError, OverflowError):
        return pd.NaT


def _indexed(frame, fields, source):
    if (not _b.isinstance(frame, pd.DataFrame) or not {'code', *fields} <= set(frame.columns)
            or frame['code'].duplicated().any()):
        raise ValueError('Invalid %s snapshot' % source)
    return frame.set_index('code')


def _financials(asof, codes):
    fields = (GROWTH_FIELD, 'statDate', 'pubDate')
    q = query(indicator.code, _b.getattr(indicator, GROWTH_FIELD), indicator.statDate,
              indicator.pubDate)
    financial = get_fundamentals(q.filter(indicator.code.in_(codes)) if _b.len(codes) <= 4500 else q,
                                 date=asof)
    if _b.isinstance(financial, pd.DataFrame) and financial.empty and _b.len(codes) <= 4500:
        financial = get_fundamentals(q, date=asof)
    financial = _indexed(financial, fields, 'financial').reindex(codes)
    report_period = financial['statDate'].map(_report_date)
    visible = ((report_period <= asof)
               & (pd.to_datetime(financial['pubDate'], errors='coerce') <= asof))
    factors = get_factor_values(securities=codes, factors=['roe_ttm'], end_date=asof.date(), count=1)
    roe = factors['roe_ttm']
    if roe.empty or pd.Timestamp(roe.index[-1]).normalize() != asof:
        raise ValueError('ROE cutoff mismatch')
    valuations = get_fundamentals(query(valuation.code, valuation.pe_ratio, valuation.pb_ratio)
                                  .filter(valuation.code.in_(codes)), date=asof)
    valuations = _indexed(valuations, ('pe_ratio', 'pb_ratio'), 'valuation').reindex(codes)
    values = valuations[['pe_ratio', 'pb_ratio']].apply(pd.to_numeric, errors='coerce')
    values['roe'] = (pd.to_numeric(roe.iloc[-1], errors='coerce').reindex(codes) * 100).where(visible)
    values['growth'] = pd.to_numeric(financial[GROWTH_FIELD], errors='coerce').where(visible)
    values = values.replace([np.inf, -np.inf], np.nan)
    return values


def _quality(asof, universe, requested):
    failed = {code: 'not_in_mainboard_universe' for code in requested - universe}
    codes = _b.sorted(requested & universe)
    if not codes:
        return set(), failed, pd.DataFrame()
    values = _financials(asof, codes)
    quotes = get_current_data()
    flags = {}
    for code in codes:
        try:
            flags[code] = _b.getattr(quotes[code], 'is_st', None)
        except KeyError:
            flags[code] = None
    st = pd.Series(flags)
    violations = pd.DataFrame({
        'roe_low': values.roe.le(ROE_MIN),
        'profit_growth_low': values.growth.le(GROWTH_MIN),
        'pe_nonpos': values.pe_ratio.le(0), 'pe_high': values.pe_ratio.ge(PE_MAX),
        'pb_nonpos': values.pb_ratio.le(0), 'pb_high': values.pb_ratio.ge(PB_MAX),
        'st': st.eq(True),
    })
    passed = set(values.index[~violations.any(axis=1) & st.notna() & values.notna().all(axis=1)])
    for code, row in violations.loc[violations.any(axis=1)].iterrows():
        failed[code] = '|'.join(row.index[row])
    return passed, failed, values


def _paused_flags(ordered):
    """执行日停牌的标的无法成交，不能占用补位名单。"""
    quotes = get_current_data()
    flags = []
    for code in ordered:
        try:
            flags.append(_b.bool(quotes[code].paused))
        except (KeyError, TypeError, AttributeError):
            flags.append(True)
    return np.array(flags, dtype=bool)


def _rank_entries(asof, codes):
    if not codes:
        return [], []
    ordered = _b.sorted(codes)
    closes = history(MOMENTUM_CLOSES, '1d', 'close', security_list=ordered,
                     skip_paused=False, df=True)
    expected = pd.DatetimeIndex(get_trade_days(end_date=asof.date(), count=MOMENTUM_CLOSES)).normalize()
    if (_b.len(expected) != MOMENTUM_CLOSES or not _b.isinstance(closes, pd.DataFrame)
            or not codes <= set(closes.columns)
            or not pd.DatetimeIndex(closes.index).normalize().equals(expected)):
        raise ValueError('Daily close matrix cutoff does not match T-1')
    closes = closes[ordered]
    prices = closes.apply(pd.to_numeric, errors='coerce').astype(_b.float).values
    vol_window = prices[-VOLATILITY_CLOSES:]
    valid_vol = (np.isfinite(vol_window) & (vol_window > 0)).all(axis=0)
    vol_window = vol_window[:, valid_vol]
    returns = vol_window[1:] / vol_window[:-1] - 1.0
    volatility = returns.std(axis=0, ddof=1) * _math.sqrt(250) * 100.0
    eligible = valid_vol.copy()
    eligible[valid_vol] = volatility < VOLATILITY_MAX
    eligible &= ~_paused_flags(ordered)
    columns = closes.columns[eligible]
    momentum = prices[:-SKIP_RECENT_CLOSES, eligible]
    valid = (np.isfinite(momentum) & (momentum > 0)).all(axis=0)
    # 按代码排序后的候选抽签；相同截止日重试会重现相同顺序。
    day = asof.year * 10000 + asof.month * 100 + asof.day
    rng = np.random.RandomState([RANDOM_SEED, day])
    ranked = rng.permutation(columns[valid].tolist())[:MAX_HOLDINGS].tolist()
    if not ranked:
        return ranked, ranked
    recent = prices[-(TREND_CLOSES + 1):, closes.columns.get_indexer(ranked)]
    ma20 = recent[1:].mean(axis=0)
    # 两期均线共享 19 个收盘价，方向取决于移入价和移出价。
    weakening = (recent[-1] < ma20) & (recent[-1] < recent[0])
    return ranked, [code for code, blocked in _b.zip(ranked, weakening) if not blocked]


def _audit_error(source, error):
    if source not in g.audit_errors:
        log.info('[QM] %s 不完整：%s' % (source, error))
    g.audit_errors.add(source)


def _audit_decisions(asof, held, passed, failed, values, top=(), ranked=(), entries=()):
    parent_rank = {code: rank for rank, code in _b.enumerate(top, 1)}
    day = g.last_signal_day.date()
    for code in _b.sorted((held - passed) | set(top)):
        reason = failed.get(code, '')
        if code in held:
            decision = 'sell_plan' if code in g.exit_pending else 'hold'
        elif code not in passed:
            decision = 'out_of_pool'
            reason = reason or 'data_missing'
        elif code in entries:
            decision = 'buy_plan'
        elif code in parent_rank and code not in ranked:
            decision, reason = 'skip', 'ma20'
        else:
            decision, reason = 'skip', 'slots_or_industry' if code in ranked else 'outside_top6'
        growth = values.loc[code] if code in values.index else {}
        g.audit_decisions[day, code] = (day, asof.date(), code,
            growth.get('growth'), code in passed,
            parent_rank.get(code),
            code in ranked if code in parent_rank else None, decision, reason)


def _update_exits(held, passed, failed):
    for code in held & passed:
        if g.exit_pending.pop(code, None) is not None:
            log.info('%s 恢复持仓资格，撤销退出' % code)
    for code in _b.sorted(held & set(failed)):
        if code not in g.exit_pending:
            g.exit_pending[code] = failed[code]
            log.info('%s 确认出池：%s' % (code, failed[code]))


def _review_holdings(asof, universe, held):
    try:
        passed, failed, values = _quality(asof, universe, held)
    except Exception as exc:
        log.info('持仓快照异常：%s' % exc)
        return False
    _update_exits(held, passed, failed)
    _audit_decisions(asof, held, passed, failed, values)
    return True


def _industry_available(code, held, industries):
    industry = industries.get(code)
    return (industry and _b.all(industries.get(other) for other in held)
            and _b.sum(industries[other] == industry for other in held) < INDUSTRY_CAP)


def on_signal(context):
    today = pd.Timestamp(context.current_dt).normalize()
    if g.last_signal_day == today:
        return
    g.last_signal_day, g.entry_plan = today, None
    held = _held(context)
    g.exit_pending = {code: reason for code, reason in g.exit_pending.items() if code in held}
    try:
        days = get_trade_days(end_date=today.date(), count=2)
        if _b.len(days) != 2 or pd.Timestamp(days[-1]).normalize() != today:
            raise ValueError('Missing previous trading day')
        asof = pd.Timestamp(days[0]).normalize()
        securities = get_all_securities(['stock'], date=today)
        if not _b.isinstance(securities, pd.DataFrame) or securities.empty:
            raise ValueError('Missing historical stock universe')
        universe = {code for code in securities.index if code[:2] in ('60', '00')}
    except Exception as exc:
        log.info('资格数据暂停：%s' % exc)
        return

    reviewed = _b.len(held) >= MAX_HOLDINGS and _review_holdings(asof, universe, held)
    if reviewed and _b.len(held - set(g.exit_pending)) >= MAX_HOLDINGS:
        return

    try:
        passed, failed, values = _quality(asof, universe, universe | held)
    except Exception as exc:
        if held and not reviewed:
            _review_holdings(asof, universe, held)
        log.info('全市场快照异常：%s' % exc)
        return
    _update_exits(held, passed, failed)
    kept = held - set(g.exit_pending)
    industries = {}
    try:
        if _b.len(kept) >= MAX_HOLDINGS:
            if not reviewed:
                _audit_decisions(asof, held, passed, failed, values)
            return
        top, ranked = _rank_entries(asof, passed)
        if ranked:
            codes = set(ranked) | held
            data = get_industry(_b.sorted(codes), date=asof)
            industries = {code: ((data.get(code) or {}).get('sw_l1') or {}).get('industry_code')
                          for code in codes}
    except Exception as exc:
        log.info('补仓数据暂停：%s' % exc)
        if not reviewed:
            _audit_decisions(asof, held, passed, failed, values)
        return

    entries = []
    selected = set(kept)
    for code in ranked:
        if _b.len(selected) >= MAX_HOLDINGS:
            break
        if code not in held and _industry_available(code, selected, industries):
            entries.append(code)
            selected.add(code)
    if ranked:
        g.entry_plan = (today, entries, industries)
    _audit_decisions(asof, held, passed, failed, values, top, ranked, entries)


def _tradable_price(quotes, code, buying):
    try:
        quote = quotes[code]
        price, low, high = _b.float(quote.last_price), _b.float(quote.low_limit), _b.float(quote.high_limit)
        if pd.isna(quote.paused) or quote.paused or pd.isna(quote.is_st) or (buying and quote.is_st):
            return None
        if not (_b.all(_math.isfinite(value) for value in (price, low, high)) and high > low > 0 and price > 0):
            return None
        if (buying and price >= high - LIMIT_PAD) or (not buying and price <= low + LIMIT_PAD):
            return None
        return price
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def _order_target(code, quantity):
    try:
        return order_target(code, quantity)
    except Exception as exc:
        log.info('%s 委托失败：%s' % (code, exc))
        return None


def on_open(context):
    today = pd.Timestamp(context.current_dt).normalize()
    if g.last_execution_day == today:
        return
    g.last_execution_day = today
    _set_costs(context)
    plan, g.entry_plan = g.entry_plan, None
    if plan is not None and plan[0] != today:
        plan = None
    if plan is None and not g.exit_pending:
        return
    try:
        quotes = get_current_data()
    except Exception as exc:
        log.info('执行行情暂停：%s' % exc)
        return
    portfolio = context.portfolio
    budget = portfolio.total_value / MAX_HOLDINGS
    open_orders = get_open_orders()
    open_codes = {order.security for order in open_orders.values()}
    for code in _b.sorted((_held(context) & set(g.exit_pending)) - open_codes):
        pos = portfolio.positions[code]
        if pos.closeable_amount > 0 and _tradable_price(quotes, code, buying=False) is not None:
            _order_target(code, _b.max(0, pos.total_amount - pos.closeable_amount))
    g.exit_pending = {code: reason for code, reason in g.exit_pending.items() if code in _held(context)}
    if plan is None:
        return

    _, entries, industries = plan
    for code in entries:
        open_orders = get_open_orders().values()
        reserved = _held(context) | {order.security for order in open_orders if order.is_buy}
        if _b.len(reserved) >= MAX_HOLDINGS:
            break
        if code in reserved or code in open_codes or not _industry_available(code, reserved, industries):
            continue
        price = _tradable_price(quotes, code, buying=True)
        if price is None:
            continue
        cash = portfolio.available_cash
        estimated = price * (1 + SLIPPAGE_SPREAD / 2)
        affordable = _b.min(cash / (estimated * (1 + COMMISSION)), (cash - MIN_COMMISSION) / estimated)
        shares = _b.int(_b.min(budget / price, affordable) // 100) * 100
        if shares >= 100:
            _order_target(code, shares)


def after_trading_end(context):
    day = context.current_dt.date()
    if day == g.audit_day:
        return
    g.audit_day = day
    portfolio = context.portfolio
    g.audit_rows['equity'].append((day, portfolio.total_value, portfolio.available_cash,
                                  _b.len(_held(context))))
    try:
        orders = get_orders()
        for trade_id, trade in get_trades().items():
            order = orders.get(trade.order_id)
            if order is None:
                _audit_error('成交方向', '未找到委托 %s' % trade.order_id)
            g.audit_rows['trades'].append((day, trade.time, trade_id, trade.order_id,
                order.security if order is not None else _b.getattr(trade, 'security', ''),
                ('buy' if order.is_buy else 'sell') if order is not None else '',
                trade.amount, trade.price))
    except Exception as exc:
        _audit_error('成交记录', exc)


def on_strategy_end(context):
    data = dict(g.audit_rows, decisions=[g.audit_decisions[key] for key in _b.sorted(g.audit_decisions)])
    for kind, columns in AUDIT_COLUMNS.items():
        filename = 'quality_momentum_random_%02d_%s.csv' % (RANDOM_SEED, kind)
        rows = data[kind]
        try:
            write_file(filename, pd.DataFrame(rows, columns=columns).to_csv(index=False))
            log.info('[QM] %s：%d 行' % (filename, _b.len(rows)))
        except Exception as exc:
            _audit_error(filename, exc)
    if g.audit_errors:
        log.info('[QM] 需复核：%s' % '、'.join(_b.sorted(g.audit_errors)))
