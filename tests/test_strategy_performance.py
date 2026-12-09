# -*- coding: utf-8 -*-
"""策略收益曲线：份额核算剔除本金划转，质量动量基准锚定策略首个有效净值日。

钉死两条口径：
1. 现金划转/持仓划转/现金分配/入出金不改变策略净值（只调份额）；
2. 划转更正只刷新策略曲线（strategy_revision 含划转），账户曲线有效性不变。
"""

from datetime import date
from itertools import pairwise
from uuid import uuid4

import pytest

from src import portfolio_config
from src.portfolio_ledger import (
    FixedClock,
    PortfolioLedger,
    RecordEvent,
    WeekdayCalendar,
    build_production_adapters,
)
from src.portfolio_ledger._store import read_ledger_raw, write_ledger_raw

INDEX_CLOSES = {"2025-01-03": 5000.0, "2025-01-06": 5050.0, "2025-01-07": 4950.0}


class _CloseFeed:
    def __init__(self, prices):
        self._prices = prices

    def close_prices(self, codes, asof):
        return self._prices


class _BenchFeed:
    def __init__(self, fn):
        self._fn = fn

    def daily_returns(self, codes, sessions):
        return self._fn(codes, sessions)


def _adapters(path, *, close_prices=None, bench_fn=None):
    return build_production_adapters(
        path,
        clock=FixedClock(date(2025, 1, 7)),
        calendar=WeekdayCalendar(date.fromisoformat(day) for day in INDEX_CLOSES),
        close_prices=_CloseFeed(close_prices if close_prices is not None else {"588000": 2}),
        benchmark_returns=_BenchFeed(bench_fn or index_feed),
    )


def index_feed(codes, sessions):
    return {
        code: {day: INDEX_CLOSES[day] / INDEX_CLOSES[previous] - 1 for previous, day in pairwise(sessions)}
        for code in codes
    }


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "data" / "etf_account.json"
    return PortfolioLedger.initialize(
        path,
        asof="2025-01-04",
        cash=1000,
        positions=[dict(code="588000", name="ETF", count=1000, price=2, strategy="core")],
        targets={"588000": 0.4},
        budgets={"core": 0.6, "quality": 0.4},
        cash_allocations={"core": 600, "quality": 400},
        adapters=_adapters(path),
    )


def post(ledger: PortfolioLedger, side: str, **fields):
    payload = dict(date="2025-01-06", side=side) | fields
    return ledger.apply(RecordEvent(payload, request_id=str(uuid4()), revision=ledger.snapshot().revision))


def histories(view):
    return {s["id"]: {row["date"]: row for row in s["history"]} for s in view["strategies"]}


def test_initial_navs_and_benchmark_names(ledger):
    view = ledger.valuation().to_dict()
    rows = histories(view)
    assert rows["core"]["2025-01-04"]["nav"] == pytest.approx(1.0)
    assert rows["quality"]["2025-01-04"]["nav"] == pytest.approx(1.0)
    assert rows["rotation"]["2025-01-04"]["nav"] is None
    names = {s["id"]: s["benchmark_name"] for s in view["strategies"]}
    assert set(names) == {"core", "rotation", "quality", "holding_area"}
    assert names["holding_area"] is None and all(names[k] for k in ("core", "rotation", "quality"))
    assert names["quality"] == "中证800全收益"
    assert names["rotation"] == "沪深300全收益"


def test_transfers_and_allocation_do_not_move_navs(ledger):
    post(ledger, "cash_transfer", from_strategy="core", strategy="rotation", amount=300)
    post(ledger, "buy", code="510300", qty=100, price=3, fee=0, strategy="rotation")
    post(ledger, "assign", from_strategy="core", strategy="quality", code="588000", qty=100)
    post(ledger, "cash_assign", cash_allocations={"core": 100, "quality": 100, "rotation": 100})
    custom = PortfolioLedger(ledger.path, adapters=_adapters(ledger.path, close_prices={"588000": 2, "510300": 3}))
    rec = custom.reconcile({"close"}, asof="2025-01-06").close_record
    navs = rec["strategy_navs"]
    assert navs["core"] == pytest.approx(1.0)
    assert navs["quality"] == pytest.approx(1.0)
    assert navs["rotation"] == pytest.approx(1.0)
    assert rec["nav"] == pytest.approx(1.0)


def test_deposit_withdraw_keep_nav_dividend_raises_it(ledger):
    post(ledger, "deposit", amount=100, strategy="quality")
    ledger.reconcile({"close"}, asof="2025-01-06")
    post(ledger, "dividend", amount=50, strategy="quality", date="2025-01-07")
    post(ledger, "withdraw", amount=50, strategy="quality", date="2025-01-07")
    rec = ledger.reconcile({"close"}, asof="2025-01-07").close_record
    rows = histories(ledger.valuation().to_dict())
    assert rows["quality"]["2025-01-06"]["nav"] == pytest.approx(1.0)
    assert rows["quality"]["2025-01-07"]["nav"] == pytest.approx(1.1)
    assert rec["strategy_navs"]["quality"] == pytest.approx(1.1)


def test_transfer_into_holding_area_starts_strategy_nav_without_moving_account_nav(ledger):
    before = ledger.reconcile({"close"}, asof="2025-01-06").close_record
    post(ledger, "cash_transfer", from_strategy="core", strategy="holding_area", amount=200)
    after = ledger.reconcile({"close"}, asof="2025-01-06").close_record
    assert after["equity"] == before["equity"]
    assert after["nav"] == before["nav"]
    assert after["cash_by_strategy"]["core"] == 400
    assert after["cash_by_strategy"]["holding_area"] == 200
    assert after["strategy_navs"]["core"] == before["strategy_navs"]["core"]
    assert before["strategy_navs"]["holding_area"] is None and after["strategy_navs"]["holding_area"] == 1.0


def test_strategy_benchmark_anchors_at_its_own_first_valid_nav(ledger):
    post(ledger, "cash_transfer", from_strategy="core", strategy="rotation", amount=300)
    ledger.reconcile({"close"}, asof="2025-01-06")
    ledger.reconcile({"close"}, asof="2025-01-07")
    ledger.reconcile({"benchmarks"})
    state = read_ledger_raw(ledger.path)
    rotation = state["benchmark_series"]["rotation"]
    assert rotation["weights"] == {"H00300": 1.0}
    assert rotation["anchor"] == "2025-01-06"
    assert rotation["navs"] == pytest.approx({"2025-01-06": 1.0, "2025-01-07": 4950 / 5050})
    quality = state["benchmark_series"]["quality"]
    assert quality["weights"] == {"H00906": 1.0}
    assert quality["anchor"] == "2025-01-04"
    rows = histories(ledger.valuation().to_dict())
    assert rows["quality"]["2025-01-07"]["benchmark_nav"] == pytest.approx(4950 / 5000)
    assert rows["rotation"]["2025-01-04"]["benchmark_nav"] is None
    assert rows["rotation"]["2025-01-07"]["benchmark_nav"] == pytest.approx(4950 / 5050)


def test_backfill_recomputes_old_records_and_anchors_at_initial(ledger):
    ledger.reconcile({"close"}, asof="2025-01-06")
    ledger.reconcile({"close"}, asof="2025-01-07")
    state = read_ledger_raw(ledger.path)
    for record in state["records"]:
        for key in ("strategy_navs", "strategy_benchmark_navs", "strategy_revision"):
            record.pop(key, None)
    write_ledger_raw(ledger.path, state)
    ledger.reconcile({"benchmarks"})
    state = read_ledger_raw(ledger.path)
    rows = {r["date"]: r for r in state["records"]}
    assert state["benchmark_series"]["quality"]["anchor"] == "2025-01-04"
    assert rows["2025-01-04"]["strategy_navs"]["quality"] == pytest.approx(1.0)
    assert state["benchmark_series"]["quality"]["navs"] == pytest.approx(
        {"2025-01-04": 1.0, "2025-01-06": 5050 / 5000, "2025-01-07": 4950 / 5000}
    )
    assert state["benchmark_series"]["etf"]["navs"]["2025-01-06"] == pytest.approx(5050 / 5000)
    before = {r["date"]: r.get("strategy_revision") for r in state["records"]}
    ledger.reconcile({"benchmarks"})
    state = read_ledger_raw(ledger.path)
    assert {r["date"]: r.get("strategy_revision") for r in state["records"]} == before


def test_transfer_edit_refreshes_strategy_curve_but_not_account_curve(ledger):
    ledger.reconcile({"close"}, asof="2025-01-06")
    post(ledger, "cash_transfer", from_strategy="core", strategy="quality", amount=200)
    view = ledger.valuation().to_dict()
    assert view["history"][-1]["nav"] == pytest.approx(1.0)
    rows = histories(view)
    assert rows["quality"]["2025-01-06"]["nav"] is None
    empty_bench = PortfolioLedger(ledger.path, adapters=_adapters(ledger.path, bench_fn=lambda *_: {}))
    empty_bench.reconcile({"benchmarks"})
    row = next(r for r in read_ledger_raw(ledger.path)["records"] if r["date"] == "2025-01-06")
    assert row["strategy_navs"]["quality"] == pytest.approx(1.0)
    assert row["strategy_navs"]["core"] == pytest.approx(1.0)
    rows = histories(ledger.valuation().to_dict())
    assert rows["quality"]["2025-01-06"]["nav"] == pytest.approx(1.0)


def test_incomplete_record_gates_strategy_navs(ledger):
    empty_close = PortfolioLedger(ledger.path, adapters=_adapters(ledger.path, close_prices={}))
    row = empty_close.reconcile({"close"}, asof="2025-01-06").close_record
    assert row["issues"] and row["nav"] is None
    assert row["strategy_navs"] == dict.fromkeys(portfolio_config.STRATEGY_NAMES)
    rows = histories(ledger.valuation().to_dict())
    assert rows["core"]["2025-01-06"]["nav"] is None
