"""同一 V0 持仓及补位日，检验报告期与选股结果。只读现有研究 CSV。"""
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2] / 'results'
OUT = ROOT / 'lifecycle'
BASE = 'quality_momentum_five_factor_equal_groups_fill_vacancies_'


def choose(frame, counts, n):
    counts = counts.copy()
    picked = []
    for row in frame.itertuples():
        if counts[row.industry] < 2:
            picked.append(row.Index)
            counts[row.industry] += 1
        if len(picked) == n:
            break
    if len(picked) != n:
        raise ValueError('候选不足，不能复原补位')
    return frame.loc[picked]


def compare(frame, label, sample):
    rows = []
    for date, x in frame.groupby('date'):
        if x.latest.nunique() != 2:
            continue
        row = dict(date=date, sample=sample, split=label)
        for flag, prefix in [(True,'latest'),(False,'older')]:
            y = x[x.latest.eq(flag)]
            row[prefix+'_n'] = len(y)
            for key in ['r20','r60','r120','reference_return']:
                row[prefix+'_'+key] = y[key].mean()
        rows.append(row)
    return rows


def run():
    trades = pd.read_csv(ROOT / 'jq' / (BASE + 'trades.csv'))
    samples = pd.read_csv(OUT / 'refill_samples.csv')
    monthly = pd.read_csv(OUT / 'month_samples.csv')
    coverage = pd.read_csv(OUT / 'coverage.csv')
    equity = pd.read_csv(ROOT / 'jq' / (BASE + 'equity.csv'))
    assert coverage.date.equals(equity.date)
    sales = trades[trades.side.eq('sell')].set_index(['date','code'])
    active = set()
    results, substitutions, feasible = [], [], []
    for date, fills in trades.groupby('date', sort=True):
        active.difference_update(fills.loc[fills.side.eq('sell'),'code'])
        buys = set(fills.loc[fills.side.eq('buy'),'code'])
        if not buys:
            continue
        pool = samples[samples.date.eq(date)]
        held = pool[pool.code.isin(active)]
        assert len(held) == len(active) and held.industry.notna().all()
        counts = Counter(held.industry)
        available = pool[pool.eligible & ~pool.code.isin(active)].sort_values('score_rank')
        available = available[available.industry.map(counts).lt(2)].copy()
        assert available.industry.notna().all()
        available['latest'] = available.report_period.eq(available.report_period.max())
        feasible.append(available)
        original = choose(available, counts, len(buys))
        assert set(original.code) == buys, date
        # CSV 总分保留 12 位有效数字，按小数点后 8 位还原理论同分。
        tied = available.assign(score=available.entry_score.round(8)).sort_values(
            ['score', 'report_period', 'score_rank'], ascending=[False, False, True])
        tied_picks = choose(tied, counts, len(buys))
        if set(tied_picks.code) != buys:
            print('报告期打破同分', date, buys - set(tied_picks.code), set(tied_picks.code) - buys)
        # 仅把同日最新报告期的候选排在前面，组内不动 V0 名次，不够时顺延。
        order = available.sort_values(['latest','score_rank'], ascending=[False,True])
        alternative = choose(order, counts, len(buys))
        for row in original.itertuples():
            if row.status == 'sold':
                assert (row.end_date, row.code) in sales.index
        results.append(original)
        lost = original[~original.code.isin(alternative.code)]
        added = alternative[~alternative.code.isin(original.code)]
        for (_, old), (_, new) in zip(lost.iterrows(), added.iterrows(), strict=True):
            case = {'date':date}
            for field in ['code','episode','industry','score_rank','report_period','report_age',
                          'status','days','exit_reason','r20','r60','r120','reference_return']:
                case['old_'+field] = old[field]
                case['new_'+field] = new[field]
            for field in ['r20','r60','r120','reference_return']:
                case['delta_'+field] = new[field] - old[field]
            substitutions.append(case)
        active.update(buys)
    picked = pd.concat(results)
    candidates = pd.concat(feasible)
    assert picked.status.eq('sold').sum() == len(sales)
    candidates['picked'] = candidates.index.isin(picked.index)
    by_day = []
    for date, x in candidates.groupby('date'):
        if x.picked.all():
            continue
        top = x.score_rank.rank().le(np.ceil(len(x)/5))
        for label, mask in [('V0', x.picked), ('top20', top)]:
            row = {'date': date, 'split': label, 'selected': int(mask.sum()), 'remaining': int((~mask).sum())}
            for key in ['r20', 'r60', 'r120', 'reference_return']:
                row['selected_'+key] = x.loc[mask, key].mean()
                row['remaining_'+key] = x.loc[~mask, key].mean()
            by_day.append(row)
    pd.DataFrame(by_day).to_csv(OUT / 'feasible_pairs.csv', index=False)
    picked.to_csv(OUT / 'v0_picks.csv', index=False)
    pd.DataFrame(substitutions).to_csv(OUT / 'period_swaps.csv', index=False)
    rows = []
    for name, x in [('monthly',monthly), ('buy_day',samples), ('feasible',candidates)]:
        x = x[x.eligible].copy()
        x['latest'] = x.report_period.eq(x.groupby('date').report_period.transform('max'))
        rows.extend(compare(x, 'all', name))
        front = x.score_rank.groupby(x.date).rank().le(np.ceil(x.groupby('date').code.transform('size')/5))
        rows.extend(compare(x[front], 'top20', name))
    pd.DataFrame(rows).to_csv(OUT / 'period_pairs.csv', index=False)


if __name__ == '__main__':
    run()
