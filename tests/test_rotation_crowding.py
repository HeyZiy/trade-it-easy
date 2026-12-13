import numpy as np
import pandas as pd
import pytest

from research.studies.rotation.dynamic_pool.attribution import switching_windows
from research.studies.rotation.legacy.fixed_pool import crowding as c


def test_heat_uses_non_overlapping_history_and_no_future_bars():
    amount = pd.Series([1.] * 31 + [10.] * 29 + [2.] * 5 + [1000.])
    heat = c.heat(amount)
    assert heat.iloc[:64].isna().all()
    assert heat.iloc[64] == 2.
    assert pd.isna(c.heat(pd.Series([0.] * 60 + [10.] * 5)).iloc[-1])


def test_episode_keeps_actual_peak_before_halt_and_skips_same_day_exit():
    code = "501018"
    bars = pd.DataFrame({
        "hfq_open": [10., np.nan, 11.8, 10.5, 10.],
        "hfq_close": [12., np.nan, 11., 10., 10.],
        "hfq_vwap": [11., np.nan, 11.5, 10.25, 10.],
        "heat": [2., np.nan, 9., 9., 9.],
        "quantity_heat": [1., np.nan, 8., 8., 8.],
        "locked": [0., 0., 0., -.10, 0.],
    })
    bars["mark"] = bars.hfq_close.ffill()
    baseline = pd.DataFrame({"held": [code] * 4 + [""]})
    episode = c.episodes(baseline, {code: bars}).iloc[0]
    assert (episode.armed, episode.peak_date, episode.signal, episode.early) == (0, 0, 2, 3)
    assert (episode.heat, episode.quantity_heat, episode.locked) == (2., 1., True)
    assert episode.continuation == pytest.approx(10/10.5 - 1)
    assert episode.continuation_vwap == pytest.approx(10/10.25 - 1)
    baseline.loc[3, "held"] = ""
    assert "early" not in c.episodes(baseline, {code: bars})


def test_first_pullback_only_and_missing_heat_is_not_cold():
    for heat in (1., np.nan):
        positions = {"a": dict(entry=10., peak=12., close=11., heat=heat, checked=False)}
        excluded = {}
        assert c.adjust(["a"], positions, excluded, "hot", "heat", {}) == (["a"], [])
        if pd.isna(heat):
            positions["a"]["checked"] = False
            assert c.adjust(["a"], positions, excluded, "other", "heat", {}) == (["a"], [])
        positions["a"].update(heat=3., peak=13.)
        assert c.adjust(["a"], positions, excluded, "hot", "heat", {}) == (["a"], [])


def test_breakout_requires_strictly_higher_close_or_leaving_top_two():
    ranked = ["a", "b", "c"]
    excluded = {"a": 12.}
    for price, breakout in [(12., True), (13., False), (np.nan, True)]:
        bars = {"a": {"hfq_close": price}}
        assert c.adjust(ranked, {}, excluded, "hot", "heat", bars, breakout) == (["b", "c"], [])
    bars = {"a": {"hfq_close": 13.}}
    assert c.adjust(ranked, {}, excluded, "hot", "heat", bars, True) == (["a", "b"], [])
    excluded = {"a": 12.}
    c.adjust(["c", "b", "a"], {}, excluded, "hot", "heat", {})
    assert excluded == {}


def test_signal_executes_next_session_and_blocked_sale_defers_whole_batch():
    market = []
    for day, close in enumerate([10., 12., 11., 9.9, 10.]):
        ranked = ["a", "b", "c"]
        price = dict(a=9.9 if day == 3 else 10., b=10., c=10.)
        bars = {code: dict(mark=value, hfq_close=value, heat=1., quantity_heat=1., locked=0.)
                for code, value in price.items()}
        bars["a"].update(mark=close, hfq_close=close, heat=2. if day == 1 else 1.,
                         locked=-.10 if day == 3 else 0.)
        market.append((day, ranked, price, price, bars))

    path = c.simulate(market, "hot")
    assert path.held.tolist() == ["", "a b", "a b", "b c", "b c"]
    assert path.loc[2, ["signal", "substitute"]].tolist() == ["a", "c"]
    assert c.simulate(market, "hot", eligible={"b"}).held.iloc[-1] == "a b"
    stressed = c.simulate(market, "hot", stress=True)
    assert stressed.loc[3, "event"] == "blocked"
    assert stressed.held.tolist() == ["", "a b", "a b", "a b", "b c"]
    assert stressed.nav.iloc[3] == c.simulate(market, "hold").nav.iloc[3]


def test_switching_windows_include_return_on_rejoining_and_open_window_at_end():
    base = pd.DataFrame({"held": ["", "a", "a", "a"], "nav": [100., 95., 90., 100.]})
    alt = pd.DataFrame({"held": ["", "b", "a", "c"], "nav": [100., 105., 110., 110.]})
    closed, unfinished = switching_windows(base, alt)
    assert (closed["prior_close"], closed["first_fill"], closed["end"]) == (0, 1, 2)
    assert closed["baseline_return"] == pytest.approx(-.1)
    assert closed["alternative_return"] == pytest.approx(.1)
    assert closed["rejoined"] and not unfinished["rejoined"]
    assert unfinished["baseline_return"] == pytest.approx(100/90 - 1)
