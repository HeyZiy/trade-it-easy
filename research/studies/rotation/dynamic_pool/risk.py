"""Issue #5：E1 的相对权重与总仓位，沿用原有准入和换仓时机。"""
from functools import lru_cache

import numpy as np
import pandas as pd

from . import liquidity
from .quarterly import CAPITAL

PARTICIPATION = .005
LOOKBACK = 20
DAILY_LIMIT = .01


def risk_weights(returns, inverse, limit):
    """按收盘到收盘的日收益估算风险。双仓有零波动时回退等权。"""
    n = returns.shape[1]
    weights = np.full(n, 1. / n)
    if not np.isfinite(returns).all():
        raise ValueError("风险窗口缺少估值")
    vol = returns.std(axis=0, ddof=1)
    fallback = bool(inverse and n > 1 and (vol <= 1e-12).any())
    if inverse and n > 1 and not fallback:
        weights = (1 / vol) / np.sum(1 / vol)
    # 同期日收益组合的样本标准差包含协方差项。
    sigma = (returns @ weights).std(ddof=1)
    if limit is not None and sigma > limit:
        weights *= limit / sigma
    return weights, sigma, fallback


def allocator(prices, inverse=False, limit=None, exposure=1., lookback=LOOKBACK):
    returns = prices.pct_change(fill_method=None).values
    locations = {day: i for i, day in enumerate(prices.index)}
    columns = {code: j for j, code in enumerate(prices.columns)}

    @lru_cache(maxsize=8192)
    def estimate(date, codes):
        end = locations[date] + 1
        if end <= lookback:
            raise ValueError(f"需要至少 {lookback + 1} 个收盘价")
        window = returns[end-lookback:end, [columns[c] for c in codes]]
        return risk_weights(window, inverse, limit)

    def allocate(date, planned, held, money, nav):
        if not planned:
            return {}, dict(sigma=np.nan, risk_scale=1., fallback=False, capacity_cut=0.)
        weights_at_risk, sigma, fallback = estimate(date, tuple(planned))
        raw = exposure * weights_at_risk
        weights = {}
        for code, weight in zip(planned, raw):
            # 沿用等权准入，额外限制超配部分。容量下降本身不强制减持。
            available = money[code] * PARTICIPATION / nav if money[code] > 0 else 0.
            weights[code] = min(weight, max(held.get(code, 0.), available))
        return weights, dict(sigma=sigma, risk_scale=raw.sum(), fallback=fallback,
                             capacity_cut=raw.sum() - sum(weights.values()))
    return allocate


def performance(path, trades, base, end, capital=CAPITAL):
    part = path.loc[:end]
    nav = part.nav
    years = (pd.Timestamp(nav.index[-1]) - pd.Timestamp(nav.index[0])).days / 365.25
    drawdown = nav / nav.cummax() - 1
    bottom = drawdown.idxmin()
    traded = trades[trades.date <= end]
    turnover = traded.value.abs().groupby(traded.date).sum().reindex(nav.index, fill_value=0.)
    fees = (traded.value.abs() * .0002).clip(lower=5.).sum()
    row = dict(cagr=(nav.iloc[-1] / capital)**(1 / years) - 1,
               drawdown=drawdown.min(), peak=nav.loc[:bottom].idxmax(), trough=bottom,
               volatility=nav.pct_change().std() * np.sqrt(250), final=nav.iloc[-1],
               avg_cash=(part.cash / nav).mean(), annual_turnover=(turnover / nav.shift()).sum() / years,
               fees=fees, trade_days=part.event.eq("trade").sum(),
               blocked=part.event.eq("blocked").sum(), skipped=part.event.eq("skip").sum(),
               over_one_pct=(traded.volume_share > .01 + 1e-10).sum(),
               changed_targets=(part.next_target != base.next_target.loc[:end]).sum(),
               changed_holdings=(part.held != base.held.loc[:end]).sum(),
               nav_changes_signal=part.nav_changes_signal.sum() if "nav_changes_signal" in part else 0)
    annual = nav.groupby(nav.index.str[:4]).last()
    row.update((annual / annual.shift().fillna(capital) - 1).to_dict())
    return row


def drawdown_windows(paths):
    """按 E1 账户各次独立回撤的同一峰谷日期比较。"""
    base = paths["E1"].nav
    dd = base / base.cummax() - 1
    for _, series in dd.groupby(dd.eq(0).cumsum()):
        if series.min() >= 0:
            continue
        start, end = series.index[0], series.idxmin()
        for label, path in paths.items():
            period = path.loc[start:end]
            yield dict(peak=start, trough=end, variant=label, base_drawdown=series.min(),
                       period_return=period.nav.iloc[-1] / period.nav.iloc[0] - 1,
                       start_held=period.held.iloc[0], start_cash=period.cash.iloc[0]/period.nav.iloc[0],
                       avg_cash=(period.cash / period.nav).mean())


def main():
    _, market, prices = liquidity.load_market(with_prices=True)
    saved = pd.read_csv(liquidity.RESULTS / "liquidity/accounts.csv", keep_default_na=False,
                        dtype={"held": str, "target": str, "next_target": str})
    policies = {
        "E1": None,
        "R1": allocator(prices, inverse=True),
        "EQ_cap": allocator(prices, limit=DAILY_LIMIT),
        "R2": allocator(prices, inverse=True, limit=DAILY_LIMIT),
        # 观察到 R2 平均现金占比约 16% 后，追加固定留 15% 现金的对照。
        "EQ85": allocator(prices, exposure=.85),
        "R1_85": allocator(prices, inverse=True, exposure=.85),
    }
    # 仅延长风险估计窗口，判断是否依赖短期波动跳升。趋势排名仍为 20 日。
    longer = {"E1": None, "R1": allocator(prices, inverse=True, lookback=60),
              "EQ_cap": allocator(prices, limit=DAILY_LIMIT, lookback=60),
              "R2": allocator(prices, inverse=True, limit=DAILY_LIMIT, lookback=60)}
    paths, fills, records, windows = {}, {}, [], []
    for scenario in ("half_limit", "half_vwap", "half_capacity", "same_signal", "risk_60"):
        options = dict(participation=PARTICIPATION, vwap=scenario == "half_vwap",
                       volume_limit=.01 if scenario == "half_capacity" else 1.)
        base = None
        variants = {}
        for label, policy in (longer if scenario == "risk_60" else policies).items():
            path, trades = liquidity.replay(market, allocation=policy, reference=base,
                                            freeze=scenario == "same_signal", **options)
            if label == "E1":
                key = "half_limit" if scenario in ("same_signal", "risk_60") else scenario
                expected = saved[(saved.scenario == key) & (saved.variant == "E1")].set_index("date")
                np.testing.assert_allclose(path.nav, expected.nav, rtol=0, atol=1e-6)
                cols = ["held", "target", "event", "next_target"]
                pd.testing.assert_frame_equal(path[cols], expected[cols])
                base = path
            elif scenario == "same_signal":
                pd.testing.assert_series_equal(path.next_target, base.next_target)
            variants[label] = path
            paths[scenario, label] = path
            fills[scenario, label] = trades
            for end in ("2025-12-31", path.index[-1]):
                records.append(dict(scenario=scenario, variant=label, end=end,
                                    **performance(path, trades, base, end)))
        windows.extend(dict(scenario=scenario, **row) for row in drawdown_windows(variants))

    output = liquidity.RESULTS / "risk"
    output.mkdir(parents=True, exist_ok=True)
    summary = pd.DataFrame(records)
    summary.to_csv(output / "summary.csv", index=False)
    pd.concat(paths, names=["scenario", "variant"]).to_csv(output / "accounts.csv")
    pd.concat(fills, names=["scenario", "variant"]).droplevel(2).to_csv(output / "trades.csv")
    pd.DataFrame(windows).to_csv(output / "drawdowns.csv", index=False)
    cols = ["scenario", "variant", "end", "cagr", "drawdown", "volatility", "avg_cash",
            "annual_turnover", "blocked", "changed_targets"]
    print(summary[cols].round(4).to_string(index=False))


if __name__ == "__main__":
    main()
