"""与 V0 函数组装，平台只记录当日截面和前收、开盘、收盘的相对价格。"""
from io import BytesIO

FIELDS = (
    'kind', 'date', 'code', 'asof', 'series_start', 'universe', 'stocks', 'reports',
    'state', 'reason', 'report_period', 'published', 'growth', 'roe', 'market_cap',
    'pe_ratio', 'normalized_pe', 'pe_used', 'pb_ratio', 'industry',
    'pe_months', 'pe_history_pct', 'pe_blocked',
    'momentum_pct', 'vol60', 'ma20_gap', 'ma20_slope', 'ma20_pass',
    'score_rank', 'entry_score', 'momentum_score', 'growth_score', 'roe_score',
    'pe_score', 'pb_score', 'paused', 'buyable', 'sellable', 'carry',
    'open_ratio', 'close_ratio',
)


def _audit_error(source, error):
    raise ValueError('%s: %s' % (source, error))


def _record_prices(closes, volatility):
    # 高波动、停牌股保留原始量；它们不进入 V0 名次分母。
    window = closes.iloc[-TREND_CLOSES-1:]
    ma = window.iloc[1:].mean(skipna=False)
    momentum = closes.iloc[:-SKIP_RECENT_CLOSES]
    valid = (momentum > 0).all() & np.isfinite(momentum).all()
    g.raw = pd.DataFrame({
        'vol60': volatility,
        'momentum_pct': ((momentum.iloc[-1] / momentum.iloc[0] - 1) * 100).where(valid),
        'ma20_gap': window.iloc[-1] / ma - 1,
        'ma20_slope': (window.iloc[-1] - window.iloc[0]) / TREND_CLOSES / ma,
    }).replace([np.inf, -np.inf], np.nan).to_dict(orient='index')


def _quarter(day):
    return '%04dQ%d' % (day.year, (day.month - 1) // 3 + 1)


def _filename(day):
    return PREFIX + _quarter(day) + '.csv'


def _restore(day, previous):
    if _quarter(day) == _quarter(previous):
        raise ValueError('续跑须从新季度第一个交易日开始')
    content = read_file(_filename(previous))
    if isinstance(content, str):
        content = content.encode('utf-8')
    frame = pd.read_csv(BytesIO(content))
    if frame.date.iloc[-1] != str(previous):
        raise ValueError('上季文件没有覆盖前一交易日')
    last = frame.loc[frame.date == str(previous)]
    meta = last[last.kind == 'day'].iloc[0]
    if len(last) != 1 + meta.stocks + meta.reports:
        raise ValueError('上季末行数不完整')
    g.series_start = meta.series_start
    g.active = set(last.loc[last.carry == 1, 'code'])
    g.waiting = last.loc[(last.carry == 1) & (last.state == 'fail')].set_index('code').reason.to_dict()


def _flush():
    if not g.rows:
        return
    name = _filename(g.last)
    data = pd.DataFrame(g.rows, columns=FIELDS)
    write_file(name, data.to_csv(index=False, float_format='%.12g'))
    log.info('[QM pool] %s %d rows through %s' % (name, len(data), g.last))
    g.rows = []


def _reports(values):
    # 先保存全市场首次可见及变化的财报，供本地重建新入池前的历史。
    frame = values.loc[values.report_period.notna(), ['report_period', 'published', 'growth']]
    previous = g.financials.reindex(index=frame.index, columns=frame.columns)
    same = frame.eq(previous) | (frame.isna() & previous.isna())
    changed = frame.loc[~same.all(axis=1)]
    g.financials = frame.copy()
    return [dict(row, kind='report', code=code) for code, row in changed.to_dict(orient='index').items()]


def collect(context):
    day = pd.Timestamp(context.current_dt).date()
    days = get_trade_days(end_date=day, count=2)
    if len(days) != 2 or pd.Timestamp(days[-1]).date() != day:
        raise ValueError('交易日历异常')
    asof = pd.Timestamp(days[0]).normalize()
    if g.pending is not None or (g.last is not None and g.last != asof.date()):
        raise ValueError('前一交易日未完成')
    if g.last is None:
        g.series_start = str(day)
        if RESUME:
            _restore(day, asof.date())
    elif _quarter(day) != _quarter(g.last):
        _flush()
    universe = {c for c in get_all_securities(['stock'], date=day).index if c[:2] in ('60', '00')}
    if not universe:
        raise ValueError('主板范围为空')
    passed, failed, values = _quality(asof, universe, universe | g.active, g.active)
    for field in ('roe', 'growth', 'pb_ratio', 'market_cap'):
        if not values[field].notna().any():
            raise ValueError('全市场字段缺失 ' + field)
    reports = _reports(values)
    g.raw = {}
    _, ranks = _rank_entries(asof, passed, values)
    # 借用 V3 的原始月份及分位计算，忽略过滤结果。包括未入榜和未过 MA20 的股票。
    history_tags = {code: {} for code in passed}
    if passed:
        if not values.pe_ratio.notna().any():
            raise ValueError('全市场 TTM PE 缺失')
        _history_filter(asof, sorted(passed), history_tags, values.pe_ratio)
    codes = sorted(passed | g.active)
    sectors = get_industry(sorted(passed), date=asof.date()) if passed else {}
    stocks = []
    details = values.reindex(codes).to_dict(orient='index')
    for code in codes:
        if code in passed:
            g.waiting.pop(code, None)
        elif code in failed:
            g.waiting.setdefault(code, failed[code])
        elif code in g.waiting:
            # 沿用已确认的退出指令，未知数据不能取消它。
            failed[code] = g.waiting[code]
        state = 'pass' if code in passed else ('fail' if code in failed else 'unknown')
        row = dict(details[code], kind='stock', code=code, state=state,
                   reason=failed.get(code, ''))
        row.update(g.raw.get(code, {}))
        row.update(ranks.get(code, {}))
        if code in passed:
            row.update(history_tags[code])
            row['pe_blocked'] = int(row['pe_blocked'])
        if code in ranks:
            row['ma20_pass'] = int(row['ma20_pass'])
        elif pd.notna(row.get('ma20_gap')) and pd.notna(row.get('ma20_slope')):
            row['ma20_pass'] = int(not (row['ma20_gap'] < 0 and row['ma20_slope'] < 0))
        row['industry'] = ((sectors.get(code) or {}).get('sw_l1') or {}).get('industry_code')
        stocks.append(row)
    meta = dict(kind='day', asof=str(asof.date()), series_start=g.series_start,
                stocks=len(stocks), reports=len(reports), universe=len(universe))
    g.pending = (day, meta, reports, stocks)


def _bars(day, asof, codes):
    if not codes:
        return {}
    fields = ['open', 'close', 'paused', 'high_limit', 'low_limit']
    frame = get_price(codes, end_date=str(day), count=2, frequency='daily', fields=fields,
                      fq='pre', skip_paused=False, panel=False)
    if frame is None or frame.empty or not set(fields + ['time', 'code']) <= set(frame.columns):
        raise ValueError('缺少日行情长表 %s' % day)
    dates = pd.to_datetime(frame.time).dt.date
    if set(dates) != {pd.Timestamp(asof).date(), day} or frame.duplicated(['time', 'code']).any():
        raise ValueError('收盘行情日期或代码重复 %s' % day)
    current = frame.loc[dates == day].set_index('code')
    # 同一请求、同一复权基准，不能跨日直接相除两次请求的收盘价。
    current['prev'] = frame.loc[dates != day].set_index('code').close
    return current.to_dict(orient='index')


def after_trading_end(context):
    day, meta, reports, stocks = g.pending
    if day != pd.Timestamp(context.current_dt).date():
        raise ValueError('收盘时间不匹配')
    removed = 'not_in_mainboard_universe'
    bars = _bars(day, meta['asof'], [r['code'] for r in stocks if r['reason'] != removed])
    active = set()
    for row in stocks:
        bar = bars.get(row['code'], {})
        prev, price, close, high, low = [bar.get(k, np.nan) for k in
                                         ('prev', 'open', 'close', 'high_limit', 'low_limit')]
        paused = bar.get('paused')
        tradable = (pd.notna(paused) and not paused and high > low > 0 and price > 0)
        row.update(paused=paused, buyable=int(tradable and price < high - LIMIT_PAD),
                   sellable=int(tradable and price > low + LIMIT_PAD))
        if prev > 0:
            if price > 0:
                row['open_ratio'] = price / prev
            if close > 0:
                row['close_ratio'] = close / prev
        carry = row['state'] != 'fail' or (not row['sellable'] and row['reason'] != removed)
        row['carry'] = int(carry)
        if carry:
            active.add(row['code'])
    g.active = active
    g.waiting = {code: reason for code, reason in g.waiting.items() if code in active}
    for row in [meta] + reports + stocks:
        row['date'] = str(day)
        g.rows.append(tuple(row.get(field) for field in FIELDS))
    g.last, g.pending, g.raw = day, None, {}


def on_strategy_end(context):
    if g.pending is not None:
        raise ValueError('收盘数据未完成')
    _flush()


def initialize(context):
    set_option('use_real_price', True)
    set_option('avoid_future_data', True)
    set_benchmark('000906.XSHG')
    g.active, g.waiting, g.rows, g.last, g.pending = set(), {}, [], None, None
    MONTHLY_PE.clear()
    g.financials = pd.DataFrame()
    run_daily(collect, time='08:00')
    log.info('[QM pool] pandas=%s numpy=%s resume=%s' % (pd.__version__, np.__version__, RESUME))
