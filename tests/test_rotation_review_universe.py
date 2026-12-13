import pandas as pd
import pytest

from research.studies.rotation.dynamic_pool import review_universe as review


def test_signal_comparison_distinguishes_ticker_from_index_and_preserves_held_exemption():
    pools = pd.DataFrame(dict(asof="q", code=["a", "b", "c", "d"], index_key=["x", "x", "y", "z"]))
    path = pd.DataFrame(dict(signal_asof="q", held="d", nav=100000., next_target="a d"),
                        index=["one", "two"])
    books = {"one": {"b": 2e7, "d": 0.}, "two": {"b": 1e6, "c": 2e7, "d": 0.}}
    first, second = review.signal_changes(path, pools, books)
    assert first["trial"] == "b d" and first["different_funds"] and not first["different_indices"]
    assert second["trial"] == "c d" and second["different_indices"]


def test_daily_pnl_keeps_entry_class_across_quarter_and_counts_exit_gap_and_fees():
    path = pd.DataFrame(dict(signal_asof=["q1", "q2", "q2"], held_weights=["", "a=0.504975", ""],
                             cash=[100000., 49990., 97980.4], nav=[100000., 100990., 97980.4]),
                        index=["signal", "buy", "sell"])
    trades = pd.DataFrame(dict(date=["buy", "sell"], code="a", value=[50000., -48000.]))
    groups = {"q1": {"a": "E1候选"}, "q2": {"a": "未分组指数"}}
    buy, sell = review.daily_pnl(path, trades, groups)
    assert buy["net"] == pytest.approx(990.)
    assert sell["net"] == pytest.approx(-3009.6)
    assert buy["group"] == sell["group"] == "E1候选"
