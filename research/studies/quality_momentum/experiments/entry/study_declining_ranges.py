"""连续三段高低点下移时跳过新仓。运行 python -m research.studies.quality_momentum.experiments.entry.study_declining_ranges。"""
from collections import Counter
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from . import study_momentum_only as m

OUT = m.ROOT / 'declining_ranges'
RULES = ('gated', 'both', 'raw', 'ranges', 'positive_check')
REPLAY_RULES = RULES + ('jq_check',)
EXTREMES = ['high1', 'high2', 'high3', 'low1', 'low2', 'low3']


def declining_ranges(windows):
    """每行恰好是截至信号日的 60 个复权收盘，最早的在左。持平不算下移。"""
    if (windows.ndim != 2 or windows.shape[1] != 60
            or not np.isfinite(windows).all() or (windows <= 0).any()):
        raise ValueError('Expected 60 valid closes per candidate')
    thirds = windows.reshape(-1, 3, 20)
    highs = thirds.max(axis=2)
    lows = thirds.min(axis=2)
    blocked = (np.diff(highs, axis=1) < 0).all(axis=1) & (np.diff(lows, axis=1) < 0).all(axis=1)
    return blocked, highs, lows


def range_signals(prices, rows):
    """只按 asof 寻址，不读取下单日行情。分批处理以限制历史面板的内存占用。"""
    t = prices.index.get_indexer(rows['asof'])
    j = prices.columns.get_indexer(rows.code.str[:6])
    if (t < 59).any() or (j < 0).any() or not prices.index.is_monotonic_increasing:
        raise ValueError('不完整的收盘价窗口')
    p = prices.to_numpy()
    extrema = np.empty((len(rows), 6))
    down = np.empty(len(rows), dtype=bool)
    for start in range(0, len(rows), 8192):
        batch = slice(start, start + 8192)
        windows = p[t[batch, None] - np.arange(59, -1, -1), j[batch, None]]
        down[batch], extrema[batch, :3], extrema[batch, 3:] = declining_ranges(windows)
    result = pd.DataFrame(extrema, index=rows.index, columns=EXTREMES)
    result['range_down'] = down
    return result


def apply_gate(x, prices):
    """只跳过已评分序列中的连续下移股。其余股票保留原分、原名次和并列顺序。"""
    rows = x.loc[x.raw.notna(), ['asof', 'code']]
    flags = range_signals(prices, rows)
    x = x.join(flags)
    block = x.range_down.eq(True)
    x['both'] = x.gated.mask(block)
    x['ranges'] = x.raw.mask(block)
    # 上轮的形态比较仅限过去 12-1 月动量为正，本列单独核对该范围。
    x['positive_check'] = x.gated.mask(block & x.m252.gt(0))
    return x


def snapshot():
    x = m.current_ranks()
    close, factor = m.matrices(x.code.tolist())
    p = m.adjusted_prices(close, factor)
    if not x['asof'].eq(p.index[-1]).all():
        raise ValueError('快照与行情末日不同')
    x = apply_gate(x, p)
    # 展示值按观察日收盘前复权，比较本身始终用未取整数据。
    x[EXTREMES] = x[EXTREMES].mul(x.code.map(close.iloc[-1] / p.iloc[-1]), axis=0)
    for rule in RULES:
        x[rule + '_after_ma20'] = x[rule].where(x.ma20_pass).rank().astype('Int64')
    fields = ['asof', 'code', 'name', 'm252', 'vol', 'ma20_pass', 'range_down', *EXTREMES,
              'gated', 'gated_score', 'raw', 'raw_score'] + [r + '_after_ma20' for r in RULES]
    return x[fields]


def replacements(picks):
    """同日同空位比较，完整回合要求两边都已卖出。"""
    changes = []
    for base, rule in [('gated', 'both'), ('raw', 'ranges'), ('gated', 'positive_check'),
                       ('score_rank', 'jq_check')]:
        diff = m.swaps(picks, base, rule)
        if diff.empty:
            continue
        if not diff.newly_blocked.all() or diff.newly_allowed.any():
            raise ValueError('换出名单与硬过滤不符')
        for side, variant in [('old', base), ('new', rule)]:
            cols = m.KEY + ['m252', 'range_down', *EXTREMES]
            detail = picks.loc[picks.rule.eq(variant), cols].rename(
                columns={f: side + '_' + f for f in cols if f != 'date'})
            diff = diff.merge(detail, on=['date', side + '_code'], how='left', validate='1:1')
            if diff[side + '_range_down'].isna().any():
                raise ValueError('未找到对应的补位信号')
        changes.append(diff.assign(base=base, rule=rule))
    if not changes:
        return pd.DataFrame(), pd.DataFrame()
    trades = pd.concat(changes, ignore_index=True)
    summary = []
    for (base, rule), group in trades.groupby(['base', 'rule']):
        for horizon in m.RETURNS:
            valid = group.dropna(subset=['delta_' + horizon])
            fields = [p + horizon for p in ('old_', 'new_', 'delta_')]
            days = valid.groupby('date')[fields].mean()
            gap = days['delta_' + horizon]
            summary.append(dict(base=base, rule=rule, horizon=horizon, swaps=len(group),
                                paired=len(valid), dates=len(days), wins=gap.gt(0).sum(),
                                old=days['old_' + horizon].mean(), new=days['new_' + horizon].mean(),
                                gap=gap.mean(), median=gap.median()))
    return trades, pd.DataFrame(summary)


def interventions(x, orders):
    """在新门槛组合的每次买入前，固定它实际保留的旧仓，复原无新门槛时会买谁。"""
    affected = []
    history = orders[orders.rule.eq('both')]
    cols = m.KEY + ['tradable', 'industry', 'gated', 'both']
    books = dict(list(x.loc[x.date.isin(history.date), cols].groupby('date')))
    held = set()
    for date, fills in history.groupby('date'):
        held.difference_update(fills.loc[fills.side.eq('sell'), 'code'])
        buys = set(fills.loc[fills.side.eq('buy'), 'code'])
        if not buys:
            continue
        book = books[date]
        old = book[book.code.isin(held)]
        if len(old) != len(held) or old.industry.isna().any():
            raise ValueError(f'{date} 旧仓行业不完整')
        counts = Counter(old.industry)
        free = book[book.tradable & book.industry.notna() & ~book.code.isin(held)]
        picked = {}
        for rule in ('both', 'gated'):
            ranked = free.dropna(subset=[rule]).sort_values(rule)
            picked[rule] = m.choose(ranked, counts, len(buys))
        if set(picked['both'].code) != buys:
            raise ValueError(f'{date} 无法复原独立组合的补位')
        without = picked['gated']
        skipped = without[~without.code.isin(buys)]
        if not skipped.empty:
            if skipped.both.notna().any():
                raise ValueError('原排名相对顺序发生变化')
            instead = picked['both'][~picked['both'].code.isin(without.code)]
            affected.append(dict(date=date, skipped='|'.join(skipped.code),
                                 bought='|'.join(instead.code), count=len(skipped)))
        held.update(buys)
    return pd.DataFrame(affected, columns=['date', 'skipped', 'bought', 'count'])


def omit_each_day(x, trades, orders):
    """每次只在一个实际改变成交的日期放行，其他日期继续使用门槛，之后独立演变。"""
    events = interventions(x, orders)
    if events.empty:
        return events
    fields = m.KEY + ['open_ratio', 'close_ratio', 'carry', 'sellable', 'state',
                      'industry', 'tradable', 'score_rank']
    study = x[fields].copy()
    rules = {}
    for i, day in enumerate(events.date):
        label = 'omit_' + str(i)
        rules[label] = day
        study[label] = x.both.where(x.date.ne(day), x.gated)
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        with redirect_stdout(StringIO()):
            variants = m.replay(study, trades, rules=('score_rank', *rules), out=folder)
        results = pd.read_csv(folder / 'replay_summary.csv')
    control = orders[orders.rule.eq('both')]
    for label, day in rules.items():
        alt = variants[variants.rule.eq(label)]
        prior = ['date', 'code', 'side', 'amount']
        if not control.loc[control.date.lt(day), prior].reset_index(drop=True).equals(
                alt.loc[alt.date.lt(day), prior].reset_index(drop=True)):
            raise ValueError(f'{day} 放行前的成交路径不同')
        added = set(alt.loc[alt.date.eq(day) & alt.side.eq('buy'), 'code'])
        original = set(control.loc[control.date.eq(day) & control.side.eq('buy'), 'code'])
        if added - original != set(events.loc[events.date.eq(day), 'skipped'].item().split('|')):
            raise ValueError(f'{day} 放行后的补位与原榜不符')
    results['date'] = results.rule.map(rules)
    return events.merge(results.dropna(subset=['date']).drop(columns='rule'), on='date',
                        validate='1:1')


def run():
    OUT.mkdir(exist_ok=True)
    today = snapshot()
    today.to_csv(OUT / 'v12_snapshot.csv', index=False, encoding='utf-8-sig')
    print(today[today.range_down.eq(True)].to_string(index=False))
    x = apply_gate(m.historical(), m.history_prices())
    # 复核行情源差异。保留聚宽原始入围集合和原名次，仅新门槛仍取本地复权收盘。
    if x.loc[x.score_rank.notna(), 'range_down'].isna().any():
        raise ValueError('聚宽已排名股票缺少三段信号')
    x['jq_check'] = x.score_rank.mask(x.range_down.eq(True))
    trades = pd.read_csv(m.ROOT / 'jq' / (m.BASE + 'trades.csv'))
    picks = m.fixed_picks(x, trades, rules=REPLAY_RULES)
    cols = ['rule', *m.KEY, 'asof', 'selected_rank', 'industry', 'vol', 'm252',
            'range_down', *EXTREMES, 'episode', *m.RETURNS]
    picks.loc[picks.rule.ne('post'), cols].to_csv(OUT / 'picks.csv', index=False)
    changes, table = replacements(picks)
    changes.to_csv(OUT / 'swaps.csv', index=False)
    table.to_csv(OUT / 'swap_summary.csv', index=False)
    print(table.round(4).to_string(index=False))
    # score_rank 用于逐日核验 V0 既有聚宽成交，不参与同源价格的四组比较。
    orders = m.replay(x, trades, rules=('score_rank',) + REPLAY_RULES, out=OUT)
    m.diagnostics(x, orders, picks, rules=REPLAY_RULES, out=OUT)
    influence = omit_each_day(x, trades, orders)
    influence.to_csv(OUT / 'omit_day.csv', index=False)
    print(influence.round(4).to_string(index=False))


if __name__ == '__main__':
    run()
