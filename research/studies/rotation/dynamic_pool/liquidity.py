"""在已保存的 E 季度名单上，分开检验按资金规模准入与大类分层。"""
from pathlib import Path

import numpy as np
import pandas as pd

from . import quarterly as q
from .attribution import switching_windows

RESULTS = Path(__file__).resolve().parents[1] / "results"
PARTICIPATION = .01
# 保留 E 全部细分类别。分层仅限制两个名额不能落在同一大类。
CLASSES = {
    "国内权益": "国内大盘 国内中小盘 国内市场 国内成长 国内风格",
    "海外权益": "美国 香港 日本 德国 法国 印度 巴西 沙特 东南亚",
    "债券": "利率 信用 转债",
    "贵金属": "贵金属",
    "工业商品": "工业商品",
    "能源": "能源",
    "农产品": "农产品",
}
CLASS_OF = {group: label for label, groups in CLASSES.items() for group in groups.split()}


def plan(ranked, held, money, nav, participation=None, classes=None):
    """按收盘净值估算整仓容量。仅余一仓时重算门槛，允许同类下一名递补。"""
    def pick(minimum):
        selected = []
        for code in ranked:
            if code not in held and not money[code] >= minimum:
                continue
            if classes and selected and classes[code] == classes[selected[0]]:
                continue
            selected.append(code)
            if len(selected) == 2:
                break
        return selected

    minimum = q.MIN_AMOUNT if participation is None else nav / 2 / participation
    target = pick(minimum)
    if participation is not None and len(target) == 1:
        minimum = nav / participation
        target = pick(minimum)
    return target, minimum


def load_market(*, with_prices=False):
    source = RESULTS / "quarterly_de"
    accounts = pd.read_csv(source / "accounts.csv", dtype=str, keep_default_na=False)
    base = accounts[accounts.variant == "E"].set_index("date")
    pools = pd.read_csv(source / "pools.csv", dtype={"code": str})
    selected = pools[pools.E]
    quarters = {date: {r.code: CLASS_OF[r.group] for r in rows.itertuples()}
                for date, rows in selected.groupby("asof")}
    directory = q.ROOT / "research/data/etf_daily_ad"
    calendar = pd.read_csv(directory / "wide_close.csv", usecols=["date"]).date
    days = calendar[(calendar >= q.START) & (calendar <= q.END)]
    if base.index.tolist() != days.tolist():
        raise ValueError("E 的交易日与行情日历不一致")
    frames = {}
    for code in sorted(selected.code.unique()):
        f = pd.read_csv(directory / "etf_daily" / (code + ".csv"), index_col="date")
        f = f[f.quality == "ok"].reindex(calendar)
        # 行情的成交额可能取整到元。只容忍该取整误差，再约束到日内价格区间。
        valid = f.amount.between(f.low * f.volume - 1.00001, f.high * f.volume + 1.00001)
        invalid = f.open.notna() & ~(valid & (f.volume > 0))
        if invalid.loc[days].any():
            raise ValueError(f"{code} 成交量或成交额异常")
        frames[code] = f
    market, prices = prepare_market(calendar, days, frames, quarters)
    if with_prices:
        return base, market, prices
    return base, market


def prepare_market(calendar, days, frames, quarters, rankings=None, stream=False, quote_factory=None):
    """日期用 ISO 字符串。行情已对齐完整交易日历，含首季前的预热期。"""
    for f in frames.values():
        f["vwap"] = (f.amount / f.volume).clip(f.low, f.high)
        f["factor"] = f.hfq_open / f.open
        f["mark"] = f.hfq_close.ffill()
        rolling = f.amount.rolling(20, min_periods=20)
        f["money"] = rolling.mean()
        f["guarded"] = np.minimum(f.money, rolling.median())
        move = f.mark.pct_change(fill_method=None)
        f["locked"] = move.where((f.high == f.low) & (move.abs() > .09), 0.)

    def panel(key):
        return pd.DataFrame({code: f[key] for code, f in frames.items()})

    prices = panel("mark")
    cols = {code: j for j, code in enumerate(prices.columns)}
    values = prices.values
    fields = ("open", "vwap", "factor", "mark", "money", "guarded", "locked", "volume")
    data = [panel(k).reindex(columns=prices.columns).values for k in fields]
    codes = list(prices.columns)

    def sessions():
        previous = None
        for i, day in days.items():
            period = pd.Period(day, freq="Q")
            if period != previous:
                classes = quarters[calendar[i-1]]
                previous = period
            scores = {c: q.trend_slope(values[i-20:i, cols[c]], values[i, cols[c]]) for c in classes}
            ranked = sorted((c for c in classes if scores[c] > 0), key=lambda c: (-scores[c], c))
            quotes = [quote_factory(cols, matrix[i]) if quote_factory else dict(zip(codes, matrix[i]))
                      for matrix in data]
            if rankings is not None:
                rankings.extend((day, j, c, scores[c], quotes[4][c]) for j, c in enumerate(ranked, 1))
            yield (day, (ranked, classes), *quotes)

    # 扩池时逐日消费，避免为全部交易日同时保留数百万条行情字典项。
    return (sessions() if stream else list(sessions())), prices


def replay(market, participation=None, grouped=False, volume_limit=1., vwap=False, median_guard=False,
           *, allocation=None, reference=None, freeze=False, buy_filter=None, initial_cash=None,
           entry_nav=None, adjust_rank=None):
    cash, units, target = q.CAPITAL if initial_cash is None else initial_cash, {}, []
    weights = None
    previous_money = previous_gate = None
    minimum = q.MIN_AMOUNT
    daily, trades = [], []
    for date, (ranked, classes), opening, average, factor, marks, money, guarded, locked, volume in market:
        raw = average if vwap else opening
        fills = {c: raw[c] * factor[c] for c in units.keys() | set(target)}
        old_cash, before = cash, units.copy()
        cash, event = q.execute(cash, units, target, fills, raw, previous_gate, minimum, weights)
        # 全天信息只用于事后撮合。用实际份额核对容量，受阻时整批回滚。
        batch = []
        blocked = []
        for c in sorted(before.keys() | units.keys()):
            delta = units.get(c, 0) - before.get(c, 0)
            if not delta:
                continue
            value = delta * fills[c]
            share = abs(delta) * factor[c] / volume[c]
            if share > volume_limit + 1e-10 or delta * locked[c] > 0:
                blocked.append(c)
            batch.append(dict(date=date, code=c, value=value, minimum=minimum,
                              avg_amount=previous_money[c], volume_share=share,
                              fraction=abs(value)/previous_money[c] if previous_money[c] > 0 else np.nan))
        if blocked:
            cash, units, event = old_cash, before, "blocked"
        else:
            trades.extend(batch)
        nav = cash + sum(qty * marks[c] for c, qty in units.items())
        gate = guarded if median_guard else money
        if buy_filter is not None:
            # 排名保留已有持仓，资格同时约束次日新买入和加仓，成交审计沿用真实均额。
            gate = buy_filter(date, ranked, gate)
        # 归因对照可以指定准入用的收盘净值，实际记账、持仓和成交仍然独立。
        budget = nav if entry_nav is None else entry_nav[date]
        if adjust_rank is not None:
            ranked = adjust_rank(date, ranked, set(units), gate, budget)
        planned, threshold = plan(ranked, units, gate, budget, participation, classes if grouped else None)
        daily.append(dict(date=date, nav=nav, held=" ".join(sorted(units)), target=" ".join(target),
                          event=event, next_target=" ".join(planned), next_minimum=threshold,
                          cash=cash, single=len(units) == 1, blocked_by=" ".join(blocked)))
        if allocation is not None:
            # 同一持仓下，仅替换准入所用净值，记录资金规模带来的选取差异。
            record = daily[-1]
            if reference is not None:
                ref = reference.loc[date]
                other, _ = plan(ranked, units, gate, ref.nav, participation)
                record["nav_changes_signal"] = other != planned
                if freeze:
                    # 归因对照沿用基准信号和门槛，不作为可交易策略。
                    planned, threshold = ref.next_target.split(), ref.next_minimum
                    record.update(next_target=ref.next_target, next_minimum=threshold)
            held = {c: qty * marks[c] / nav for c, qty in units.items()}
            weights, details = allocation(date, planned, held, gate, nav)
            record.update(details)
            record["held_weights"] = " ".join(f"{c}={held[c]:.6f}" for c in sorted(held))
            record["next_weights"] = " ".join(f"{c}={weights[c]:.6f}" for c in planned)
        previous_money, previous_gate, minimum, target = money, gate, threshold, planned
    columns = ["date", "code", "value", "minimum", "avg_amount", "volume_share", "fraction"]
    return pd.DataFrame(daily).set_index("date"), pd.DataFrame(trades, columns=columns)


def metrics(path, trades):
    nav = path.nav
    def annual(series):
        years = (pd.Timestamp(series.index[-1]) - pd.Timestamp(series.index[0])).days / 365.25
        return (series.iloc[-1] / q.CAPITAL)**(1 / years) - 1

    drawdown = nav / nav.cummax() - 1
    trough = drawdown.idxmin()
    buys = trades[trades.value > 0]
    row = dict(cagr=annual(nav), drawdown=drawdown.min(), peak=nav.loc[:trough].idxmax(),
               trough=trough, final=nav.iloc[-1], through_2025=annual(nav.loc[:"2025-12-31"]),
               trades=path.event.eq("trade").sum(), blocked=path.event.eq("blocked").sum(),
               skipped=path.event.eq("skip").sum(), single_days=path.single.sum(),
               low_liquidity_buys=(buys.avg_amount < q.MIN_AMOUNT).sum(),
               max_buy_fraction=buys.fraction.max(), above_1pct=(trades.volume_share > .01 + 1e-10).sum(),
               above_10pct=(trades.volume_share > .1 + 1e-10).sum())
    ends = nav.groupby(nav.index.str[:4]).last()
    row.update((ends/ends.shift().fillna(q.CAPITAL)-1).to_dict())
    return row


def main():
    base, market = load_market()
    paths, fills, summary, windows = {}, {}, [], []
    scenarios = [
        ("open", PARTICIPATION, 1., False, False),
        ("capacity", PARTICIPATION, .01, False, False),
        ("vwap", PARTICIPATION, 1., True, False),
        ("half_limit", PARTICIPATION / 2, 1., False, False),
        ("half_capacity", PARTICIPATION / 2, .01, False, False),
        ("half_vwap", PARTICIPATION / 2, 1., True, False),
        ("median_guard", PARTICIPATION, 1., False, True),
        ("median_capacity", PARTICIPATION, .01, False, True),
    ]
    for scenario, rate, volume_limit, vwap, median in scenarios:
        variants = [("E", None, False), ("E_group", None, True), ("E1", rate, False), ("E2", rate, True)]
        for name, limit, grouped in variants:
            guard = limit is not None and median
            path, trades = replay(market, limit, grouped, volume_limit, vwap=vwap, median_guard=guard)
            if (scenario, name) == ("open", "E"):
                np.testing.assert_allclose(path.nav, base.nav.astype(float), atol=1e-6, rtol=0)
                cols = ["held", "target", "event"]
                pd.testing.assert_frame_equal(path[cols], base[cols])
            paths[scenario, name] = path
            fills[scenario, name] = trades
            summary.append(dict(scenario=scenario, variant=name, **metrics(path, trades)))
        for old, new in [("E", "E1"), ("E1", "E2"), ("E", "E_group"), ("E", "E2")]:
            for w in switching_windows(paths[scenario, old], paths[scenario, new]):
                windows.append(dict(scenario=scenario, baseline=old, alternative=new, **w))
    out = RESULTS / "liquidity"
    out.mkdir(parents=True, exist_ok=True)
    result = pd.DataFrame(summary)
    result.to_csv(out / "summary.csv", index=False)
    pd.concat(paths, names=["scenario", "variant"]).to_csv(out / "accounts.csv")
    pd.concat(fills, names=["scenario", "variant"]).droplevel(2).to_csv(out / "trades.csv")
    pd.DataFrame(windows).to_csv(out / "windows.csv", index=False)
    cols = ["scenario", "variant", "cagr", "drawdown", "through_2025", "trades", "blocked", "above_1pct"]
    print(result[cols].round(4).to_string(index=False))


if __name__ == "__main__":
    main()
