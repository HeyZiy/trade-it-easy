"""估值组在排名里的作用：权重 0（PE、PB 都不看）、去掉 PE、估值组减半。

池子门槛（0<PE<30、0<PB<5）与卖出规则不动，只改排名权重。
替换口径沿用 review_lifecycle.py：按成交重建持仓与行业名额，固定原有卖出与补位日。
"""
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2] / 'results'
OUT = ROOT / 'lifecycle'
BASE = 'quality_momentum_five_factor_equal_groups_fill_vacancies_'
VARIANTS = {
    '去PE与PB': {'momentum': 2, 'roe': 1, 'growth': 1, 'pe': 0, 'pb': 0},
    '去PE': {'momentum': 2, 'roe': 1, 'growth': 1, 'pe': 0, 'pb': 1},
    '估值减半': {'momentum': 2, 'roe': 1, 'growth': 1, 'pe': .5, 'pb': .5},
}
FIN = {'801780': '银行', '801790': '非银金融'}
FIELDS = ['code', 'industry', 'score_rank', 'pe_used', 'pb_ratio', 'momentum_pct', 'status',
          'days', 'exit_reason', 'r20', 'r60', 'r120', 'reference_return']
METRICS = ['r20', 'r60', 'r120', 'reference_return']


def rerank(universe, weights):
    ranks = pd.DataFrame({
        'momentum': universe.momentum_pct, 'roe': universe.roe, 'growth': universe.growth,
        'pe': -universe.pe_used, 'pb': -universe.pb_ratio,
    }).rank(method='average')
    total = sum(weights.values())
    weighted = ranks.mul(pd.Series(weights), axis=1).sum(axis=1) / total
    score = (weighted - 1.0) * (100.0 / (len(universe) - 1)) if len(universe) > 1 else 50.0
    return universe.assign(entry=score).sort_values(
        ['entry', 'momentum_pct', 'code'], ascending=[False, False, True])


def choose(frame, counts, n):
    counts = counts.copy()
    picked = []
    for row in frame.itertuples():
        if counts[row.industry] < 2:
            picked.append(row.Index)
            counts[row.industry] += 1
        if len(picked) == n:
            break
    return frame.loc[picked]


def top6_tilt(samples, label):
    rows = []
    for date, group in samples.groupby('date'):
        universe = group[group.score_rank.notna()]
        if len(universe) < 10:
            continue
        row = {'date': date, 'n': len(universe), 'fin_share': universe.industry.isin(FIN).mean()}
        for name, weights in {'V0': {'momentum': 2, 'roe': 1, 'growth': 1, 'pe': 1, 'pb': 1},
                              **VARIANTS}.items():
            top = rerank(universe, weights).head(6)
            row[name + '_fin'] = top.industry.isin(FIN).sum()
            row[name + '_bank'] = top.industry.eq('801780').sum()
            row[name + '_pe'] = top.pe_used.median()
        rows.append(row)
    frame = pd.DataFrame(rows)
    print(f'\n=== 前 6 名构成（{label}，{len(frame)} 个观察日，入榜金融占比 {frame.fin_share.mean():.1%}）')
    for name in ['V0', *VARIANTS]:
        print(f'{name:>8}：金融 {frame[name + "_fin"].mean():.2f} 只（银行 {frame[name + "_bank"].mean():.2f}），'
              f'前六采用 PE 中位 {frame[name + "_pe"].median():.1f}')
    return frame


def swaps(samples, trades):
    active, rows, cash = set(), {k: [] for k in VARIANTS}, {k: [] for k in VARIANTS}
    for date, fills in trades.groupby('date', sort=True):
        active.difference_update(fills.loc[fills.side.eq('sell'), 'code'])
        buys = set(fills.loc[fills.side.eq('buy'), 'code'])
        if not buys:
            continue
        pool = samples[samples.date.eq(date)]
        held = pool[pool.code.isin(active)]
        assert len(held) == len(active) and held.industry.notna().all(), date
        counts = Counter(held.industry)
        universe = pool[pool.score_rank.notna()]
        available = pool[pool.eligible & ~pool.code.isin(active)]
        available = available[available.industry.map(counts).lt(2)].sort_values('score_rank')
        original = choose(available, counts, len(buys))
        assert set(original.code) == buys, date
        for name, weights in VARIANTS.items():
            alt = rerank(universe, weights)
            alt = alt[alt.eligible & ~alt.code.isin(active)]
            alt = choose(alt[alt.industry.map(counts).lt(2)], counts, len(buys))
            lost = original[~original.code.isin(alt.code)]
            added = alt[~alt.code.isin(original.code)]
            for (_, old), (_, new) in zip(lost.iterrows(), added.iterrows()):
                row = {'date': date, 'variant': name}
                for field in FIELDS:
                    row['old_' + field] = old[field]
                    row['new_' + field] = new[field]
                for field in METRICS:
                    row['delta_' + field] = new[field] - old[field]
                rows[name].append(row)
            if len(lost) > len(added):
                cash[name].append(lost.iloc[len(added):])
        active.update(buys)
    return ({k: pd.DataFrame(v) for k, v in rows.items()},
            {k: pd.concat(v) if v else pd.DataFrame() for k, v in cash.items()})


def report(name, frame, left):
    if frame.empty:
        print(f'{name}: 无替换')
        return
    print(f'\n=== {name}：{len(frame)} 笔替换，{frame.date.nunique()} 个交易日')
    for metric in METRICS:
        d = frame['delta_' + metric].dropna()
        day = frame.groupby('date')['delta_' + metric].mean().dropna()
        print(f'{metric:>17}  被挤掉 {frame["old_" + metric].mean():+.2%}  顶进来 {frame["new_" + metric].mean():+.2%}  '
              f'逐笔差 {d.mean():+.2%}（中位 {d.median():+.2%}，改善 {int(d.gt(0).sum())}/{len(d)}）  '
              f'按日等权 {day.mean():+.2%}（{len(day)} 日，改善 {int(day.gt(0).sum())}）')
    both = frame[frame.old_status.eq('sold') & frame.new_status.eq('sold')]
    print(f'双方均已退出 {len(both)} 对：被挤掉 ≥+50% {int(both.old_reference_return.ge(.5).sum())} 笔，'
          f'替代 {int(both.new_reference_return.ge(.5).sum())} 笔；'
          f'≤-20% {int(both.old_reference_return.le(-.2).sum())} 对 {int(both.new_reference_return.le(-.2).sum())} 笔；'
          f'持有中位 {both.old_days.median():.0f} 天对 {both.new_days.median():.0f} 天')
    print(f'被挤掉采用 PE 中位 {frame.old_pe_used.median():.1f}、PB {frame.old_pb_ratio.median():.2f}；'
          f'顶进来 PE {frame.new_pe_used.median():.1f}、PB {frame.new_pb_ratio.median():.2f}；'
          f'顶进来因 PE/PB 触顶退出 {int(frame.new_exit_reason.fillna("").str.contains("pe_high|pb_high").sum())} 笔，'
          f'被挤掉 {int(frame.old_exit_reason.fillna("").str.contains("pe_high|pb_high").sum())} 笔')
    if not left.empty:
        print(f'另有 {len(left)} 笔被挤掉后无候选可补（留现金），完整回合均值 {left.reference_return.mean():+.2%}')


def run():
    trades = pd.read_csv(ROOT / 'jq' / (BASE + 'trades.csv'), parse_dates=['date'])
    refill = pd.read_csv(OUT / 'refill_samples.csv', parse_dates=['date'], dtype={'industry': str})
    monthly = pd.read_csv(OUT / 'month_samples.csv', parse_dates=['date'], dtype={'industry': str})
    top6_tilt(monthly, '月初截面')
    top6_tilt(refill, 'V0 买入日截面')
    frames, cash = swaps(refill, trades)
    for name in VARIANTS:
        report(name, frames[name], cash[name])
        if not frames[name].empty:
            frames[name].to_csv(OUT / f'no_valuation_{list(VARIANTS).index(name)}_swaps.csv', index=False)


if __name__ == '__main__':
    run()
