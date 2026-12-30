"""行业上限放松：完全不限行业（无上限）与一级 3 只两档，对照现役一级 2 只。

沿用 review_lifecycle.py 的替换口径：按成交重建持仓与行业名额，固定原有卖出与补位日，
只替换被放松后顶进来的席位。不改排序、不改买卖资格。
"""
from collections import Counter
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2] / 'results'
OUT = ROOT / 'lifecycle'
BASE = 'quality_momentum_five_factor_equal_groups_fill_vacancies_'
FIELDS = ['code', 'industry', 'score_rank', 'pe_used', 'pb_ratio', 'momentum_pct', 'status',
          'days', 'exit_reason', 'r20', 'r60', 'r120', 'reference_return']
METRICS = ['r20', 'r60', 'r120', 'reference_return']
VARIANTS = {'一级3只': 3, '无行业上限': None}


def choose(frame, counts, n, cap):
    counts = Counter(counts)
    picked = []
    for row in frame.itertuples():
        if cap is None or counts[row.industry] < cap:
            picked.append(row.Index)
            counts[row.industry] += 1
        if len(picked) == n:
            break
    return frame.loc[picked]


def run():
    trades = pd.read_csv(ROOT / 'jq' / (BASE + 'trades.csv'), parse_dates=['date'])
    samples = pd.read_csv(OUT / 'refill_samples.csv', parse_dates=['date'], dtype={'industry': str})
    active, rows = set(), {k: [] for k in VARIANTS}
    seats = {k: [] for k in VARIANTS}
    base_seats = []
    for date, fills in trades.groupby('date', sort=True):
        active.difference_update(fills.loc[fills.side.eq('sell'), 'code'])
        buys = set(fills.loc[fills.side.eq('buy'), 'code'])
        if not buys:
            continue
        pool = samples[samples.date.eq(date)]
        held = pool[pool.code.isin(active)]
        assert len(held) == len(active) and held.industry.notna().all(), date
        counts = Counter(held.industry)
        eligible = pool[pool.eligible & ~pool.code.isin(active)].sort_values('score_rank')
        available = eligible[eligible.industry.map(counts).lt(2)]
        original = choose(available, counts, len(buys), 2)
        assert set(original.code) == buys, date
        after = Counter(held.industry)
        after.update(original.industry)
        base_seats.append({'date': date, 'max_seat': max(after.values()), 'industries': len(after)})
        for name, cap in VARIANTS.items():
            alt = choose(eligible, counts, len(buys), cap)
            lost = original[~original.code.isin(alt.code)]
            added = alt[~alt.code.isin(original.code)]
            for (_, old), (_, new) in zip(lost.iterrows(), added.iterrows()):
                row = {'date': date}
                for field in FIELDS:
                    row['old_' + field] = old[field]
                    row['new_' + field] = new[field]
                for field in METRICS:
                    row['delta_' + field] = new[field] - old[field]
                rows[name].append(row)
            snapshot = Counter(held.industry)
            snapshot.update(alt.industry)
            seats[name].append({'date': date, 'max_seat': max(snapshot.values()),
                                'industries': len(snapshot)})
        active.update(buys)

    base = pd.DataFrame(base_seats)
    print(f'补位日 {len(base)} 个；现役口径买入后同行业最多席位分布：')
    print(base.max_seat.value_counts().sort_index().to_string())
    for name in VARIANTS:
        frame = pd.DataFrame(rows[name])
        seat = pd.DataFrame(seats[name])
        print(f'\n=== {name}：{len(frame)} 笔替换，{frame.date.nunique()} 个交易日'
              f'（占补位日 {frame.date.nunique() / len(base):.0%}）')
        if frame.empty:
            continue
        for metric in METRICS:
            d = frame['delta_' + metric].dropna()
            day = frame.groupby('date')['delta_' + metric].mean().dropna()
            print(f'{metric:>17}  被挤掉 {frame["old_" + metric].mean():+.2%}  顶进来 {frame["new_" + metric].mean():+.2%}  '
                  f'逐笔差 {d.mean():+.2%}（中位 {d.median():+.2%}，改善 {int(d.gt(0).sum())}/{len(d)}）  '
                  f'按日等权 {day.mean():+.2%}（{len(day)} 日，改善 {int(day.gt(0).sum())}）')
        both = frame[frame.old_status.eq('sold') & frame.new_status.eq('sold')]
        print(f'双方均已退出 {len(both)} 对：被挤掉 ≥+50% {int(both.old_reference_return.ge(.5).sum())} 笔，'
              f'顶进来 {int(both.new_reference_return.ge(.5).sum())} 笔；'
              f'≤-20% {int(both.old_reference_return.le(-.2).sum())} 对 {int(both.new_reference_return.le(-.2).sum())} 笔')
        print(f'名次：被挤掉均值 {frame.old_score_rank.mean():.1f}，顶进来 {frame.new_score_rank.mean():.1f}；'
              f'采用 PE {frame.old_pe_used.median():.1f} → {frame.new_pe_used.median():.1f}，'
              f'PB {frame.old_pb_ratio.median():.2f} → {frame.new_pb_ratio.median():.2f}，'
              f'动量 {frame.old_momentum_pct.median():+.1f}% → {frame.new_momentum_pct.median():+.1f}%')
        print('被挤掉最多的申万一级：')
        print(frame.old_industry.value_counts().head(8).to_string())
        print('顶进来最多的申万一级：')
        print(frame.new_industry.value_counts().head(8).to_string())
        print('买入后同行业最多席位分布（对照现役）：')
        print(seat.max_seat.value_counts().sort_index().to_string())
        frame.to_csv(OUT / f'industry_cap_relax_{"none" if VARIANTS[name] is None else VARIANTS[name]}_swaps.csv',
                     index=False)


if __name__ == '__main__':
    run()
