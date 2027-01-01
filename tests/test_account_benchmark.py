"""账户基准按日复利，与账户流水及估值独立。"""

from datetime import date
import json

import pytest

from src.portfolio_ledger import FixedClock, PortfolioLedger, WeekdayCalendar, build_production_adapters
from src.portfolio_ledger._store import read_ledger_raw, write_ledger_raw

SESSIONS = ["2025-01-03", "2025-01-06", "2025-01-07", "2025-01-08"]
DAILY_RETURNS = {
    "H00300": {"2025-01-06": 0.10, "2025-01-07": -0.10, "2025-01-08": 0.05},
    "H11001": {"2025-01-06": 0.01, "2025-01-07": 0.02, "2025-01-08": -0.01},
    "513500": {"2025-01-06": 0.20, "2025-01-07": -0.04},
    "159934": {"2025-01-06": -0.02, "2025-01-07": 0.06},
    "001821": {"2025-01-06": 0.001, "2025-01-07": 0.0002},
}


class _CloseFeed:
    def __init__(self, fn):
        self._fn = fn

    def close_prices(self, codes, asof):
        return self._fn(codes, asof)


class _BenchFeed:
    def __init__(self, fn):
        self._fn = fn

    def daily_returns(self, symbols, sessions):
        return self._fn(symbols, sessions)


def _adapters(path, *, close_fn=None, bench_fn=None):
    return build_production_adapters(
        path,
        clock=FixedClock(date(2025, 1, 8)),
        calendar=WeekdayCalendar(date.fromisoformat(day) for day in SESSIONS),
        close_prices=_CloseFeed(close_fn or (lambda *_: {"588000": 2})),
        benchmark_returns=_BenchFeed(bench_fn or (lambda *_: DAILY_RETURNS)),
    )


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "data" / "etf_account.json"
    return PortfolioLedger.initialize(
        path,
        asof="2025-01-04",
        cash=1000,
        positions=[{"code": "588000", "count": 1000, "price": 2, "strategy": "core"}],
        targets={"588000": 0.4},
        budgets={"core": 1},
        cash_allocations={"core": 1000},
        adapters=_adapters(path),
    )


def close(ledger: PortfolioLedger, day: str, prices=None):
    if prices is not None:
        custom = PortfolioLedger(ledger.path, adapters=_adapters(ledger.path, close_fn=lambda *_: prices))
        return custom.reconcile({"close"}, asof=day)
    return ledger.reconcile({"close"}, asof=day)


def test_composites_chain_daily_and_continue_from_last_saved_level(ledger):
    close(ledger, "2025-01-06")
    close(ledger, "2025-01-07")
    calls = []

    def feed(codes, sessions):
        calls.append((codes, sessions))
        return DAILY_RETURNS

    bench_ledger = PortfolioLedger(ledger.path, adapters=_adapters(ledger.path, bench_fn=feed))
    bench_ledger.reconcile({"benchmarks"})
    state = read_ledger_raw(ledger.path)
    assert calls == [(["001821", "159934", "513500", "H00300", "H11001"], SESSIONS[:3])]
    assert state["benchmark_series"]["etf"]["navs"] == pytest.approx(
        {"2025-01-04": 1, "2025-01-06": 1.064, "2025-01-07": 1.064 * 0.948}
    )
    core = 1 + 0.30 * 0.10 + 0.35 * 0.20 + 0.05 * -0.02 + 0.30 * 0.001
    assert state["benchmark_series"]["core"]["navs"]["2025-01-06"] == pytest.approx(core)
    assert ledger.valuation().payload["history"][-1]["benchmark_nav"] == pytest.approx(1.064 * 0.948)
    calls.clear()
    bench_ledger.reconcile({"benchmarks"})
    assert not calls

    close(ledger, "2025-01-08")
    bench_ledger.reconcile({"benchmarks"})
    state = read_ledger_raw(ledger.path)
    assert calls[0][1] == SESSIONS[-2:]
    assert state["benchmark_series"]["etf"]["navs"]["2025-01-08"] == pytest.approx(1.064 * 0.948 * 1.026)


def test_legacy_price_benchmark_is_not_displayed_under_new_label(ledger):
    close(ledger, "2025-01-06")
    state = read_ledger_raw(ledger.path)
    state["benchmark"] = {"name": "沪深300", "index": "000300", "baseline_price": 4000}
    state["records"][-1]["benchmark_nav"] = 1.06
    write_ledger_raw(ledger.path, state)

    view = ledger.valuation()
    assert view.payload["benchmark_name"] == "沪深300全收益60% + 中证全债40%"
    assert view.payload["history"][-1]["benchmark_nav"] is None
    ledger.reconcile({"benchmarks"})
    assert read_ledger_raw(ledger.path)["records"][-1]["benchmark_nav"] == 1.06
    assert ledger.valuation().payload["history"][-1]["benchmark_nav"] == pytest.approx(1.064)


def test_missing_intermediate_session_blocks_compounding_and_retries(ledger):
    close(ledger, "2025-01-07")
    records = read_ledger_raw(ledger.path)["records"]
    incomplete = {**DAILY_RETURNS, "H11001": {"2025-01-07": 0.02}}
    incomplete_ledger = PortfolioLedger(ledger.path, adapters=_adapters(ledger.path, bench_fn=lambda *_: incomplete))
    incomplete_ledger.reconcile({"benchmarks"})
    state = read_ledger_raw(ledger.path)
    assert state["records"] == records
    assert state["benchmark_series"]["etf"]["navs"] == {"2025-01-04": 1}
    assert state["benchmark_series"]["core"]["navs"]["2025-01-07"] > 1
    assert ledger.valuation().payload["history"][-1]["benchmark_nav"] is None

    ledger.reconcile({"benchmarks"})
    state = read_ledger_raw(ledger.path)
    assert state["records"] == records
    assert state["benchmark_series"]["etf"]["navs"]["2025-01-07"] == pytest.approx(1.064 * 0.948)


def test_invalid_account_close_is_excluded_from_comparison(ledger):
    close(ledger, "2025-01-06", prices={})
    close(ledger, "2025-01-07")
    ledger.reconcile({"benchmarks"})
    state = read_ledger_raw(ledger.path)
    assert state["records"][1]["nav"] is None
    val = ledger.valuation()
    assert val.payload["history"][1]["benchmark_nav"] is None
    assert val.payload["history"][2]["benchmark_nav"] == pytest.approx(1.064 * 0.948)


def test_explicit_collection_cutoff_does_not_calculate_future_records(ledger):
    close(ledger, "2025-01-06")
    close(ledger, "2025-01-07")
    ledger.reconcile({"benchmarks"}, asof="2025-01-06")
    state = read_ledger_raw(ledger.path)
    assert state["benchmark_series"]["etf"]["navs"] == pytest.approx({"2025-01-04": 1, "2025-01-06": 1.064})
