"""Issue #10。核对 #9 对照、上日准入与实际成交，按建仓日拆分持仓损益。"""
import argparse
from zipfile import ZipFile

import numpy as np
import pandas as pd

from . import liquidity, risk
from .attribution import switching_windows
from .review_jq import read
from .review_universe import daily_pnl, entry_groups


def verify_buys(accounts, trades, ranks):
    keys = ["scenario", "variant"]
    fields = ["date", "held", "next_target", "next_minimum", "buy_limit"]
    prior = accounts.groupby(keys)[fields].shift().add_prefix("prior_")
    pd.testing.assert_series_equal(prior.prior_next_target.fillna(""), accounts.target, check_names=False)
    signals = pd.concat([accounts[keys + ["date"]], prior], axis=1)
    buys = trades[trades.value > 0].merge(signals, on=keys + ["date"], how="left", validate="m:1")
    ranks = ranks.rename(columns={"date": "prior_date", "avg_amount": "amount"})
    buys = buys.merge(ranks, on=["prior_date", "code"], how="left", validate="m:1")
    np.testing.assert_allclose(buys.avg_amount.astype(float), buys.amount.astype(float))
    np.testing.assert_allclose(buys.minimum, buys.prior_next_minimum)
    if not ((buys.score > 0) & (buys.amount.astype(float) >= buys.minimum)).all():
        raise ValueError("买入前一日无正分或成交额不足")
    if any(c not in t.split() for c, t in zip(buys.code, buys.prior_next_target)):
        raise ValueError("买入标的不在前一日目标内")
    gated = buys[buys.prior_buy_limit != ""].copy()
    sigma = np.where(gated.variant == "V1_60", gated.sigma60, gated.sigma20)
    if not (sigma <= gated.prior_buy_limit.astype(float) + 1e-12).all():
        raise ValueError("买入或加仓超过前一日波动率上限")
    gated["topup"] = [c in t.split() for c, t in zip(gated.code, gated.prior_held)]
    return gated


def signal_changes(paths, pools, ranks):
    """从正分明细重建 F 和 V1，再固定 F 的持仓及净值单独加上限。"""
    members = {date: set(part.code) for date, part in pools[pools.F].groupby("asof")}
    books = {date: part for date, part in ranks.groupby("date")}
    for row in paths["F"].itertuples():
        part = books.get(row.Index, ranks.iloc[:0])
        part = part[part.code.isin(members[row.signal_asof])].sort_values(
            ["score", "code"], ascending=[False, True])
        money = dict(zip(part.code, pd.to_numeric(part.avg_amount)))
        gated = {c: money[c] if vol <= .02 else np.nan for c, vol in zip(part.code, part.sigma20)}

        def plan(held, nav, amounts):
            return liquidity.plan(list(money), held.split(), amounts, nav, risk.PARTICIPATION)[0]

        orig = plan(row.held, row.nav, money)
        direct = plan(row.held, row.nav, gated)
        v1 = paths["V1"].loc[row.Index]
        actual = plan(v1.held, v1.nav, gated)
        if orig != row.next_target.split() or actual != v1.next_target.split():
            raise ValueError(f"{row.Index} 排名复算与账户目标不一致")
        yield dict(date=row.Index, original=row.next_target, fixed=" ".join(direct), actual=v1.next_target,
                   direct=set(orig) != set(direct), independent=set(orig) != set(actual))


def holding_periods(path):
    """建仓到清仓的交易日间隔。配平保留原起点，期末未平仓不计。"""
    entries = {}
    for i, row in enumerate(path.itertuples()):
        held = set(row.held.split())
        for code in sorted(entries.keys() - held):
            start = entries.pop(code)
            yield dict(code=code, entry=path.index[start], exit=row.Index, days=i - start)
        for code in held - entries.keys():
            entries[code] = i


def verify_summary(accounts, trades, summary):
    """用回传账户和成交复算所有截止日，包括借用其他账户净值做准入的对照。"""
    keys = ["scenario", "variant"]
    paths = {k: part.set_index("date") for k, part in accounts.groupby(keys)}
    fills = trades.groupby(keys)
    for (scenario, variant), rows in summary.groupby(keys):
        base = paths["open" if scenario == "nav_control" else scenario, "F"]
        path = paths[scenario, variant]
        part = fills.get_group((scenario, variant))
        for _, row in rows.iterrows():
            metrics = risk.performance(path, part, base, row.end, capital=row.capital)
            for key, value in metrics.items():
                if isinstance(value, str):
                    ok = value == row[key]
                else:
                    ok = np.isclose(value, float(row[key]), rtol=1e-10, atol=1e-8)
                if not ok:
                    raise ValueError(f"{scenario} {variant} {row.end} 汇总不一致 {key}")
    print("已复算汇总", len(summary))


def review(jq=False):
    out = liquidity.RESULTS / ("volatility_jq" if jq else "volatility")
    current = out / "rotation_volatility_jq.zip" if jq else out.with_suffix(".zip")
    prior = liquidity.RESULTS / ("universe_jq/rotation_universe_jq.zip" if jq else "universe_local.zip")
    with ZipFile(current) as archive:
        summary = read(archive.open("summary.csv"))
        pools, ranks, accounts, trades = [read(archive.open(k + ".csv"))
                                          for k in ("pools", "rankings", "accounts", "trades")]
    with ZipFile(prior) as archive:
        old = read(archive.open("accounts.csv"))
        old_pools = read(archive.open("pools.csv"))
        old_trades = read(archive.open("trades.csv"))
    paths = {k: part.set_index("date") for k, part in accounts[accounts.scenario == "open"].groupby("variant")}
    for k in ("E1", "F"):
        cols = ["nav", "held", "target", "next_target", "event"]
        pd.testing.assert_frame_equal(paths[k][cols], old[old.variant == k].set_index("date")[cols],
                                      check_exact=True)
        pd.testing.assert_series_equal(pools[pools[k]].groupby("asof").code.agg(set),
                                       old_pools[old_pools[k]].groupby("asof").code.agg(set))
        current_fills = trades[(trades.scenario == "open") & (trades.variant == k)][old_trades.columns]
        pd.testing.assert_frame_equal(current_fills.reset_index(drop=True),
                                      old_trades[old_trades.variant == k].reset_index(drop=True), check_exact=True)
    for _, part in accounts.groupby(["scenario", "variant"]):
        pd.testing.assert_index_equal(pd.Index(part.date), paths["F"].index)
    verify_summary(accounts, trades, summary)
    buys = verify_buys(accounts, trades, ranks)
    periods = pd.concat([pd.DataFrame(holding_periods(path)).assign(variant=k)
                         for k, path in paths.items()], ignore_index=True)
    signals = pd.DataFrame(signal_changes(paths, pools, ranks))
    windows = pd.DataFrame(switching_windows(paths["F"], paths["V1"]))
    groups = entry_groups(pools)
    rows = []
    for k in ("F", "V1", "V2", "V1_exit"):
        fills = trades[(trades.scenario == "open") & (trades.variant == k)]
        pnl = pd.DataFrame(daily_pnl(paths[k], fills, groups))
        rows.append(pnl.assign(variant=k))
    pnl = pd.concat(rows, ignore_index=True)
    out.mkdir(exist_ok=True)
    for name, table in [("gated_buys", buys), ("signal_changes", signals), ("windows", windows),
                        ("daily_pnl", pnl), ("holding_periods", periods)]:
        table.to_csv(out / (name + ".csv"), index=False)
    print("受限买入", len(buys), "其中加仓", buys.topup.sum())
    print(signals[["direct", "independent"]].sum())
    print(pnl.groupby(["variant", "group"]).weight.sum() / len(paths["F"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--jq", action="store_true", help="使用聚宽 #9 和 #10 的回传文件")
    review(parser.parse_args().jq)
