"""金融（银行＋非银）合并计一个 2 只上限：历史上是否真的会约束，以及被挤掉的席位表现。

不改排序，只改行业名额口径。沿用固定原有卖出与补位日的替换口径。
"""
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2] / 'results'
OUT = ROOT / 'lifecycle'
BASE = 'quality_momentum_five_factor_equal_groups_fill_vacancies_'
FIN = {'801780', '801790'}
FIELDS = ['code', 'industry', 'score_rank', 'pe_used', 'pb_ratio', 'momentum_pct', 'status',
          'days', 'exit_reason', 'r20', 'r60', 'r120', 'reference_return']
METRICS = ['r20', 'r60', 'r120', 'reference_return']


def bucket(industry, merged):
    if not merged:
        return industry
    return 'FIN' if industry in FIN else industry


def choose(frame, counts, n, merged):
    counts = Counter({bucket(k, merged): v for k, v in counts.items()})
    picked = []
    for row in frame.itertuples():
        key = bucket(row.industry, merged)
        if counts[key] < 2:
            picked.append(row.Index)
            counts[key] += 1
        if len(picked) == n:
            break
    return frame.loc[picked]


def run():
    trades = pd.read_csv(ROOT / 'jq' / (BASE + 'trades.csv'), parse_dates=['date'])
    samples = pd.read_csv(OUT / 'refill_samples.csv', parse_dates=['date'], dtype={'industry': str})
    episodes = pd.read_csv(OUT / 'episodes.csv', dtype={'industry': str})
    industry_of = episodes.groupby('code').industry.agg(lambda x: x.mode().iat[0])

    # 1. 实际持仓里金融席位数的历史分布（按完整交易日展开）
    calendar = pd.read_csv(OUT / 'coverage.csv', parse_dates=['date']).date
    holdings, rows, held = set(), [], set()
    by_date = {date: fills for date, fills in trades.groupby('date', sort=True)}
    for date in calendar:
        fills = by_date.get(date)
        if fills is not None:
            held.difference_update(fills.loc[fills.side.eq('sell'), 'code'])
            held.update(fills.loc[fills.side.eq('buy'), 'code'])
        rows.append(dict(date=date, held=len(held),
                         fin=sum(1 for code in held if industry_of.get(code) in FIN),
                         banks=sum(1 for code in held if industry_of.get(code) == '801780'),
                         brokers=sum(1 for code in held if industry_of.get(code) == '801790')))
    daily = pd.DataFrame(rows)
    print(f'=== 实际账户 {len(daily)} 个交易日')
    print('金融席位数分布（天数）：')
    print(daily.fin.value_counts().sort_index().to_string())
    print(f'金融 ≥3 只 {int(daily.fin.ge(3).sum())} 天（{daily.fin.ge(3).mean():.1%}），'
          f'≥4 只 {int(daily.fin.ge(4).sum())} 天；平均席位 {daily.fin.mean():.2f} 只')
    print('按年平均金融席位：')
    print(daily.groupby(daily.date.dt.year).fin.mean().round(2).to_string())

    # 2. 补位日按合并上限重排
    active, swaps, cash = set(), [], []
    for date, fills in trades.groupby('date', sort=True):
        active.difference_update(fills.loc[fills.side.eq('sell'), 'code'])
        buys = set(fills.loc[fills.side.eq('buy'), 'code'])
        if not buys:
            continue
        pool = samples[samples.date.eq(date)]
        held = pool[pool.code.isin(active)]
        assert len(held) == len(active) and held.industry.notna().all(), date
        counts = Counter(held.industry)
        available = pool[pool.eligible & ~pool.code.isin(active)]
        available = available[available.industry.map(counts).lt(2)].sort_values('score_rank')
        original = choose(available, counts, len(buys), False)
        assert set(original.code) == buys, date
        # 合并口径：先按现行规则过滤，再在合并桶上重新计名额
        merged_pool = pool[pool.eligible & ~pool.code.isin(active)].sort_values('score_rank')
        alt = choose(merged_pool, counts, len(buys), True)
        lost = original[~original.code.isin(alt.code)]
        added = alt[~alt.code.isin(original.code)]
        for (_, old), (_, new) in zip(lost.iterrows(), added.iterrows()):
            row = {'date': date}
            for field in FIELDS:
                row['old_' + field] = old[field]
                row['new_' + field] = new[field]
            for field in METRICS:
                row['delta_' + field] = new[field] - old[field]
            swaps.append(row)
        if len(lost) > len(added):
            cash.append(lost.iloc[len(added):])
        active.update(buys)

    frame = pd.DataFrame(swaps)
    print(f'\n=== 合并上限下的替换：{len(frame)} 笔，{frame.date.nunique()} 个交易日')
    if not frame.empty:
        for metric in METRICS:
            d = frame['delta_' + metric].dropna()
            day = frame.groupby('date')['delta_' + metric].mean().dropna()
            print(f'{metric:>17}  被挤掉 {frame["old_" + metric].mean():+.2%}  顶进来 {frame["new_" + metric].mean():+.2%}  '
                  f'逐笔差 {d.mean():+.2%}（中位 {d.median():+.2%}，改善 {int(d.gt(0).sum())}/{len(d)}）  '
                  f'按日等权 {day.mean():+.2%}')
        print('\n逐笔：')
        print(frame[['date', 'old_code', 'old_industry', 'old_score_rank', 'new_code', 'new_industry',
                     'new_score_rank', 'delta_r60', 'delta_r120', 'delta_reference_return']]
              .round(4).to_string(index=False))
        frame.to_csv(OUT / 'financial_cap_swaps.csv', index=False)
    if cash:
        left = pd.concat(cash)
        print(f'\n另有 {len(left)} 笔被挤掉后无候选可补（留现金），完整回合均值 {left.reference_return.mean():+.2%}')


if __name__ == '__main__':
    run()
