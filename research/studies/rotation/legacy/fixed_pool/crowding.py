"""固定研究池 A 的利润回吐与交易热度。只读取本地研究快照，不改变账户建议。"""
from pathlib import Path

import numpy as np
import pandas as pd

from ...build_replay import POOL, ROOT
from ...dynamic_pool.attribution import switching_windows
from ...dynamic_pool.quarterly import CAPITAL, execute

RESULTS = Path(__file__).resolve().parents[2] / "results"
ARM = 1.10
TRAIL = .95
HOT = 2.


def heat(amount):
    """高点当日及之前四根有效日线，对比再往前 60 根，两个窗口不重叠。"""
    typical = amount.shift(5).rolling(60).median()
    return amount.rolling(5).mean() / typical.where(typical > 0)


def load_inputs():
    source = RESULTS / "quarterly_de"
    daily = pd.read_csv(source / "accounts.csv", dtype=str, keep_default_na=False)
    baseline = daily[daily.variant == "A"].set_index("date")
    ranks = pd.read_csv(source / "rankings.csv", dtype={"code": str})
    signals = ranks[ranks.variant == "A"].sort_values(["date", "rank"]).groupby("date").code.agg(list)
    frames = {}
    for code in POOL:
        bars = pd.read_csv(ROOT / f"research/data/etf_daily_ad/etf_daily/{code}.csv", index_col="date")
        bars = bars.loc[bars.quality == "ok"].sort_index().copy()
        bars["heat"] = heat(bars.amount)
        # 成交额除以复权价，检查价格上涨和拆分对放量代理的影响。
        bars["quantity_heat"] = heat(bars.amount / bars.hfq_close)
        f = bars.reindex(baseline.index)
        f["vwap"] = f.amount / f.volume.where(f.volume > 0)
        valid = f.vwap.between(f.low - .001, f.high + .001)
        if (f.open.notna() & ~valid).any():
            raise ValueError(f"{code} 成交均价缺失或超出日内区间")
        f["hfq_vwap"] = f.vwap * f.hfq_open / f.open
        f["mark"] = f.hfq_close.ffill()
        move = f.mark.pct_change(fill_method=None)
        f["locked"] = move.where((f.high == f.low) & (move.abs() > .09), 0.)
        frames[code] = f
    return baseline, signals.to_dict(), frames


def episodes(baseline, frames):
    """只用于事后路径对照。原持仓不变时按首次成交价算单份回报。"""
    held = baseline.held.str.split().map(set)
    dates = baseline.index
    records = []
    for code, f in frames.items():
        owned = held.map(lambda h: code in h).to_numpy()
        starts = np.flatnonzero(owned & ~np.r_[False, owned[:-1]])
        exits = np.flatnonzero(~owned & np.r_[False, owned[:-1]])
        prices, opening = f.mark.to_numpy(), f.hfq_open.to_numpy()
        for start, end in zip(starts, exits):  # 期末未平仓单独留在账户净值中
            entry = opening[start]
            peak = np.maximum.accumulate(prices[start:end])
            outcome = dict(code=code, group=POOL[code][1], entry=dates[start], exit=dates[end],
                           max_gain=peak[-1]/entry-1, gain=opening[end]/entry-1)
            armed = np.flatnonzero(peak >= ARM * entry)
            if len(armed):
                first = start + armed[0]
                outcome.update(armed=dates[first], arm_heat=f.heat.iloc[first],
                               from_arm=opening[end]/prices[first]-1)
            # 只在原信号次日仍会持有时计作提前卖出。
            hits = np.flatnonzero((peak >= ARM * entry) & (prices[start:end] <= TRAIL * peak))
            if len(hits) and start + hits[0] + 1 < end:
                t = start + hits[0]
                high = peak[hits[0]]
                # 停牌沿用的估值不能覆盖高点日成交额。
                k = start + np.flatnonzero(f.hfq_close.iloc[start:t+1].to_numpy() == high)[-1]
                outcome.update(peak_date=dates[k], signal=dates[t], early=dates[t+1],
                               heat=f.heat.iloc[k], quantity_heat=f.quantity_heat.iloc[k],
                               locked=f.locked.iloc[t+1] < 0,
                               early_gain=opening[t+1]/entry-1,
                               continuation=opening[end]/opening[t+1]-1,
                               continuation_vwap=f.hfq_vwap.iloc[end]/f.hfq_vwap.iloc[t+1]-1,
                               new_high=bool((prices[t+1:end] > high).any()))
            records.append(outcome)
    return pd.DataFrame(records)


def adjust(ranked, positions, excluded, mode, field, bars, breakout=False):
    """每段仅检查首次回撤。跌出原始前二解除限制，突破对照也允许收盘创新高后重入。"""
    top = set(ranked[:2])
    for code in list(excluded):
        if code not in top or (breakout and bars[code]["hfq_close"] > excluded[code]):
            del excluded[code]
    fired = []
    for code, state in positions.items():
        if (code not in top or state["checked"] or state["peak"] < ARM * state["entry"]
                or state["close"] > TRAIL * state["peak"]):
            continue
        state["checked"] = True
        level = state[field]
        if mode == "all" or (mode == "hot" and level >= HOT) or (mode == "other" and level < HOT):
            excluded[code] = state["peak"]
            fired.append(code)
    return [c for c in ranked if c not in excluded][:2], fired


def simulate(market, mode, field="heat", stress=False, eligible=None, breakout=False):
    cash, units, target = CAPITAL, {}, []
    positions, excluded = {}, {}
    records = []
    for day, ranked, fills, raw, bars in market:
        before = units.copy()
        old_cash = cash
        cash, event = execute(cash, units, target, fills, raw)
        if stress and any((units.get(c, 0)-before.get(c, 0))*bars[c]["locked"] > 0
                          for c in units.keys() | before.keys()):
            # 全天一价只用于事后撮合压力情景，不影响前一日目标。
            cash, units, event = old_cash, before, "blocked"
        for code in positions.keys() - units.keys():
            del positions[code]
        for code in units:
            bar = bars[code]
            if code not in positions:
                positions[code] = dict(entry=fills[code], checked=False, peak=0.)
            state = positions[code]
            state["close"] = bar["mark"]
            if bar["hfq_close"] >= state["peak"]:
                state.update(peak=bar["hfq_close"], heat=bar["heat"],
                             quantity_heat=bar["quantity_heat"])
        nav = cash + sum(q * bars[c]["mark"] for c, q in units.items())
        active = {c: s for c, s in positions.items() if eligible is None or c in eligible}
        planned, fired = adjust(ranked, active, excluded, mode, field, bars, breakout)
        records.append(dict(date=day, nav=nav, held=" ".join(sorted(units)),
                            event=event, target=" ".join(target), signal=" ".join(fired),
                            excluded=" ".join(sorted(excluded)),
                            substitute=" ".join(c for c in planned if c not in ranked[:2])))
        target = planned
    return pd.DataFrame(records).set_index("date")


def build_market(dates, signals, frames, price):
    rows = {c: f.to_dict("records") for c, f in frames.items()}
    market = []
    for i, day in enumerate(dates):
        bars = {c: rows[c][i] for c in frames}
        market.append((day, signals.get(day, []), {c: b["hfq_" + price] for c, b in bars.items()},
                       {c: b[price] for c, b in bars.items()}, bars))
    return market


def main():
    baseline, signals, frames = load_inputs()
    out = RESULTS / "giveback"
    out.mkdir(parents=True, exist_ok=True)
    segments = episodes(baseline, frames)
    segments.to_csv(out / "episodes.csv", index=False)
    events = segments.dropna(subset=["continuation"])
    armed = segments.dropna(subset=["armed"])
    print("已平仓、曾涨10%、可提前退出", len(segments), len(armed), len(events))
    for hot, sub in armed.dropna(subset=["arm_heat"]).groupby(armed.arm_heat >= HOT):
        print("首次浮盈10%时放量、段数、可提前退出、原退出低于当日收盘",
              hot, len(sub), sub.signal.count(), (sub.from_arm < 0).sum())
    for field in ("heat", "quantity_heat"):
        for hot, sub in events.dropna(subset=[field]).groupby(events[field] >= HOT):
            print(field, hot, len(sub), (sub.continuation < 0).sum(),
                  sub.continuation.median(), sub.continuation.mean(), sub.new_high.sum())
    for group, sub in events[events.heat >= HOT].groupby("group"):
        print(group, len(sub), (sub.continuation < 0).sum(), (sub.continuation_vwap < 0).sum())

    summaries, paths, windows = [], {}, []
    overseas = {code for code, (_, group) in POOL.items() if group == "海外权益"}
    rules = {
        "A": dict(mode="hold"),
        "all": dict(mode="all"),
        "hot": dict(mode="hot"),
        "other": dict(mode="other"),
        "quantity": dict(mode="hot", field="quantity_heat"),
        # 下列诊断在看过原油和分组结果后添加。
        "hot_except_oil": dict(mode="hot", eligible=set(POOL) - {"501018"}),
        "all_breakout": dict(mode="all", breakout=True),
        "hot_breakout": dict(mode="hot", breakout=True),
        "overseas_all": dict(mode="all", eligible=overseas),
        "overseas_hot": dict(mode="hot", eligible=overseas),
    }
    for execution in ("open", "blocked", "vwap"):
        price = "vwap" if execution == "vwap" else "open"
        market = build_market(baseline.index, signals, frames, price)
        for name, params in rules.items():
            path = simulate(market, stress=execution == "blocked", **params)
            if name == "A" and execution == "open":
                np.testing.assert_allclose(path.nav, baseline.nav.astype(float), atol=1e-6, rtol=0)
                cols = ["held", "target", "event"]
                pd.testing.assert_frame_equal(path[cols], baseline[cols])
            paths[(name, execution)] = path
            nav = path.nav
            years = (pd.Timestamp(nav.index[-1])-pd.Timestamp(nav.index[0])).days/365.25
            annual = nav.groupby(nav.index.str[:4]).last()
            row = dict(rule=name, execution=execution, final=nav.iloc[-1], cagr=(nav.iloc[-1]/CAPITAL)**(1/years)-1,
                       drawdown=(nav/nav.cummax()-1).min(), triggers=path.signal.str.split().str.len().sum(),
                       trades=path.event.eq("trade").sum(), blocked=path.event.eq("blocked").sum())
            row.update((annual/annual.shift().fillna(CAPITAL)-1).to_dict())
            summaries.append(row)
    for (name, execution), path in paths.items():
        for window in switching_windows(paths[("A", execution)], path):
            windows.append(dict(rule=name, execution=execution, **window))
    pd.concat(paths, names=["rule", "execution"]).to_csv(out / "accounts.csv")
    pd.DataFrame(windows).to_csv(out / "windows.csv", index=False)
    summary = pd.DataFrame(summaries)
    summary.to_csv(out / "summary.csv", index=False)
    print(summary.iloc[:, :8].round(4).to_string(index=False))


if __name__ == "__main__":
    main()
