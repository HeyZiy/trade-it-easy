"""区分高波动和买入前下跌。V0 本地重放，扣非 V1.1 使用聚宽成交。"""
import numpy as np
import pandas as pd

from .study_downside_volatility import BASE, KEY, PRICES, ROOT, load, ranked, replay
from .study_vol_prices import adjusted_prices

OUT = ROOT / 'prebuy_drawdown'


def signals(prices, frame):
    # 决策日不参与任何窗口。高点含窗口首尾两个收盘。
    row = prices.index.get_indexer(frame.date) - 1
    col = prices.columns.get_indexer(frame.code.str[:6])
    if (row < 252).any() or (col < 0).any():
        raise ValueError('价格窗口不完整')
    p = prices.to_numpy()
    last = p[row, col]
    values = frame[KEY].copy()
    for n in (21, 60, 252):
        peak = prices.rolling(n+1).max().to_numpy()[row, col]
        values['dd'+str(n)] = last / peak - 1
        values['ret'+str(n)] = last / p[row-n, col] - 1
    values['mom'] = p[row-21, col] / p[row-252, col] - 1
    return values


def pairs(orders):
    records = orders.copy()
    if 'amount' not in records:
        records['amount'] = records.shares * records.price
    records['nth'] = records.groupby(['code','side']).cumcount()
    buy = records[records.side.eq('buy')][KEY+['nth','amount']]
    sell = records[records.side.eq('sell')][KEY+['nth','amount']]
    t = buy.merge(sell, on=['code','nth'], how='outer', suffixes=('', '_exit'), validate='1:1')
    if not (t.date.notna() & (t.date_exit.isna() | (t.date_exit > t.date))).all():
        raise ValueError('买卖日期错位')
    t['pnl'] = t.amount_exit - t.amount
    t['ret'] = t.pnl / t.amount
    return t.sort_values(KEY)


def v0(prices):
    x = load()
    valid = x.ad_vol60.notna()
    info = signals(prices, x[valid])
    assert np.allclose(info.ret60 * 100, x.loc[valid, 'return60'])
    x['dd60'] = info.dd60
    x['unfiltered'] = ranked(x, valid)
    x['drawdown'] = ranked(x, valid & x.dd60.gt(-.10))
    x['both'] = ranked(x, x.score_rank.notna() & x.dd60.gt(-.10))
    orders = replay(x, pd.read_csv(ROOT / 'jq' / (BASE + 'trades.csv')), out=OUT,
                    rules=('score_rank', 'unfiltered', 'drawdown', 'both'))
    info['vol'] = x.loc[valid, 'vol60'] / 100
    for rule, orders_for_rule in orders.groupby('rule'):
        t = pairs(orders_for_rule).merge(info, on=KEY, how='left', validate='1:1')
        assert t.vol.notna().all() and t.dd60.notna().all()
        yield 'v0_'+rule, t


def v11(prices):
    t = pairs(pd.read_csv(ROOT / 'jq' / 'quality_momentum_adjusted_v1_1_novol_trades.csv'))
    codes = t.code.str[:6].unique()
    p = prices.reindex(columns=codes)
    for code in set(codes) - set(prices.columns):
        raw = pd.read_csv(OUT/'raw'/f'{code}.csv', index_col='date')
        if not raw.index.equals(p.index) or raw.factor.isna().any():
            raise ValueError(f'{code} 补充行情不完整')
        p[code] = adjusted_prices(raw.close.to_frame(code), raw.factor.to_frame(code)
                                  )[code].ffill(limit_area='inside')
    info = signals(p, t)
    vol = p.pct_change(fill_method=None).rolling(60).std() * np.sqrt(250)
    info['vol'] = vol.to_numpy()[p.index.get_indexer(info.date)-1,
                                p.columns.get_indexer(info.code.str[:6])]
    if info.isna().any().any():
        raise ValueError('V1.1 买入前行情缺失')
    return t.merge(info, on=KEY, how='left', validate='1:1')


def summarize(label, t):
    t.to_csv(OUT/(label+'.csv'), index=False)
    done = t.dropna(subset=['ret','dd60','vol']).copy()
    done['high'] = done.vol >= .35
    print(label, len(t), 'closed', t.ret.count(), 'covered', len(done))
    for name, falling in {
        'dd60_10':done.dd60 <= -.10, 'dd60_05':done.dd60 <= -.05,
        'dd60_15':done.dd60 <= -.15, 'dd252_10':done.dd252 <= -.10,
        'ret21_negative':done.ret21 < 0, 'ret21_10':done.ret21 <= -.10,
        'ret60_negative':done.ret60 < 0,
        'dd60_or_ret21':(done.dd60 <= -.10) | (done.ret21 < 0)
    }.items():
        for (high, fell), g in done.groupby(['high',falling]):
            yield dict(sample=label, test=name, high=high, fell=fell, n=len(g),
                       avg=g.ret.mean(), median=g.ret.median(), losses=(g.ret<0).sum(),
                       deep=(g.ret<=-.2).sum(), gross_loss=-g.ret.clip(upper=0).sum(),
                       cash_loss=-g.pnl.clip(upper=0).sum(), pnl=g.pnl.sum())


def run():
    OUT.mkdir(exist_ok=True)
    prices = pd.read_csv(PRICES/'hfq_close.csv', index_col=0).ffill(limit_area='inside')
    rows = list(summarize('v11_novol', v11(prices)))
    for name, t in v0(prices):
        rows.extend(summarize(name, t))
    table = pd.DataFrame(rows)
    table.to_csv(OUT/'summary.csv', index=False)
    print(table[table.test.eq('dd60_10')].round(4).to_string(index=False))


if __name__ == '__main__':
    run()
