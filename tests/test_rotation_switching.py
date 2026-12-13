import numpy as np
import pandas as pd
import pytest

from research.studies.rotation.dynamic_pool import liquidity, retention, switching


def test_exits_use_signal_membership_and_do_not_pair_two_replacements():
    path = pd.DataFrame(dict(held=["", "a b", "a c", "d e"], signal_asof=["q0", "q0", "q1", "q1"]),
                        index=["mon", "tue", "wed", "thu"])
    trades = pd.DataFrame(dict(date=["wed", "wed"], code=["b", "c"], value=[-10000., 50000.]))
    members = {"q0": set("abc"), "q1": set("cde")}
    scores = {"mon": {"a": .01, "b": .004}, "tue": {"a": .01, "b": .005, "c": .006},
              "wed": {"d": .01, "e": .005}}
    rows = list(switching.identify(path, trades, members, scores))
    assert [(r["old"], r["new"], r["reason"]) for r in rows] == [
        ("b", "c", "rank"), ("a", "", "pool"), ("c", "", "trend")]
    assert rows[0]["next_date"] == "thu"
    assert rows[0]["cost"] == pytest.approx(.0007)
    assert rows[0]["change"] == pytest.approx(.001)


def test_open_to_open_net_return_ignores_future_closes_and_missing_endpoints():
    dates = pd.Series(pd.bdate_range("2023-01-01", periods=125).strftime("%Y-%m-%d"))
    bars = pd.DataFrame(dict(hfq_open=100., hfq_close=np.arange(125) + 100.))
    frames = {"a": bars, "b": bars.copy()}
    frames["b"].loc[121:, "hfq_close"] = 1.
    frames["b"].loc[122, "hfq_open"] = 102.
    frames["a"].loc[124, "hfq_open"] = np.nan
    exits = pd.DataFrame([dict(signal=dates[120], date=dates[121], old="a", new="b",
                               cost=.0004, next_date=dates[122])])
    row = switching.evaluate(exits, dates, frames, dates[124]).iloc[0]
    assert row.corr120 == pytest.approx(1.)
    assert row.net_1 == row.net_next == pytest.approx(.0196)
    assert pd.isna(row.get("net_3", np.nan))
    assert pd.isna(row.get("net_5", np.nan))


def test_fee_attribution_adds_each_leg_back_at_its_own_date():
    path = pd.DataFrame(dict(nav=[100000., 99995., 109980.], held=["", "a", ""]),
                        index=["2020-01-01", "2020-02-03", "2021-01-01"])
    trades = pd.DataFrame(dict(date=path.index[1:], value=[20000., -50000.]))
    result = retention.cost_attribution(path, trades)
    assert result["gross_rate"] == pytest.approx((109990 / 99995) ** (365.25 / 366) - 1)
    assert result["short"] == result["closed"] == 1


def target(rule, scores, prior, held, excluded=(), corr=.9):
    order = sorted(scores, key=scores.get, reverse=True)
    money = {c: np.nan if c in excluded else 1e8 for c in order}
    adjust = retention.retention(rule, {1: scores, 0: prior}, {1: 0}, lambda *args: corr)
    order = adjust(1, order, set(held), money, 100000.)
    return set(liquidity.plan(order, set(held), money, 100000., .005)[0])


def test_rank_buffer_counts_eligible_positions_and_stops_at_three():
    scores = dict(a=.01, b=.009, c=.008, d=.007)
    assert target("H1", scores, {}, "d", excluded="a") == set("bd")
    assert target("H1", scores, {}, "d") == set("ab")


def test_cost_buffer_and_acceleration_protect_different_incumbents():
    scores = dict(a=.01, b=.009, c=.0088, d=.004)
    prior = dict(c=.009, d=.003)
    assert target("H2", scores, prior, "cd") == set("ac")
    assert target("H3", scores, prior, "cd") == set("ad")


def test_similarity_only_applies_to_a_single_swap():
    scores = dict(a=.01, b=.009, c=.008, d=.007)
    assert target("H4", scores, {}, "ac") == set("ac")
    assert target("H4", scores, {}, "ac", corr=.8) == set("ab")
    assert target("H4", scores, {}, "cd") == set("ab")


@pytest.mark.parametrize("rule", ["H1", "H2", "H3", "H4"])
def test_never_reinstate_absent_or_buy_ineligible_candidate(rule):
    assert target(rule, dict(a=.01, b=.009, c=.008), dict(d=.001), "cd", excluded="a") == set("bc")
