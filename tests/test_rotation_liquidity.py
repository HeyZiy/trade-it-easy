import numpy as np
import pytest

from research.studies.rotation.dynamic_pool import liquidity as liq


def test_grouping_covers_all_e_categories_and_keeps_commodity_sectors_separate():
    assert set(liq.CLASS_OF) == set(liq.q.GROUPS)
    assert liq.CLASS_OF["美国"] == liq.CLASS_OF["印度"]
    assert liq.CLASS_OF["贵金属"] != liq.CLASS_OF["能源"]


def test_entry_budget_scales_with_nav_and_rechecks_single_position():
    money = {"a": 5e6, "b": 6e6}
    assert liq.plan(["a", "b"], {}, money, 1e5, .01) == (["a", "b"], 5e6)
    assert liq.plan(["a", "b"], {}, money, 2e5, .01)[0] == []
    assert liq.plan(["a"], {}, money, 1e5, .01) == ([], 1e7)
    assert liq.plan(["a", "b"], {}, money, 1e5) == ([], 3e7)


def test_class_leaders_compete_after_eligibility_and_single_slot_can_fall_through():
    ranked = ["a", "b", "c"]
    groups = dict(a="x", b="x", c="y")
    money = dict(a=6e6, b=2e7, c=9e6)
    assert liq.plan(ranked, {}, money, 1e5, .01, groups)[0] == ["a", "c"]
    money["c"] = np.nan
    assert liq.plan(ranked, {}, money, 1e5, .01, groups) == (["b"], 1e7)
    assert liq.plan(ranked, {"c": 100}, money, 1e5, .01, groups)[0] == ["a", "c"]


def session(day, ranked, money=3e7, median=3e7, volume=1e7, locked=0.):
    def both(x):
        return {"a": x, "b": x}
    return (day, (ranked, {"a": "x", "b": "y"}), both(1.), both(1.1), both(2.), both(2.),
            both(money), both(min(money, median)), dict(a=locked, b=0.), dict(a=volume, b=1e7))


def test_daily_gate_uses_prior_close_and_retained_position_cannot_add():
    market = [session("signal", ["a", "b"], 6e6, 2e6),
              session("enter", ["a"], 4e6), session("sell_b", [])]
    path, trades = liq.replay(market, .01)
    assert path.held.tolist() == ["", "a b", "a"]
    assert trades[trades.date == "sell_b"].code.tolist() == ["b"]
    assert path.cash.iloc[-1] > 49000
    guarded, _ = liq.replay(market, .01, median_guard=True)
    assert guarded.held.tolist() == ["", "", ""]


@pytest.mark.parametrize("volume, locked, limit", [(40000, 0., 1.), (4e6, 0., .01), (1e7, .1, 1.)])
def test_volume_uses_raw_units_and_blocked_batch_does_not_leave_partial_fills(volume, locked, limit):
    market = [session("signal", ["a", "b"]),
              session("blocked", ["a", "b"], volume=volume, locked=locked),
              session("retry", [])]
    path, trades = liq.replay(market, .01, volume_limit=limit)
    assert path.event.tolist() == ["hold", "blocked", "trade"]
    assert path.cash.iloc[1] == liq.q.CAPITAL
    assert path.blocked_by.iloc[1] == "a"
    assert path.held.iloc[2] == "a b"
    assert trades.date.tolist() == ["retry", "retry"]
    assert trades.iloc[0].volume_share == pytest.approx(trades.iloc[0].value / 1e7)
