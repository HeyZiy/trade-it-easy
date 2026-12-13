import numpy as np
import pandas as pd
import pytest

from research.studies.rotation.dynamic_pool import liquidity, risk


def test_inverse_volatility_and_covariance_are_separate_decisions():
    daily = np.array([-.02, .02] * 10)
    same = np.column_stack((daily, 2*daily))
    hedge = np.column_stack((daily, -2*daily))
    full, sigma, _ = risk.risk_weights(same, True, None)
    assert full == pytest.approx([2/3, 1/3])
    controlled, _, _ = risk.risk_weights(same, True, .01)
    assert controlled.sum() == pytest.approx(.01 / sigma)
    assert (same @ controlled).std(ddof=1) == pytest.approx(.01)
    offset, _, _ = risk.risk_weights(hedge, True, .01)
    assert offset == pytest.approx(full)


def test_flat_prices_fall_back_to_equal_and_one_asset_still_scales():
    daily = np.array([-.02, .02] * 10)
    w, _, fallback = risk.risk_weights(np.column_stack((daily, daily*0)), True, None)
    assert fallback and w.tolist() == [.5, .5]
    single, _, _ = risk.risk_weights(daily[:, None], True, .01)
    assert single[0] == pytest.approx(.01/daily.std(ddof=1))
    with pytest.raises(ValueError):
        risk.risk_weights(np.array([[np.nan], [.02]]), False, .01)


def test_allocator_uses_signal_close_including_today_but_no_later_quotes():
    bars = pd.DataFrame({"a": [1.]*20 + [1.1, 1.1], "b": [1.]*20 + [1.2, 1.2]})
    allocate = risk.allocator(bars, inverse=True)
    args = (20, ["a", "b"], {}, {"a": 1e8, "b": 1e8}, 1e5)
    weights, _ = allocate(*args)
    assert weights == pytest.approx({"a": 2/3, "b": 1/3})
    bars.loc[21, "a"] = 20.
    assert risk.allocator(bars, inverse=True)(*args)[0] == weights
    limited, audit = allocate(20, ["a", "b"], {}, {"a": 1e7, "b": 1e8}, 1e5)
    assert limited == pytest.approx({"a": .5, "b": 1/3})
    assert audit["capacity_cut"] == pytest.approx(1/6)
    # 缩量本身不迫使已有的 60% 仓位减至 50%，也不再加到 2/3。
    held, _ = allocate(20, ["a", "b"], {"a": .60}, {"a": 1e7, "b": 1e8}, 1e5)
    assert held["a"] == .60


def test_signal_weights_fill_at_next_open_and_drift_until_members_change():
    def day(i, price):
        x = {"a": price, "b": 1.}
        same = lambda value: dict.fromkeys(x, value)
        return (i, (list(x), {}), x, x, same(1.), x, same(5e7), same(5e7), same(0.), same(1e8))

    def allocate(i, *args):
        return ({"a": .3, "b": .2} if i == 0 else {"a": .1, "b": .9}), {}

    path, trades = liquidity.replay([day(0, 1.), day(1, 2.), day(2, 3.)],
                                    participation=.005, allocation=allocate)
    assert path.event.tolist() == ["hold", "trade", "hold"]
    assert trades.date.tolist() == [1, 1]
    assert trades.value.tolist() == [29800., 19900.]
    assert path.cash.iloc[2] == path.cash.iloc[1]
    assert path.nav.iloc[2] - path.nav.iloc[1] == pytest.approx(14900.)


def test_drawdown_comparison_uses_baseline_peaks_and_includes_last_open_loss():
    def path(nav):
        return pd.DataFrame({"nav": nav, "cash": 0., "held": "x"})
    windows = list(risk.drawdown_windows({
        "E1": path([100., 80., 110., 100., 90.]),
        "R2": path([100., 95., 98., 70., 98.]),
    }))
    assert [(r["peak"], r["trough"]) for r in windows if r["variant"] == "R2"] == [(0, 1), (2, 4)]
    assert windows[1]["period_return"] == pytest.approx(-.05)
    assert windows[-1]["period_return"] == 0.


def test_frozen_signal_uses_reference_threshold_only_for_attribution():
    def day(i, value, money):
        price = {"a": value, "b": 1.}
        avg = dict.fromkeys(price, money)
        return (i, (["a"] if i < 2 else ["a", "b"], {}), price, price,
                dict.fromkeys(price, 1.), price, avg, avg, dict.fromkeys(price, 0.),
                dict.fromkeys(price, 1e8))

    # 单仓翻倍后，满仓账户和半仓账户对新标的 b 的门槛不同。
    market = [day(0, 1., 4e7), day(1, 1., 4e7), day(2, 2., 1.7e7), day(3, 2., 1.7e7)]
    base, _ = liquidity.replay(market, .005)

    def half(date, planned, *args):
        return {c: .5/len(planned) for c in planned}, {}

    own, _ = liquidity.replay(market, .005, allocation=half, reference=base)
    frozen, _ = liquidity.replay(market, .005, allocation=half, reference=base, freeze=True)
    assert own.nav_changes_signal.iloc[2]
    assert own.held.iloc[3] == "a b"
    assert frozen.held.iloc[3] == base.held.iloc[3] == "a"
    assert frozen.next_minimum.iloc[2] == base.next_minimum.iloc[2]
