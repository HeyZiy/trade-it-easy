"""全榜的波动率惩罚。项目根目录运行 python -m research.studies.quality_momentum.experiments.entry.study_volatility_penalty。"""
from collections import Counter
from itertools import zip_longest

import numpy as np
import pandas as pd

from . import study_momentum_only as m

OUT = m.ROOT / 'volatility_penalty'
LIMIT = 35.
EXCESS = ('half', 'excess', 'double', 'variance')
TRIALS = ('rankvol', 'linear') + EXCESS
RULES = ('gated', 'raw', 'budget', 'zero') + TRIALS


def penalty_scores(score, vol, percentile):
    """输入为全榜综合分和以百分点表示的年化波动率。扣完后不截断、不重算分位。"""
    extra = (vol - LIMIT).clip(lower=0.)
    return {
        'rankvol': score - percentile / 3.,
        'linear': score - vol,
        'half': score - extra / 2.,
        'excess': score - extra,
        'double': score - extra * 2.,
        'variance': score * (LIMIT / vol.clip(lower=LIMIT)) ** 2,
    }


def rerank(frame):
    x = frame[frame.raw.notna()]
    if (x.duplicated(m.KEY).any() or not x.index.is_unique or not np.isfinite(
            x[['raw_score', 'vol', 'm252']].to_numpy()).all() or (x.vol < 0).any()):
        raise ValueError('排名输入缺失或重复')
    g = x.groupby('date').vol
    count = g.transform('size')
    pct = ((g.rank() - 1) * 100 / (count - 1).clip(lower=1)).where(count > 1, 50.)
    result = pd.DataFrame(index=x.index)
    for rule, score in penalty_scores(x.raw_score, x.vol, pct).items():
        # 分位相减时避免浮点舍入拆开理论同分，其他规则沿用原始精度。
        points = score.round(11) if rule == 'rankvol' else score
        order = x[m.KEY + ['m252']].assign(points=points).sort_values(
            ['date', 'points', 'm252', 'code'], ascending=[True, False, False, True])
        result[rule] = order.groupby('date').cumcount() + 1
        result[rule + '_score'] = score
    if result.isna().any().any():
        raise ValueError('不能过滤任一高波股')
    return frame.join(result)


def current():
    x = rerank(m.current_ranks())
    for rule in TRIALS:
        x[rule + '_after_ma20'] = x[rule].where(x.ma20_pass).rank().astype('Int64')
    fields = ['date', 'code', 'name', 'vol', 'ma20_pass', 'm252', 'past60', 'dd60']
    fields += [rule + suffix for rule in RULES for suffix in ('', '_score', '_after_ma20')]
    x[fields].to_csv(OUT / 'v12_ranks.csv', index=False, encoding='utf-8-sig')
    print(x[['name', 'vol', 'ma20_pass', *RULES]].head(12).round(2).to_string(index=False))
    for rule in RULES:
        print(rule, x[x.ma20_pass].nsmallest(6, rule).name.tolist())


def own_choices(x, orders):
    """保持试验组当日模拟旧仓、卖出和已成交笔数，计算跳过高波股会补谁。"""
    selected = []
    dates = orders.loc[orders.side.eq('buy'), 'date']
    columns = m.KEY + ['vol', 'industry', 'tradable', 'post', *EXCESS]
    books = dict(list(x.loc[x.date.isin(dates), columns].groupby('date')))
    for rule in EXCESS:
        held = set()
        for date, orders_today in orders[orders.rule.eq(rule)].groupby('date'):
            held.difference_update(orders_today.loc[orders_today.side.eq('sell'), 'code'])
            buys = set(orders_today.loc[orders_today.side.eq('buy'), 'code'])
            if not buys:
                continue
            book = books[date]
            prev = book[book.code.isin(held)]
            if len(prev) != len(held) or prev.industry.isna().any():
                raise ValueError(f'{date} 旧仓行业不完整')
            free = book[book.tradable & ~book.code.isin(held) & book.industry.notna()]
            counts = Counter(prev.industry)
            actual = m.choose(free.dropna(subset=[rule]).sort_values(rule), counts, len(buys))
            if set(actual.code) != buys:
                raise ValueError(f'{rule} {date} 选股和回放不符')
            held.update(buys)
            if actual.vol.lt(LIMIT).all():
                continue
            # 各组旧仓不同，顺延到榜尾可能仍有空位，用现金作该席的对照。
            ranked = free.dropna(subset=['post']).sort_values('post')
            occupied = ranked.industry.map(dict(counts)).fillna(0)
            control = ranked[ranked.groupby('industry').cumcount() + occupied < 2].head(len(buys))
            new = actual[~actual.code.isin(control.code)]
            old = control[~control.code.isin(actual.code)]
            if not new.vol.ge(LIMIT).all() or len(new) != actual.vol.ge(LIMIT).sum():
                raise ValueError('惩罚改变了低波股之间的相对顺序')
            for a, b in zip_longest(new.itertuples(), old.itertuples()):
                selected.append((rule, date, a.code, a.vol, b.code if b else 'CASH',
                                 b.vol if b else np.nan))
    return pd.DataFrame(selected, columns=['rule', 'date', 'new_code', 'new_ad_vol60',
                                           'old_code', 'old_ad_vol60'])


def own_replacements(x, orders):
    pairs = own_choices(x, orders)
    # 用生命周期的复权路径从本次开盘重新起算，出池后持现金。回报仅在选股完毕后附加。
    fields = m.KEY + ['episode', 'path_return', 'open_ratio', 'close_ratio']
    path = pd.read_csv(m.LIFE / 'paths.csv', usecols=fields).sort_values(['episode', 'date'])
    gross = path.path_return + 1
    grouped = gross.groupby(path.episode)
    end = grouped.shift(-59)
    ended = path.groupby('episode').cumcount(ascending=False).lt(59)
    sold = pd.read_csv(m.LIFE / 'episodes.csv', usecols=['episode', 'status'])
    sold = set(sold.loc[sold.status.eq('sold'), 'episode'])
    end = end.mask(ended & path.episode.isin(sold), grouped.transform('last'))
    path['r60'] = (end / gross * path.close_ratio / path.open_ratio - 1).where(
        path.date <= sorted(path.date.unique())[-60])
    for side in ('new', 'old'):
        cols = path[m.KEY + ['episode', 'r60']].rename(columns={
            c: side + '_' + c for c in ['code', 'episode', 'r60']})
        pairs = pairs.merge(cols, on=['date', side + '_code'], how='left', validate='m:1')
    # 与已发布的原补位样本逐只核验相同日期和代码的参考收益。
    known = pd.read_csv(m.LIFE / 'refill_samples.csv', usecols=m.KEY + ['r60', 'buyable', 'ma20_pass'])
    check = known[known.buyable.eq(1) & known.ma20_pass.eq(1)].merge(
        path[m.KEY + ['r60']], on=m.KEY, validate='1:1', suffixes=('_old', '_new'))
    if check.empty or not np.allclose(check.r60_old, check.r60_new, equal_nan=True):
        raise ValueError('未能复核已有 60 日窗口')
    cash = pairs.old_code.eq('CASH')
    pairs.loc[cash, 'old_episode'] = 'CASH'
    pairs.loc[cash & pairs.new_r60.notna(), 'old_r60'] = 0.
    if pairs[['new_episode', 'old_episode']].isna().any().any():
        raise ValueError('未能匹配补位路径')
    pairs['delta_r60'] = pairs.new_r60 - pairs.old_r60
    pairs.to_csv(OUT / 'own_swaps.csv', index=False)
    return pairs


def band_summary(fixed, own):
    rows = []
    for sample, data in [('fixed', fixed), ('own', own), ('own_stock', own[own.old_code.ne('CASH')])]:
        for rule, frame in data.groupby('rule'):
            band = frame.new_ad_vol60.lt(40)
            for name, sub in [('all', frame), ('35-40', frame[band]), ('40+', frame[~band])]:
                def gap(part):
                    return part.groupby('date').delta_r60.mean().dropna()
                main = gap(sub)
                first = gap(sub.drop_duplicates('new_code'))
                rows.append(dict(sample=sample, rule=rule, band=name, swaps=len(sub),
                                 codes=sub.new_code.nunique(), days=len(main), wins=main.gt(0).sum(),
                                 gap=main.mean(), median=main.median(), first_days=len(first),
                                 first_gap=first.mean(), before_2026=gap(sub[sub.date < '2026']).mean(),
                                 omit_worst=main.drop(main.idxmin()).mean() if len(main) > 1 else np.nan))
    table = pd.DataFrame(rows)
    table.to_csv(OUT / 'bands.csv', index=False)
    print(table.round(4).to_string(index=False))


def run():
    OUT.mkdir(exist_ok=True)
    current()
    x = rerank(m.historical())
    trades = pd.read_csv(m.ROOT / 'jq' / (m.BASE + 'trades.csv'))
    picks = m.fixed_picks(x, trades, rules=RULES)
    picks.to_csv(OUT / 'picks.csv', index=False)
    changes, summary = m.swap_comparison(picks, rules=RULES)
    changes.to_csv(OUT / 'swaps.csv', index=False)
    summary.to_csv(OUT / 'swap_summary.csv', index=False)
    print(summary[(summary.base == 'post') & (summary.horizon == 'r60')].round(4).to_string(index=False))
    orders = m.replay(x, trades, rules=('score_rank', 'post') + RULES, out=OUT)
    m.diagnostics(x, orders, picks, rules=RULES, out=OUT)
    fixed = changes[changes.base.eq('post') & changes.rule.isin(EXCESS)]
    band_summary(fixed, own_replacements(x, orders))


if __name__ == '__main__':
    run()
