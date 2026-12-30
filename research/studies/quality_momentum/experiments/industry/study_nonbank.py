"""非银金融（801790）在质量动量 V0 上的完整结果：账户逐笔、池内生命周期、二级行业拆分、
补位日候选与行业上限挡掉的席位。只读现有 CSV，不改任何策略文件。
"""
from collections import Counter
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2] / 'results'
OUT = ROOT / 'lifecycle'
INDUSTRY = ROOT / 'industry'
BASE = 'quality_momentum_five_factor_equal_groups_fill_vacancies_'
NONBANK = '801790'
BANK = '801780'
METRICS = ['r20', 'r60', 'r120', 'reference_return']


def l2_intervals():
    members = pd.read_csv(INDUSTRY / 'sw_l2_members.csv', dtype=str)
    members['code'] = members.CON_CODE.str.split('.').str[0]
    members['entered'] = pd.to_datetime(members.INDATE.str.strip(), format='%Y%m%d', errors='coerce')
    blank = members.OUTDATE.isna() | members.OUTDATE.str.strip().eq('')
    members['exited'] = pd.to_datetime(members.OUTDATE.str.strip(), format='%Y%m%d',
                                       errors='coerce').where(~blank)
    return members[['code', 'INDEX_CODE', 'LEVEL2_NAME', 'entered', 'exited']]


def l2_at(intervals, codes, date):
    cutoff = pd.Timestamp(date)
    bare = {c: str(c).split('.')[0] for c in codes}
    part = intervals[intervals.code.isin(set(bare.values()))]
    active = part[(part.entered <= cutoff) & (part.exited.isna() | (part.exited > cutoff))]
    counts = active.groupby('code').INDEX_CODE.nunique()
    lookup = {code: group.INDEX_CODE.iat[0] for code, group in active.groupby('code')
              if counts[code] == 1}
    return {original: lookup[b] for original, b in bare.items() if b in lookup}


def dist(x, label):
    ret = x.reference_return.dropna()
    sold = x[x.status.eq('sold')]
    if ret.empty:
        return dict(分组=label, 段数=len(x))
    return dict(分组=label, 段数=len(x), 已卖=int(x.status.eq('sold').sum()),
                均值=ret.mean(), 中位=ret.median(), 胜率=ret.gt(0).mean(),
                亏20=ret.le(-.2).mean(), 盈50=ret.ge(.5).mean(),
                中位天=sold.days.median(),
                r20=x.r20.mean(), r60=x.r60.mean(), r120=x.r120.mean())


def account_rounds(trades, picks, intervals):
    industry = picks.set_index(['date', 'code']).industry
    detail = picks.set_index(['date', 'code'])
    rows = []
    for code, group in trades.groupby('code'):
        buys = group[group.side.eq('buy')].sort_values('date').reset_index(drop=True)
        sells = group[group.side.eq('sell')].sort_values('date').reset_index(drop=True)
        for i, buy in buys.iterrows():
            row = dict(code=code, buy_date=buy.date, industry=industry.get((buy.date, code)))
            if i < len(sells):
                sell = sells.iloc[i]
                row.update(sell_date=sell.date, days=(sell.date - buy.date).days,
                           trade_ret=sell.shares * sell.price / (buy.shares * buy.price) - 1,
                           share_ratio=sell.shares / buy.shares, closed=True)
            else:
                row.update(closed=False)
            rows.append(row)
    frame = pd.DataFrame(rows)
    frame['l2'] = [l2_at(intervals, [c], d).get(c) for c, d in zip(frame.code, frame.buy_date)]
    for field in ['score_rank', 'entry_score', 'pe_used', 'pb_ratio', 'momentum_pct', 'roe',
                  'growth', 'vol60', 'exit_reason', 'reference_return', 'mfe', 'mae',
                  'r20', 'r60', 'r120', 'status']:
        frame[field] = [detail[field].get((d, c)) for d, c in zip(frame.buy_date, frame.code)]
    return frame


def cap_blocked(trades, samples):
    """重建补位：记录因一级 2 只上限被跳过的非银候选。"""
    active, blocked, picks_by_date = set(), [], {}
    for date, fills in trades.groupby('date', sort=True):
        active.difference_update(fills.loc[fills.side.eq('sell'), 'code'])
        buys = set(fills.loc[fills.side.eq('buy'), 'code'])
        if not buys:
            continue
        pool = samples[samples.date.eq(date)]
        held = pool[pool.code.isin(active)]
        assert len(held) == len(active) and held.industry.notna().all(), date
        counts = Counter(held.industry)
        candidates = pool[pool.eligible & ~pool.code.isin(active)].sort_values('score_rank')
        picked = []
        for row in candidates.itertuples():
            if counts[row.industry] < 2:
                picked.append(row.Index)
                counts[row.industry] += 1
                if len(picked) == len(buys):
                    break
            elif row.industry == NONBANK:
                blocked.append(dict(date=date, code=row.code, score_rank=row.score_rank,
                                    held_nonbank=counts[NONBANK], status=row.status,
                                    days=row.days, exit_reason=row.exit_reason,
                                    r20=row.r20, r60=row.r60, r120=row.r120,
                                    reference_return=row.reference_return,
                                    marginal_rank=candidates.score_rank.iloc[len(buys) - 1]))
        chosen = candidates.loc[picked]
        assert set(chosen.code) == buys, date
        picks_by_date[date] = chosen
        active.update(buys)
    return pd.DataFrame(blocked), picks_by_date


def paired(samples, label):
    """同日配对：非银可买候选 对 其余可买候选。"""
    rows = []
    for date, group in samples[samples.eligible].groupby('date'):
        nb = group[group.industry.eq(NONBANK)]
        rest = group[~group.industry.isin([NONBANK, BANK])]
        if nb.empty or rest.empty:
            continue
        row = dict(date=date, n_nb=len(nb), n_rest=len(rest),
                   rank_nb=nb.score_rank.mean(), rank_rest=rest.score_rank.mean())
        for metric in METRICS:
            row['nb_' + metric] = nb[metric].mean()
            row['rest_' + metric] = rest[metric].mean()
            row['d_' + metric] = row['nb_' + metric] - row['rest_' + metric]
        rows.append(row)
    frame = pd.DataFrame(rows)
    print(f'\n=== {label}：{len(frame)} 个观察日（非银与其余可买候选同日配对）')
    print(f'非银每日 {frame.n_nb.mean():.2f} 只，其余 {frame.n_rest.mean():.1f} 只；'
          f'平均名次 {frame.rank_nb.mean():.1f} 对 {frame.rank_rest.mean():.1f}')
    for metric in METRICS:
        d = frame['d_' + metric].dropna()
        print(f'{metric:>17}  非银 {frame["nb_" + metric].mean():+.2%}  其余 {frame["rest_" + metric].mean():+.2%}  '
              f'按日差 {d.mean():+.2%}（中位 {d.median():+.2%}，非银更好 {int(d.gt(0).sum())}/{len(d)} 日）')
    print('按年（完整回合按日差）：')
    print(frame.groupby(frame.date.dt.year).d_reference_return.agg(['size', 'mean']).round(4).to_string())
    return frame


def run():
    intervals = l2_intervals()
    trades = pd.read_csv(ROOT / 'jq' / (BASE + 'trades.csv'), parse_dates=['date'])
    picks = pd.read_csv(OUT / 'v0_picks.csv', parse_dates=['date', 'end_date'], dtype={'industry': str})
    episodes = pd.read_csv(OUT / 'episodes.csv', parse_dates=['date', 'end_date'], dtype={'industry': str})
    refill = pd.read_csv(OUT / 'refill_samples.csv', parse_dates=['date'], dtype={'industry': str})
    monthly = pd.read_csv(OUT / 'month_samples.csv', parse_dates=['date'], dtype={'industry': str})

    # 1. 实际账户
    rounds = account_rounds(trades, picks, intervals)
    nb = rounds[rounds.industry.eq(NONBANK)]
    print(f'=== 实际账户：非银 {len(nb)} 笔买入（完整回合 {int(nb.closed.sum())} 笔），'
          f'其余 {len(rounds) - len(nb)} 笔')
    closed = nb[nb.closed]
    total_days = rounds[rounds.closed].days.sum()
    print(f'非银持有 {closed.days.sum()} 天，占全部持有天 {closed.days.sum() / total_days:.1%}；'
          f'成交口径均值 {closed.trade_ret.mean():+.2%}、中位 {closed.trade_ret.median():+.2%}、'
          f'胜率 {closed.trade_ret.gt(0).mean():.1%}；'
          f'生命周期口径均值 {closed.reference_return.mean():+.2%}、中位 {closed.reference_return.median():+.2%}')
    print('\n逐笔（成交口径 trade_ret 与生命周期口径 reference_return 并列）：')
    show = nb[['buy_date', 'sell_date', 'code', 'l2', 'score_rank', 'days', 'trade_ret',
               'reference_return', 'mfe', 'mae', 'exit_reason', 'status']].copy()
    show['l2'] = show.l2.map(intervals.drop_duplicates('INDEX_CODE')
                             .set_index('INDEX_CODE').LEVEL2_NAME)
    print(show.round(4).to_string(index=False))
    print('\n按申万二级：')
    print(nb.assign(l2=nb.l2.map(intervals.drop_duplicates('INDEX_CODE')
                                 .set_index('INDEX_CODE').LEVEL2_NAME))
          .groupby('l2', dropna=False)
          .agg(笔数=('code', 'size'), 完整回合=('closed', 'sum'),
               持有天=('days', 'sum'), 成交均值=('trade_ret', 'mean'),
               生命均值=('reference_return', 'mean')).round(4).to_string())
    print('\n按代码（同一只股票被反复买入的次数）：')
    print(nb.groupby('code').agg(笔数=('code', 'size'), 首次=('buy_date', 'min'),
                                 末次=('buy_date', 'max'),
                                 成交均值=('trade_ret', 'mean')).round(4).to_string())

    # 2. 池内生命周期
    print('\n=== 池内生命周期（episodes.csv，每次入池一段）')
    table = []
    for name, part in [('非银金融', episodes[episodes.industry.eq(NONBANK)]),
                       ('银行', episodes[episodes.industry.eq(BANK)]),
                       ('其余', episodes[~episodes.industry.isin([NONBANK, BANK])])]:
        table.append(dist(part, name))
        table.append(dist(part[part.eligible], name + '·可买'))
    nb_ep = episodes[episodes.industry.eq(NONBANK)].copy()
    nb_ep['l2'] = [l2_at(intervals, [c], d).get(c) for c, d in zip(nb_ep.code, nb_ep.date)]
    nb_ep['l2'] = nb_ep.l2.map(intervals.drop_duplicates('INDEX_CODE').set_index('INDEX_CODE').LEVEL2_NAME)
    for name, part in nb_ep.groupby('l2', dropna=False):
        table.append(dist(part, f'非银·{name}'))
        table.append(dist(part[part.eligible], f'非银·{name}·可买'))
    print(pd.DataFrame(table).round(4).to_string(index=False))
    print('\n非银退出原因：')
    print(nb_ep[nb_ep.status.eq('sold')].exit_reason.value_counts().to_string())
    print(f'\n非银池内 {nb_ep.code.nunique()} 只股票、{len(nb_ep)} 段；'
          f'入池时双闸门通过 {int(nb_ep.eligible.sum())} 段（{nb_ep.eligible.mean():.1%}），'
          f'其余行业 {episodes[~episodes.industry.isin([NONBANK, BANK])].eligible.mean():.1%}、'
          f'银行 {episodes[episodes.industry.eq(BANK)].eligible.mean():.1%}')

    # 3. 补位日候选与行业上限
    blocked, _ = cap_blocked(trades, refill)
    print(f'\n=== 补位日：非银被一级 2 只上限挡掉 {len(blocked)} 次'
          f'（{blocked.date.nunique() if len(blocked) else 0} 个交易日）')
    if len(blocked):
        print(blocked.round(4).to_string(index=False))
    nb_refill = refill[refill.industry.eq(NONBANK)]
    print(f'补位日截面非银 {len(nb_refill)} 行、{nb_refill.date.nunique()} 个交易日，'
          f'其中可买 {int(nb_refill.eligible.sum())} 行；实际买入 {int(picks.industry.eq(NONBANK).sum())} 笔')

    paired(refill, '补位日截面')
    paired(monthly, '月初截面')


if __name__ == '__main__':
    run()
