"""用已保存的本地排名复核 A、D，拆分扩大范围与替换原成员的影响。"""
from pathlib import Path

import numpy as np
import pandas as pd

from .quarterly import CAPITAL, ROOT, execute


def switching_windows(base, path):
    """从持仓首次不同的前一收盘，比较至重新持有相同标的的收盘。"""
    different = path.held.ne(base.held).to_numpy()
    starts = np.flatnonzero(different & ~np.r_[False, different[:-1]])
    stops = np.flatnonzero(~different & np.r_[False, different[:-1]])
    for i, start in enumerate(starts):
        end = stops[i] if i < len(stops) else len(path) - 1
        yield dict(prior_close=path.index[start-1], first_fill=path.index[start], end=path.index[end],
                   rejoined=not different[end], baseline_held=base.held.iloc[start],
                   alternative_held=path.held.iloc[start],
                   baseline_return=base.nav.iloc[end]/base.nav.iloc[start-1]-1,
                   alternative_return=path.nav.iloc[end]/path.nav.iloc[start-1]-1)


def targets(ranks, pools):
    """保留 A 的指数和代表，增量候选只取 D 中 A 从未覆盖的本地分类键。"""
    # 本地白名单按代码固定分类。逐季变更映射的聚宽数据不能直接使用此处的键。
    if pools.groupby("code").index_key.nunique(dropna=False).max() > 1:
        raise ValueError("需要固定的本地分类键")
    first = pools[pools["asof"] == pools["asof"].min()]
    fixed = set(first.loc[first.A, "index_key"])
    extra = set(first.loc[~first.index_key.isin(fixed), "code"])
    a = ranks[ranks.variant == "A"]
    d = ranks[ranks.variant == "D"]
    expanded = pd.concat([a, d[d.code.isin(extra)]])
    for name, rows in [("A", a), ("D", d), ("A + D 新增指数", expanded)]:
        ordered = rows.sort_values(["date", "score", "code"], ascending=[True, False, True])
        yield name, ordered.groupby("date").head(2).groupby("date").code.agg(list).to_dict()


def replay(days, signals, prices, blocked=None):
    """按前一日信号成交。逐标的毛盈亏包含退出日和留仓配平的现金流。"""
    cash, units, target = CAPITAL, {}, []
    records, contributions = [], []
    previous = {}
    for date in days:
        opening, raw, marks = prices[date]
        before = units.copy()
        old_cash = cash
        cash, _ = execute(cash, units, target, opening, raw)
        # 仅作事后成交压力测试，全天高低价不进入选池、排名或订单决策。
        if blocked:
            for code, move in blocked.get(date, {}).items():
                if (units.get(code, 0) - before.get(code, 0)) * move > 0:
                    cash, units = old_cash, before
                    break
        values = {c: qty * marks[c] for c, qty in units.items()}
        pnl = {}
        for code in before.keys() | units.keys():
            delta = units.get(code, 0) - before.get(code, 0)
            cost = delta * opening[code] if delta else 0.
            pnl[code] = values.get(code, 0) - previous.get(code, 0) - cost
        records.append((cash + sum(values.values()), " ".join(sorted(units))))
        contributions.append(pnl)
        previous = values
        target = signals.get(date, [])
    daily = pd.DataFrame(records, index=days, columns=["nav", "held"])
    return daily, pd.DataFrame(contributions, index=days).fillna(0.)


def main():
    folder = Path(__file__).parents[1] / "results/quarterly_de"
    accounts = pd.read_csv(folder / "accounts.csv", dtype={"held": str}, keep_default_na=False)
    ranks = pd.read_csv(folder / "rankings.csv", dtype={"code": str}, float_precision="round_trip")
    pools = pd.read_csv(folder / "pools.csv", dtype={"code": str})
    days = pd.Index(accounts.loc[accounts.variant == "A", "date"])
    scenarios = dict(targets(ranks, pools))
    codes = {code for signals in scenarios.values() for pair in signals.values() for code in pair}
    directory = ROOT / "research/data/etf_daily_ad/etf_daily"
    frames, blocked = {}, {}
    for code in codes:
        df = pd.read_csv(directory / f"{code}.csv", index_col="date")
        f = frames[code] = df[df.quality == "ok"].reindex(days)
        move = f.hfq_close.ffill().pct_change()
        for date, change in move[(f.high == f.low) & (move.abs() > .09)].items():
            blocked.setdefault(date, {})[code] = change

    def panel(field):
        matrix = pd.DataFrame({c: f[field] for c, f in frames.items()})
        return (matrix.ffill() if field == "hfq_close" else matrix).to_dict("records")

    prices = dict(zip(days, zip(panel("hfq_open"), panel("open"), panel("hfq_close"))))
    years = (pd.Timestamp(days[-1]) - pd.Timestamp(days[0])).days / 365.25
    for label, signals in scenarios.items():
        daily, pnl = replay(days, signals, prices)
        if label in ("A", "D"):
            saved = accounts[accounts.variant == label].set_index("date")
            np.testing.assert_allclose(daily.nav, saved.nav, rtol=0, atol=1e-6)
            pd.testing.assert_series_equal(daily.held, saved.held)
        dd = daily.nav / daily.nav.cummax() - 1
        end = dd.idxmin()
        start = daily.nav.loc[:end].idxmax()
        cagr = (daily.nav.iloc[-1] / CAPITAL) ** (1 / years) - 1
        print(f"{label} 年化 {cagr:.2%} 最大回撤 {dd.min():.2%}（{start} 至 {end}）")
        prior = daily.nav[days.str[:4] < days[-1][:4]]
        prior_years = (pd.Timestamp(prior.index[-1]) - pd.Timestamp(days[0])).days / 365.25
        print(f"截至 {prior.index[-1]} 年化 {(prior.iloc[-1]/CAPITAL)**(1/prior_years)-1:.2%} "
              f"最大回撤 {(prior/prior.cummax()-1).min():.2%}")
        stress, _ = replay(days, signals, prices, blocked)
        print(f"单一价位阻断整批时年化 {(stress.nav.iloc[-1]/CAPITAL)**(1/years)-1:.2%} "
              f"最大回撤 {(stress.nav/stress.nav.cummax()-1).min():.2%}")
        loss = daily.nav[start] - daily.nav[end]
        by_code = pnl.loc[start:end].iloc[1:].sum()
        code = by_code.idxmin()
        print(f"回撤期净损失 {loss:,.2f}，最大毛亏损 {code} {by_code[code]:,.2f}")
        # 追踪覆盖最大亏损日的完整持仓段，包含最后一次卖出。
        worst = pnl.loc[start:end, code].iloc[1:].idxmin()
        held = daily.held.str.split().apply(lambda xs: code in xs)
        pos = days.get_loc(worst) - int(not held[worst])
        left = right = pos
        while left > 0 and held.iloc[left-1]:
            left -= 1
        while right < len(days)-1 and held.iloc[right]:
            right += 1
        print(f"{code} {days[left]} 至 {days[right]} 持仓段毛盈亏 {pnl[code].iloc[left:right+1].sum():,.2f}")


if __name__ == "__main__":
    main()
