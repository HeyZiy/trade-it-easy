"""同日等数量的总波动率与下行波动率比较。仅用本地 V0 历史面板，另列 V1.2 快照。

项目根目录运行 python -m research.studies.quality_momentum.experiments.entry.study_downside_volatility
"""
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

from ..lifecycle.review_lifecycle import BASE, choose

ROOT = Path(__file__).resolve().parents[2] / 'results'
LIFE = ROOT / 'lifecycle'
PRICES = ROOT / 'vol_prices'
OUT = ROOT / 'downside_volatility'
KEY = ['date', 'code']
RETURNS = ['r20', 'r60', 'r120', 'reference_return']
FACTORS = ['momentum_pct', 'roe', 'growth', 'pe_used', 'pb_ratio']


def ranked(x, mask):
    """先截取入围股票，再按 V0 权重重算全榜。"""
    y = x.loc[mask, KEY + FACTORS].copy()
    if y.isna().any().any():
        raise ValueError('排名输入不完整')
    y[['pe_used', 'pb_ratio']] *= -1
    r = y.groupby('date')[FACTORS].rank()
    y['points'] = r.sum(axis=1) + r.momentum_pct
    y = y.sort_values(['date', 'points', 'momentum_pct', 'code'],
                      ascending=[True, False, False, True])
    return y.groupby('date').cumcount() + 1


def rank_both(x):
    # x 按日期、代码排序，同下行波动率按代码打破平局。
    total = x.ad_vol60.lt(35)
    k = total.groupby(x.date).transform('sum')
    down = x.groupby('date').down60.rank(method='first').le(k)
    x['total'] = ranked(x, total)
    x['down'] = ranked(x, down)
    if not x.groupby('date').total.count().equals(x.groupby('date').down.count()):
        raise ValueError('两组入围数量不同')


def load():
    fields = KEY + FACTORS + ['kind', 'state', 'paused', 'vol60', 'score_rank', 'industry',
                             'ma20_pass', 'buyable', 'carry', 'sellable', 'open_ratio', 'close_ratio']
    frames = []
    for path in sorted((LIFE / 'raw').glob('qm_pool_v0_*.csv')):
        raw = pd.read_csv(path, usecols=fields, dtype={'industry': str}, low_memory=False)
        frames.append(raw[raw.kind.eq('stock')])
    x = pd.concat(frames, ignore_index=True).sort_values(KEY)
    v = pd.read_csv(PRICES / 'v0_volatility.csv')
    x = x.merge(v, on=KEY, how='outer', validate='1:1').sort_values(KEY, ignore_index=True)
    valid = x.state.eq('pass') & x.paused.eq(0) & x.momentum_pct.notna() & x.vol60.notna()
    if not (valid.equals(x.ad_vol60.notna()) and valid.equals(x.down60.notna())
            and np.allclose(x.loc[valid, 'vol60'], x.loc[valid, 'jq_vol60'])
            and (x.loc[valid, 'asof'] < x.loc[valid, 'date']).all()):
        raise ValueError('价格面板未能对齐')
    rank_both(x)
    x['tradable'] = x.ma20_pass.eq(1) & x.buyable.eq(1) & x.open_ratio.gt(0)
    return x


def fixed(x, trades):
    """固定 V0 实际旧仓、卖出、补位日与名额，先复原聚宽，再对比两条 AD 规则。"""
    samples = pd.read_csv(LIFE / 'refill_samples.csv', usecols=KEY + RETURNS +
                          ['episode', 'days', 'mae', 'exit_reason', 'end_date'])
    s = x[x.date.isin(samples.date)].merge(samples, how='left', on=KEY, validate='1:1')
    days = dict(list(s.groupby('date')))
    held = set()
    choices = []
    for date, trades_today in trades.groupby('date'):
        held.difference_update(trades_today.loc[trades_today.side.eq('sell'), 'code'])
        buys = set(trades_today.loc[trades_today.side.eq('buy'), 'code'])
        if not buys:
            continue
        day = days[date]
        incumbents = day[day.code.isin(held)]
        assert len(incumbents) == len(held) and incumbents.industry.notna().all()
        counts = Counter(incumbents.industry)
        free = day[day.tradable & ~day.code.isin(held)]
        for rule in ['score_rank', 'total', 'down']:
            order = free[free[rule].notna()].sort_values(rule)
            assert order.industry.notna().all()
            pick = choose(order, counts, len(buys))
            assert pick.episode.notna().all()
            if rule == 'score_rank' and set(pick.code) != buys:
                raise ValueError(f'{date} 未能复原聚宽买入')
            choices.append(pick.assign(rule=rule, selected_rank=pick[rule]))
        held.update(buys)
    return pd.concat(choices, ignore_index=True)


def swaps(choices, old, new):
    rows = []
    for date, day in choices.groupby('date'):
        a, b = day[day.rule.eq(old)], day[day.rule.eq(new)]
        lost, added = a[~a.code.isin(b.code)], b[~b.code.isin(a.code)]
        # 多空位时按各自入选顺序配对，汇总以同日均值为主。
        for (_, left), (_, right) in zip(lost.iterrows(), added.iterrows(), strict=True):
            row = {'date': date}
            for col in ['code', 'episode', 'selected_rank', 'ad_vol60', 'down60', 'return60',
                        'momentum_pct', 'missing_closes61', 'industry', 'days', 'end_date',
                        'exit_reason', 'mae'] + RETURNS:
                row['old_'+col], row['new_'+col] = left[col], right[col]
            for col in RETURNS:
                row['delta_'+col] = right[col] - left[col]
            row['newly_allowed'] = pd.isna(right[old])
            row['newly_blocked'] = pd.isna(left[new])
            rows.append(row)
    return pd.DataFrame(rows)


def monthly(x):
    """月初仅看通过 MA20、开盘可买且准入不同的候选，两侧各自等权。"""
    m = pd.read_csv(LIFE / 'month_samples.csv', usecols=KEY+RETURNS)
    y = m.merge(x[KEY+['tradable', 'total', 'down', 'return60']], on=KEY, validate='1:1')
    y = y[y.tradable & (y.total.notna() != y.down.notna())]
    groups = y.groupby(['date', y.down.notna()])[RETURNS+['return60']].mean()
    return groups.xs(True, level=1).subtract(groups.xs(False, level=1))


def summary(delta):
    print('替换', len(delta), '笔', delta.date.nunique(), '天')
    print(pd.crosstab(delta.newly_allowed, delta.newly_blocked))
    rows = []
    for col in RETURNS:
        y = delta.dropna(subset=['delta_'+col])
        gap = y.groupby('date')['delta_'+col].mean()
        annual = gap.groupby(gap.index.str[:4]).mean()
        rows.append(dict(horizon=col, pairs=len(y), dates=len(gap),
                         old=y.groupby('date')['old_'+col].mean().mean(),
                         new=y.groupby('date')['new_'+col].mean().mean(),
                         mean_gap=gap.mean(), median_gap=gap.median(), wins=(gap>0).sum(),
                         years=len(annual), positive_years=(annual>0).sum()))
    return pd.DataFrame(rows)


def replay(x, trades, *, rules=('score_rank', 'total', 'down'), out=OUT):
    """开盘参考价、连续金额、六仓顺延。买入时分配 1/6，不重置幸存仓权重。"""
    # 直接使用 V0 生命周期中的当日开盘/昨收、收盘/昨收，含复权。
    cash = dict.fromkeys(rules, 1_000_000.)
    positions = {k: {} for k in rules}
    nav, actions = [], []
    for day, block in x.groupby('date'):
        book = {row.code: row for row in block.itertuples()}
        for rule in rules:
            held = positions[rule]
            opening = {c: value * book[c].open_ratio for c, value in held.items()}
            budget = (cash[rule] + sum(opening.values())) / 6
            if not np.isfinite(budget) or budget <= 0:
                raise ValueError(f'{day} 无有效开盘估值')
            for c in list(held):
                bar = book[c]
                if not bar.carry:
                    if bar.sellable != 1 or bar.state != 'fail':
                        raise ValueError(f'{day} {c} 无法还原卖出')
                    tax = .0005 if day >= '2023-08-28' else .001
                    amount = opening[c] * .999
                    cash[rule] += amount * (1-tax) - max(5., amount*.00025)
                    del held[c]
                    actions.append((rule, day, c, 'sell', amount))
                else:
                    held[c] *= bar.close_ratio
            if len(held) < 6:
                counts = Counter(book[c].industry for c in held)
                if any(pd.isna(k) for k in counts):
                    raise ValueError(f'{day} 旧仓行业缺失')
                order = sorted((b for b in book.values() if b.tradable and
                                np.isfinite(getattr(b, rule))), key=lambda b: getattr(b, rule))
                for b in order:
                    if b.code in held or pd.isna(b.industry) or counts[b.industry] >= 2:
                        continue
                    amount = min(budget*1.001, cash[rule]/1.00025, cash[rule]-5.)
                    if amount <= 0:
                        break
                    cash[rule] -= amount + max(5., amount*.00025)
                    held[b.code] = amount/1.001 * b.close_ratio/b.open_ratio
                    counts[b.industry] += 1
                    actions.append((rule, day, b.code, 'buy', amount))
                    if len(held) == 6:
                        break
            equity = cash[rule] + sum(held.values())
            assert np.isfinite(equity) and equity > 0 and cash[rule] >= -.001
            nav.append((day, rule, equity, cash[rule], len(held)))
    path = pd.DataFrame(nav, columns=['date', 'rule', 'equity', 'cash', 'positions'])
    orders = pd.DataFrame(actions, columns=['rule', 'date', 'code', 'side', 'amount'])
    keys = KEY + ['side']
    match = trades[keys].merge(orders.loc[orders.rule.eq('score_rank'), keys],
                               on=keys, how='outer', indicator=True, validate='1:1')
    if not match._merge.eq('both').all():
        raise ValueError(f'原版开盘交易不吻合：{match[match._merge.ne("both")].head()}')
    path.to_csv(out/'replay_daily.csv', index=False)
    orders.to_csv(out/'replay_orders.csv', index=False)
    levels = path.pivot(index='date', columns='rule', values='equity') / 1e6
    year_end = levels.groupby(levels.index.str[:4]).last()
    annual = year_end / year_end.shift(fill_value=1.) - 1
    annual.to_csv(out/'replay_years.csv')
    report = pd.DataFrame({
        'cagr': levels.iloc[-1]**(250/len(levels))-1,
        'max_drawdown': (levels/levels.cummax().clip(lower=1.)-1).min(),
        'ann_vol': (levels/levels.shift(fill_value=1.)-1).std()*np.sqrt(250),
        'buy': orders[orders.side.eq('buy')].groupby('rule').size(),
        'sell': orders[orders.side.eq('sell')].groupby('rule').size(),
        'terminal': levels.iloc[-1],
    })
    report.to_csv(out/'replay_summary.csv')
    print(report.round(4))
    print(annual.round(4))
    return orders


def snapshot():
    s = pd.read_csv(PRICES/'snapshot_check_20261225.csv', dtype={'code': str})
    f = pd.read_csv(PRICES / 'vol_cases_v12_20261225.csv', dtype={'code': str})
    x = s.merge(f[['code']+['roe_deduct_ttm_pct', 'adjusted_yoy_pct', 'pe_used', 'pb']],
                on='code', validate='1:1').sort_values('code').rename(columns={
                    'roe_deduct_ttm_pct':'roe', 'adjusted_yoy_pct':'growth', 'pb':'pb_ratio',
                    'corrected_vol60':'ad_vol60', 'corrected_down60':'down60'})
    x['date'] = '2026-12-25'
    x['momentum_pct'] = x.corrected_momentum
    rank_both(x)
    assert x.total.equals(x.corrected_rank)
    x.to_csv(OUT/'v12_snapshot.csv', index=False)
    for rule in ['total','down']:
        print(rule, x[x.corrected_ma20 & x[rule].notna()].nsmallest(6, rule).name.tolist())


def robustness(delta):
    strict = delta.old_missing_closes61.eq(0) & delta.new_missing_closes61.eq(0)
    cases = {'all':delta, 'first_episode':delta.drop_duplicates('new_episode'),
             'before_2026':delta[delta.date.lt('2026')], 'no_gaps':delta[strict],
             'newly_allowed':delta[delta.newly_allowed]}
    rows = []
    for label, part in cases.items():
        gap = part.groupby('date').delta_r60.mean().dropna()
        rows.append((label, len(gap), (gap>0).sum(), gap.mean(), gap.median()))
    pd.DataFrame(rows, columns=['sample','dates','wins','mean','median']).to_csv(
        OUT/'robustness60.csv', index=False)


def run():
    OUT.mkdir(exist_ok=True)
    x = load()
    trades = pd.read_csv(ROOT / 'jq' / (BASE + 'trades.csv'))
    choices = fixed(x, trades)
    choices.to_csv(OUT/'fixed_picks.csv', index=False)
    base = swaps(choices, 'score_rank', 'total')
    print('仅行情源变化', len(base), '笔')
    base.to_csv(OUT/'source_changes.csv', index=False)
    delta = swaps(choices, 'total', 'down')
    delta.to_csv(OUT/'swaps.csv', index=False)
    table = summary(delta)
    print(table.round(4).to_string(index=False))
    table.to_csv(OUT/'summary.csv', index=False)
    months = monthly(x)
    print(months.describe().round(4))
    months.to_csv(OUT/'monthly.csv')
    robustness(delta)
    replay(x, trades)
    snapshot()


if __name__ == '__main__':
    run()
