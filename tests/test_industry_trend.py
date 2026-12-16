import pandas as pd
import pytest

from research.studies.industry_trend.backtest import (
    BENCH, audit_signals, challenge_pairs, doubles, participation, schedule, simulate,
    swap_comparison, weekly_signals,
)


def test_weekly_breakout_confirms_once_and_exits_after_two_weak_weeks():
    dates = pd.date_range("2020-01-03", periods=33, freq="W-FRI")
    c = pd.Series([100.] * 26 + [110., 112., 111., 112., 115., 90., 89.], index=dates)
    market = pd.Series(100., index=dates)
    events = list(weekly_signals(c, market))
    assert [(t, action) for t, action, *_ in events] == [
        (dates[26], "breakout"), (dates[30], "confirmed"), (dates[32], "exit")]
    assert list(weekly_signals(c.iloc[:31], market.iloc[:31])) == events[:2]
    market.iloc[30] = 106.
    assert [r[1] for r in weekly_signals(c, market)] == ["breakout", "rejected", "exit"]
    c.iloc[31] = float("nan")
    assert [r[1] for r in weekly_signals(c, market)] == ["breakout", "rejected"]


def test_next_open_three_slots_adjustment_and_missed_signal():
    dates = pd.bdate_range("2020-01-06", periods=170)
    close = pd.DataFrame(1., index=dates, columns=["A", "B", "C", "D", BENCH])
    close.iloc[134:, :4] = [1.1, 1.2, 1.3, 1.4]
    close.iloc[150:, :4] = 0.8
    adjusted = close.copy()
    close.loc[dates[140]:, "B"] /= 2
    events = schedule(adjusted)
    _, trades, nav, ledger = simulate("breakout", events, close, close, adjusted)
    assert trades.set_index("code").status.to_dict() == {
        "A": "full", "B": "filled", "C": "filled", "D": "filled"}
    assert trades.planned.eq(dates[135]).all()
    assert trades.exit.dropna().eq(dates[160]).all()
    assert ledger.side.eq("adjustment").sum() == 1
    assert nav.value.iloc[140] == pytest.approx(nav.value.iloc[139])
    audit = audit_signals(trades, events, close, close, adjusted)
    assert len(audit) == 4 and audit.return_pct.lt(0).all()
    assert nav.cash.iloc[-1] == pytest.approx(nav.value.iloc[-1])


def test_doubles_are_disjoint_and_coverage_counts_only_held_closes():
    dates = pd.bdate_range("2020-01-06", periods=7)
    prices = pd.Series([1., 1.2, 1.6, 2., 2.1, 2.6, 4.2], index=dates)
    assert list(doubles(prices, window=3)) == [
        (dates[0], dates[1], dates[3]), (dates[4], dates[5], dates[6])]
    trades = pd.DataFrame([dict(code="A", entry=dates[1], exit=dates[3], adjusted_entry=1.2,
                                cost=120., pnl=65.)])
    events = participation(pd.DataFrame({"A": prices, BENCH: 1.}), trades)
    assert list(events.days_held) == [2, 0]
    assert list(events.days) == [3, 2]
    assert list(events.pnl) == [65., 0.]


def test_challenge_only_after_free_slots_and_ties_keep_incumbent():
    scores = {"A": .01, "B": .05, "C": .03, "D": .05, "E": .10}
    # C 有空位。D 与 B 同分，只有 E 能挤掉 A。
    assert challenge_pairs(["A", "B"], ["C", "D", "E"], scores) == {"E": "A"}
    assert challenge_pairs(["A", "B", "C"], ["D", "E"], scores) == {"E": "A", "D": "C"}


def test_competition_uses_signal_close_and_compares_until_earlier_exit():
    dates = pd.bdate_range("2020-01-06", periods=175)
    close = pd.DataFrame(1., index=dates, columns=["A", "B", "C", "D", BENCH])
    close.iloc[134:, :3] = [1.3, 1.2, 1.1]
    close.iloc[139:, :4] = [1.08, 1.2, 1.1, 1.09]
    close.iloc[140:, 3] = 1.05
    close.iloc[150:, 0] = .8
    close.iloc[160:, 3] = .8
    events = schedule(close)
    _, trades, nav, _ = simulate("breakout", events, close, close, close, compete=True)
    assert nav.positions.iloc[139] == "A,B,C"
    assert nav.positions.iloc[140] == "B,C,D"
    swaps = swap_comparison(trades, events, close, close, close)
    assert len(swaps) == 1
    swap = swaps.iloc[0]
    assert (swap.old, swap.code, swap.end, swap.actual_exit) == ("A", "D", dates[160], dates[170])
    assert swap.old_pct == pytest.approx((.8 / 1.08 - 1) * 100)
    assert swap.new_pct == pytest.approx((.8 / 1.05 * .999 * .9999 / 1.001 / 1.0001 - 1) * 100)
    _, _, control, _ = simulate("breakout", events, close, close, close, compete=True,
                                skip_competition_on=dates[140])
    assert control.positions.iloc[140] == "A,B,C"
