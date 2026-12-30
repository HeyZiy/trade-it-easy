# -*- coding: utf-8 -*-
"""质量动量聚宽回测，每日按五因子排名比较旧仓与替代股。

聚宽设置为日频、2016-01-04 至 2026-09-01、初始资金 100 万元。基准为中证 800。
财报和日线截到上一交易日。开盘时按当时报价检查可交易性并下单。
旧仓的基本资格由主板范围、ST、ROE、常态 PE 和 PB 决定。最新单季和最近两季
合计归母利润均同比减少时，也可以直接卖成现金。
合格旧仓与满足单季增长和波动率开仓门槛的新候选同榜。MA20 和开盘可买性决定
当天能否买入。可买前六指空仓时按排名和行业约束能选出的六只。
先用完整的买入顺序补空位。前十二名的合格旧仓保留原股数，更靠后的旧仓只有
遇到分数更高、能实际换入的可买前六候选才换。旧仓全部卖完才提交配对买单。
输出 decisions、trades、equity 三张 CSV。decisions 记录旧仓、可买前六和实际
进入交易决策的个股，paired_code 是排名换仓的另一只股票，利润差额单位为元。
trades 记录实际成交。
"""
from jqdata import *
from jqfactor import get_factor_values
import builtins as _b
import math as _math

import numpy as np
import pandas as pd


MAX_HOLDINGS = 6
HOLD_RANK_LIMIT = 12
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
OUTPUT_PREFIX = 'quality_momentum_rank_replacement'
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
    'decisions': ('date', 'asof', 'code', 'score_rank', 'entry_score', 'fresh_rank',
                  'momentum_pct', 'roe_ttm', 'parent_yoy', 'pe_used', 'pb_ratio', 'vol60', 'ma20_pass',
                  'quarter_profit_change', 'two_quarter_profit_change', 'decision', 'reason', 'paired_code'),
    'trades': ('date', 'time', 'trade_id', 'order_id', 'code', 'side', 'shares', 'price'),
    'equity': ('date', 'equity', 'cash', 'positions'),
}


def initialize(context):
    set_option('use_real_price', True)
    set_option('avoid_future_data', True)
    set_benchmark('000906.XSHG')
    set_slippage(PriceRelatedSlippage(SLIPPAGE_SPREAD))
    log.set_level('order', 'error')
    log.info('[QM] 旧仓排名保留前 %d，输出前缀 %s' % (HOLD_RANK_LIMIT, OUTPUT_PREFIX))
    g.exit_pending = {}
    g.signal = None
    g.last_signal_day = g.last_execution_day = g.sell_tax = None
    g.audit_rows = {kind: [] for kind in AUDIT_COLUMNS}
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
    published = pd.to_datetime(financial['pubDate'], errors='coerce')
    visible = (report_period <= published) & (published <= asof)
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
        'pb_nonpos': values.pb_ratio.le(0), 'pb_high': values.pb_ratio.ge(PB_MAX),
        'st': st.eq(True),
    })
    basic_without_pe = (~violations.any(axis=1) & st.notna()
                        & values[['roe', 'pb_ratio']].notna().all(axis=1))
    pe_needed = (basic_without_pe & values.growth.gt(GROWTH_MIN)) | values.index.isin(held)
    computable = pe_needed & values.report_period.notna() & values.market_cap.gt(0)
    values['pe_used'] = np.nan
    try:
        normalized = _normalized_pe(asof, values.loc[computable]).reindex(values.index)
        values['pe_used'] = normalized.fillna(values.pe_ratio).where(pe_needed)
    except Exception as exc:
        _audit_error('常态 PE 快照', exc)
    violations['pe_nonpos'] = values.pe_used.le(0)
    violations['pe_high'] = values.pe_used.ge(PE_MAX)
    passed = set(values.index[basic_without_pe & values.pe_used.gt(0) & values.pe_used.lt(PE_MAX)])
    for code, row in violations.loc[violations.any(axis=1)].iterrows():
        failed[code] = '|'.join(row.index[row])
    return passed, failed, values


def _annual_report_date(value):
    text = _b.str(value).strip()
    if _b.len(text) == 4 and text.isdigit():
        value = text + '-12-31'
    date = _report_date(value)
    return date if pd.notna(date) and date.month == 12 else pd.NaT


def _income_history(asof, codes, numeric_fields, count, annual=False):
    columns = ['code', 'statDate', 'pubDate'] + numeric_fields
    fields = [income.statDate, income.pubDate] + [_b.getattr(income, name) for name in numeric_fields]
    blocks = []
    for start in _b.range(0, _b.len(codes), INCOME_BATCH_SIZE):
        batch = codes[start:start + INCOME_BATCH_SIZE]
        frame = get_history_fundamentals(batch, fields, watch_date=asof.date(), count=count,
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
    quarters = _income_history(asof, codes, [REVENUE_FIELD], count=4)
    quarters['sequence'] = quarters.statDate.dt.year * 4 + quarters.statDate.dt.month // 3
    quarterly = quarters.groupby('code')
    consecutive = (quarterly.sequence.max() - quarterly.sequence.min()).eq(3)
    ttm_revenue = quarterly[REVENUE_FIELD].sum().reindex(codes)
    ttm_revenue = ttm_revenue.where(consecutive & quarterly[REVENUE_FIELD].count().eq(4)
                                    & quarterly.statDate.max().reindex(codes).eq(candidates.report_period)
                                    & ttm_revenue.gt(0))

    years = _income_history(asof, codes, [REVENUE_FIELD, PROFIT_FIELD], count=3, annual=True)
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


def _profit_changes(asof, held, values):
    if not held or values.empty:
        return {}
    periods = values.loc[values.index.isin(held), 'report_period'].dropna()
    if periods.empty:
        return {}
    rows = _income_history(asof, periods.index.tolist(), [PROFIT_FIELD], count=6)
    profits = rows.set_index(['code', 'statDate'])[PROFIT_FIELD]
    changes = {}
    for code in periods.index:
        quarter = pd.Period(periods.at[code], freq='Q')
        # 锚定最新可见报告期，缺季时不会拿更早的季报代替。
        current, previous, year_ago, previous_year_ago = (
            profits.get((code, (quarter - lag).end_time.normalize()), np.nan)
            for lag in (0, 1, 4, 5)
        )
        changes[code] = (current - year_ago, (current + previous) - (year_ago + previous_year_ago))
    return changes


def _rank_candidates(asof, codes, held, values):
    ordered = _b.sorted(code for code in codes if pd.notna(values.at[code, 'growth']))
    if not ordered:
        return {}
    closes = history(MOMENTUM_CLOSES, '1d', 'close', security_list=ordered,
                     skip_paused=False, df=True, fq='pre')
    expected = pd.DatetimeIndex(get_trade_days(end_date=asof.date(), count=MOMENTUM_CLOSES)).normalize()
    if (_b.len(expected) != MOMENTUM_CLOSES or not _b.isinstance(closes, pd.DataFrame)
            or not set(ordered) <= set(closes.columns)
            or not pd.DatetimeIndex(closes.index).normalize().equals(expected)):
        raise ValueError('Daily close matrix cutoff does not match T-1')
    closes = closes[ordered]
    prices = closes.apply(pd.to_numeric, errors='coerce').astype(_b.float).values
    vol_window = prices[-VOLATILITY_CLOSES:]
    valid_vol = (np.isfinite(vol_window) & (vol_window > 0)).all(axis=0)
    returns = vol_window[1:, valid_vol] / vol_window[:-1, valid_vol] - 1.0
    volatility = np.full(_b.len(ordered), np.nan)
    volatility[valid_vol] = returns.std(axis=0, ddof=1) * _math.sqrt(250) * 100.0
    entry = (volatility < VOLATILITY_MAX) & values.loc[ordered, 'growth'].gt(GROWTH_MIN).values
    momentum = prices[:-SKIP_RECENT_CLOSES]
    valid = ((np.isfinite(momentum) & (momentum > 0)).all(axis=0)
             & (entry | closes.columns.isin(held)))
    valid_codes = closes.columns[valid]
    if valid_codes.empty:
        return {}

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
    mean_rank = weighted_ranks / _b.sum(RANK_WEIGHTS.values())
    count = _b.len(valid_codes)
    if count == 1:
        score = pd.Series(50.0, index=valid_codes)
    else:
        score = (mean_rank - 1.0) * (100.0 / (count - 1))

    momentum_order = _b.sorted(valid_codes, key=lambda code: (-momentum_pct.at[code], code))
    # 稳定排序让综合分相同的股票沿用纯动量顺序。
    score_order = _b.sorted(momentum_order, key=lambda code: -score.at[code])
    recent = prices[-(TREND_CLOSES + 1):, valid]
    ma20 = recent[1:].mean(axis=0)
    valid_recent = (np.isfinite(recent) & (recent > 0)).all(axis=0)
    # 两期均线共享 19 个收盘价，方向取决于移入价和移出价。
    ma20_pass = valid_recent & ~((recent[-1] < ma20) & (recent[-1] < recent[0]))
    ranks = pd.DataFrame({
        'entry_score': score,
        'momentum_pct': momentum_pct,
        'vol60': volatility[valid],
        'ma20_pass': ma20_pass,
        'entry_eligible': entry[valid] & ma20_pass,
    }).loc[score_order].to_dict(orient='index')
    for rank, code in _b.enumerate(score_order, 1):
        ranks[code]['score_rank'] = rank
    return ranks


def _audit_error(source, error):
    if source not in g.audit_errors:
        log.info('[QM] %s 不完整：%s' % (source, error))
    g.audit_errors.add(source)


def _audit_decisions(signal, fresh, actions):
    held, ranks, values = signal['held'], signal['ranks'], signal['values']
    fresh_ranks = {code: rank for rank, code in _b.enumerate(fresh, 1)}
    day = g.last_signal_day.date()
    for code in _b.sorted(held | set(fresh) | set(actions)):
        ranking = ranks.get(code, {})
        if code in actions:
            decision, reason, paired = actions[code]
        elif code not in held:
            decision, reason, paired = 'watch', '', ''
        else:
            decision, paired = 'hold', ''
            if not ranking:
                reason = 'rank_unavailable'
            elif ranking['score_rank'] <= HOLD_RANK_LIMIT:
                reason = 'within_hold_rank'
            else:
                reason = 'no_executable_replacement'
        financials = values.loc[code] if code in values.index else {}
        quarter, half_year = signal['changes'].get(code, (None, None))
        g.audit_rows['decisions'].append((day, signal['asof'].date(), code,
            ranking.get('score_rank'), ranking.get('entry_score'), fresh_ranks.get(code),
            ranking.get('momentum_pct'), financials.get('roe'), financials.get('growth'),
            financials.get('pe_used'), financials.get('pb_ratio'), ranking.get('vol60'),
            ranking.get('ma20_pass'), quarter, half_year, decision, reason, paired))


def _update_exits(held, passed, failed, changes):
    pending = {}
    for code in held:
        quality, profit_down = g.exit_pending.get(code, ('', False))
        if code in passed or code in failed:
            quality = failed.get(code, '')
        quarter, half_year = changes.get(code, (np.nan, np.nan))
        if quarter >= 0 or half_year >= 0:
            profit_down = False
        elif quarter < 0 and half_year < 0:
            profit_down = True
        if quality or profit_down:
            pending[code] = quality, profit_down
    g.exit_pending = pending


def _industry_available(code, held, industries):
    industry = industries.get(code)
    return (industry and _b.all(industries.get(other) for other in held)
            and _b.sum(industries[other] == industry for other in held) < INDUSTRY_CAP)


def on_signal(context):
    today = pd.Timestamp(context.current_dt).normalize()
    if g.last_signal_day == today:
        return
    g.last_signal_day, g.signal = today, None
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

    market_complete = True
    try:
        passed, failed, values = _quality(asof, universe, universe | held, held)
    except Exception as exc:
        _audit_error('全市场快照', exc)
        market_complete = False
        try:
            passed, failed, values = _quality(asof, universe, held, held)
        except Exception as held_exc:
            _audit_error('持仓快照', held_exc)
            return
    try:
        changes = _profit_changes(asof, held, values)
    except Exception as exc:
        _audit_error('单季归母利润历史', exc)
        changes = {}
    _update_exits(held, passed, failed, changes)

    ranks, industries = {}, {}
    if market_complete:
        try:
            ranks = _rank_candidates(asof, passed - set(g.exit_pending), held, values)
            entries = {code for code, rank in ranks.items() if rank['entry_eligible']}
            if entries:
                codes = entries | held
                data = get_industry(_b.sorted(codes), date=asof)
                industries = {code: ((data.get(code) or {}).get('sw_l1') or {}).get('industry_code')
                              for code in codes}
        except Exception as exc:
            _audit_error('排名或行业快照', exc)
    g.signal = dict(asof=asof, held=held, values=values, changes=changes, ranks=ranks, industries=industries)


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


def _occupied(context):
    orders = get_open_orders().values()
    return (_held(context) | {order.security for order in orders if order.is_buy},
            {order.security for order in orders})


def _buy_shares(budget, cash, price):
    estimated = price * (1 + SLIPPAGE_SPREAD / 2)
    affordable = _b.min(cash / (estimated * (1 + COMMISSION)), (cash - MIN_COMMISSION) / estimated)
    return _b.max(0, _b.int(_b.min(budget / price, affordable) // 100) * 100)


def _sell_confirmed_exits(context, quotes, actions):
    open_codes = {order.security for order in get_open_orders().values()}
    for code in _b.sorted(_held(context) & set(g.exit_pending)):
        quality, profit_down = g.exit_pending[code]
        reason = '|'.join(_b.filter(None, (quality, 'profit_contraction' if profit_down else '')))
        actions[code] = ('sell_plan', reason, '')
        pos = context.portfolio.positions[code]
        if (code not in open_codes and pos.closeable_amount > 0
                and _tradable_price(quotes, code, buying=False) is not None):
            _order_target(code, _b.max(0, pos.total_amount - pos.closeable_amount))
    held = _held(context)
    g.exit_pending = {code: reason for code, reason in g.exit_pending.items() if code in held}


def _fresh_portfolio(buy_prices, industries):
    fresh = []
    for code in buy_prices:
        if _industry_available(code, fresh, industries):
            fresh.append(code)
            if _b.len(fresh) == MAX_HOLDINGS:
                break
    return fresh


def _fill_vacancies(context, buy_prices, industries, budget, actions):
    occupied, open_codes = _occupied(context)
    for code, price in buy_prices.items():
        if _b.len(occupied) >= MAX_HOLDINGS:
            break
        if code in occupied or code in open_codes or not _industry_available(code, occupied, industries):
            continue
        shares = _buy_shares(budget, context.portfolio.available_cash, price)
        if shares >= 100:
            actions[code] = ('buy_plan', 'vacancy', '')
            _order_target(code, shares)
            occupied, open_codes = _occupied(context)


def _replace_positions(context, quotes, signal, buy_prices, fresh, budget, actions):
    portfolio = context.portfolio
    ranks, industries = signal['ranks'], signal['industries']
    occupied, open_codes = _occupied(context)
    weak = signal['held'] & set(ranks)
    worst_first = _b.sorted(weak, key=lambda code: ranks[code]['score_rank'], reverse=True)
    for old in worst_first:
        if ranks[old]['score_rank'] <= HOLD_RANK_LIMIT:
            break
        if old not in occupied or old in open_codes or old in actions:
            continue
        pos = portfolio.positions[old]
        if pos.closeable_amount < pos.total_amount or _b.getattr(pos, 'locked_amount', 0) > 0:
            continue
        price = _tradable_price(quotes, old, buying=False)
        if price is None:
            continue
        sale_value = pos.total_amount * price * (1 - SLIPPAGE_SPREAD / 2)
        sale_fees = sale_value * g.sell_tax + _b.max(MIN_COMMISSION, sale_value * COMMISSION)
        cash_after_sale = portfolio.available_cash + sale_value - sale_fees
        remaining = occupied - {old}
        for new in fresh:
            if (new not in occupied and new not in open_codes and new not in actions
                    and ranks[new]['entry_score'] > ranks[old]['entry_score']
                    and _industry_available(new, remaining, industries)
                    and _buy_shares(budget, cash_after_sale, buy_prices[new]) >= 100):
                break
        else:
            continue

        actions[old] = ('sell_plan', 'rank_replacement', new)
        _order_target(old, 0)
        occupied, open_codes = _occupied(context)
        shares = _buy_shares(budget, portfolio.available_cash, buy_prices[new])
        # 部分成交仍占原仓位。若这一对未能完成，剩余换仓等明天重新排名。
        if old in occupied or _b.len(occupied) >= MAX_HOLDINGS or shares < 100:
            break
        actions[new] = ('buy_plan', 'rank_replacement', old)
        _order_target(new, shares)
        occupied, open_codes = _occupied(context)
        if new not in occupied:
            break


def on_open(context):
    today = pd.Timestamp(context.current_dt).normalize()
    if g.last_execution_day == today:
        return
    g.last_execution_day = today
    _set_costs(context)
    signal, g.signal = g.signal, None
    if g.last_signal_day != today:
        signal = None
    if signal is None and not g.exit_pending:
        return
    try:
        quotes = get_current_data()
    except Exception as exc:
        _audit_error('执行行情', exc)
        return
    actions = {}
    budget = context.portfolio.total_value / MAX_HOLDINGS
    _sell_confirmed_exits(context, quotes, actions)
    if signal is None:
        return

    industries = signal['industries']
    buy_prices = {}
    for code, rank in signal['ranks'].items():
        if rank['entry_eligible'] and industries.get(code):
            price = _tradable_price(quotes, code, buying=True)
            if price is not None and price * 100 <= budget:
                buy_prices[code] = price
    fresh = _fresh_portfolio(buy_prices, industries)
    _fill_vacancies(context, buy_prices, industries, budget, actions)
    if fresh:
        _replace_positions(context, quotes, signal, buy_prices, fresh, budget, actions)
    _audit_decisions(signal, fresh, actions)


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
            code = order.security if order is not None else _b.getattr(trade, 'security', '')
            side = ('buy' if order.is_buy else 'sell') if order is not None else ''
            g.audit_rows['trades'].append((day, trade.time, trade_id, trade.order_id,
                code, side, trade.amount, trade.price))
    except Exception as exc:
        _audit_error('成交记录', exc)


def on_strategy_end(context):
    for kind, columns in AUDIT_COLUMNS.items():
        filename = '%s_%s.csv' % (OUTPUT_PREFIX, kind)
        rows = g.audit_rows[kind]
        try:
            write_file(filename, pd.DataFrame(rows, columns=columns).to_csv(index=False))
            log.info('[QM] %s：%d 行' % (filename, _b.len(rows)))
        except Exception as exc:
            _audit_error(filename, exc)
    if g.audit_errors:
        log.info('[QM] 需复核：%s' % '、'.join(_b.sorted(g.audit_errors)))
