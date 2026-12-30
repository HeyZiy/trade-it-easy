"""诊断 #8 V2（行业相对估值）为何年化下降：池内近似的相对名次与绝对名次的关系。

V2 用全市场同业中位数算溢价率；本地只有质量池面板，这里用池内同行业（申万一级）中位数近似，
只用于看机制方向，不复现 V2 的实际成交。相对名次口径与脚本一致：在有溢价的候选间排名后拉伸回全池尺度。
"""
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2] / 'results'
OUT = ROOT / 'lifecycle'
BASE = 'quality_momentum_five_factor_equal_groups_fill_vacancies_'
WEIGHTS = {'momentum': 2, 'roe': 1, 'growth': 1, 'pe': 1, 'pb': 1}
MIN_PEERS = 3
FIN = {'801780': '银行', '801790': '非银金融'}
FIELDS = ['code', 'industry', 'score_rank', 'pe_used', 'pb_ratio', 'momentum_pct', 'status',
          'days', 'exit_reason', 'r20', 'r60', 'r120', 'reference_return']
METRICS = ['r20', 'r60', 'r120', 'reference_return']


def rerank(universe, relative_weight):
    """按 V0/V2 口径重算综合分。relative_weight=0 即 V0。"""
    ranks = pd.DataFrame({
        'momentum': universe.momentum_pct, 'roe': universe.roe, 'growth': universe.growth,
        'pe': -universe.pe_used, 'pb': -universe.pb_ratio,
    }).rank(method='average')
    total = len(universe)
    info = {}
    for metric, field in (('pe', 'pe_used'), ('pb', 'pb_ratio')):
        raw = universe[field].where(universe[field].gt(0))
        med = raw.groupby(universe.industry).transform('median')
        count = raw.groupby(universe.industry).transform('count')
        premium = (raw / med - 1.0).where(count.ge(MIN_PEERS))
        rel = (-premium).rank(method='average')
        n = premium.count()
        rel = 1 + (rel - 1) * ((total - 1.0) / (n - 1)) if n > 1 else rel * np.nan
        info[metric] = dict(premium=premium, rel=rel, count=count)
        ranks[metric] = ranks[metric] * (1 - relative_weight) + rel.fillna(ranks[metric]) * relative_weight
    weighted = ranks.mul(pd.Series(WEIGHTS), axis=1).sum(axis=1) / sum(WEIGHTS.values())
    score = (weighted - 1.0) * (100.0 / (total - 1)) if total > 1 else 50.0
    out = universe.assign(entry=score, pe_abs_rank=universe.pe_used.rank(),
                          pe_rel_rank=info['pe']['rel'], pe_premium=info['pe']['premium'],
                          pb_premium=info['pb']['premium'], peers=info['pe']['count'])
    return out.sort_values(['entry', 'momentum_pct', 'code'], ascending=[False, False, True]), ranks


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


def structure(samples, label):
    rows = []
    for date, group in samples.groupby('date'):
        universe = group[group.score_rank.notna()].copy()
        if len(universe) < 10:
            continue
        v0, _ = rerank(universe, 0.0)
        v2, _ = rerank(universe, 0.5)
        top0, top2 = set(v0.head(6).code), set(v2.head(6).code)
        banks = universe[universe.industry.eq('801780')]
        rows.append(dict(
            date=date, n=len(universe),
            pe_corr=v0.pe_abs_rank.corr(v0.pe_rel_rank, method='spearman'),
            peers_median=v0.peers.median(), peers_lt3=(v0.peers < MIN_PEERS).mean(),
            bank_pe_abs=banks.pe_used.rank(pct=True).mean() if len(banks) else np.nan,
            bank_pe_rel=v0.loc[banks.index, 'pe_rel_rank'].rank(pct=True).mean() if len(banks) else np.nan,
            bank_pe_premium=v0.loc[banks.index, 'pe_premium'].mean() if len(banks) else np.nan,
            rest_pe_premium=v0.loc[~v0.index.isin(banks.index), 'pe_premium'].mean(),
            keep=len(top0 & top2), enter_pe=v2[~v2.code.isin(top0)].head(6).pe_used.mean(),
            leave_pe=v0[~v0.code.isin(top2)].head(6).pe_used.mean(),
            bank_top6_v0=v0.head(6).industry.eq('801780').sum(),
            bank_top6_v2=v2.head(6).industry.eq('801780').sum()))
    frame = pd.DataFrame(rows)
    print(f'\n=== {label}：{len(frame)} 个观察日，入榜平均 {frame.n.mean():.1f} 只')
    print(f'PE 绝对名次与池内相对名次的秩相关：{frame.pe_corr.mean():.3f}')
    print(f'同行业候选数中位 {frame.peers_median.median():.1f} 只，'
          f'不足 {MIN_PEERS} 只而无法算溢价的候选占 {frame.peers_lt3.mean():.1%}')
    print(f'银行 PE 分位：绝对 {frame.bank_pe_abs.mean():.3f} → 相对 {frame.bank_pe_rel.mean():.3f}；'
          f'银行平均溢价 {frame.bank_pe_premium.mean():+.1%}，其余候选 {frame.rest_pe_premium.mean():+.1%}')
    print(f'前 6 名重合 {frame.keep.mean():.2f} 只；'
          f'V2 顶进来的平均 PE {frame.enter_pe.mean():.1f}，被挤出去的 {frame.leave_pe.mean():.1f}；'
          f'前 6 名银行 V0 {frame.bank_top6_v0.mean():.2f} 只 → V2 {frame.bank_top6_v2.mean():.2f} 只')
    return frame


def swaps():
    trades = pd.read_csv(ROOT / 'jq' / (BASE + 'trades.csv'), parse_dates=['date'])
    samples = pd.read_csv(OUT / 'refill_samples.csv', parse_dates=['date'], dtype={'industry': str})
    active, rows, cash = set(), [], []
    for date, fills in trades.groupby('date', sort=True):
        active.difference_update(fills.loc[fills.side.eq('sell'), 'code'])
        buys = set(fills.loc[fills.side.eq('buy'), 'code'])
        if not buys:
            continue
        pool = samples[samples.date.eq(date)]
        held = pool[pool.code.isin(active)]
        counts = Counter(held.industry)
        universe = pool[pool.score_rank.notna()]
        v2, _ = rerank(universe, 0.5)
        available = pool[pool.eligible & ~pool.code.isin(active)]
        available = available[available.industry.map(counts).lt(2)].sort_values('score_rank')
        original = choose(available, counts, len(buys))
        assert set(original.code) == buys, date
        alt = v2[v2.eligible & ~v2.code.isin(active)]
        alt = choose(alt[alt.industry.map(counts).lt(2)], counts, len(buys))
        lost = original[~original.code.isin(alt.code)]
        added = alt[~alt.code.isin(original.code)]
        for (_, old), (_, new) in zip(lost.iterrows(), added.iterrows()):
            row = {'date': date}
            for field in FIELDS:
                row['old_' + field] = old[field]
                row['new_' + field] = new[field]
            for field in METRICS:
                row['delta_' + field] = new[field] - old[field]
            rows.append(row)
        if len(lost) > len(added):
            cash.append(lost.iloc[len(added):])
        active.update(buys)
    frame = pd.DataFrame(rows)
    print(f'\n=== V0 买入日按 V2 口径重排：{len(frame)} 笔替换，{frame.date.nunique()} 个交易日')
    for metric in METRICS:
        d = frame['delta_' + metric].dropna()
        day = frame.groupby('date')['delta_' + metric].mean().dropna()
        print(f'{metric:>17}  被挤掉 {frame["old_" + metric].mean():+.2%}  顶进来 {frame["new_" + metric].mean():+.2%}  '
              f'逐笔差 {d.mean():+.2%}（中位 {d.median():+.2%}，改善 {int(d.gt(0).sum())}/{len(d)}）  '
              f'按日等权 {day.mean():+.2%}（改善 {int(day.gt(0).sum())}/{len(day)} 日）')
    print(f'被挤掉股票平均 PE {frame.old_pe_used.mean():.1f}、PB {frame.old_pb_ratio.mean():.2f}；'
          f'顶进来平均 PE {frame.new_pe_used.mean():.1f}、PB {frame.new_pb_ratio.mean():.2f}')
    print(f'被挤掉中银行 {int(frame.old_industry.eq("801780").sum())} 笔、'
          f'非银 {int(frame.old_industry.eq("801790").sum())} 笔；'
          f'顶进来中银行 {int(frame.new_industry.eq("801780").sum())} 笔、'
          f'非银 {int(frame.new_industry.eq("801790").sum())} 笔')
    if cash:
        left = pd.concat(cash)
        print(f'另有 {len(left)} 笔被挤掉后无候选可补（留现金），'
              f'其完整回合均值 {left.reference_return.mean():+.2%}')
    frame.to_csv(OUT / 'valuation_v2_swaps.csv', index=False)
    return frame


def run():
    monthly = pd.read_csv(OUT / 'month_samples.csv', parse_dates=['date'], dtype={'industry': str})
    refill = pd.read_csv(OUT / 'refill_samples.csv', parse_dates=['date'], dtype={'industry': str})
    structure(monthly, '月初截面')
    structure(refill, 'V0 买入日截面')
    swaps()


if __name__ == '__main__':
    run()
