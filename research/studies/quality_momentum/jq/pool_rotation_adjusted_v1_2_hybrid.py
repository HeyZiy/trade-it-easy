# -*- coding: utf-8 -*-
"""质量动量 · 扣非 V1.2 混合评分对照。

日频，2016-01-04 至 2026-09-01，初始资金 100 万元，基准中证 800。
仅替换五因子评分方式。12-1 动量在沪深主板内取百分位，扣非 ROE、单季扣非同比、
盈利收益率和 PB 按固定尺度打分。保留 V1.2 的资格、权重、双闸门、行业限制和全榜顺延。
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
VOLATILITY_GATE_ON = True
MOMENTUM_CLOSES = 253
MARKET_BATCH_SIZE = 400
SKIP_RECENT_CLOSES = 21
TREND_CLOSES = 20
TREND_GATE_ON = True
OUTPUT_PREFIX = 'quality_momentum_adjusted_v1_2_hybrid'
PATH_DAYS = 120
PATH_COLUMNS = ('kind', 'date', 'code', 'price') + tuple('close_%d' % i for i in _b.range(PATH_DAYS + 1))
COMMISSION = 0.00025
MIN_COMMISSION = 5.0
SLIPPAGE_SPREAD = 0.002
LIMIT_PAD = 0.001
SCORE_WEIGHTS = {
    'momentum_score': 2,
    'roe_score': 1,
    'growth_score': 1,
    'pe_score': 1,
    'pb_score': 1,
}
SCORE_LEVELS = (0., 25., 50., 75., 100.)
ROE_LEVELS = (12., 15., 20., 25., 35.)
GROWTH_LEVELS = (10., 15., 25., 50., 100.)
YIELD_RANGE = (1. / 30., 1. / 10.)
PB_RANGE = (1., 5.)
AUDIT_COLUMNS = {
    'decisions': ('date', 'asof', 'code', 'parent_yoy', 'adjusted_yoy', 'adjusted_profit', 'quality_pass',
                  'momentum_rank', 'score_rank', 'momentum_pct', 'momentum_market_rank', 'momentum_market_n',
                  'roe_ttm', 'roe_parent', 'pb_ratio',
                  'pe_ttm', 'normalized_pe', 'pe_used',
                  'momentum_score', 'roe_score', 'growth_score', 'pe_score', 'pb_score', 'entry_score',
                  'vol60', 'ma20_pass', 'ma20_slope', 'ma20_gap', 'decision', 'reason'),
    'adjusted_coverage': ('date', 'asof', 'scope', 'requested', 'missing', 'nonpositive',
                          'profit_nonpositive', 'gt10'),
    'roe_coverage': ('date', 'asof', 'candidates', 'parent_ok', 'deduct_ok', 'deduct_missing',
                     'dropped', 'added'),
    'pe_coverage': ('date', 'asof', 'candidates', 'computed', 'fallback', 'unavailable',
                    'added', 'removed'),
    'trades': ('date', 'time', 'trade_id', 'order_id', 'code', 'side', 'shares', 'price'),
    'equity': ('date', 'equity', 'cash', 'positions'),
    'paths': PATH_COLUMNS,
}


def qm_apply_costs(context):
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
    valuations = get_fundamentals(query(valuation.code, valuation.pe_ratio, valuation.pb_ratio,
                                        valuation.market_cap)
                                  .filter(valuation.code.in_(codes)), date=asof)
    valuation_fields = ['pe_ratio', 'pb_ratio', 'market_cap']
    valuations = _indexed(valuations, valuation_fields, 'valuation').reindex(codes)
    values = valuations[valuation_fields].apply(pd.to_numeric, errors='coerce')
    factors = get_factor_values(securities=codes, factors=['roe_ttm'], end_date=asof.date(), count=1)
    roe = factors['roe_ttm']
    if roe.empty or pd.Timestamp(roe.index[-1]).normalize() != asof:
        raise ValueError('ROE cutoff mismatch')
    values['roe_parent'] = (pd.to_numeric(roe.iloc[-1], errors='coerce').reindex(codes) * 100).where(visible)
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
        'pb_nonpos': values.pb_ratio.le(0), 'pb_high': values.pb_ratio.ge(PB_MAX),
        'st': st.eq(True),
    })
    eligible = ~violations.any(axis=1) & st.notna() & values.pb_ratio.notna()
    is_held = values.index.isin(held)
    needed = eligible | is_held
    values['parent_yoy'] = values.growth
    scope = 'holdings' if requested == held else 'universe'
    values['growth'], values['adjusted_profit'], values['roe'] = _adjusted_metrics(
        asof, values.loc[needed, 'report_period'], scope, values.loc[needed])
    violations['roe_low'] = values.roe.le(ROE_MIN)
    violations['adjusted_growth_low'] = values.growth.le(GROWTH_MIN)
    violations['adjusted_profit_nonpos'] = values.adjusted_profit.le(0)
    # 两种 ROE 的覆盖统计共用同一批估值，避免漏掉只通过归母门槛的股票。
    common = eligible & values.growth.gt(GROWTH_MIN) & values.adjusted_profit.gt(0)
    values['entry_without_pe'] = common & values.roe.gt(ROE_MIN)
    pe_needed = common | is_held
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


def _report_history(asof, codes, table, numeric_fields, count, annual=False):
    columns = ['code', 'statDate', 'pubDate'] + numeric_fields
    fields = [table.statDate, table.pubDate] + [_b.getattr(table, name) for name in numeric_fields]
    blocks = []
    for start in _b.range(0, _b.len(codes), INCOME_BATCH_SIZE):
        batch = codes[start:start + INCOME_BATCH_SIZE]
        frame = get_history_fundamentals(batch, fields, watch_date=asof.date(),
                                         count=count,
                                         interval='1y' if annual else '1q', stat_by_year=annual)
        if not _b.isinstance(frame, pd.DataFrame):
            raise ValueError('Invalid financial history')
        if frame.empty:
            continue
        if not set(columns) <= set(frame.columns) or not frame.code.isin(batch).all():
            raise ValueError('Invalid financial history columns or codes')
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


def _adjusted_metrics(asof, reports, scope, valuations):
    """单季扣非同比、单季扣非金额与扣非 ROE_TTM；任一期缺失时不向前滚动。"""
    growth = pd.Series(np.nan, index=reports.index, dtype=_b.float)
    current = pd.Series(np.nan, index=reports.index, dtype=_b.float)
    roe_deduct = pd.Series(np.nan, index=reports.index, dtype=_b.float)
    targets = reports.dropna()
    if not targets.empty:
        try:
            rows = _report_history(asof, _b.sorted(targets.index), indicator, ['adjusted_profit'], 5)
            if not rows.empty:
                amounts = rows.set_index(['code', 'statDate'])['adjusted_profit']

                def amounts_at(dates):
                    keys = pd.MultiIndex.from_arrays([targets.index, dates])
                    return pd.Series(amounts.reindex(keys).values, index=targets.index)

                now = amounts_at(targets)
                prior = amounts_at(targets - pd.DateOffset(years=1))
                yoy = (now - prior) / prior.abs().where(prior.ne(0)) * 100.0
                growth = yoy.where(np.isfinite(yoy)).reindex(reports.index)
                current = now.where(np.isfinite(now)).reindex(reports.index)

                rows['sequence'] = rows.statDate.dt.year * 4 + rows.statDate.dt.month // 3
                latest = rows.groupby('code').sequence.max().rename('latest')
                rows = rows.join(latest, on='code')
                window = rows.loc[rows.sequence.between(rows.latest - 3, rows.latest)]
                grouped = window.groupby('code')
                ttm = grouped['adjusted_profit'].sum(min_count=4).where(grouped.size().eq(4))
                latest_period = rows.groupby('code').statDate.max()
                ttm = ttm.where(latest_period.reindex(ttm.index).eq(targets.reindex(ttm.index)))
                equity = (valuations.market_cap * 1e8
                          / valuations.pb_ratio.where(valuations.pb_ratio.gt(0))).reindex(ttm.index)
                roe_deduct = (ttm / equity.where(equity.gt(0)) * 100.0).reindex(reports.index)
            if growth.isna().all():
                _audit_error('扣非同比', '本批无可用数据')
        except Exception as exc:
            _audit_error('扣非同比', exc)
            raise
    g.audit_rows['adjusted_coverage'].append((
        g.last_signal_day.date(), asof.date(), scope, _b.len(growth),
        _b.int(growth.isna().sum()), _b.int(growth.le(0).sum()),
        _b.int(current.le(0).sum()), _b.int(growth.gt(GROWTH_MIN).sum())))
    return growth, current, roe_deduct


def _normalized_pe(asof, candidates):
    if candidates.empty:
        return pd.Series(dtype=_b.float)
    codes = _b.sorted(candidates.index)
    quarters = _report_history(asof, codes, income, [REVENUE_FIELD], 4)
    quarters['sequence'] = quarters.statDate.dt.year * 4 + quarters.statDate.dt.month // 3
    quarterly = quarters.groupby('code')
    consecutive = (quarterly.sequence.max() - quarterly.sequence.min()).eq(3)
    ttm_revenue = quarterly[REVENUE_FIELD].sum().reindex(codes)
    ttm_revenue = ttm_revenue.where(consecutive & quarterly[REVENUE_FIELD].count().eq(4)
                                    & quarterly.statDate.max().reindex(codes).eq(candidates.report_period)
                                    & ttm_revenue.gt(0))

    years = _report_history(asof, codes, income, [REVENUE_FIELD, PROFIT_FIELD], 3, annual=True)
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


def _audit_roe_coverage(asof, held, passed, values):
    """同一成长/估值条件下，仅把 ROE 从归母换成扣非后的合格池变化。"""
    if values.empty:
        return
    candidates = values.loc[~values.index.isin(held)]
    # 非持仓仅在通过 ST、PB、扣非盈利和成长检查后才有 pe_used。
    base = candidates.pe_used.gt(0) & candidates.pe_used.lt(PE_MAX)
    parent_ok = set(candidates.index[base & candidates.roe_parent.gt(ROE_MIN)])
    deduct_ok = passed - held
    missing = _b.int((base & candidates.roe.isna()).sum())
    g.audit_rows['roe_coverage'].append((
        g.last_signal_day.date(), asof.date(), _b.len(candidates), _b.len(parent_ok),
        _b.len(deduct_ok), missing, _b.len(parent_ok - deduct_ok), _b.len(deduct_ok - parent_ok)))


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


def _market_momentum(asof, universe, codes):
    """分批算主板动量，只保留质量池的收盘矩阵供 vol60 和 MA20 使用。"""
    expected = pd.DatetimeIndex(get_trade_days(end_date=asof.date(), count=MOMENTUM_CLOSES)).normalize()
    if _b.len(expected) != MOMENTUM_CLOSES or expected[-1] != asof:
        raise ValueError('Trading calendar cutoff does not match T-1')
    ordered = _b.sorted(universe)
    returns, candidates = [], []
    for start in _b.range(0, _b.len(ordered), MARKET_BATCH_SIZE):
        batch = ordered[start:start + MARKET_BATCH_SIZE]
        block = history(MOMENTUM_CLOSES, '1d', 'close', security_list=batch,
                        skip_paused=False, df=True)
        if (not _b.isinstance(block, pd.DataFrame) or not block.columns.is_unique
                or not set(batch) <= set(block.columns)
                or not pd.DatetimeIndex(block.index).normalize().equals(expected)):
            raise ValueError('Incomplete market close matrix or cutoff mismatch at %s' % batch[0])
        block = block[batch].apply(pd.to_numeric, errors='coerce').astype(_b.float)
        window = block.values[:-SKIP_RECENT_CLOSES]
        valid = (np.isfinite(window) & (window > 0)).all(axis=0)
        returns.append(pd.Series((window[-1, valid] / window[0, valid] - 1.) * 100.,
                                 index=block.columns[valid]))
        keep = [code for code in batch if code in codes]
        if keep:
            candidates.append(block[keep].copy())
    return pd.concat(returns), pd.concat(candidates, axis=1)


def _hybrid_scores(market_pct, financials):
    # 市场名次从强到弱，并列取均值。四项绝对分在锚点之间线性插值，两端封顶。
    count = _b.len(market_pct)
    market_rank = market_pct.rank(ascending=False, method='average').loc[financials.index]
    scores = pd.DataFrame(index=financials.index)
    scores['momentum_score'] = 50. if count == 1 else (count - market_rank) * (100. / (count - 1))
    scores['roe_score'] = np.interp(financials.roe, ROE_LEVELS, SCORE_LEVELS)
    scores['growth_score'] = np.interp(financials.growth, GROWTH_LEVELS, SCORE_LEVELS)
    scores['pe_score'] = np.interp(1. / financials.pe_used, YIELD_RANGE, (0., 100.))
    scores['pb_score'] = np.interp(financials.pb_ratio, PB_RANGE, (100., 0.))
    weighted = scores.mul(pd.Series(SCORE_WEIGHTS), axis=1).sum(axis=1, skipna=False)
    scores['entry_score'] = (weighted / _b.sum(SCORE_WEIGHTS.values())).round(12)
    scores['momentum_market_rank'] = market_rank
    scores['momentum_market_n'] = count
    return scores


def _rank_entries(asof, codes, values, universe):
    if not codes:
        return [], {}
    market_pct, closes = _market_momentum(asof, universe, codes)
    prices = closes.values
    vol_window = prices[-VOLATILITY_CLOSES:]
    valid_vol = (np.isfinite(vol_window) & (vol_window > 0)).all(axis=0)
    vol_window = vol_window[:, valid_vol]
    returns = vol_window[1:] / vol_window[:-1] - 1.0
    # 波动率始终计算并写入决策明细，门槛开关只决定是否用它剔除候选。
    volatility = pd.Series(returns.std(axis=0, ddof=1) * _math.sqrt(250) * 100.0,
                           index=closes.columns[valid_vol])
    eligible = valid_vol.copy()
    if VOLATILITY_GATE_ON:
        eligible[valid_vol] = volatility.values < VOLATILITY_MAX
    eligible &= ~_paused_flags(closes.columns)
    valid_codes = closes.columns[eligible & closes.columns.isin(market_pct.index)]
    if valid_codes.empty:
        return [], {}

    momentum_pct = market_pct.loc[valid_codes]
    scores = _hybrid_scores(market_pct, values.loc[valid_codes])

    momentum_order = _b.sorted(valid_codes, key=lambda code: (-momentum_pct.at[code], code))
    # 稳定排序让综合分相同的股票沿用纯动量顺序。
    score_order = _b.sorted(momentum_order, key=lambda code: -scores.at[code, 'entry_score'])
    momentum_ranks = {code: rank for rank, code in _b.enumerate(momentum_order, 1)}
    score_ranks = {code: rank for rank, code in _b.enumerate(score_order, 1)}
    recent = prices[-(TREND_CLOSES + 1):, closes.columns.get_indexer(score_order)]
    ma20 = recent[1:].mean(axis=0)
    # 两期均线共享 19 个收盘价，方向取决于移入价和移出价。
    weakening = (recent[-1] < ma20) & (recent[-1] < recent[0])
    gap = recent[-1] / ma20 - 1
    slope = (recent[-1] - recent[0]) / TREND_CLOSES / ma20
    ranks = scores.loc[score_order].to_dict(orient='index')
    for code, blocked, gap_value, slope_value in _b.zip(score_order, weakening, gap, slope):
        ranks[code].update(momentum_rank=momentum_ranks[code], score_rank=score_ranks[code],
                           momentum_pct=momentum_pct.at[code], vol60=volatility.get(code),
                           ma20_pass=not blocked, ma20_gap=gap_value, ma20_slope=slope_value)
    entries = score_order if not TREND_GATE_ON else [code for code in score_order if ranks[code]['ma20_pass']]
    return entries, ranks


def _audit_error(source, error):
    if source not in g.audit_errors:
        log.info('[QM] %s 不完整：%s' % (source, error))
    g.audit_errors.add(source)


def _audit_decisions(asof, held, passed, failed, values, ranks=None):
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
        elif TREND_GATE_ON and not ranking['ma20_pass']:
            decision, reason = 'skip', 'ma20'
        else:
            decision, reason = 'skip', 'not_reached'
        financials = values.loc[code] if code in values.index else {}
        g.audit_decisions[day, code] = (day, asof.date(), code,
            financials.get('parent_yoy'), financials.get('growth'),
            financials.get('adjusted_profit'), code in passed,
            ranking.get('momentum_rank'), ranking.get('score_rank'), ranking.get('momentum_pct'),
            ranking.get('momentum_market_rank'), ranking.get('momentum_market_n'),
            financials.get('roe'), financials.get('roe_parent'), financials.get('pb_ratio'),
            financials.get('pe_ratio'), financials.get('normalized_pe'), financials.get('pe_used'),
            ranking.get('momentum_score'), ranking.get('roe_score'), ranking.get('growth_score'),
            ranking.get('pe_score'), ranking.get('pb_score'), ranking.get('entry_score'),
            ranking.get('vol60'), ranking.get('ma20_pass'), ranking.get('ma20_slope'), ranking.get('ma20_gap'),
            decision, reason)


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
        _audit_roe_coverage(asof, held, passed, values)
        _audit_pe_coverage(asof, held, passed, values)
        ranked, ranks = _rank_entries(asof, passed, values, universe)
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

    if ranked:
        g.entry_plan = (today, [code for code in ranked if code not in held], industries)
    _audit_decisions(asof, held, passed, failed, values, ranks)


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


def _audit_entry(day, code, decision, reason=''):
    key = day.date(), code
    g.audit_decisions[key] = g.audit_decisions[key][:-2] + (decision, reason)


def on_open(context):
    today = pd.Timestamp(context.current_dt).normalize()
    if g.last_execution_day == today:
        return
    g.last_execution_day = today
    qm_apply_costs(context)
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
        if code in reserved or code in open_codes:
            continue
        if not _industry_available(code, reserved, industries):
            _audit_entry(today, code, 'skip', 'industry')
            continue
        price = _tradable_price(quotes, code, buying=True)
        if price is None:
            _audit_entry(today, code, 'skip', 'untradable')
            continue
        cash = portfolio.available_cash
        estimated = price * (1 + SLIPPAGE_SPREAD / 2)
        affordable = _b.min(cash / (estimated * (1 + COMMISSION)), (cash - MIN_COMMISSION) / estimated)
        shares = _b.int(_b.min(budget / price, affordable) // 100) * 100
        if shares >= 100:
            _audit_entry(today, code, 'buy_plan')
            _order_target(code, shares)
        else:
            _audit_entry(today, code, 'skip', 'cash_or_lot')


def _update_paths(day, events):
    """记录每笔成交之后 PATH_DAYS 个交易日的收盘价，用于评估入场动量衰减和退出假阳性。"""
    for kind, code, price in events:
        g.paths.setdefault((kind, day, code), [price])
    active = {key: path for key, path in g.paths.items() if _b.len(path) <= PATH_DAYS + 1}
    if not active:
        return
    codes = _b.sorted({key[2] for key in active})
    frame = get_price(codes, end_date=str(day), count=1, frequency='daily', fields=['close'],
                      skip_paused=False, panel=False)
    if frame is None or frame.empty:
        raise ValueError('收盘价快照为空')
    stamps = frame['time'] if 'time' in frame.columns else frame.index
    if pd.Timestamp(_b.list(stamps)[-1]).normalize() != pd.Timestamp(day):
        raise ValueError('收盘价快照截止日与当日不符')
    # 聚宽对多标的单字段会退化成宽表（列=代码），长表则带 code/close 列。
    if {'code', 'close'} <= set(frame.columns):
        closes = pd.to_numeric(frame.set_index('code')['close'], errors='coerce')
    else:
        closes = pd.to_numeric(frame.iloc[-1], errors='coerce')
        closes.index = [str(code) for code in closes.index]
    for key, path in active.items():
        value = closes.get(str(key[2]))
        path.append(_b.float(value) if value is not None and pd.notna(value) else None)


def after_trading_end(context):
    day = context.current_dt.date()
    if day == g.audit_day:
        return
    g.audit_day = day
    portfolio = context.portfolio
    g.audit_rows['equity'].append((day, portfolio.total_value, portfolio.available_cash,
                                  _b.len(_held(context))))
    events = []
    try:
        orders = get_orders()
        for trade_id, trade in get_trades().items():
            order = orders.get(trade.order_id)
            if order is None:
                _audit_error('成交方向', '未找到委托 %s' % trade.order_id)
            code = order.security if order is not None else _b.getattr(trade, 'security', '')
            side = ('buy' if order.is_buy else 'sell') if order is not None else ''
            g.audit_rows['trades'].append((day, trade.time, trade_id, trade.order_id,
                code, side, trade.amount, trade.price))
            if code and side:
                events.append((side, code, _b.float(trade.price)))
    except Exception as exc:
        _audit_error('成交记录', exc)
    try:
        _update_paths(day, events)
    except Exception as exc:
        _audit_error('路径收盘价', exc)


def on_strategy_end(context):
    paths = []
    for kind, day, code in _b.sorted(g.paths):
        path = g.paths[(kind, day, code)]
        padding = _b.max(0, PATH_DAYS + 2 - _b.len(path))
        paths.append((kind, day, code, path[0]) + tuple(path[1:]) + (None,) * padding)
    data = dict(g.audit_rows, paths=paths,
                decisions=[g.audit_decisions[key] for key in _b.sorted(g.audit_decisions)])
    for kind, columns in AUDIT_COLUMNS.items():
        filename = '%s_%s.csv' % (OUTPUT_PREFIX, kind)
        rows = data[kind]
        try:
            write_file(filename, pd.DataFrame(rows, columns=columns).to_csv(index=False))
            log.info('[QM] %s：%d 行' % (filename, _b.len(rows)))
        except Exception as exc:
            _audit_error(filename, exc)
    if g.audit_errors:
        log.info('[QM] 需复核：%s' % '、'.join(_b.sorted(g.audit_errors)))


# Keep the entry point last so incomplete copies cannot start a backtest.
def initialize(context):
    set_option('use_real_price', True)
    set_option('avoid_future_data', True)
    set_benchmark('000906.XSHG')
    set_slippage(PriceRelatedSlippage(SLIPPAGE_SPREAD))
    log.set_level('order', 'error')
    log.info('[QM] VOLATILITY_GATE_ON=%s TREND_GATE_ON=%s 输出前缀=%s'
             % (VOLATILITY_GATE_ON, TREND_GATE_ON, OUTPUT_PREFIX))
    g.exit_pending = {}
    g.entry_plan = None
    g.last_signal_day = g.last_execution_day = g.sell_tax = None
    g.audit_decisions = {}
    g.audit_rows = {'trades': [], 'equity': [], 'pe_coverage': [], 'adjusted_coverage': [],
                    'roe_coverage': []}
    g.paths = {}
    g.audit_day = None
    g.audit_errors = set()
    qm_apply_costs(context)
    run_daily(on_signal, time='08:00')
    run_daily(on_open, time='09:31')
    log.info('[QM] READY adjusted V1.2 hybrid')
