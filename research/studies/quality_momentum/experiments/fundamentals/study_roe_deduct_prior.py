# -*- coding: utf-8 -*-
"""ROE_TTM 扣非口径的第一层先验（固定 V0 卖出与补位日，只替换 ROE 排名）。

从 AmazingData 的合并报表累计扣非净利润（NET_PRO_AFTER_DED_NR_GL）还原 TTM，
按 lifecycle 面板的 report_period 对齐，只替换五因子里的 roe_score 重排补位，
量被挤掉与顶进来的 20/60/120 日及完整回合收益差。不模拟账户净值与回撤。

用法（项目根目录）：
    .conda/python.exe -X utf8 -m research.studies.quality_momentum.experiments.fundamentals.study_roe_deduct_prior
    ... --refresh   # 重新拉取 AD 累计扣非缓存
"""
from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

from data_provider.fetchers.amazingdata.fundamentals import _info_call

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'results' / 'lifecycle'
RESULTS = ROOT / 'results'
BASE = 'quality_momentum_five_factor_equal_groups_fill_vacancies_'
INCOME_CACHE = OUT / 'roe_deduct_income.csv'
SWAPS_CSV = OUT / 'roe_deduct_swaps.csv'
WEIGHTS = {'momentum_pct': 2, 'roe': 1, 'growth': 1, 'pe_used': 1, 'pb_ratio': 1}
COLUMNS = ('REPORTING_PERIOD', 'ANN_DATE', 'ACTUAL_ANN_DATE', 'STATEMENT_TYPE',
           'NET_PRO_EXCL_MIN_INT_INC', 'NET_PRO_AFTER_DED_NR_GL')
BATCH = 32


def _period(series: pd.Series) -> pd.Series:
    return pd.to_datetime(series.astype(str), format='%Y%m%d', errors='coerce')


def _date(series: pd.Series) -> pd.Series:
    return pd.to_datetime(series.astype(str), format='%Y%m%d', errors='coerce')


def fetch_income(codes: list[str], refresh: bool = False) -> pd.DataFrame:
    """缓存 ST=1 合并报表累计利润（归母 + 扣非），按 (code, period, pub) 去重。"""
    if INCOME_CACHE.exists() and not refresh:
        return pd.read_csv(INCOME_CACHE, dtype={'code': str, 'period': str, 'pub': str})
    frames = []
    bare = sorted({c.split('.')[0] for c in codes})
    for start in range(0, len(bare), BATCH):
        batch = bare[start:start + BATCH]
        raw = _info_call('get_income', batch, '2012-01-01', '2026-12-31', COLUMNS)
        for code, df in raw.items():
            df = df.copy()
            df['STATEMENT_TYPE'] = df['STATEMENT_TYPE'].astype(str)
            df = df[df.STATEMENT_TYPE.eq('1')].copy()
            if df.empty:
                continue
            df['code'] = code
            df['period'] = _period(df['REPORTING_PERIOD']).dt.strftime('%Y-%m-%d')
            ann = _date(df['ANN_DATE'])
            actual = _date(df['ACTUAL_ANN_DATE'])
            df['pub'] = actual.fillna(ann).dt.strftime('%Y-%m-%d')
            frames.append(df[['code', 'period', 'pub', 'NET_PRO_EXCL_MIN_INT_INC',
                              'NET_PRO_AFTER_DED_NR_GL']])
        print(f'AD 累计利润 {start + len(batch)}/{len(bare)}', flush=True)
    out = pd.concat(frames, ignore_index=True)
    out = out.dropna(subset=['period', 'pub'])
    out = out[(out.pub >= out.period) & out.period.str.endswith(('03-31', '06-30', '09-30', '12-31'))]
    # 同报告期取最晚披露，同披露日的多行按空值最少优先。
    out['nonnull'] = out[['NET_PRO_EXCL_MIN_INT_INC', 'NET_PRO_AFTER_DED_NR_GL']].notna().sum(axis=1)
    out = out.sort_values(['code', 'period', 'pub', 'nonnull']).drop_duplicates(
        ['code', 'period'], keep='last').drop(columns='nonnull')
    out.to_csv(INCOME_CACHE, index=False)
    return out


def _ttm(cum: dict[pd.Timestamp, float], period: pd.Timestamp, field: str) -> float:
    """由合并报表累计值还原 TTM；Q4 直接取全年，其余用当年累计 + 上年 Q4 − 上年同季。"""
    value = cum.get((period, field))
    if value is None or not np.isfinite(value):
        return np.nan
    if period.month == 12:
        return value
    prev_year = period.year - 1
    q4 = cum.get((pd.Timestamp(f'{prev_year}-12-31'), field))
    same = cum.get((pd.Timestamp(f'{prev_year}-{period.month:02d}-{period.day:02d}'), field))
    if not np.isfinite(q4) or not np.isfinite(same):
        return np.nan
    return value + q4 - same


def add_deduct_roe(samples: pd.DataFrame, income: pd.DataFrame, asof_map: dict[str, str]) -> tuple[pd.DataFrame, dict]:
    """按每行的可见报告期计算扣非 TTM，并与归母 TTM 比值换算成 roe_deduct。"""
    by_code = {code: grp for code, grp in income.groupby('code')}
    bare = samples['code'].str.split('.').str[0]
    periods = pd.to_datetime(samples['report_period'], errors='coerce')
    asof = pd.to_datetime(samples['date'].map(asof_map), errors='coerce')
    ded_ttm = np.full(len(samples), np.nan)
    par_ttm = np.full(len(samples), np.nan)
    visible_ok = np.zeros(len(samples), dtype=bool)
    cache: dict[tuple, tuple] = {}
    bare_set = set(bare)
    for code, grp in by_code.items():
        if code not in bare_set:
            continue
        pub = pd.to_datetime(grp['pub'], errors='coerce')
        per = pd.to_datetime(grp['period'], errors='coerce')
        parent = pd.to_numeric(grp['NET_PRO_EXCL_MIN_INT_INC'], errors='coerce').to_numpy()
        deduct = pd.to_numeric(grp['NET_PRO_AFTER_DED_NR_GL'], errors='coerce').to_numpy()
        cum = {}
        for p, t, a, b in zip(per, pub, parent, deduct):
            if pd.notna(p) and pd.notna(t):
                cum[(p, 'parent')] = a
                cum[(p, 'deduct')] = b
                cum[(p, 'pub')] = t
        for pos in np.flatnonzero(bare.to_numpy() == code):
            cutoff = asof.iloc[pos]
            k = (code, cutoff, periods.iloc[pos])
            if pd.isna(cutoff) or pd.isna(periods.iloc[pos]):
                continue
            if k in cache:
                ded_ttm[pos], par_ttm[pos], visible_ok[pos] = cache[k]
                continue
            rp = periods.iloc[pos]
            # 面板 report_period 必须在截止日可见；Q4 与去年同季须早于该报告期披露。
            pub_rp = cum.get((rp, 'pub'))
            if pub_rp is None or pd.isna(pub_rp) or pub_rp > cutoff:
                cache[k] = (np.nan, np.nan, False)
                continue
            d = _ttm(cum, rp, 'deduct')
            p = _ttm(cum, rp, 'parent')
            cache[k] = (d, p, True)
            ded_ttm[pos], par_ttm[pos], visible_ok[pos] = d, p, True

    out = samples.copy()
    out['deduct_ttm'] = ded_ttm
    out['parent_ttm'] = par_ttm
    equity = out['market_cap'] * 1e8 / out['pb_ratio'].where(out['pb_ratio'] > 0)
    out['roe_deduct'] = out['deduct_ttm'] / equity * 100
    out['roe_deduct_ratio'] = out['roe'] * (out['deduct_ttm'] / out['parent_ttm'])
    out.loc[out['parent_ttm'].abs().le(1e-6), 'roe_deduct_ratio'] = np.nan
    rel = (out['parent_ttm'] / equity * 100 - out['roe']).abs() / out['roe'].abs().clip(lower=1e-6)
    stats = {
        'rows': len(out),
        'visible': int(visible_ok.sum()),
        'deduct_known': int(out['deduct_ttm'].notna().sum()),
        'roe_deduct_known': int(out['roe_deduct'].notna().sum()),
        'ranked': int(out['score_rank'].notna().sum()),
        'ranked_deduct_known': int(out.loc[out['score_rank'].notna(), 'roe_deduct'].notna().sum()),
        'parent_roe_median_rel_err': round(float(rel.median()), 5),
        'parent_roe_p95_rel_err': round(float(rel.quantile(0.95)), 5),
        'parent_roe_gt5pct': int((rel > 0.05).sum()),
    }
    return out, stats


def rank_deduct(frame: pd.DataFrame) -> pd.DataFrame:
    """在 V0 排名集合上只替换 roe 输入，重算五因子百分位与并列稳定顺序。"""
    out = frame.copy()
    out['new_rank'] = np.nan
    out['deduct_entry_score'] = np.nan
    for _, x in out.groupby('date'):
        ranked = x[x['score_rank'].notna() & x['roe_deduct'].notna()].copy()
        if len(ranked) < 2:
            continue
        factors = pd.DataFrame({
            'momentum_pct': ranked['momentum_pct'],
            'roe': ranked['roe_deduct'],
            'growth': ranked['growth'],
            'pe_used': -ranked['pe_used'],
            'pb_ratio': -ranked['pb_ratio'],
        }).rank(method='average')
        wscore = factors.mul(pd.Series(WEIGHTS), axis=1).sum(axis=1, skipna=False)
        score = (wscore / sum(WEIGHTS.values()) - 1.0) * (100.0 / (len(ranked) - 1))
        order = ranked['momentum_pct'].sort_values(ascending=False, kind='stable').index
        order = sorted(order, key=lambda c: -score.at[c])
        for i, code in enumerate(order, 1):
            out.at[code, 'new_rank'] = i
            out.at[code, 'deduct_entry_score'] = score.at[code]
    return out


def choose(frame: pd.DataFrame, counts: Counter, n: int) -> pd.DataFrame:
    counts = counts.copy()
    picked = []
    for idx, row in frame.iterrows():
        if counts[row.industry] < 2:
            picked.append(idx)
            counts[row.industry] += 1
        if len(picked) == n:
            break
    if len(picked) != n:
        raise ValueError(f'候选不足，不能复原补位：{n} vs {len(picked)}')
    return frame.loc[picked]


def build_swaps(samples: pd.DataFrame, trades: pd.DataFrame) -> pd.DataFrame:
    rows = []
    active: set[str] = set()
    for date, fills in trades.groupby('date', sort=True):
        sells = set(fills.loc[fills.side.eq('sell'), 'code'])
        buys = set(fills.loc[fills.side.eq('buy'), 'code'])
        active.difference_update(sells)
        if not buys:
            continue
        pool = samples[samples.date.eq(date)]
        held = pool[pool.code.isin(active)]
        assert len(held) == len(active) and held.industry.notna().all(), date
        counts = Counter(held.industry)
        available = pool[pool.eligible & ~pool.code.isin(active)].copy()
        available = available[available.industry.map(counts).lt(2)]
        assert available.industry.notna().all(), date
        v0 = choose(available.sort_values('score_rank'), counts, len(buys))
        assert set(v0.code) == buys, date
        alt_pool = available[available.new_rank.notna()]
        alt = choose(alt_pool.sort_values(['deduct_entry_score', 'momentum_pct', 'code'],
                                          ascending=[False, False, True]), counts, len(buys))
        # 按集合差配对：同日多笔买入时只算真正换掉的席位，内部名次互换不计替换。
        lost = v0[~v0.code.isin(alt.code)]
        added = alt[~alt.code.isin(v0.code)]
        assert len(lost) == len(added), date
        for (_, old), (_, new) in zip(lost.iterrows(), added.iterrows(), strict=True):
            case = {'date': date}
            for field in ['code', 'episode', 'industry', 'score_rank', 'roe', 'roe_deduct',
                          'growth', 'pe_used', 'pb_ratio', 'report_period', 'status', 'days',
                          'exit_reason', 'r20', 'r60', 'r120', 'reference_return']:
                case['old_' + field] = old[field]
                case['new_' + field] = new[field]
            for key in ['new_rank', 'deduct_entry_score']:
                case['old_' + key] = old[key]
                case['new_' + key] = new[key]
            for key in ['r20', 'r60', 'r120', 'reference_return']:
                case['delta_' + key] = new[key] - old[key]
            rows.append(case)
        active.update(buys)
    return pd.DataFrame(rows)


def summarize(swaps: pd.DataFrame) -> None:
    keys = ['r20', 'r60', 'r120', 'reference_return']
    print(f'逐笔替换 {len(swaps)} 笔，涉及 {swaps.date.nunique()} 个补位日')
    for key in keys:
        d = swaps['delta_' + key].dropna()
        print(f'  逐笔 {key}: 均值 {d.mean():+.4f} 中位 {d.median():+.4f} 改善 {int((d > 0).sum())}/{len(d)}')
    by_day = swaps.groupby('date')[['delta_' + k for k in keys]].mean()
    print(f'  按交易日等权（{len(by_day)} 日）:')
    for key in keys:
        d = by_day['delta_' + key].dropna()
        print(f'    {key}: 均值 {d.mean():+.4f} 中位 {d.median():+.4f} 改善 {int((d > 0).sum())}/{len(d)}')
    for side in ('old', 'new'):
        d = swaps[side + '_reference_return'].dropna()
        print(f'  {side} 完整回合: 均值 {d.mean():+.4f} 中位 {d.median():+.4f} '
              f'≥+50% {int((d >= 0.5).sum())} ≤-20% {int((d <= -0.2).sum())}')


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--refresh', action='store_true')
    args = parser.parse_args()
    samples = pd.read_csv(OUT / 'refill_samples.csv')
    trades = pd.read_csv(RESULTS / 'jq' / (BASE + 'trades.csv'))
    asof_map = {}
    for path in sorted((OUT / 'raw').glob('qm_pool_v0_*.csv')):
        part = pd.read_csv(path, usecols=['kind', 'date', 'asof'],
                           dtype={'date': str, 'asof': str}, low_memory=False)
        asof_map.update(dict(part[part.kind.eq('day')][['date', 'asof']].dropna().values))
    income = fetch_income(samples.code.unique().tolist(), refresh=args.refresh)
    samples, stats = add_deduct_roe(samples, income, asof_map)
    print('扣非覆盖', stats)
    samples = rank_deduct(samples)
    swaps = build_swaps(samples, trades)
    swaps.to_csv(SWAPS_CSV, index=False)
    print('明细', SWAPS_CSV)
    summarize(swaps)


if __name__ == '__main__':
    main()
