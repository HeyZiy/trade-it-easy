"""Issue #11。固定 V1 的季度名单和买入门槛，只改变正趋势持仓的排名优先级。"""
import numpy as np
import pandas as pd

from . import liquidity, risk, volatility
from .attribution import switching_windows
from .quarterly import CAPITAL, END, START
from .review_jq import read
from .review_volatility import holding_periods
from .switching import OUT, correlation, load_bars
from .universe import equal_weights


def retention(rule, scores, previous, similarity=None):
    def adjust(date, ranked, held, gate, budget):
        # 只处理正分名单内的持仓。退出季度池或趋势非正时不能留仓。
        if not held.intersection(ranked):
            return ranked
        if rule == "H1":
            # 两个目标名额，再给老持仓一个名次的缓冲。新标的先过半仓准入。
            minimum = budget / 2 / risk.PARTICIPATION
            eligible = [c for c in ranked if c in held or gate[c] >= minimum]
            keep = held.intersection(eligible[:3])
        elif rule == "H2":
            # 一日斜率差至少覆盖一次卖旧买新的双边佣金，按半仓估算最低费用。
            fee = 2 * max(.0002, 5 / (budget / 2))
            return sorted(ranked, key=lambda c: (-(scores[date][c] + (fee if c in held else 0)),
                                                 c not in held, c))
        elif rule == "H3":
            prior = scores.get(previous[date], {})
            keep = {c for c in held.intersection(ranked) if c in prior and scores[date][c] >= prior[c]}
        elif rule == "H4":
            # 只在可唯一配对的一换一上使用原去重阈值。保留正分的旧仓。
            planned, _ = liquidity.plan(ranked, held, gate, budget, risk.PARTICIPATION)
            sold, bought = held.difference(planned), set(planned) - held
            if len(sold) != 1 or len(bought) != 1:
                return ranked
            old, new = next(iter(sold)), next(iter(bought))
            if old not in ranked or not similarity(date, old, new) > .8:
                return ranked
            keep = held
        else:
            raise ValueError(rule)
        return sorted(ranked, key=lambda c: c not in keep)
    return adjust


def market_data():
    source = liquidity.RESULTS / "volatility"
    pools = read(source / "pools.csv")
    # 仅加载 F 池，重新计算每日斜率、买入波动率和成交额。
    selected = pools[pools.F].copy()
    selected["E1"] = False
    calendar, frames = load_bars(set(selected.code))
    calendar = pd.DatetimeIndex(calendar)
    days = calendar[(calendar >= START) & (calendar <= END)]
    for frame in frames.values():
        frame.index = calendar
    quotes, _, sigma, _, _, audit, prices = volatility.prepare_signals(calendar, days, frames, selected)
    scores = {date: dict(zip(rows.code, rows.score)) for date, rows in audit.groupby("date")}
    gate = volatility.entry_filter(dict.fromkeys(sigma[20], .02), sigma[20])
    def similarity(date, old, new):
        end = prices.index.get_loc(date) + 1
        return correlation(prices[old].values[end-121:end], prices[new].values[end-121:end])
    return quotes, scores, gate, similarity


def verify_v1(path, trades, saved, fills):
    fields = ["held", "event", "target", "next_target"]
    pd.testing.assert_frame_equal(path[fields], saved[fields])
    np.testing.assert_allclose(path.nav, saved.nav, rtol=0, atol=1e-6)
    pd.testing.assert_frame_equal(trades[["date", "code"]], fills.reset_index(drop=True)[["date", "code"]])
    np.testing.assert_allclose(trades.value, fills.value, rtol=0, atol=1e-6)


def cost_attribution(path, trades):
    """固定成交和原始每日净值分母，逐日加回佣金后复利，不改后续准入和持仓。"""
    nav = path.nav
    fees = (trades.value.abs() * .0002).clip(lower=5.).groupby(trades.date).sum()
    gross = (nav + fees.reindex(nav.index, fill_value=0.)) / nav.shift()
    years = (pd.Timestamp(nav.index[-1]) - pd.Timestamp(nav.index[0])).days / 365.25
    net_rate = (nav.iloc[-1] / nav.iloc[0]) ** (1 / years) - 1
    gross_rate = gross.iloc[1:].prod() ** (1 / years) - 1
    periods = pd.DataFrame(holding_periods(path))
    return dict(net_rate=net_rate, gross_rate=gross_rate, drag=gross_rate-net_rate,
                closed=len(periods), short=(periods.days <= 3).sum(), median=periods.days.median())


def main():
    OUT.mkdir(exist_ok=True)
    source = liquidity.RESULTS / "volatility"
    saved = read(source / "accounts.csv")
    fills = read(source / "trades.csv")
    quotes, scores, gate, similarity = market_data()
    dates = [q[0] for q in quotes]
    previous = dict(zip(dates[1:], dates))
    rows, accounts, orders, windows, costs = [], [], [], [], []
    for scenario in ("open", "vwap", "capacity", "capital_300k", "nav_control"):
        capital = 300000. if scenario == "capital_300k" else CAPITAL
        original = "open" if scenario == "nav_control" else scenario
        base = saved[(saved.scenario == original) & (saved.variant == "V1")].set_index("date")
        for label in ("V1", "H1", "H2", "H3", "H4"):
            if label == "V1" and scenario == "nav_control":
                continue
            adjust = None if label == "V1" else retention(label, scores, previous, similarity)
            path, trades = liquidity.replay(
                quotes, risk.PARTICIPATION, vwap=scenario == "vwap", initial_cash=capital,
                volume_limit=.01 if scenario == "capacity" else 1., allocation=equal_weights,
                buy_filter=gate, entry_nav=base.nav if scenario == "nav_control" else None,
                adjust_rank=adjust)
            if label == "V1":
                verify_v1(path, trades, base, fills[(fills.scenario == scenario) & (fills.variant == "V1")])
            for end in ("2023-12-31", "2025-12-31", END):
                result = risk.performance(path, trades, base, end, capital=capital)
                rows.append(dict(scenario=scenario, variant=label, end=end, **result))
            accounts.append(path.reset_index().assign(scenario=scenario, variant=label))
            orders.append(trades.assign(scenario=scenario, variant=label))
            costs.append(dict(scenario=scenario, variant=label, **cost_attribution(path, trades)))
            if scenario == "open" and label != "V1":
                windows.extend(dict(variant=label, **w) for w in switching_windows(base, path))
        print(scenario, "完成")
    summary = pd.DataFrame(rows)
    for name, frame in [("accounts", pd.concat(accounts)), ("trades", pd.concat(orders)),
                        ("summary", summary), ("windows", pd.DataFrame(windows)),
                        ("costs", pd.DataFrame(costs))]:
        frame.to_csv(OUT / (name + ".csv"), index=False)
    cols = ["scenario", "variant", "cagr", "drawdown", "trade_days", "annual_turnover", "volatility"]
    print(summary[summary.end == END][cols].round(4).to_string(index=False))


if __name__ == "__main__":
    main()
