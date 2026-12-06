# -*- coding: utf-8 -*-
"""质量动量聚宽回测，用四项排名分决定补仓顺序。

日频，2016-01-04 至 2026-09-01，初始资金 100 万元，基准中证 800。
动量、ROE、单季归母净利润同比和 PB 的排名分按 60:10:10:10 加权。
常态 PE 用于资格检查。PE 分统一为 50，两版的综合分采用同一标尺。
输出前缀为 quality_momentum_four_factor。decisions 记录纯动量和综合排序前六的并集，
trades 记录平台实际成交。
"""
from jqdata import *
from jqfactor import get_factor_values
import builtins as _b
import math as _math

import numpy as np
import pandas as pd


MAX_HOLDINGS = 6
INDUSTRY_CAP = 2
ROE_MIN = 12.0
GROWTH_MIN = 10.0
GROWTH_FIELD = 'inc_net_profit_to_shareholders_year_on_year'
PE_MAX = 30.0
PB_MAX = 5.0
INCOME_BATCH_SIZE = 200
REVENUE_FIELD = 'total_operating_revenue'
PROFIT_FIELD = 'np_parent_company_owners'
VOLATILITY_MAX = 35.0
VOLATILITY_CLOSES = 61
MOMENTUM_CLOSES = 253
SKIP_RECENT_CLOSES = 21
TREND_CLOSES = 20
COMMISSION = 0.00025
MIN_COMMISSION = 5.0
SLIPPAGE_SPREAD = 0.002
LIMIT_PAD = 0.001
RANK_WEIGHTS = {
    'momentum_score': 6,
    'roe_score': 1,
    'growth_score': 1,
    'pe_score': 1,
    'pb_score': 1,
}
AUDIT_COLUMNS = {
    'decisions': ('date', 'asof', 'code', 'parent_yoy', 'parent_pass',
                  'momentum_rank', 'score_rank', 'momentum_pct', 'roe_ttm', 'pb_ratio',
                  'pe_ttm', 'normalized_pe', 'pe_used',
                  'momentum_score', 'roe_score', 'growth_score', 'pe_score', 'pb_score', 'entry_score',
                  'ma20_pass', 'decision', 'reason'),
    'pe_coverage': ('date', 'asof', 'candidates', 'computed', 'fallback', 'unavailable',
                    'added', 'removed'),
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
    g.audit_rows = {'trades': [], 'equity': [], 'pe_coverage': []}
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
    valuations = get_fundamentals(query(valuation.code, valuation.pe_ratio, valuation.pb_ratio,
                                        valuation.market_cap)
                                  .filter(valuation.code.in_(codes)), date=asof)
    valuation_fields = ['pe_ratio', 'pb_ratio', 'market_cap']
    valuations = _indexed(valuations, valuation_fields, 'valuation').reindex(codes)
    values = valuations[valuation_fields].apply(pd.to_numeric, errors='coerce')
    values['roe'] = (pd.to_numeric(roe.iloc[-1], errors='coerce').reindex(codes) * 100).where(visible)
    values['growth'] = pd.to_numeric(financial[GROWTH_FIELD], errors='coerce').where(visible)
    values = values.replace([np.inf, -np.inf], np.nan)
    values['report_period'] = report_period.where(visible)
    return values


def _quality(asof, universe, requested, held):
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
        'pb_nonpos': values.pb_ratio.le(0), 'pb_high': values.pb_ratio.ge(PB_MAX),
        'st': st.eq(True),
    })
    values['entry_without_pe'] = (~violations.any(axis=1) & st.notna()
                                  & values[['roe', 'growth', 'pb_ratio']].notna().all(axis=1))
    pe_needed = values.entry_without_pe | values.index.isin(held)
    computable = pe_needed & values.report_period.notna() & values.market_cap.gt(0)
    values['normalized_pe'] = np.nan
    values['pe_used'] = np.nan
    try:
        values['normalized_pe'] = _normalized_pe(asof, values.loc[computable])
        values['pe_used'] = values.normalized_pe.fillna(values.pe_ratio).where(pe_needed)
    except Exception as exc:
        _audit_error('常态 PE 快照', exc)
    violations['pe_nonpos'] = values.pe_used.le(0)
    violations['pe_high'] = values.pe_used.ge(PE_MAX)
    passed = set(values.index[values.entry_without_pe & values.pe_used.gt(0)
                              & values.pe_used.lt(PE_MAX)])
    for code, row in violations.loc[violations.any(axis=1)].iterrows():
        failed[code] = '|'.join(row.index[row])
    return passed, failed, values


def _annual_report_date(value):
    text = _b.str(value).strip()
    if _b.len(text) == 4 and text.isdigit():
        value = text + '-12-31'
    date = _report_date(value)
    return date if pd.notna(date) and date.month == 12 else pd.NaT


def _income_history(asof, codes, annual):
    numeric_fields = [REVENUE_FIELD, PROFIT_FIELD] if annual else [REVENUE_FIELD]
    columns = ['code', 'statDate', 'pubDate'] + numeric_fields
    fields = [income.statDate, income.pubDate] + [_b.getattr(income, name) for name in numeric_fields]
    blocks = []
    for start in _b.range(0, _b.len(codes), INCOME_BATCH_SIZE):
        batch = codes[start:start + INCOME_BATCH_SIZE]
        frame = get_history_fundamentals(batch, fields, watch_date=asof.date(),
                                         count=3 if annual else 4,
                                         interval='1y' if annual else '1q', stat_by_year=annual)
        if not _b.isinstance(frame, pd.DataFrame):
            raise ValueError('Invalid income history')
        if frame.empty:
            continue
        if not set(columns) <= set(frame.columns) or not frame.code.isin(batch).all():
            raise ValueError('Invalid income history columns or codes')
        blocks.append(frame[columns])
    rows = pd.concat(blocks, ignore_index=True) if blocks else pd.DataFrame(columns=columns)
    rows['statDate'] = pd.to_datetime(rows.statDate.map(_annual_report_date if annual else _report_date))
    rows['pubDate'] = pd.to_datetime(rows.pubDate, errors='coerce').dt.normalize()
    rows = rows.loc[(rows.statDate <= asof) & (rows.pubDate <= asof)
                    & (rows.pubDate >= rows.statDate)].copy()
    latest_release = rows.groupby(['code', 'statDate']).pubDate.transform('max')
    rows = rows.loc[rows.pubDate.eq(latest_release)].drop_duplicates().copy()
    amounts = rows[numeric_fields].apply(pd.to_numeric, errors='coerce').replace([np.inf, -np.inf], np.nan)
    # 同日冲突按缺失处理，保留报告期以免跳过坏数据。
    rows[numeric_fields] = amounts.where(~rows.duplicated(['code', 'statDate'], keep=False), axis=0)
    return rows.drop_duplicates(['code', 'statDate'])


def _normalized_pe(asof, candidates):
    if candidates.empty:
        return pd.Series(dtype=_b.float)
    codes = _b.sorted(candidates.index)
    quarters = _income_history(asof, codes, annual=False)
    quarters['sequence'] = quarters.statDate.dt.year * 4 + quarters.statDate.dt.month // 3
    quarterly = quarters.groupby('code')
    consecutive = (quarterly.sequence.max() - quarterly.sequence.min()).eq(3)
    ttm_revenue = quarterly[REVENUE_FIELD].sum().reindex(codes)
    ttm_revenue = ttm_revenue.where(consecutive & quarterly[REVENUE_FIELD].count().eq(4)
                                    & quarterly.statDate.max().reindex(codes).eq(candidates.report_period)
                                    & ttm_revenue.gt(0))

    years = _income_history(asof, codes, annual=True)
    years['year'] = years.statDate.dt.year
    years['margin'] = years[PROFIT_FIELD] / years[REVENUE_FIELD].where(years[REVENUE_FIELD].gt(0))
    annual = years.groupby('code')
    consecutive = (annual.year.max() - annual.year.min()).eq(2)
    margin = annual.margin.median().where(consecutive & annual.margin.count().eq(3))
    normal_profit = ttm_revenue * margin
    value_yuan = candidates.market_cap.where(candidates.market_cap.gt(0)) * 1e8
    pe = value_yuan / normal_profit
    # 零利润已知，落在门槛以外；NaN 才表示需沿用 TTM PE。
    return pe.reindex(candidates.index)


def _audit_pe_coverage(asof, held, passed, values):
    if values.empty:
        return
    candidates = values.loc[values.entry_without_pe & ~values.index.isin(held)]
    baseline = set(candidates.index[candidates.pe_ratio.gt(0) & candidates.pe_ratio.lt(PE_MAX)])
    eligible = passed & set(candidates.index)
    computed = _b.int(candidates.normalized_pe.notna().sum())
    unavailable = _b.int(candidates.pe_used.isna().sum())
    fallback = _b.len(candidates) - computed - unavailable
    g.audit_rows['pe_coverage'].append((g.last_signal_day.date(), asof.date(), _b.len(candidates),
        computed, fallback, unavailable, _b.len(eligible - baseline),
        _b.len(baseline - eligible)))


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


def _rank_entries(asof, codes, values):
    if not codes:
        return [], {}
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
    valid_codes = columns[valid]
    if valid_codes.empty:
        return [], {}

    momentum_pct = pd.Series((momentum[-1, valid] / momentum[0, valid] - 1) * 100,
                             index=valid_codes)
    financials = values.loc[valid_codes]
    factor_ranks = pd.DataFrame({
        'momentum_score': momentum_pct,
        'roe_score': financials.roe,
        'growth_score': financials.growth,
        'pb_score': -financials.pb_ratio,
    }).rank(method='average')
    count = _b.len(valid_codes)
    # 平均名次折为 50 分，给所有候选的综合分加相同的 5 分。
    factor_ranks['pe_score'] = (count + 1.0) / 2.0
    # 先合成名次再换成百分位，避免浮点舍入拆开理论同分。
    weighted_ranks = factor_ranks.mul(pd.Series(RANK_WEIGHTS), axis=1).sum(axis=1, skipna=False)
    factor_ranks['entry_score'] = weighted_ranks / _b.sum(RANK_WEIGHTS.values())
    if count == 1:
        scores = pd.DataFrame(50.0, index=factor_ranks.index, columns=factor_ranks.columns)
    else:
        scores = (factor_ranks - 1.0) / (count - 1) * 100.0

    momentum_order = _b.sorted(valid_codes, key=lambda code: (-momentum_pct.at[code], code))
    # 稳定排序让综合分相同的股票沿用纯动量顺序。
    score_order = _b.sorted(momentum_order, key=lambda code: -scores.at[code, 'entry_score'])
    momentum_ranks = {code: rank for rank, code in _b.enumerate(momentum_order, 1)}
    score_ranks = {code: rank for rank, code in _b.enumerate(score_order, 1)}
    score_top = score_order[:MAX_HOLDINGS]
    candidates = _b.sorted(set(score_top) | set(momentum_order[:MAX_HOLDINGS]))
    recent = prices[-(TREND_CLOSES + 1):, closes.columns.get_indexer(candidates)]
    ma20 = recent[1:].mean(axis=0)
    # 两期均线共享 19 个收盘价，方向取决于移入价和移出价。
    weakening = (recent[-1] < ma20) & (recent[-1] < recent[0])
    ranks = scores.loc[candidates].to_dict(orient='index')
    for code, blocked in _b.zip(candidates, weakening):
        ranks[code].update(momentum_rank=momentum_ranks[code], score_rank=score_ranks[code],
                           momentum_pct=momentum_pct.at[code], ma20_pass=not blocked)
    return [code for code in score_top if ranks[code]['ma20_pass']], ranks


def _audit_error(source, error):
    if source not in g.audit_errors:
        log.info('[QM] %s 不完整：%s' % (source, error))
    g.audit_errors.add(source)


def _audit_decisions(asof, held, passed, failed, values, ranks=None, entries=()):
    ranks = ranks or {}
    day = g.last_signal_day.date()
    for code in _b.sorted((held - passed) | set(ranks)):
        ranking = ranks.get(code, {})
        reason = failed.get(code, '')
        if code in held:
            decision = 'sell_plan' if code in g.exit_pending else 'hold'
        elif code not in passed:
            decision = 'out_of_pool'
            reason = reason or 'data_missing'
        elif code in entries:
            decision = 'buy_plan'
        elif ranking['score_rank'] > MAX_HOLDINGS:
            decision, reason = 'skip', 'outside_score_top6'
        elif not ranking['ma20_pass']:
            decision, reason = 'skip', 'ma20'
        else:
            decision, reason = 'skip', 'slots_or_industry'
        financials = values.loc[code] if code in values.index else {}
        g.audit_decisions[day, code] = (day, asof.date(), code,
            financials.get('growth'), code in passed,
            ranking.get('momentum_rank'), ranking.get('score_rank'), ranking.get('momentum_pct'),
            financials.get('roe'), financials.get('pb_ratio'),
            financials.get('pe_ratio'), financials.get('normalized_pe'), financials.get('pe_used'),
            ranking.get('momentum_score'), ranking.get('roe_score'), ranking.get('growth_score'),
            ranking.get('pe_score'), ranking.get('pb_score'), ranking.get('entry_score'),
            ranking.get('ma20_pass'), decision, reason)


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
        passed, failed, values = _quality(asof, universe, held, held)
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
        passed, failed, values = _quality(asof, universe, universe | held, held)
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
        _audit_pe_coverage(asof, held, passed, values)
        ranked, ranks = _rank_entries(asof, passed, values)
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
    _audit_decisions(asof, held, passed, failed, values, ranks, entries)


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
        filename = 'quality_momentum_four_factor_%s.csv' % kind
        rows = data[kind]
        try:
            write_file(filename, pd.DataFrame(rows, columns=columns).to_csv(index=False))
            log.info('[QM] %s：%d 行' % (filename, _b.len(rows)))
        except Exception as exc:
            _audit_error(filename, exc)
    if g.audit_errors:
        log.info('[QM] 需复核：%s' % '、'.join(_b.sorted(g.audit_errors)))
