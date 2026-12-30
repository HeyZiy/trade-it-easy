"""12-1 动量因子在五因子里的贡献：权重扫描 + 池内单因子预测力。

替换口径与 review_lifecycle.py 一致：按成交重建持仓与行业名额，固定原有卖出与补位日，
只替换被重排挤掉的席位。权重 0 时并列按代码升序，避免动量通过并列规则残留。
"""
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2] / 'results'
OUT = ROOT / 'lifecycle'
BASE = 'quality_momentum_five_factor_equal_groups_fill_vacancies_'
BASE_WEIGHTS = {'momentum': 2, 'roe': 1, 'growth': 1, 'pe': 1, 'pb': 1}
VARIANTS = {'w0': 0, 'w1': 1, 'w2': 2, 'w4': 4}
FIELDS = ['code', 'industry', 'score_rank', 'pe_used', 'pb_ratio', 'momentum_pct', 'status',
          'days', 'exit_reason', 'r20', 'r60', 'r120', 'reference_return']
METRICS = ['r20', 'r60', 'r120', 'reference_return']


def rerank(universe, momentum_weight):
    weights = dict(BASE_WEIGHTS, momentum=momentum_weight)
    ranks = pd.DataFrame({
        'momentum': universe.momentum_pct, 'roe': universe.roe, 'growth': universe.growth,
        'pe': -universe.pe_used, 'pb': -universe.pb_ratio,
    }).rank(method='average')
    total = sum(weights.values())
    weighted = ranks.mul(pd.Series(weights), axis=1).sum(axis=1) / total
    score = (weighted - 1.0) * (100.0 / (len(universe) - 1)) if len(universe) > 1 else 50.0
    out = universe.assign(entry=score)
    if momentum_weight:
        return out.sort_values(['entry', 'momentum_pct', 'code'], ascending=[False, False, True])
    return out.sort_values(['entry', 'code'], ascending=[False, True])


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
        for label, weight in VARIANTS.items():
            alt = rerank(universe, weight)
            alt = alt[alt.eligible & ~alt.code.isin(active)]
            alt = choose(alt[alt.industry.map(counts).lt(2)], counts, len(buys))
            lost = original[~original.code.isin(alt.code)]
            added = alt[~alt.code.isin(original.code)]
            for (_, old), (_, new) in zip(lost.iterrows(), added.iterrows()):
                row = {'date': date, 'variant': label}
                for field in FIELDS:
                    row['old_' + field] = old[field]
                    row['new_' + field] = new[field]
                for field in METRICS:
                    row['delta_' + field] = new[field] - old[field]
                rows[label].append(row)
            if len(lost) > len(added):
                cash[label].append(lost.iloc[len(added):])
        active.update(buys)
    return {k: pd.DataFrame(v) for k, v in rows.items()}, {k: pd.concat(v) if v else pd.DataFrame() for k, v in cash.items()}


def report(label, frame, left):
    if frame.empty:
        print(f'{label}: 无替换')
        return
    print(f'\n=== 动量权重 {label}（基线 2/6）：{len(frame)} 笔替换，{frame.date.nunique()} 个交易日')
    for metric in METRICS:
        d = frame['delta_' + metric].dropna()
        day = frame.groupby('date')['delta_' + metric].mean().dropna()
        print(f'{metric:>17}  被挤掉 {frame["old_" + metric].mean():+.2%}  顶进来 {frame["new_" + metric].mean():+.2%}  '
              f'逐笔差 {d.mean():+.2%}（中位 {d.median():+.2%}，改善 {int(d.gt(0).sum())}/{len(d)}）  '
              f'按日等权 {day.mean():+.2%}（{len(day)} 日，改善 {int(day.gt(0).sum())}）')
    print(f'被挤掉的买入日动量均值 {frame.old_momentum_pct.mean():+.1f}%，'
          f'顶进来的 {frame.new_momentum_pct.mean():+.1f}%')
    if not left.empty:
        print(f'另有 {len(left)} 笔被挤掉后无候选可补（留现金），完整回合均值 {left.reference_return.mean():+.2%}')


def single_factor(samples, label):
    rows = []
    for date, group in samples.groupby('date'):
        frame = group[group.eligible & group.momentum_pct.notna()]
        if len(frame) < 5:
            continue
        top = frame.momentum_pct.rank(method='average', ascending=False) <= np.ceil(len(frame) / 5)
        if not top.any() or top.all():
            continue
        row = {'date': date}
        for name, part in [('top', frame[top]), ('rest', frame[~top])]:
            for metric in METRICS:
                row[f'{name}_{metric}'] = part[metric].mean()
        rows.append(row)
    frame = pd.DataFrame(rows)
    print(f'\n=== 池内单因子（{label}）：动量前 20% 对其余，{len(frame)} 个观察日')
    for metric in METRICS:
        a, b = frame['top_' + metric], frame['rest_' + metric]
        valid = a.notna() & b.notna()
        gap = (a - b)[valid]
        years = gap.groupby(frame.date.dt.year).mean()
        print(f'{metric:>17}  前组 {a[valid].mean():+.2%}  其余 {b[valid].mean():+.2%}  '
              f'同日差 {gap.mean():+.2%}（中位 {gap.median():+.2%}，前组占优 {int(gap.gt(0).sum())}/{len(gap)} 日，'
              f'{int(years.gt(0).sum())}/{len(years)} 年）')


def run():
    trades = pd.read_csv(ROOT / 'jq' / (BASE + 'trades.csv'), parse_dates=['date'])
    refill = pd.read_csv(OUT / 'refill_samples.csv', parse_dates=['date'], dtype={'industry': str})
    monthly = pd.read_csv(OUT / 'month_samples.csv', parse_dates=['date'], dtype={'industry': str})
    frames, cash = swaps(refill, trades)
    for label in VARIANTS:
        report(label, frames[label], cash[label])
    single_factor(refill, 'V0 买入日')
    single_factor(monthly, '月初')


if __name__ == '__main__':
    run()
