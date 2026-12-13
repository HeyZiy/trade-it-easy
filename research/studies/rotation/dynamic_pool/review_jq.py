"""Issue #6。核对聚宽回传，再用聚宽季度候选和本地行情交叉回放。"""
from zipfile import ZipFile

import numpy as np
import pandas as pd

from . import liquidity, quarterly as q, risk
from .attribution import switching_windows

OUT = liquidity.RESULTS / "risk_jq"
VARIANTS = ("E", "E1", "R2")


def read(file):
    return pd.read_csv(file, keep_default_na=False, low_memory=False,
                       dtype={k: str for k in ("code", "held", "target", "next_target", "index_key")})


def verify(paths, rankings, summary, trades, days):
    """从准入前排名和收盘持仓重算目标，再从净值、成交复算两段汇总。"""
    def rank_books(part):
        return {day: rows.set_index("code").avg_amount.to_dict()
                for day, rows in part.sort_values("rank").groupby("date")}

    rankings = rankings.assign(avg_amount=pd.to_numeric(rankings.avg_amount))
    if "variant" in rankings.columns:
        books = {k: rank_books(rows) for k, rows in rankings.groupby("variant")}
    else:
        books = dict.fromkeys(paths, rank_books(rankings))
    for label, path in paths.items():
        if path.index.tolist() != days.tolist():
            raise ValueError(f"{label} 交易日期与本地不一致")
        rate = None if label == "E" else risk.PARTICIPATION
        for row in path.itertuples():
            book = books[label].get(row.Index, {})
            target, gate = liquidity.plan(list(book), row.held.split(), book, row.nav, rate)
            if " ".join(target) != row.next_target or not np.isclose(gate, row.next_minimum, rtol=1e-10):
                raise ValueError(f"{label} {row.Index} 收盘目标或准入门槛不一致")
        orders = trades[trades.variant == label]
        for end in ("2025-12-31", q.END):
            expected = summary.loc[(label, end)]
            for key, value in risk.performance(path, orders, paths["E1"], end).items():
                if isinstance(value, str):
                    if value != expected[key]:
                        raise ValueError(f"{label} {end} {key} 日期不一致")
                else:
                    np.testing.assert_allclose(value, float(expected[key]), rtol=1e-10, atol=1e-7,
                                               err_msg=f"{label} {end} {key}")
    return books


def candidates(pools):
    return pools[pools.E].groupby("asof").code.agg(set)


def cross_replay(pools, calendar, days, accounts):
    """只换季度候选。缺本地行情的代码若曾入选聚宽目标，停止近似对照。"""
    directory = q.ROOT / "research/data/etf_daily_ad/etf_daily"
    frames, missing = {}, set()
    for code in sorted(set.union(*pools)):
        file = directory / f"{code}.csv"
        if not file.exists():
            missing.add(code)
            continue
        data = pd.read_csv(file, index_col="date")
        frames[code] = data[data.quality == "ok"].reindex(calendar)
    if missing & set(accounts.next_target.str.split().explode()):
        raise ValueError(f"聚宽选中过缺行情的代码 {sorted(missing)}")
    print("本地无行情，交叉回放略过", sorted(missing))
    quarters = {date: sorted(codes - missing) for date, codes in pools.items()}
    market, prices = liquidity.prepare_market(calendar, days, frames, quarters)
    policy = risk.allocator(prices, inverse=True, limit=risk.DAILY_LIMIT)
    for label in VARIANTS:
        rate = None if label == "E" else risk.PARTICIPATION
        yield label, liquidity.replay(market, rate, allocation=policy if label == "R2" else None)


def main():
    with ZipFile(OUT / "rotation_risk_jq.zip") as archive:
        pools, ranks, accounts, trades, summary = [
            read(archive.open(name + ".csv"))
            for name in ("pools", "rankings", "accounts", "trades", "summary")]
    accounts["nav_changes_signal"] = accounts.nav_changes_signal.eq("True")
    paths = {k: accounts[accounts.variant == k].set_index("date") for k in VARIANTS}
    calendar = pd.read_csv(q.ROOT / "research/data/etf_daily_ad/wide_close.csv", usecols=["date"]).date
    days = calendar[calendar.between(q.START, q.END)]
    verify(paths, ranks, summary.set_index(["variant", "end"]), trades, days)

    jq = candidates(pools)
    local = candidates(read(liquidity.RESULTS / "quarterly_de/pools.csv"))
    if not jq.index.equals(local.index):
        raise ValueError("季末日期不一致")
    changes = [dict(asof=date, jq_only=" ".join(sorted(codes - local[date])),
                    local_only=" ".join(sorted(local[date] - codes))) for date, codes in jq.items()]
    base = read(liquidity.RESULTS / "liquidity/accounts.csv")
    sizing = read(liquidity.RESULTS / "risk/accounts.csv")
    comparisons, holdings = [], []
    for label, (hybrid, orders) in cross_replay(jq, calendar, days, accounts):
        data, scenario = (base, "open") if label == "E" else (sizing, "half_limit")
        original = data[(data.variant == label) & (data.scenario == scenario)].set_index("date")
        platform = paths[label]
        diff = original.held != platform.held
        residual = hybrid.held != platform.held
        comparisons.append(dict(variant=label, local_diff=diff.sum(), hybrid_diff=residual.sum(),
                                resolved=(diff & ~residual).sum(), **liquidity.metrics(hybrid, orders)))
        holdings.append(pd.DataFrame(dict(variant=label, local=original.held, jq=platform.held,
                                          hybrid=hybrid.held, hybrid_nav=hybrid.nav)))
    windows = pd.DataFrame(switching_windows(paths["E"], paths["E1"]))
    windows["relative"] = (1 + windows.alternative_return) / (1 + windows.baseline_return) - 1
    result = pd.DataFrame(comparisons)
    pd.DataFrame(changes).to_csv(OUT / "pool_diff.csv", index=False)
    pd.concat(holdings).to_csv(OUT / "holdings.csv")
    result.to_csv(OUT / "cross_replay.csv", index=False)
    windows.to_csv(OUT / "entry_windows.csv", index=False)
    print(result[["variant", "local_diff", "hybrid_diff", "resolved", "cagr", "drawdown"]].to_string(index=False))
    print(windows.nlargest(2, "relative").to_string(index=False))


if __name__ == "__main__":
    main()
