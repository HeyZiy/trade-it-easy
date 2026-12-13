"""Issue #9。复核 E1、F 回传，区分换代表、换指数及 F 自身的持仓损益。"""
from zipfile import ZipFile

import numpy as np
import pandas as pd

from . import liquidity, review_jq, risk
from .attribution import switching_windows

OUT = liquidity.RESULTS / "universe_jq"


def signal_changes(base, pools, books):
    """逐日沿用 E1 的净值和实际持仓，只把当日排名换成 F，不串联成账户。"""
    keys = {date: part.set_index("code").index_key.to_dict() for date, part in pools.groupby("asof")}
    for row in base.itertuples():
        book = books.get(row.Index, {})
        trial, _ = liquidity.plan(list(book), row.held.split(), book, row.nav, risk.PARTICIPATION)
        original = row.next_target.split()
        key = keys[row.signal_asof]
        yield dict(date=row.Index, original=row.next_target, trial=" ".join(trial),
                   different_funds=set(original) != set(trial),
                   different_indices={key[c] for c in original} != {key[c] for c in trial})


def entry_groups(pools):
    groups = {}
    for date, part in pools.groupby("asof"):
        known = set(part[part.E1].index_key)
        groups[date] = {
            r.code: ("E1候选" if r.E1 else "同指数其他代表" if r.index_key in known else
                     "其他有分组指数" if r.group else "未分组指数")
            for r in part[part.F].itertuples()}
    return groups


def daily_pnl(path, trades, groups):
    """按建仓信号的季末归类，持有期间不改组。含退出日开盘价差和逐笔费用。"""
    orders = {date: part.set_index("code").value.to_dict() for date, part in trades.groupby("date")}
    previous, entries = {}, {}
    prior_nav, asof = risk.CAPITAL, None
    for row in path.itertuples():
        # 回传权重只有六位小数，按净值扣除现金后的实际总市值分摊舍入差。
        weights = {c: float(w) for c, w in (item.split("=") for item in row.held_weights.split())}
        total = sum(weights.values())
        marks = {c: (row.nav - row.cash) * w / total for c, w in weights.items()}
        fills = orders.get(row.Index, {})
        daily = 0.
        for code in sorted(previous.keys() | marks.keys() | fills.keys()):
            if code not in previous:
                entries[code] = (row.Index, groups[asof][code])
            value = fills.get(code, 0.)
            fee = max(5., abs(value) * .0002) if value else 0.
            net = marks.get(code, 0.) - previous.get(code, 0.) - value - fee
            daily += net
            entry, group = entries[code]
            yield dict(date=row.Index, code=code, entry=entry, group=group, net=net, fee=fee,
                       weight=marks.get(code, 0.) / row.nav)
        if abs(daily - (row.nav - prior_nav)) > 1e-6:
            raise ValueError(f"{row.Index} 持仓损益与账户变动不符")
        previous, prior_nav, asof = marks, row.nav, row.signal_asof


def main():
    with ZipFile(OUT / "rotation_universe_jq.zip") as archive:
        pools, ranks, accounts, trades, summary = [
            review_jq.read(archive.open(name + ".csv"))
            for name in ("pools", "rankings", "accounts", "trades", "summary")]
    with ZipFile(review_jq.OUT / "rotation_risk_jq.zip") as archive:
        old = review_jq.read(archive.open("accounts.csv"))
        old_trades = review_jq.read(archive.open("trades.csv"))
        old_pools = review_jq.read(archive.open("pools.csv"))
    paths = {k: accounts[accounts.variant == k].set_index("date") for k in ("E1", "F")}
    base, fund = paths["E1"], paths["F"]
    prior = old[old.variant == "E1"].set_index("date")
    cols = prior.columns.intersection(base.columns)
    pd.testing.assert_frame_equal(prior[cols], base[cols], check_exact=True)
    pd.testing.assert_frame_equal(*[t[t.variant == "E1"].reset_index(drop=True)
                                    for t in (old_trades, trades)], check_exact=True)
    pd.testing.assert_series_equal(review_jq.candidates(old_pools),
                                   pools[pools.E1].groupby("asof").code.agg(set))
    summary = summary.set_index(["variant", "end"])
    books = review_jq.verify(paths, ranks, summary, trades, prior.index)
    for label, path in paths.items():
        selected = pools[pools[label]]
        if selected.duplicated(["asof", "index_key"]).any() or selected.history.min() < 120:
            raise ValueError(f"{label} 存在重复指数或历史不足")
        pd.testing.assert_series_equal(path.target, path.next_target.shift(fill_value=""), check_names=False)
    signals = pd.DataFrame(signal_changes(base, pools, books["F"]))
    pnl = pd.DataFrame(daily_pnl(fund, trades[trades.variant == "F"], entry_groups(pools)))
    windows = pd.DataFrame(switching_windows(base, fund))
    full = summary.loc[("F", fund.index[-1])]
    interval = pnl[pnl.date.between(full.peak, full.trough, inclusive="right")]
    by_group = interval.groupby("group")[["net", "fee", "weight"]].sum()
    by_group["weight"] /= len(fund.loc[full.peak:full.trough]) - 1
    signals.to_csv(OUT / "signal_changes.csv", index=False)
    pnl.to_csv(OUT / "daily_pnl.csv", index=False)
    windows.to_csv(OUT / "windows.csv", index=False)
    by_group.to_csv(OUT / "drawdown_pnl.csv")
    print(signals[["different_funds", "different_indices"]].sum())
    print(full.peak, full.trough, by_group.round(4), sep="\n")


if __name__ == "__main__":
    main()
