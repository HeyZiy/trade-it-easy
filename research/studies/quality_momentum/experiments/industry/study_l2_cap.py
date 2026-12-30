"""行业上限改口径：申万二级不重复（二级 1 只）＋保留一级 2 只，另附一级 1 只作为更严的对照。

沿用 review_lifecycle.py 的替换口径：按成交重建持仓与行业名额，固定原有卖出与补位日。
申万二级成员按 INDATE/OUTDATE 还原到每个补位日；本地缺二级的标的按独立桶处理并单独计数。
"""
from collections import Counter
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2] / 'results'
OUT = ROOT / 'lifecycle'
INDUSTRY = ROOT / 'industry'
BASE = 'quality_momentum_five_factor_equal_groups_fill_vacancies_'
FIELDS = ['code', 'industry', 'score_rank', 'pe_used', 'pb_ratio', 'momentum_pct', 'status',
          'days', 'exit_reason', 'r20', 'r60', 'r120', 'reference_return']
METRICS = ['r20', 'r60', 'r120', 'reference_return']
VARIANTS = {'二级不重复': 'l2', '一级1只': 'l1'}


def load_l2_members():
    cache = INDUSTRY / 'sw_l2_members.csv'
    if cache.exists():
        return pd.read_csv(cache, dtype=str)
    import sys
    root = Path(__file__).resolve().parents[5]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from src.config import setup_env
    setup_env()
    from data_provider.fetchers.amazingdata.industries import fetch_industry_base, fetch_industry_members
    base = fetch_industry_base()
    level2 = base[pd.to_numeric(base['LEVEL_TYPE'], errors='coerce') == 2]
    names = level2.set_index('INDEX_CODE')['LEVEL2_NAME'].to_dict()
    frames = []
    for index_code in sorted(level2['INDEX_CODE'].astype(str)):
        raw = fetch_industry_members(index_code)
        frame = raw if isinstance(raw, pd.DataFrame) else pd.concat(
            [v for v in raw.values() if isinstance(v, pd.DataFrame)], ignore_index=True)
        if frame.empty or not {'CON_CODE', 'INDATE', 'OUTDATE'} <= set(frame.columns):
            continue
        frame = frame[['CON_CODE', 'INDATE', 'OUTDATE']].copy()
        frame['INDEX_CODE'] = index_code
        frame['LEVEL2_NAME'] = names.get(index_code)
        frames.append(frame)
    members = pd.concat(frames, ignore_index=True)
    INDUSTRY.mkdir(parents=True, exist_ok=True)
    members.to_csv(cache, index=False)
    return members


def parse_day(series):
    """INDATE/OUTDATE 可能是 int、float 或字符串，统一按 %Y%m%d 解析。"""
    text = series.astype(str).str.strip().str.replace(r'\.0$', '', regex=True)
    return pd.to_datetime(text, format='%Y%m%d', errors='coerce')


def l2_intervals(members):
    members = members.copy()
    members['code'] = members['CON_CODE'].astype(str).str.split('.').str[0]
    members['entered'] = parse_day(members['INDATE'])
    members['exited'] = parse_day(members['OUTDATE'])
    return members[['code', 'INDEX_CODE', 'LEVEL2_NAME', 'entered', 'exited']]


def l2_at(intervals, codes, date):
    """codes 用面板口径（含 .XSHG/.XSHE），返回按原代码索引的二级行业代码。"""
    cutoff = pd.Timestamp(date)
    bare = {c: str(c).split('.')[0] for c in codes}
    part = intervals[intervals.code.isin(set(bare.values()))]
    active = part[(part.entered <= cutoff) & (part.exited.isna() | (part.exited > cutoff))]
    counts = active.groupby('code').INDEX_CODE.nunique()
    lookup = {code: group.INDEX_CODE.iat[0] for code, group in active.groupby('code')
              if counts[code] == 1}
    return {original: lookup[b] for original, b in bare.items() if b in lookup}


def choose(frame, counts, n, level, l2, held_l2=None):
    """level='base' 一级 2 只；'l1' 一级 1 只；'l2' 二级 1 只且一级仍 2 只。"""
    counts = Counter(counts)
    l2counts = Counter(held_l2 or {})
    picked = []
    for row in frame.itertuples():
        key1 = row.industry
        key2 = l2.get(row.code)
        if level == 'base':
            ok = counts[key1] < 2
        elif level == 'l1':
            ok = counts[key1] < 1
        else:
            ok = counts[key1] < 2 and (key2 is None or l2counts[key2] < 1)
        if ok:
            picked.append(row.Index)
            counts[key1] += 1
            if key2 is not None:
                l2counts[key2] += 1
        if len(picked) == n:
            break
    return frame.loc[picked]


def run():
    members = load_l2_members()
    intervals = l2_intervals(members)
    trades = pd.read_csv(ROOT / 'jq' / (BASE + 'trades.csv'), parse_dates=['date'])
    samples = pd.read_csv(OUT / 'refill_samples.csv', parse_dates=['date'], dtype={'industry': str})
    active, rows, cash = set(), {k: [] for k in VARIANTS}, {k: [] for k in VARIANTS}
    unknown, collisions = set(), []
    for date, fills in trades.groupby('date', sort=True):
        active.difference_update(fills.loc[fills.side.eq('sell'), 'code'])
        buys = set(fills.loc[fills.side.eq('buy'), 'code'])
        if not buys:
            continue
        pool = samples[samples.date.eq(date)]
        held = pool[pool.code.isin(active)]
        assert len(held) == len(active) and held.industry.notna().all(), date
        codes = set(pool.code) | active
        l2 = l2_at(intervals, codes, date)
        unknown |= {c for c in pool.code if c not in l2}
        counts = Counter(held.industry)
        held_l2 = Counter(l2[c] for c in active if c in l2)
        available = pool[pool.eligible & ~pool.code.isin(active)]
        available = available[available.industry.map(counts).lt(2)].sort_values('score_rank')
        original = choose(available, counts, len(buys), 'base', l2)
        assert set(original.code) == buys, date
        after = Counter(l2[c] for c in (active | buys) if c in l2)
        dup = {k: v for k, v in after.items() if v > 1}
        if dup:
            collisions.append((date, dup))
        for name, level in VARIANTS.items():
            alt = choose(available, counts, len(buys), level, l2, held_l2)
            lost = original[~original.code.isin(alt.code)]
            added = alt[~alt.code.isin(original.code)]
            for (_, old), (_, new) in zip(lost.iterrows(), added.iterrows()):
                row = {'date': date, 'variant': name,
                       'old_l2': l2.get(old.code), 'new_l2': l2.get(new.code)}
                for field in FIELDS:
                    row['old_' + field] = old[field]
                    row['new_' + field] = new[field]
                for field in METRICS:
                    row['delta_' + field] = new[field] - old[field]
                rows[name].append(row)
            if len(lost) > len(added):
                cash[name].append(lost.iloc[len(added):])
        active.update(buys)

    names = members.drop_duplicates('INDEX_CODE').set_index('INDEX_CODE')['LEVEL2_NAME'].to_dict()
    print(f'申万二级成员表 {len(members)} 行；补位日候选中缺二级的标的 {len(unknown)} 只')
    print(f'原口径下买入后出现同一申万二级 2 只的补位日 {len(collisions)} 个')
    for date, dup in collisions[:12]:
        print('  ', date.strftime('%Y-%m-%d'), '、'.join(f'{names.get(k, k)}×{v}' for k, v in dup.items()))
    for name in VARIANTS:
        frame = pd.DataFrame(rows[name])
        left = pd.concat(cash[name]) if cash[name] else pd.DataFrame()
        if frame.empty:
            print(f'\n{name}: 无替换')
            continue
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
              f'≤-20% {int(both.old_reference_return.le(-.2).sum())} 对 {int(both.new_reference_return.le(-.2).sum())} 笔')
        print('被挤掉最多的申万一级：')
        print(frame.old_industry.value_counts().head(8).to_string())
        if name == '二级不重复':
            print('被挤掉最多的申万二级：')
            print(frame.old_l2.map(lambda k: names.get(k, k)).value_counts().head(10).to_string())
        if not left.empty:
            print(f'另有 {len(left)} 笔被挤掉后无候选可补（留现金），完整回合均值 {left.reference_return.mean():+.2%}')
        frame.to_csv(OUT / f'industry_cap_{VARIANTS[name]}_swaps.csv', index=False)


if __name__ == '__main__':
    run()
