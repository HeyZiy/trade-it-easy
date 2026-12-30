"""估值历史百分位（五年 TTM PE 分位）在选股方向的检验：分桶预测力 + 换入排名的替换测试。

分位口径沿用 #9：T−1 当天 TTM PE 与此前 60 个完整月的月末 PE 比较，有效月数不足 36 视为未知。
替换口径沿用 review_lifecycle.py：按成交重建持仓与行业名额，固定原有卖出与补位日。
"""
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2] / 'results'
OUT = ROOT / 'lifecycle'
BASE = 'quality_momentum_five_factor_equal_groups_fill_vacancies_'
WEIGHTS = {'momentum': 2, 'roe': 1, 'growth': 1, 'pe': 1, 'pb': 1}
FIELDS = ['code', 'industry', 'score_rank', 'pe_used', 'pb_ratio', 'momentum_pct',
          'pe_history_pct', 'pe_months', 'status', 'days', 'exit_reason',
          'r20', 'r60', 'r120', 'reference_return']
METRICS = ['r20', 'r60', 'r120', 'reference_return']
BUCKETS = [0, .2, .4, .6, .8, .9, 1.0]
LABELS = ['0-20%', '20-40%', '40-60%', '60-80%', '80-90%', '90-100%']


def coverage(samples, label):
    known = samples[samples.pe_history_pct.notna()]
    print(f'\n=== 覆盖（{label}）：{len(samples)} 次观察，分位已知 {len(known)}（{len(known) / len(samples):.1%}），'
          f'涉及 {known.date.dt.year.nunique()} 个年份')
    print(known.groupby(known.date.dt.year).size().to_string())


def buckets(samples, label):
    rows = []
    for date, group in samples.groupby('date'):
        frame = group[group.eligible].copy()
        if frame.empty:
            continue
        frame['bucket'] = pd.cut(frame.pe_history_pct, BUCKETS, labels=LABELS, include_lowest=True)
        row = {'date': date}
        for key in [*LABELS, 'unknown']:
            part = frame[frame.bucket.eq(key)] if key != 'unknown' else frame[frame.pe_history_pct.isna()]
            row[key + '_n'] = len(part)
            for metric in METRICS:
                row[f'{key}_{metric}'] = part[metric].mean()
        rows.append(row)
    frame = pd.DataFrame(rows)
    print(f'\n=== 分桶（{label}，V0 可买子集，同日均值）：{len(frame)} 个观察日')
    for metric in METRICS:
        parts = []
        for key in [*LABELS, 'unknown']:
            col = frame[f'{key}_{metric}']
            parts.append(f'{key} {col.mean():+.2%}({int(frame[key + "_n"].mean())})')
        print(f'{metric:>17}  ' + '  '.join(parts))
    # 最低五分位对其余（同日配对）
    print('最低 20% 对其余（同日配对）：')
    for metric in METRICS:
        low = frame[f'0-20%_{metric}']
        rest = frame[[f'{k}_{metric}' for k in LABELS[1:]]].mean(axis=1)
        valid = low.notna() & rest.notna()
        gap = (low - rest)[valid]
        years = gap.groupby(frame.date.dt.year).mean()
        print(f'{metric:>17}  差 {gap.mean():+.2%}（中位 {gap.median():+.2%}，'
              f'占优 {int(gap.gt(0).sum())}/{len(gap)} 日，{int(years.gt(0).sum())}/{len(years)} 年）')
    return frame


def rerank(universe, mode):
    """mode: replace=PE 名次换成历史分位名次；blend=各半；add=新增第六因子。"""
    ranks = pd.DataFrame({
        'momentum': universe.momentum_pct, 'roe': universe.roe, 'growth': universe.growth,
        'pe': -universe.pe_used, 'pb': -universe.pb_ratio,
    }).rank(method='average')
    pct_rank = (-universe.pe_history_pct).rank(method='average')
    weights = dict(WEIGHTS)
    if mode == 'replace':
        ranks['pe'] = pct_rank.fillna(ranks['pe'])
    elif mode == 'blend':
        ranks['pe'] = (ranks['pe'] + pct_rank.fillna(ranks['pe'])) / 2
    elif mode == 'add':
        ranks['history'] = pct_rank.fillna(ranks['pe'])
        weights['history'] = 1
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


def swaps(samples, trades, modes):
    active, rows, cash = set(), {m: [] for m in modes}, {m: [] for m in modes}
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
        for mode in modes:
            alt = rerank(universe, mode)
            alt = alt[alt.eligible & ~alt.code.isin(active)]
            alt = choose(alt[alt.industry.map(counts).lt(2)], counts, len(buys))
            lost = original[~original.code.isin(alt.code)]
            added = alt[~alt.code.isin(original.code)]
            for (_, old), (_, new) in zip(lost.iterrows(), added.iterrows()):
                row = {'date': date, 'mode': mode}
                for field in FIELDS:
                    row['old_' + field] = old[field]
                    row['new_' + field] = new[field]
                for field in METRICS:
                    row['delta_' + field] = new[field] - old[field]
                rows[mode].append(row)
            if len(lost) > len(added):
                cash[mode].append(lost.iloc[len(added):])
        active.update(buys)
    return ({m: pd.DataFrame(v) for m, v in rows.items()},
            {m: pd.concat(v) if v else pd.DataFrame() for m, v in cash.items()})


def report(mode, frame, left):
    if frame.empty:
        print(f'{mode}: 无替换')
        return
    print(f'\n=== 排名改法 {mode}：{len(frame)} 笔替换，{frame.date.nunique()} 个交易日')
    for metric in METRICS:
        d = frame['delta_' + metric].dropna()
        day = frame.groupby('date')['delta_' + metric].mean().dropna()
        print(f'{metric:>17}  被挤掉 {frame["old_" + metric].mean():+.2%}  顶进来 {frame["new_" + metric].mean():+.2%}  '
              f'逐笔差 {d.mean():+.2%}（中位 {d.median():+.2%}，改善 {int(d.gt(0).sum())}/{len(d)}）  '
              f'按日等权 {day.mean():+.2%}（{len(day)} 日，改善 {int(day.gt(0).sum())}）')
    both = frame[frame.old_status.eq('sold') & frame.new_status.eq('sold')]
    print(f'双方均已退出 {len(both)} 对：被挤掉 ≥+50% {int(both.old_reference_return.ge(.5).sum())} 笔，'
          f'替代 {int(both.new_reference_return.ge(.5).sum())} 笔；'
          f'≤-20% {int(both.old_reference_return.le(-.2).sum())} 对 {int(both.new_reference_return.le(-.2).sum())} 笔')
    print(f'被挤掉的历史分位均值 {frame.old_pe_history_pct.mean():.1%}，'
          f'顶进来的 {frame.new_pe_history_pct.mean():.1%}；'
          f'被挤掉采用 PE {frame.old_pe_used.mean():.1f}，顶进来 {frame.new_pe_used.mean():.1f}')
    if not left.empty:
        print(f'另有 {len(left)} 笔被挤掉后无候选可补（留现金），完整回合均值 {left.reference_return.mean():+.2%}')


def run():
    trades = pd.read_csv(ROOT / 'jq' / (BASE + 'trades.csv'), parse_dates=['date'])
    refill = pd.read_csv(OUT / 'refill_samples.csv', parse_dates=['date'], dtype={'industry': str})
    monthly = pd.read_csv(OUT / 'month_samples.csv', parse_dates=['date'], dtype={'industry': str})
    coverage(refill, 'V0 买入日')
    coverage(monthly, '月初')
    buckets(refill, 'V0 买入日')
    buckets(monthly, '月初')
    frames, cash = swaps(refill, trades, ['replace', 'blend', 'add'])
    for mode in ['replace', 'blend', 'add']:
        report(mode, frames[mode], cash[mode])
        if not frames[mode].empty:
            frames[mode].to_csv(OUT / f'pe_history_{mode}_swaps.csv', index=False)


if __name__ == '__main__':
    run()
