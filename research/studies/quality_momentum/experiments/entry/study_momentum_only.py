"""只改变动量分能否替代新仓波动率门槛？V0 同池回放和扣非 V1.2 当日重排。"""
from collections import Counter
import json

import numpy as np
import pandas as pd

from ..lifecycle.review_lifecycle import BASE, choose
from .study_downside_volatility import KEY, LIFE, PRICES, RETURNS, ROOT, load, replay, swaps
from .study_prebuy_drawdown import pairs
from .study_vol_prices import adjusted_prices, matrices, snapshot

OUT = ROOT / 'momentum_only'
DISCOUNTS = ('budget', 'scaled', 'zero')
RULES = ('gated', 'raw', 'risk', 'trend', 'joint') + DISCOUNTS
FUND = ['roe', 'growth', 'pe_used', 'pb_ratio']
HORIZONS = [252, 126, 63]


def history_prices():
    """初始窗口中三只股票停牌，用窗口开始前最后可见收盘补齐。"""
    p = pd.read_csv(PRICES / 'hfq_close.csv', index_col=0)
    # AD 补查 2014-01-01 至 2015-02-16。停牌前末次报价至复牌间无除权。
    # 固定这三条已知收盘价，清理研究结果后仍能从 vol_prices 离线还原。
    if p.index[0] != '2014-12-01':
        raise ValueError('历史矩阵起始日变化，需核对跨期停牌')
    for code, prior, first, resumed in (
        ('000413', 7.67, '2015-01-28', 8.44),    # 2014-11-24
        ('002050', 13.57, '2015-01-27', 14.93),  # 2014-10-24
        ('002437', 23.75, '2015-01-26', 26.13),  # 2014-11-20
    ):
        if p[code].first_valid_index() != first or not np.isclose(p.at[first, code], resumed):
            raise ValueError(f'{code} 复牌报价变化，需核对复权基准')
        p.loc[p.index < first, code] = prior
    return p.ffill(limit_area='inside')


def features(prices, candidates):
    """asof 是已收盘的最后交易日。三个动量窗口都跳过 21 天。"""
    t = prices.index.get_indexer(candidates['asof'])
    j = prices.columns.get_indexer(candidates.code.str[:6])
    if (t < 252).any() or (j < 0).any():
        raise ValueError('代码或价格日期不完整')
    p = prices.to_numpy()
    f = pd.DataFrame(index=candidates.index)
    for n in HORIZONS:
        f[f'm{n}'] = 100 * (p[t-21, j] / p[t-n, j] - 1)
    ret = prices.pct_change(fill_method=None)
    f['sigma231'] = ret.rolling(231).std(ddof=1).to_numpy()[t-21, j] * np.sqrt(250) * 100
    f['vol'] = ret.rolling(60).std(ddof=1).to_numpy()[t, j] * np.sqrt(250) * 100
    for n in [20, 60, 120]:
        f[f'past{n}'] = 100 * (p[t, j] / p[t-n, j] - 1)
    f['dd60'] = 100 * (p[t, j] / prices.rolling(61).max().to_numpy()[t, j] - 1)
    if not np.isfinite(f.to_numpy()).all():
        raise ValueError('不能用缺失收益缩小某一组的候选池')
    return f


def joint_wins(trend, vol):
    """同时比对方趋势强、近 60 日波动小才记一次。"""
    return ((trend[:, None] > trend[None, :]) & (vol[:, None] < vol[None, :])).sum(axis=1)


def discount_rank(rank, vol, vol_rank, count, rule, limit):
    """直接缩放 0 到 100 的动量分。换算回名次的原点是 1，不再重排该因子。"""
    if rule == 'budget':
        multiplier = (limit / vol.clip(lower=limit)) ** 2
    elif rule == 'scaled':
        multiplier = (count - vol_rank) / np.maximum(1, count - 1)
    elif rule == 'zero':
        # 边界诊断，保留全榜，观察其余四项能否独立把股票推上补位席。
        multiplier = (vol < limit).astype(float)
    else:
        raise ValueError(rule)
    return 1 + (rank - 1) * multiplier


def momentum_signals(x):
    f = pd.DataFrame(index=x.index)
    f['raw'] = x.m252
    f['risk'] = x.m252.div(x.sigma231.where(x.sigma231 > 0)).fillna(0.)
    periods = [f'm{n}' for n in HORIZONS]
    f['trend'] = x.groupby('date')[periods].rank(method='average').sum(axis=1)
    counts = np.zeros(len(x), dtype=int)
    trend, vol = f.trend.to_numpy(), x.vol.to_numpy()
    for pos in x.groupby('date', sort=False).indices.values():
        counts[pos] = joint_wins(trend[pos], vol[pos])
    f['joint'] = counts
    return f


def rank_scores(x):
    """每个分组内先取横截面名次；动量占 2/6，另四项各占 1/6。"""
    numeric = FUND + ['vol', 'm252', 'm126', 'm63', 'sigma231']
    if (x[KEY].isna().any().any() or x.duplicated(KEY).any() or not x.index.is_unique
            or not np.isfinite(x[numeric].to_numpy()).all() or (x[['vol', 'sigma231']] < 0).any().any()):
        raise ValueError('排名行缺字段或重复')
    signals = momentum_signals(x)
    result = signals.add_prefix('input_')
    for rules, sample in [(RULES[1:], x), (('gated',), x[x.vol < 35])]:
        values = sample[FUND].copy()
        values[['pe_used', 'pb_ratio']] *= -1
        base = values.groupby(sample.date).rank().sum(axis=1)
        count = sample.groupby('date').code.transform('size')
        vol_rank = sample.groupby('date').vol.rank()
        for rule in rules:
            value = signals.loc[sample.index, rule if rule in signals else 'raw']
            rank = value.groupby(sample.date).rank(method='average')
            if rule in DISCOUNTS:
                rank = discount_rank(rank, sample.vol, vol_rank, count, rule, 35.)
                value = rank
            weight = (base + 2 * rank) / 6
            order = sample[KEY].assign(points=weight, strength=value).sort_values(
                ['date', 'points', 'strength', 'code'], ascending=[True, False, False, True])
            result[rule] = order.groupby('date').cumcount() + 1
            for label, series in [('momentum', rank), ('score', weight)]:
                result[f'{rule}_{label}'] = ((series-1)*100 / (count-1).clip(lower=1)).where(count > 1, 50)
    if result[list(RULES[1:])].isna().any().any():
        raise ValueError('全榜对照组缺排名')
    return result


def current_ranks():
    # 复用 110 只的财务信息，用累计复权后的收盘重算全部价格指标。
    from src.quality_pool import screener
    fund = snapshot()
    cl, mult = matrices(fund.index)
    p = adjusted_prices(cl, mult).tail(253)
    if not (len(p) == 253 and p.index[-1] == '2026-12-25' and (p > 0).all().all()):
        raise ValueError('快照价格不完整')
    stocks = list(fund.index)
    normal, scores = screener.rank_pool(stocks, p, fund)
    x = fund[['name','roe_deduct_ttm_pct','adjusted_yoy_pct','pe_used','pb']].rename(
        columns={'roe_deduct_ttm_pct': 'roe', 'adjusted_yoy_pct': 'growth', 'pb': 'pb_ratio'})
    x = x.assign(date=p.index[-1], asof=p.index[-1], code=x.index).reset_index(drop=True)
    x['ma20_pass'] = ~x.code.isin(screener.entry_trend_blocked(stocks, p))
    x = x.join(features(p, x))
    x = x.join(rank_scores(x))
    check = x.dropna(subset=['gated']).sort_values('gated')
    if normal != check.code.tolist() or not np.allclose(
            check.gated_score, [scores[c]['entry_score'] for c in normal]):
        raise ValueError('未能复原账户版排名')
    for rule in RULES:
        x[rule+'_after_ma20'] = x[rule].where(x.ma20_pass).rank().astype('Int64')
    return x.sort_values('raw')


def current():
    x = current_ranks()
    x.to_csv(OUT/'v12_ranks.csv', index=False, encoding='utf-8-sig')
    print(x[['name', 'vol', 'ma20_pass', *RULES]].head(12).round(2).to_string(index=False))
    for rule in RULES:
        print(rule, x[x.ma20_pass].nsmallest(6, rule).name.tolist())
    return x


def fixed_picks(x, trades, *, rules=RULES):
    """固定原版成交前已知旧仓和当日卖出，按每组全榜选择相同空位数。"""
    sample = pd.read_csv(LIFE / 'refill_samples.csv', usecols=KEY + RETURNS +
                         ['episode', 'days', 'mae', 'exit_reason', 'end_date'])
    pool = x[x.date.isin(sample.date)].merge(sample, how='left', on=KEY, validate='1:1')
    days = dict(list(pool.groupby('date')))
    held, picks = set(), []
    for date, fills in trades.groupby('date'):
        held.difference_update(fills.loc[fills.side == 'sell', 'code'])
        buys = set(fills.loc[fills.side == 'buy', 'code'])
        if not buys:
            continue
        day = days[date]
        old = day[day.code.isin(held)]
        if len(old) != len(held) or old.industry.isna().any():
            raise ValueError(f'{date} 无法复原旧仓行业')
        counts = Counter(old.industry)
        free = day[day.tradable & ~day.code.isin(held)]
        for rule in ('score_rank', 'post') + rules:
            eligible = free.dropna(subset=[rule]).sort_values(rule)
            if eligible.industry.isna().any():
                raise ValueError(f'{date} 缺失候选行业')
            pick = choose(eligible, counts, len(buys))
            if pick.episode.isna().any() or (rule == 'score_rank' and set(pick.code) != buys):
                raise ValueError(f'{date} 无法复原补位')
            picks.append(pick.assign(rule=rule, selected_rank=pick[rule]))
        held.update(buys)
    return pd.concat(picks, ignore_index=True)


def swap_comparison(picks, *, rules=RULES, baselines=('gated', 'raw', 'post')):
    tables, results = [], []
    for old in baselines:
        for rule in rules:
            if old == rule:
                continue
            delta = swaps(picks, old, rule)
            if delta.empty:
                continue
            delta = delta.rename(columns={'old_momentum_pct': 'old_jq_momentum_pct',
                                          'new_momentum_pct': 'new_jq_momentum_pct'})
            tables.append(delta.assign(base=old, rule=rule))
            for h in RETURNS:
                valid = delta.dropna(subset=['delta_'+h])
                by_day = valid.groupby('date')[['old_'+h, 'new_'+h, 'delta_'+h]].mean()
                gap = by_day['delta_'+h]
                first = valid.drop_duplicates('new_episode').groupby('date')['delta_'+h].mean()
                complete = valid[valid.old_missing_closes61.eq(0) & valid.new_missing_closes61.eq(0)]
                results.append(dict(base=old, rule=rule, swaps=len(delta), horizon=h,
                                    n=len(valid), dates=len(gap), wins=gap.gt(0).sum(),
                                    old=by_day['old_'+h].mean(), new=by_day['new_'+h].mean(),
                                    gap=gap.mean(), median=gap.median(), first_gap=first.mean(),
                                    before_2026=gap[gap.index < '2026'].mean(),
                                    no_gaps61=complete.groupby('date')['delta_'+h].mean().mean()))
    return pd.concat(tables, ignore_index=True), pd.DataFrame(results)


def compare_picks(picks):
    changes, report = swap_comparison(picks)
    changes.to_csv(OUT/'swaps.csv', index=False)
    selection_cases(picks, changes)
    report.to_csv(OUT/'swap_summary.csv', index=False)
    print(report[(report.horizon == 'r60') & (report.base == 'gated')].round(4).to_string(index=False))


def selection_cases(picks, changes):
    """以全榜后过滤为对照，只考察高波股进入候选带来的变化。"""
    post = changes[changes.base.eq('post')]
    source = post[post.rule.eq('raw')].copy()
    rows = picks[picks.rule.eq('raw') & picks.vol.ge(35)]
    columns = ['past20', 'past60', 'past120', 'dd60', 'm252'] + list(RULES[1:])
    cases = source.merge(rows[KEY + columns], left_on=['date', 'new_code'], right_on=KEY,
                         validate='1:1', how='left')
    if len(cases) != len(rows) or cases.code.isna().any() or not cases.newly_allowed.all():
        raise ValueError('原动量的换入股须全部来自高波股')
    cases['single'] = ~cases.date.duplicated(keep=False)
    cases['rising'] = cases[['past20', 'past60', 'past120']].gt(0).all(axis=1)
    cases['near_high'] = (cases.past60 > 0) & (cases.dd60 > -10)
    cases['falling'] = (cases.past60 <= 0) & (cases.dd60 <= -10)
    for rule in RULES[1:]:
        keep = picks.loc[picks.rule.eq(rule), KEY]
        cases['kept_'+rule] = pd.MultiIndex.from_frame(cases[KEY]).isin(pd.MultiIndex.from_frame(keep))
    cases.to_csv(OUT / 'high_cases.csv', index=False)
    summaries = []
    for group in ('all', 'rising', 'near_high', 'falling'):
        part = cases if group == 'all' else cases[cases[group]]
        for split, sample in [('all', part), ('single', part[part.single]),
                              ('first', part.drop_duplicates('new_episode')),
                              ('before_2026', part[part.date < '2026'])]:
            valid = sample.dropna(subset=['delta_r60'])
            daily = valid.groupby('date')[['old_r60', 'new_r60', 'delta_r60']].mean()
            summaries.append(dict(group=group, sample=split, picks=len(sample), valid=len(valid),
                                  days=len(daily), wins=daily.delta_r60.gt(0).sum(),
                                  old=daily.old_r60.mean(), new=daily.new_r60.mean(),
                                  gap=daily.delta_r60.mean(), median=daily.delta_r60.median()))
    pd.DataFrame(summaries).to_csv(OUT / 'high_summary.csv', index=False)

    # 两组低波股顺序不变。并列列出原动量、归零后的分数和顺延结果。
    zero = post[post.rule.eq('zero')].copy()
    for prefix, rule in [('old', 'post'), ('new', 'zero')]:
        fields = KEY + ['raw', 'raw_score', 'zero', 'zero_score', 'm252', 'past60', 'dd60'] + FUND
        detail = picks.loc[picks.rule.eq(rule), fields].rename(
            columns={c: prefix + '_' + c for c in fields if c != 'date'})
        zero = zero.merge(detail, on=['date', prefix + '_code'], validate='1:1', how='left')
    if (not zero.newly_allowed.all() or zero.new_zero_score.isna().any()
            or zero.old_zero_score.isna().any()):
        raise ValueError('归零诊断出现非高波换入或缺失分数')
    zero.to_csv(OUT / 'zero_cases.csv', index=False)


def diagnostics(x, orders, picks, *, rules=RULES, out=OUT):
    attrs = ['vol', 'm252', 'm126', 'm63', 'past60', 'dd60', 'missing_closes61']
    features_at_buy = x[KEY + attrs + list(rules) + FUND]
    rounds = []
    stats = []
    for rule, group in orders.groupby('rule'):
        t = pairs(group).merge(features_at_buy, on=KEY, how='left', validate='1:1')
        if t.vol.isna().any():
            raise ValueError(f'{rule} 缺少入场观察')
        t['high'] = t.vol.ge(35)
        # replay 的金额已含滑点，逐笔补齐双边佣金及印花税。
        cost = t.amount + (t.amount * .00025).clip(lower=5)
        tax = np.where(t.date_exit.fillna('') >= '2023-08-28', .0005, .001)
        net = t.amount_exit * (1-tax) - (t.amount_exit * .00025).clip(lower=5)
        t['net_return'] = net / cost - 1
        t['net_pnl'] = net - cost
        rounds.append(t.assign(rule=rule))
        picked = picks[picks.rule == rule]
        done = t[t.net_return.notna()]
        stats.append(dict(rule=rule, fixed_high=picked.vol.ge(35).sum(), fixed_buys=len(picked),
                          buys=len(t), high=t.high.sum(), mean_vol=t.vol.mean(),
                          closed=len(done), deep_loss=done.net_return.le(-.2).sum(),
                          big_win=done.net_return.ge(.5).sum(), closed_high=done.high.sum(),
                          deep_loss_high=(done.high & done.net_return.le(-.2)).sum(),
                          big_win_high=(done.high & done.net_return.ge(.5)).sum(),
                          below_peak10=t.dd60.le(-10).sum()))
    pd.concat(rounds).to_csv(out/'rounds.csv', index=False)
    portfolio = pd.read_csv(out/'replay_summary.csv')
    report = portfolio.merge(pd.DataFrame(stats), on='rule', validate='1:1')
    report.to_csv(out/'summary.csv', index=False)
    print(report.round(4).to_string(index=False))
    by_day = []
    for rule in rules:
        free = x.loc[x.tradable & x[rule].notna()].sort_values(['date', rule])
        top = free.groupby('date').head(6)
        daily = top.assign(high=top.vol.ge(35)).groupby('date').agg(
            count=('code','size'), high=('high','sum'), first_high=('high','first'))
        by_day.append(daily.assign(rule=rule))
    pd.concat(by_day).to_csv(out/'top6_daily.csv')


def refresh_report():
    """将本次 CSV 嵌入同目录的快照页，允许通过 file:// 离线筛选。"""
    path = OUT / 'index.html'
    if not path.exists():
        return
    page = path.read_text(encoding='utf-8')
    marker = '<script id="payload" type="application/json">'
    if page.count(marker) != 1:
        raise ValueError('找不到唯一的报告数据块')
    start = page.index(marker) + len(marker)
    end = page.index('</script>', start)
    rank_cols = ['code', 'name', 'ma20_pass', 'vol', 'past60', *RULES]
    for rule in RULES:
        rank_cols.extend([rule + suffix for suffix in ('_after_ma20', '_score', '_momentum')])
    common = ['date', 'new_code', 'old_code', 'new_ad_vol60', 'new_return60',
              'new_r60', 'old_r60', 'delta_r60']
    datasets = {
        'stocks': pd.read_csv(OUT / 'v12_ranks.csv', usecols=rank_cols, dtype={'code': str}),
        'stats': pd.read_csv(OUT / 'summary.csv').set_index('rule'),
        'cases': pd.read_csv(OUT / 'high_cases.csv', usecols=common + ['raw', 'zero', 'rising', 'near_high']),
        'zero': pd.read_csv(OUT / 'zero_cases.csv', usecols=common + ['new_raw', 'new_zero']),
    }
    payload = {name: json.loads(frame.to_json(orient='index' if name == 'stats' else 'records'))
               for name, frame in datasets.items()}
    encoded = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).replace('<', r'\u003c')
    path.write_text(page[:start] + encoded + page[end:], encoding='utf-8')


def run():
    OUT.mkdir(exist_ok=True)
    current()
    x = historical()
    trades = pd.read_csv(ROOT / 'jq' / (BASE + 'trades.csv'))
    picks = fixed_picks(x, trades)
    picks.to_csv(OUT/'picks.csv', index=False)
    compare_picks(picks)
    orders = replay(x, trades, rules=('score_rank', 'post') + RULES, out=OUT)
    diagnostics(x, orders, picks)
    refresh_report()


def historical():
    x = load()
    eligible = x.ad_vol60.notna()
    pool = x.loc[eligible, KEY + ['asof'] + FUND].copy()
    prices = history_prices()
    idx = prices.index.get_indexer(pool['asof'])
    if not np.array_equal(prices.index[idx+1], pool.date):
        raise ValueError('历史特征必须在 T-1 截止')
    f = features(prices, pool)
    if not (np.allclose(f.vol, x.loc[eligible, 'ad_vol60'], atol=1e-5)
            and np.allclose(f.past60, x.loc[eligible, 'return60'], atol=1e-5)):
        raise ValueError('历史 60 日价格未对齐')
    pool = pool.join(f)
    ranks = rank_scores(pool)
    # 保留聚宽原始价格与 35% 门槛的原始名次，replay 会核验该组成交。
    x = x.join(f).join(ranks)
    # 诊断对照，全榜打分后才过滤。低波股之间的顺序与 budget 和 zero 一致。
    x['post'] = x.raw.where(x.vol < 35)
    return x


if __name__ == '__main__':
    run()
