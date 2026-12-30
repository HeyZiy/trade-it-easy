"""在 V0 补位日检验「12-1 动量为正」门槛的错杀与机会成本。

沿用 review_lifecycle.py 的复原口径：按成交重建持仓与行业名额，
固定原有卖出与补位日，只替换被门槛拦下的那几笔。
A = 补位阶段跳过（排名不变）；B = 排名前剔除并重算五因子分。
"""
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2] / 'results'
OUT = ROOT / 'lifecycle'
BASE = 'quality_momentum_five_factor_equal_groups_fill_vacancies_'
WEIGHTS = {'m': 2, 'r': 1, 'g': 1, 'pe': 1, 'pb': 1}
FIELDS = ['code', 'episode', 'industry', 'score_rank', 'momentum_pct', 'status', 'days',
          'exit_reason', 'r20', 'r60', 'r120', 'reference_return']
METRICS = ['r20', 'r60', 'r120', 'reference_return']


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


def rerank(universe):
    """在剔除后的入榜子集上重算五因子综合分，排序沿用动量降序、代码升序的稳定规则。"""
    if len(universe) < 2:
        return universe.assign(score=50.0)
    ranks = pd.DataFrame({
        'm': universe.momentum_pct, 'r': universe.roe, 'g': universe.growth,
        'pe': -universe.pe_used, 'pb': -universe.pb_ratio,
    }).rank(method='average')
    weighted = ranks.mul(pd.Series(WEIGHTS), axis=1).sum(axis=1) / sum(WEIGHTS.values())
    score = (weighted - 1.0) * (100.0 / (len(universe) - 1))
    return universe.assign(score=score).sort_values(
        ['score', 'momentum_pct', 'code'], ascending=[False, False, True])


def swap_rows(date, label, original, alternative, sales):
    lost = original[~original.code.isin(alternative.code)]
    added = alternative[~alternative.code.isin(original.code)]
    rows = []
    for (_, old), (_, new) in zip(lost.iterrows(), added.iterrows()):
        row = {'date': date, 'variant': label}
        for field in FIELDS:
            row['old_' + field] = old[field]
            row['new_' + field] = new[field]
        for field in METRICS:
            row['delta_' + field] = new[field] - old[field]
        rows.append(row)
    unpaired = lost.iloc[len(added):]
    return rows, unpaired


def summarize(swaps, label):
    print(f'\n=== {label}：{len(swaps)} 笔替换，{swaps.date.nunique()} 个交易日')
    if swaps.empty:
        return
    for metric in METRICS:
        d = swaps['delta_' + metric].dropna()
        day = swaps.groupby('date')['delta_' + metric].mean().dropna()
        old = swaps['old_' + metric].dropna()
        new = swaps['new_' + metric].dropna()
        print(f'{metric:>17}  被拦 {old.mean():+.2%}  替代 {new.mean():+.2%}  '
              f'逐笔差 {d.mean():+.2%}（中位 {d.median():+.2%}，改善 {int(d.gt(0).sum())}/{len(d)}）  '
              f'按日等权 {day.mean():+.2%}（{len(day)} 日，改善 {int(day.gt(0).sum())}）')
    both = swaps[swaps.old_status.eq('sold') & swaps.new_status.eq('sold')]
    print(f'双方均已退出 {len(both)} 对：被拦均值 {both.old_reference_return.mean():+.2%}，'
          f'替代均值 {both.new_reference_return.mean():+.2%}，'
          f'被拦 ≥+50% {int(both.old_reference_return.ge(.5).sum())} 笔，'
          f'替代 ≥+50% {int(both.new_reference_return.ge(.5).sum())} 笔')


def pool_view(samples, label):
    rows = []
    for date, group in samples.groupby('date'):
        eligible = group[group.eligible & group.momentum_pct.notna()]
        neg, pos = eligible[eligible.momentum_pct.le(0)], eligible[eligible.momentum_pct.gt(0)]
        if neg.empty or pos.empty:
            continue
        row = {'date': date, 'neg_n': len(neg), 'pos_n': len(pos)}
        for metric in METRICS + ['mfe', 'mae']:
            row['neg_' + metric] = neg[metric].mean()
            row['pos_' + metric] = pos[metric].mean()
        rows.append(row)
    frame = pd.DataFrame(rows)
    print(f'\n=== 全池同日对照（{label}）：{len(frame)} 个观察日，'
          f'动量≤0 平均 {frame.neg_n.mean():.1f} 只，动量>0 平均 {frame.pos_n.mean():.1f} 只')
    for metric in METRICS:
        a, b = frame['neg_' + metric], frame['pos_' + metric]
        valid = a.notna() & b.notna()
        gap = (a - b)[valid]
        years = gap.groupby(frame.date.dt.year).mean()
        print(f'{metric:>17}  ≤0 {a[valid].mean():+.2%}  >0 {b[valid].mean():+.2%}  '
              f'同日差 {gap.mean():+.2%}（中位 {gap.median():+.2%}，'
              f'≤0 占优 {int(gap.gt(0).sum())}/{len(gap)} 日，{int(years.gt(0).sum())}/{len(years)} 年）')


def run():
    trades = pd.read_csv(ROOT / 'jq' / (BASE + 'trades.csv'), parse_dates=['date'])
    samples = pd.read_csv(OUT / 'refill_samples.csv', parse_dates=['date', 'end_date'])
    monthly = pd.read_csv(OUT / 'month_samples.csv', parse_dates=['date', 'end_date'])
    active, swaps_a, swaps_b, cash_a, cash_b = set(), [], [], [], []
    blocked = []
    for date, fills in trades.groupby('date', sort=True):
        active.difference_update(fills.loc[fills.side.eq('sell'), 'code'])
        buys = set(fills.loc[fills.side.eq('buy'), 'code'])
        if not buys:
            continue
        pool = samples[samples.date.eq(date)]
        held = pool[pool.code.isin(active)]
        assert len(held) == len(active) and held.industry.notna().all(), date
        counts = Counter(held.industry)
        ranked = pool[pool.score_rank.notna()]
        available = pool[pool.eligible & ~pool.code.isin(active)]
        available = available[available.industry.map(counts).lt(2)].sort_values('score_rank')
        original = choose(available, counts, len(buys))
        assert set(original.code) == buys, date
        blocked.append(original.assign(vacancies=len(buys)))

        gated = available[available.momentum_pct.gt(0)]
        alt_a = choose(gated, counts, len(buys))
        rows, unpaired = swap_rows(date, 'A', original, alt_a, None)
        swaps_a += rows
        if len(unpaired):
            cash_a.append(unpaired)

        universe = rerank(ranked[ranked.momentum_pct.gt(0)])
        universe = universe[universe.eligible & ~universe.code.isin(active)]
        universe = universe[universe.industry.map(counts).lt(2)]
        alt_b = choose(universe, counts, len(buys))
        rows, unpaired = swap_rows(date, 'B', original, alt_b, None)
        swaps_b += rows
        if len(unpaired):
            cash_b.append(unpaired)
        active.update(buys)

    picked = pd.concat(blocked)
    print(f'V0 实际买入 {len(picked)} 笔，其中买入日动量≤0 {int(picked.momentum_pct.le(0).sum())} 笔，'
          f'占 {picked.momentum_pct.le(0).mean():.1%}；涉及 {picked[picked.momentum_pct.le(0)].date.nunique()} 个交易日')
    for label, cash in [('A', cash_a), ('B', cash_b)]:
        frame = pd.concat(cash) if cash else pd.DataFrame(columns=FIELDS)
        if frame.empty:
            print(f'{label}：被拦下的买入全部有替代股')
            continue
        print(f'{label}：{len(frame)} 笔被拦下后无候选可补，资金留现金，'
              f'涉及 {frame.date.nunique()} 个交易日；这些被拦股票 '
              f'r60 {frame.r60.mean():+.2%}、r120 {frame.r120.mean():+.2%}、'
              f'完整回合 {frame.reference_return.mean():+.2%}'
              f'（中位 {frame.reference_return.median():+.2%}，≥+50% {int(frame.reference_return.ge(.5).sum())} 笔）')
        print(frame[['date', 'code', 'score_rank', 'momentum_pct', 'days', 'exit_reason',
                     'r60', 'r120', 'reference_return']].to_string(index=False))

    frame_a, frame_b = pd.DataFrame(swaps_a), pd.DataFrame(swaps_b)
    summarize(frame_a, 'A 补位阶段跳过')
    summarize(frame_b, 'B 排名前剔除并重算')
    if not frame_b.empty:
        for sign, part in [('动量≤0', frame_b[frame_b.old_momentum_pct.le(0)]),
                           ('动量>0', frame_b[frame_b.old_momentum_pct.gt(0)])]:
            print(f'B 中被挤掉的 {sign}：{len(part)} 笔，'
                  f'逐笔差 r60 {part.delta_r60.mean():+.2%}、r120 {part.delta_r120.mean():+.2%}、'
                  f'完整回合 {part.delta_reference_return.mean():+.2%}')
    pool_view(samples, 'V0 买入日')
    pool_view(monthly, '月初')
    frame_a.to_csv(OUT / 'momentum_gate_swaps_a.csv', index=False)
    frame_b.to_csv(OUT / 'momentum_gate_swaps_b.csv', index=False)


if __name__ == '__main__':
    run()
