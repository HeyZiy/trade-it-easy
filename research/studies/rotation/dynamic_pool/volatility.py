"""Issue #10。固定 #9 的季度名单，分开检验波动率买入准入与趋势排名。"""
import numpy as np
import pandas as pd

from .liquidity import RESULTS, prepare_market, replay
from .quarterly import CAPITAL, END, START
from .risk import DAILY_LIMIT, PARTICIPATION, allocator, performance
from .universe import equal_weights, save_tables, universe_pools


class QuoteRow:
    """多个账户共享日线数组，按代码取值，避免复制整段历史的报价字典。"""
    def __init__(self, columns, values):
        self.columns = columns
        self.values = values

    def __getitem__(self, code):
        return self.values[self.columns[code]]


def scaled_order(scores, sigma):
    """只调整正斜率的排序，零波动或风险窗口不完整时无有效比值。"""
    ratios = {c: value / sigma[c] for c, value in scores.items()
              if value > 0 and np.isfinite(sigma[c]) and sigma[c] > 1e-12}
    return sorted(ratios, key=lambda c: (-ratios[c], c))


def entry_filter(limits, volatility):
    def eligible(date, ranked, money):
        limit = limits[date]
        sigma = volatility[date]
        # 只改准入，不动原始排名及实际成交额。plan 会让存量持仓继续排名。
        return {c: money[c] if sigma[c] <= limit else np.nan for c in ranked}
    return eligible


def prepare_signals(calendar, days, frames, pools):
    dates = pd.Series(calendar.strftime("%Y-%m-%d"))
    sessions = dates[calendar.isin(days)]
    selected = pools[pools.E1 | pools.F]
    quarters = {date: part.set_index("code") for date, part in selected.groupby("asof")}
    cutoffs = dates.where(dates.isin(list(quarters))).ffill().shift(1).loc[sessions.index]
    asof = dict(zip(sessions, cutoffs))
    groups = {d: rows.group.fillna("").to_dict() for d, rows in quarters.items()}
    members = {d: (set(rows[rows.E1].index), set(rows[rows.F].index)) for d, rows in quarters.items()}
    bars = {}
    for code in sorted(selected.code.unique()):
        frame = frames[code].reindex(calendar)
        frame.index = dates.values
        bars[code] = frame
    ranking = []
    market, prices = prepare_market(dates, sessions, bars, groups, ranking, stream=True,
                                    quote_factory=QuoteRow)
    returns = prices.pct_change(fill_method=None)
    std = {n: returns.rolling(n, min_periods=n).std(ddof=1).values for n in (20, 60)}
    positions = {c: i for i, c in enumerate(prices.columns)}
    quotes, audit = [], []
    orders = {k: {} for k in ("E1", "F", "scaled")}
    risk = {20: {}, 60: {}}
    q75 = {}
    for i, session in zip(sessions.index, market):
        date, (ranked, classes) = session[:2]
        e1, wide = members[asof[date]]
        for n in risk:
            risk[n][date] = {c: std[n][i, positions[c]] for c in classes}
        sigma = risk[20][date]
        q75[date] = np.nanpercentile([sigma[c] for c in wide], 75)
        orders["E1"][date] = [c for c in ranked if c in e1]
        orders["F"][date] = [c for c in ranked if c in wide]
        scores = {c: s for _, _, c, s, _ in ranking if c in wide}
        orders["scaled"][date] = scaled_order(scores, sigma)
        for _, _, c, score, amount in ranking:
            audit.append((date, c, score, amount, sigma[c], risk[60][date][c]))
        ranking.clear()
        quotes.append(session)
    if len(quotes) != len(days):
        raise ValueError("行情交易日不完整")
    audit = pd.DataFrame(audit, columns=["date", "code", "score", "avg_amount", "sigma20", "sigma60"])
    return quotes, orders, risk, q75, asof, audit, prices


def run_volatility(source, output, expected=None):
    calendar, frames, inventory_at = source
    days = calendar[(calendar >= START) & (calendar <= END)]
    if days.empty or str(days[0].date()) != START or str(days[-1].date()) != END:
        raise ValueError("行情区间不完整")
    pools = universe_pools(calendar, days, frames, inventory_at)
    quotes, orders, risk, q75, asof, audit, prices = prepare_signals(calendar, days, frames, pools)
    r2 = allocator(prices, inverse=True, limit=DAILY_LIMIT)
    # 分别记录排名、买入上限、风险窗口、是否强制退出。先固定规则再做压力检查。
    main = {
        "F": ("F", None, 20, False),
        "E1": ("E1", None, 20, False),
        "V1": ("F", .02, 20, False),
        "V2": ("scaled", None, 20, False),
        "V3": ("scaled", .02, 20, False),
        "E1_gate": ("E1", .02, 20, False),
    }
    sensitivity = {
        "V1_18": ("F", .018, 20, False),
        "V1_22": ("F", .022, 20, False),
        "V1_60": ("F", .02, 60, False),
        "V1_exit": ("F", .02, 20, True),
        "V1_q75": ("F", "q75", 20, False),
    }
    # 仓位对照直接复用 #5 的 R2，先检查 F 单独降仓，再看准入能否额外改善。
    sizing = {"E1_R2": "E1", "F_R2": "F", "V1_R2": "V1",
              "V1_18_R2": "V1_18", "V1_22_R2": "V1_22"}
    tests = [("open", CAPITAL, False, 1.), ("vwap", CAPITAL, True, 1.),
             ("capacity", CAPITAL, False, .01), ("capital_300k", 300000., False, 1.)]
    records, accounts, fills = [], [], []
    for scenario, capital, vwap, volume_limit in tests:
        variants = main.copy()
        reference_nav = {}
        controls = {}
        if scenario == "open":
            variants.update(sensitivity)
            controls = {"V1_at_F": "F", "F_at_V1": "V1"}
            variants.update({"V1_at_F": main["V1"], "F_at_V1": main["F"]})
        variants.update({label: variants[parent] for label, parent in sizing.items() if parent in variants})
        base = None
        for label, (ranking, limit, n, force_exit) in variants.items():
            case = "nav_control" if label in controls else scenario
            sigma = risk[n]
            limits = q75 if limit == "q75" else dict.fromkeys(asof, limit)
            gate = entry_filter(limits, sigma) if limit is not None else None

            def feed():
                for session in quotes:
                    date, (_, classes) = session[:2]
                    ranked = orders[ranking][date]
                    if force_exit:
                        ranked = [c for c in ranked if sigma[date][c] <= limits[date]]
                    yield (date, (ranked, classes), *session[2:])

            path, trades = replay(feed(), PARTICIPATION, volume_limit=volume_limit, vwap=vwap,
                                  allocation=r2 if label in sizing else equal_weights,
                                  buy_filter=gate, initial_cash=capital,
                                  entry_nav=reference_nav[controls[label]] if label in controls else None)
            if label in ("F", "V1"):
                reference_nav[label] = path.nav.to_dict()
            if label == "F":
                base = path
            if expected is not None and scenario == "open" and label in expected:
                saved = expected[label]
                np.testing.assert_allclose(path.nav, saved.nav, rtol=0, atol=1e-6)
                for field in ("held", "target", "event", "next_target"):
                    pd.testing.assert_series_equal(path[field], saved[field], check_dtype=False)
            path["signal_asof"] = [asof[d] for d in path.index]
            path["buy_limit"] = [limits[d] for d in path.index]
            path["target_sigma"] = [" ".join(f"{c}={sigma[d][c]:.6f}" for c in target.split())
                                    for d, target in path.next_target.items()]
            accounts.append(path.reset_index().assign(variant=label, scenario=case))
            fills.append(trades.assign(variant=label, scenario=case))
            for end in ("2023-12-31", "2025-12-31", END):
                records.append(dict(variant=label, scenario=case, end=end, capital=capital,
                                    **performance(path, trades, base, end, capital=capital)))
        print(scenario, len(variants), "组完成")
    summary = pd.DataFrame(records)
    save_tables(dict(summary=summary, pools=pools, rankings=audit,
                     accounts=pd.concat(accounts, ignore_index=True, sort=False),
                     trades=pd.concat(fills, ignore_index=True)), output)
    cols = ["variant", "cagr", "drawdown", "volatility", "trade_days", "blocked", "skipped"]
    print(len(days), "个交易日", str(output) + ".zip")
    print(summary[(summary.end == END) & (summary.scenario == "open")][cols].round(4).to_string(index=False))


def local_expected():
    original = pd.read_csv(RESULTS / "universe_local/accounts.csv", keep_default_na=False,
                           dtype={"held": str, "target": str, "next_target": str})
    return {k: part.set_index("date") for k, part in original.groupby("variant")}


if __name__ == "__main__":
    from .universe import local_source
    run_volatility(local_source(), RESULTS / "volatility", local_expected())
