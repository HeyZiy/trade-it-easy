# -*- coding: utf-8 -*-
"""质量动量聚宽回测，用五项排名分决定补仓顺序。

日频，2016-01-04 至 2026-09-01，初始资金 100 万元，基准中证 800。
动量、盈利与成长、估值三组等权。动量占 1/3，ROE、单季归母净利润同比、常态 PE 和 PB 各占 1/6。
PE 与资格筛选同口径。每项按当日合格且通过波动率筛选的候选排名，并列取平均名次。
输出前缀随 SIZE_MODE、PROFIT_CALIBER 和 TREND_GATE_ON 变化，四种组合不会互相覆盖。
decisions 记录纯动量和综合排序前六的并集，含五项原值与分数，以及 MA20 斜率和价格相对 MA20 的偏离度。
trades 记录平台实际成交。
decisions 额外记录 vol60（60 日年化波动率）与 deduct_ratio（最新单季扣非净利润/净利润）。
deduct_coverage 记录扣非口径相对归母口径的合格池变化，仅在 PROFIT_CALIBER='deducted' 时写入。

策略收益
407.36%
策略年化收益
16.96%
超额收益
333.23%
基准收益
17.11%
阿尔法
0.147
贝塔
0.719
夏普比率
0.601
胜率
0.537
盈亏比
2.877
最大回撤 
31.00%
索提诺比率
0.869
日均超额收益
0.06%
超额收益最大回撤
33.24%
超额收益夏普比率
0.645
日胜率
0.509
盈利次数
58
亏损次数
50
信息比率
0.891
策略波动率
0.216
基准波动率
0.194
最大回撤区间
2018/02/05,2019/01/02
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
TREND_GATE_ON = True
# ① 仓位权重：equal 沿用每只 1/6；inverse_vol 按 1/年化波动率 分配，截断后重新归一，总额不变。
SIZE_MODE = 'equal'
VOL_WEIGHT_MIN = 0.5
VOL_WEIGHT_MAX = 1.5
# ② 财务口径：parent 用归母净利；deducted 用扣非近似（构造见 _deducted_metrics）。
PROFIT_CALIBER = 'parent'
DEDUCT_RATIO_FIELD = 'adjusted_profit_to_profit'
OUTPUT_PREFIX = 'quality_momentum_five_factor_v7_%s_%s%s' % (
    SIZE_MODE, PROFIT_CALIBER, '' if TREND_GATE_ON else '_noma20')
PATH_DAYS = 120
PATH_COLUMNS = ('kind', 'date', 'code', 'price') + tuple('close_%d' % i for i in _b.range(PATH_DAYS + 1))
COMMISSION = 0.00025
MIN_COMMISSION = 5.0
SLIPPAGE_SPREAD = 0.002
LIMIT_PAD = 0.001
RANK_WEIGHTS = {
    'momentum_score': 2,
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
                  'ma20_pass', 'ma20_slope', 'ma20_gap', 'vol60', 'deduct_ratio', 'decision', 'reason'),
    'pe_coverage': ('date', 'asof', 'candidates', 'computed', 'fallback', 'unavailable',
                    'added', 'removed'),
    'deduct_coverage': ('date', 'asof', 'candidates', 'parent_pass', 'deduct_pass',
                        'deduct_missing', 'dropped'),
    'trades': ('date', 'time', 'trade_id', 'order_id', 'code', 'side', 'shares', 'price'),
    'equity': ('date', 'equity', 'cash', 'positions'),
    'paths': PATH_COLUMNS,
}


def initialize(context):
    set_option('use_real_price', True)
    set_option('avoid_future_data', True)
    set_benchmark('000906.XSHG')
    set_slippage(PriceRelatedSlippage(SLIPPAGE_SPREAD))
    log.set_level('order', 'error')
    log.info('[QM] TREND_GATE_ON=%s SIZE_MODE=%s PROFIT_CALIBER=%s 输出前缀=%s'
             % (TREND_GATE_ON, SIZE_MODE, PROFIT_CALIBER, OUTPUT_PREFIX))
    g.exit_pending = {}
    g.entry_plan = None
    g.last_signal_day = g.last_execution_day = g.sell_tax = None
    g.audit_decisions = {}
    g.audit_rows = {'trades': [], 'equity': [], 'pe_coverage': [], 'deduct_coverage': []}
    g.paths = {}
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
    margin_override = None
    if PROFIT_CALIBER == 'deducted':
        values['roe_parent'] = values['roe']
        values['growth_parent'] = values['growth']
        # 只对归母口径已过门槛的标的和持仓重算扣非：其余标的在两种口径下都会出局，
        # 全市场重算只会把回测成本放大一个量级。代价是扣非高于归母的少数标的不会被识别。
        scope = set(values.index[values.roe.gt(ROE_MIN) & values.growth.gt(GROWTH_MIN)
                                   & values.pb_ratio.gt(0) & values.pb_ratio.lt(PB_MAX)]) | set(held)
        try:
            deducted = _deducted_metrics(asof, values, scope & set(values.index))
            values['roe'] = deducted['roe'].reindex(values.index)
            values['growth'] = deducted['growth'].reindex(values.index)
            values['deduct_ratio'] = deducted['ratio'].reindex(values.index)
            margin_override = deducted['margin']
        except Exception as exc:
            # 口径不可用时不能退回归母，否则等于悄悄换回基准。
            _audit_error('扣非快照', exc)
            values['roe'] = np.nan
            values['growth'] = np.nan
            values['deduct_ratio'] = np.nan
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
        values['normalized_pe'] = _normalized_pe(asof, values.loc[computable], margin_override)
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


def _fundamentals_history(asof, codes, table, numeric_fields, count, annual):
    columns = ['code', 'statDate', 'pubDate'] + numeric_fields
    fields = [table.statDate, table.pubDate] + [_b.getattr(table, name) for name in numeric_fields]
    blocks = []
    for start in _b.range(0, _b.len(codes), INCOME_BATCH_SIZE):
        batch = codes[start:start + INCOME_BATCH_SIZE]
        frame = get_history_fundamentals(batch, fields, watch_date=asof.date(), count=count,
                                         interval='1y' if annual else '1q', stat_by_year=annual)
        if not _b.isinstance(frame, pd.DataFrame):
            raise ValueError('Invalid fundamentals history')
        if frame.empty:
            continue
        if not set(columns) <= set(frame.columns) or not frame.code.isin(batch).all():
            raise ValueError('Invalid fundamentals history columns or codes')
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


def _income_history(asof, codes, annual):
    numeric_fields = [REVENUE_FIELD, PROFIT_FIELD] if annual else [REVENUE_FIELD]
    return _fundamentals_history(asof, codes, income, numeric_fields, 3 if annual else 4, annual)


def _deducted_metrics(asof, values, scope):
    """扣非口径的 ROE_TTM、单季同比、年报净利率和最新单季扣非比例。

    聚宽没有单季扣非归母净利的绝对值字段，这里用 indicator.adjusted_profit_to_profit
    （扣除非经常损益后的净利润/净利润，单季）乘单季归母净利近似。该比例的分母是净利润而不是
    归母净利，存在口径误差，差异与覆盖率在 deduct_coverage 中留痕。
    """
    codes = _b.sorted(scope)
    if not codes:
        return {}
    quarters = _fundamentals_history(asof, codes, income, [PROFIT_FIELD], 5, False)
    ratios = _fundamentals_history(asof, codes, indicator, [DEDUCT_RATIO_FIELD], 5, False)
    merged = quarters.merge(ratios[['code', 'statDate', DEDUCT_RATIO_FIELD]],
                            on=['code', 'statDate'], how='inner')
    merged['deduct_profit'] = merged[PROFIT_FIELD] * merged[DEDUCT_RATIO_FIELD] / 100.0
    merged['sequence'] = merged.statDate.dt.year * 4 + merged.statDate.dt.month // 3
    merged = merged.join(merged.groupby('code').sequence.max().rename('latest'), on='code')
    window = merged.loc[merged.sequence.between(merged.latest - 3, merged.latest)].groupby('code')
    ttm = window.deduct_profit.sum(min_count=4).where(window.size().eq(4))
    current = merged.loc[merged.sequence.eq(merged.latest)].set_index('code')
    prior = merged.loc[merged.sequence.eq(merged.latest - 4)].set_index('code').deduct_profit
    growth = ((current.deduct_profit - prior) / prior.abs()).where(prior.abs().gt(0)) * 100.0
    # 与 _financials 的可见报告期对齐，避免用更早的四个季度拼 TTM。
    latest_period = merged.groupby('code').statDate.max()
    ttm = ttm.where(latest_period.reindex(ttm.index).eq(values.report_period.reindex(ttm.index)))
    equity = (values.market_cap * 1e8 / values.pb_ratio.where(values.pb_ratio.gt(0))).reindex(ttm.index)
    roe = (ttm / equity).where(equity.gt(0)) * 100.0

    years = _fundamentals_history(asof, codes, income, [REVENUE_FIELD, PROFIT_FIELD], 3, True)
    year_ratios = _fundamentals_history(asof, codes, indicator, [DEDUCT_RATIO_FIELD], 3, True)
    annual = years.merge(year_ratios[['code', 'statDate', DEDUCT_RATIO_FIELD]],
                         on=['code', 'statDate'], how='inner')
    annual['margin'] = (annual[PROFIT_FIELD] * annual[DEDUCT_RATIO_FIELD] / 100.0
                        / annual[REVENUE_FIELD].where(annual[REVENUE_FIELD].gt(0)))
    annual['year'] = annual.statDate.dt.year
    grouped = annual.groupby('code')
    consecutive = (grouped.year.max() - grouped.year.min()).eq(2)
    margin = grouped.margin.median().where(consecutive & grouped.margin.count().eq(3))
    return {'roe': roe, 'growth': growth.reindex(ttm.index), 'margin': margin,
            'ratio': current[DEDUCT_RATIO_FIELD]}


def _normalized_pe(asof, candidates, margin_override=None):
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

    if margin_override is None:
        years = _income_history(asof, codes, annual=True)
        years['year'] = years.statDate.dt.year
        years['margin'] = years[PROFIT_FIELD] / years[REVENUE_FIELD].where(years[REVENUE_FIELD].gt(0))
        annual = years.groupby('code')
        consecutive = (annual.year.max() - annual.year.min()).eq(2)
        margin = annual.margin.median().where(consecutive & annual.margin.count().eq(3))
    else:
        margin = margin_override.reindex(codes)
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


def _audit_deduct_coverage(asof, held, passed, values):
    """扣非口径相对归母口径的合格池变化。pe_used 在扣非口径下已是扣非净利率算出的常态 PE。"""
    if values.empty or 'roe_parent' not in values.columns:
        return
    candidates = values.loc[~values.index.isin(held)]
    parent_ok = (candidates.roe_parent.gt(ROE_MIN) & candidates.growth_parent.gt(GROWTH_MIN)
                 & candidates.pb_ratio.gt(0) & candidates.pb_ratio.lt(PB_MAX)
                 & candidates.pe_used.gt(0) & candidates.pe_used.lt(PE_MAX))
    deduct_ok = candidates.index.isin(passed)
    g.audit_rows['deduct_coverage'].append((
        g.last_signal_day.date(), asof.date(), _b.len(candidates), _b.int(parent_ok.sum()),
        _b.len(deduct_ok), _b.int((candidates.roe.isna() | candidates.growth.isna()).sum()),
        _b.int((parent_ok & ~deduct_ok).sum())))


def _entry_weights(entries, ranks):
    """单只预算相对 1/6 的倍数。inverse_vol 时按 1/波动率 分配，截断后重新归一，总额不变。"""
    if not entries:
        return {}
    if SIZE_MODE != 'inverse_vol':
        return {code: 1.0 for code in entries}
    inverse = pd.Series({code: 1.0 / _b.max(ranks[code]['vol60'], 1e-6) for code in entries})
    weights = (inverse / inverse.sum() * _b.len(entries)).clip(VOL_WEIGHT_MIN, VOL_WEIGHT_MAX)
    weights = weights / weights.sum() * _b.len(entries)
    return {code: _b.float(weights.at[code]) for code in entries}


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
    vol_series = pd.Series(volatility, index=closes.columns[valid_vol])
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
        'pe_score': -financials.pe_used,
        'pb_score': -financials.pb_ratio,
    }).rank(method='average')
    # 先合成名次再换成百分位，避免浮点舍入拆开理论同分。
    weighted_ranks = factor_ranks.mul(pd.Series(RANK_WEIGHTS), axis=1).sum(axis=1, skipna=False)
    factor_ranks['entry_score'] = weighted_ranks / _b.sum(RANK_WEIGHTS.values())
    count = _b.len(valid_codes)
    if count == 1:
        scores = pd.DataFrame(50.0, index=factor_ranks.index, columns=factor_ranks.columns)
    else:
        scores = (factor_ranks - 1.0) * (100.0 / (count - 1))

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
    gap = recent[-1] / ma20 - 1
    slope = (recent[-1] - recent[0]) / TREND_CLOSES / ma20
    ranks = scores.loc[candidates].to_dict(orient='index')
    for code, blocked, gap_value, slope_value in _b.zip(candidates, weakening, gap, slope):
        ranks[code].update(momentum_rank=momentum_ranks[code], score_rank=score_ranks[code],
                           momentum_pct=momentum_pct.at[code], ma20_pass=not blocked,
                           ma20_gap=gap_value, ma20_slope=slope_value,
                           vol60=_b.float(vol_series.get(code)))
    entries = score_top if not TREND_GATE_ON else [code for code in score_top if ranks[code]['ma20_pass']]
    return entries, ranks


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
        elif TREND_GATE_ON and not ranking['ma20_pass']:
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
            ranking.get('ma20_pass'), ranking.get('ma20_slope'), ranking.get('ma20_gap'),
            ranking.get('vol60'), financials.get('deduct_ratio'),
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
        _audit_pe_coverage(asof, held, passed, values)
        _audit_deduct_coverage(asof, held, passed, values)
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
        g.entry_plan = (today, entries, industries, _entry_weights(entries, ranks))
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
    slot_budget = portfolio.total_value / MAX_HOLDINGS
    open_orders = get_open_orders()
    open_codes = {order.security for order in open_orders.values()}
    for code in _b.sorted((_held(context) & set(g.exit_pending)) - open_codes):
        pos = portfolio.positions[code]
        if pos.closeable_amount > 0 and _tradable_price(quotes, code, buying=False) is not None:
            _order_target(code, _b.max(0, pos.total_amount - pos.closeable_amount))
    g.exit_pending = {code: reason for code, reason in g.exit_pending.items() if code in _held(context)}
    if plan is None:
        return

    _, entries, industries, weights = plan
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
        budget = slot_budget * weights.get(code, 1.0)
        cash = portfolio.available_cash
        estimated = price * (1 + SLIPPAGE_SPREAD / 2)
        affordable = _b.min(cash / (estimated * (1 + COMMISSION)), (cash - MIN_COMMISSION) / estimated)
        shares = _b.int(_b.min(budget / price, affordable) // 100) * 100
        if shares >= 100:
            _order_target(code, shares)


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
