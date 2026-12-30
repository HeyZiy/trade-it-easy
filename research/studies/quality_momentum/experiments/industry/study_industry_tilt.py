"""检查五因子排名是否系统性偏向金融（银行 801780、非银金融 801790）。只读现有 CSV。"""
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2] / 'results'
OUT = ROOT / 'lifecycle'
BASE = 'quality_momentum_five_factor_equal_groups_fill_vacancies_'
FIN = {'801780': '银行', '801790': '非银金融'}
WEIGHTS = {'momentum': 2, 'roe': 1, 'growth': 1, 'pe': 1, 'pb': 1}


def factor_scores(universe):
    """按 V0 口径在当日入榜子集上重算五因子分与综合分。"""
    ranks = pd.DataFrame({
        'momentum': universe.momentum_pct, 'roe': universe.roe, 'growth': universe.growth,
        'pe': -universe.pe_used, 'pb': -universe.pb_ratio,
    }).rank(method='average')
    weighted = ranks.mul(pd.Series(WEIGHTS), axis=1).sum(axis=1) / sum(WEIGHTS.values())
    count = len(universe)
    scores = (ranks - 1.0) * (100.0 / (count - 1)) if count > 1 else ranks * 50
    scores['entry'] = (weighted - 1.0) * (100.0 / (count - 1)) if count > 1 else 50.0
    return scores


def ranking_view(samples, label):
    rows, factors = [], []
    for date, group in samples.groupby('date'):
        universe = group[group.score_rank.notna()].copy()
        if len(universe) < 10:
            continue
        universe['fin'] = universe.industry.isin(FIN)
        universe['bank'] = universe.industry.eq('801780')
        universe = universe.sort_values('score_rank')
        scores = factor_scores(universe)
        universe = universe.join(scores.add_prefix('s_'))
        top = universe.head(6)
        rows.append(dict(date=date, n=len(universe),
                         fin_share=universe.fin.mean(), bank_share=universe.bank.mean(),
                         fin_top6=top.fin.sum(), bank_top6=top.bank.sum(),
                         fin_top10=universe.head(10).fin.sum(),
                         fin_top20=universe.head(20).fin.sum(),
                         fin_eligible=universe[universe.eligible].fin.sum(),
                         eligible_n=int(universe.eligible.sum()),
                         fin_rank_pct=universe.loc[universe.fin, 'score_rank'].mean() / len(universe),
                         rest_rank_pct=universe.loc[~universe.fin, 'score_rank'].mean() / len(universe)))
        for key, part in universe.groupby(universe.industry.map(FIN).fillna('其他')):
            factors.append(dict(date=date, group=key, n=len(part),
                                **{k: part['s_' + k].mean() for k in WEIGHTS},
                                entry=part.s_entry.mean(),
                                vol60=part.vol60.mean(), raw_pe=part.pe_used.mean(),
                                raw_pb=part.pb_ratio.mean(), raw_roe=part.roe.mean(),
                                raw_growth=part.growth.mean(),
                                raw_momentum=part.momentum_pct.mean()))
    frame, fframe = pd.DataFrame(rows), pd.DataFrame(factors)
    print(f'\n=== {label}：{len(frame)} 个观察日，入榜平均 {frame.n.mean():.1f} 只')
    print(f'入榜中金融占比 {frame.fin_share.mean():.1%}（银行 {frame.bank_share.mean():.1%}）')
    print(f'前 6 名中金融 {frame.fin_top6.mean():.2f} 只（银行 {frame.bank_top6.mean():.2f} 只），'
          f'按占比随机应为 {frame.fin_share.mean() * 6:.2f} 只')
    print(f'前 10 名金融 {frame.fin_top10.mean():.2f} 只（随机 {frame.fin_share.mean() * 10:.2f}），'
          f'前 20 名 {frame.fin_top20.mean():.2f} 只（随机 {frame.fin_share.mean() * 20:.2f}）')
    print(f'当日可买（双闸门通过）{frame.eligible_n.mean():.1f} 只，其中金融 {frame.fin_eligible.mean():.2f} 只')
    print(f'平均名次分位：金融 {frame.fin_rank_pct.mean():.3f}，其余 {frame.rest_rank_pct.mean():.3f}（越小越靠前）')
    yearly = frame.groupby(frame.date.dt.year).agg(观察日=('n', 'size'),
                                                  入榜金融占比=('fin_share', 'mean'),
                                                  前六金融=('fin_top6', 'mean'),
                                                  前六银行=('bank_top6', 'mean'))
    print('按年：')
    print(yearly.round(3).to_string())
    print('分因子平均分（0–100，越高越有利）：')
    table = fframe.groupby('group')[['entry'] + list(WEIGHTS) +
                                   ['vol60', 'raw_pe', 'raw_pb', 'raw_roe', 'raw_growth', 'raw_momentum', 'n']].mean()
    print(table.round(2).to_string())
    return frame, fframe


def portfolio_view():
    trades = pd.read_csv(ROOT / 'jq' / (BASE + 'trades.csv'), parse_dates=['date'])
    picks = pd.read_csv(OUT / 'v0_picks.csv', parse_dates=['date', 'end_date'], dtype={'industry': str})
    industry = picks.set_index(['date', 'code']).industry
    rows = []
    for code, group in trades.groupby('code'):
        buys = group[group.side.eq('buy')].sort_values('date').reset_index(drop=True)
        sells = group[group.side.eq('sell')].sort_values('date').reset_index(drop=True)
        for i, buy in buys.iterrows():
            if i >= len(sells):
                continue
            sell = sells.iloc[i]
            rows.append(dict(code=code, buy_date=buy.date, sell_date=sell.date,
                             days=(sell.date - buy.date).days,
                             ret=sell.shares * sell.price / (buy.shares * buy.price) - 1,
                             industry=industry.get((buy.date, code))))
    frame = pd.DataFrame(rows)
    frame['group'] = frame.industry.map(FIN).fillna('其他')
    total_days = frame.days.sum()
    print(f'\n=== 实际账户：{len(frame)} 个完整回合')
    for key, part in frame.groupby('group'):
        print(f'{key:>6}：{len(part):3d} 笔（{len(part) / len(frame):.1%}），'
              f'持有 {part.days.sum():6d} 天（占 {part.days.sum() / total_days:.1%}），'
              f'回合均值 {part.ret.mean():+.2%}，中位 {part.ret.median():+.2%}，'
              f'胜率 {part.ret.gt(0).mean():.1%}')
    print('按行业（笔数≥3）：')
    table = frame.groupby('industry').agg(笔数=('ret', 'size'), 持有天=('days', 'sum'),
                                          均值=('ret', 'mean'), 中位=('ret', 'median'))
    table['天占比'] = table.持有天 / total_days
    print(table[table.笔数 >= 3].sort_values('持有天', ascending=False).round(4).to_string())
    print('\n金融逐笔：')
    print(frame[frame.group.ne('其他')].assign(行业=frame.industry.map(FIN))
          .sort_values('buy_date')[['buy_date', 'sell_date', 'code', '行业', 'days', 'ret']]
          .to_string(index=False))
    print('\n金融持有天数按年（占当年组合持有天数）：')
    rows = []
    for year, part in frame.groupby(frame.buy_date.dt.year):
        rows.append(dict(year=year, 回合=len(part), 金融回合=int(part.group.ne('其他').sum()),
                         金融天占比=part.loc[part.group.ne('其他'), 'days'].sum() / part.days.sum()))
    print(pd.DataFrame(rows).round(3).to_string(index=False))
    return frame


def run():
    monthly = pd.read_csv(OUT / 'month_samples.csv', parse_dates=['date'], dtype={'industry': str})
    refill = pd.read_csv(OUT / 'refill_samples.csv', parse_dates=['date'], dtype={'industry': str})
    ranking_view(monthly, '月初截面')
    ranking_view(refill, 'V0 买入日截面')
    portfolio_view()


if __name__ == '__main__':
    run()
