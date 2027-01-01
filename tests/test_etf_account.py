from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from uuid import uuid4

import pytest

from src import portfolio_config
from src.portfolio_ledger import (
    CashRebalancePreviewQuery,
    CommitSignal,
    DismissSuggestion,
    EditContextQuery,
    EditEvent,
    FundNavQuoteQuery,
    PortfolioLedger,
    RecordEvent,
    build_production_adapters,
)
from src.portfolio_ledger._store import ledger_revision, read_ledger_raw, write_ledger_raw
from src.trading_calendar import SHANGHAI


class _FetcherCloseFeed:
    def __init__(self, fetcher) -> None:
        self._fetcher = fetcher

    def close_prices(self, codes, asof):
        return dict(self._fetcher(list(codes), asof))


def _now_for(day: str | date, hour: int = 10) -> datetime:
    d = date.fromisoformat(day) if isinstance(day, str) else day
    return datetime(d.year, d.month, d.day, hour, 0, tzinfo=SHANGHAI)


def set_today(monkeypatch, day: date) -> None:
    fixed = _now_for(day)
    monkeypatch.setattr("src.portfolio_ledger._ports.ShanghaiClock.now", lambda self: fixed)
    monkeypatch.setattr("src.portfolio_ledger._ports.ShanghaiClock.today", lambda self: day)


@pytest.fixture(autouse=True)
def account_day(monkeypatch):
    set_today(monkeypatch, date(2025, 1, 7))


def load(path):
    return read_ledger_raw(path)


def current_revision(path, asof=None):
    snap = PortfolioLedger(path).snapshot(asof)
    return snap.asof_revision(asof) if asof else snap.revision


def account_data(path):
    return PortfolioLedger(path).valuation().to_dict()


def collect_close(path, day, fetcher):
    adapters = build_production_adapters(path, close_prices=_FetcherCloseFeed(fetcher))
    PortfolioLedger(path, adapters=adapters).reconcile({"close"}, asof=day, now=_now_for(day, 16))
    return read_ledger_raw(path)


def record_event(path, payload):
    return PortfolioLedger(path).apply(
        RecordEvent(payload, request_id=payload.get("request_id"), revision=payload.get("revision"))
    )


def edit_event(path, payload):
    return PortfolioLedger(path).apply(
        EditEvent(
            payload["event_id"],
            payload,
            request_id=payload.get("request_id"),
            revision=payload.get("revision"),
        )
    )


def event(path, side, **fields):
    return (
        dict(
            request_id=str(uuid4()),
            revision=current_revision(path),
            date="2025-01-06",
            side=side,
            strategy="core",
        )
        | fields
    )


@pytest.fixture
def account(tmp_path):
    path = tmp_path / "data" / "etf_account.json"
    PortfolioLedger.initialize(
        path,
        asof="2025-01-04",
        cash=1000,
        positions=[dict(code="588000", name="ETF", count=1000, price=2, strategy="core")],
        targets={"588000": 0.4},
        budgets={"core": 1},
        cash_allocations={"core": 1000},
    )
    collect_close(path, "2025-01-06", lambda *_: {"588000": 2})
    return path


def test_fund_redemption_reserves_shares_until_manual_receipt(account):
    record_event(
        account,
        event(account, "fund_buy", code="000051", qty=50, amount=100, nav=2, nav_date="2025-01-06"),
    )
    before = account_data(account)
    valuation_revision = current_revision(account, "2025-01-06")
    order = record_event(account, event(account, "fund_redeem_pending", code="000051", qty=35))
    assert current_revision(account, "2025-01-06") == valuation_revision
    pending = account_data(account)
    for key in ("cash", "equity", "invested", "fund_positions", "custody_cash", "custody_positions"):
        assert pending[key] == before[key]
    assert pending["fund_redeem_pending"][order["id"]]["qty"] == 35
    for side, fields in [("fund_redeem_pending", {}), ("fund_redeem", {"amount": 32})]:
        with pytest.raises(ValueError, match="可用份额"):
            record_event(account, event(account, side, code="000051", qty=16, **fields))

    receipt = event(account, "fund_redeem", pending_id=order["id"], amount=69, date="2025-01-07")
    settled = record_event(account, receipt)
    assert settled["qty"] == 35
    assert record_event(account, receipt) == settled
    with pytest.raises(ValueError, match="待到账赎回"):
        record_event(
            account,
            event(account, "fund_redeem", pending_id=order["id"], amount=69, date="2025-01-07"),
        )
    after = account_data(account)
    assert after["fund_redeem_pending"] == {}
    assert after["cash"] == before["cash"] + 69
    assert after["fund_positions"]["000051"]["qty"] == 15
    assert after["custody_cash"]["unlocated"] == before["custody_cash"]["unlocated"] + 69


@pytest.mark.parametrize(("rate", "estimate"), [(1.5, 68.95), (0, 70.0), (None, 70.0)])
def test_redemption_quote_uses_registered_rate_and_exact_nav(account, monkeypatch, rate, estimate):
    ledger = PortfolioLedger(account)
    record_event(account, event(account, "fund_buy", code="000051", qty=50, amount=100))
    before = account_data(account)["cash"]
    order = record_event(
        account,
        event(
            account,
            "fund_redeem_pending",
            code="000051",
            qty=35,
            redemption_rate=rate,
            nav_date="2025-01-07",
        ),
    )
    expected_rate = 0.0 if rate is None else rate
    assert account_data(account)["fund_redeem_pending"][order["id"]]["redemption_rate"] == expected_rate
    query = FundNavQuoteQuery(redemption_id=order["id"])
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda *_: ("2025-01-06", 2))
    with pytest.raises(ValueError, match="净值暂不可用"):
        ledger.preview(query)
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda *_: ("2025-01-07", 2))
    assert ledger.preview(query)["estimated_amount"] == estimate
    assert account_data(account)["cash"] == before
    record_event(
        account,
        event(account, "fund_redeem", pending_id=order["id"], amount=68.90, date="2025-01-07"),
    )
    assert account_data(account)["cash"] == pytest.approx(before + 68.90)


def test_fund_redemption_void_releases_reserved_shares(account):
    record_event(account, event(account, "fund_buy", code="000051", qty=50, amount=100))
    order = record_event(account, event(account, "fund_redeem_pending", code="000051", qty=50))
    record_event(account, event(account, "fund_redeem_void", voided_pending_id=order["id"]))
    with pytest.raises(ValueError, match="待到账赎回"):
        record_event(account, event(account, "fund_redeem", pending_id=order["id"], amount=99))
    assert account_data(account)["fund_redeem_pending"] == {}
    record_event(account, event(account, "fund_redeem_pending", code="000051", qty=50))


def test_one_redemption_entry_confirms_then_credits_on_planned_day(account, monkeypatch):
    ledger = PortfolioLedger(account)

    def view(day):
        return ledger.snapshot(day).raw

    record_event(
        account,
        event(account, "fund_buy", code="000051", qty=50, amount=100, nav=2, nav_date="2025-01-06"),
    )
    before = view("2025-01-06")
    order = record_event(
        account,
        event(
            account,
            "fund_redeem_pending",
            code="000051",
            qty=35,
            auto_confirm=True,
            redemption_rate=1.5,
            expected_cash_date="2025-01-08",
        ),
    )
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda code, day: (day, 2))
    ledger.reconcile({"funds"}, asof="2025-01-07", now=_now_for("2025-01-07"))
    in_transit = view("2025-01-07")
    assert in_transit["fund_positions"]["000051"]["qty"] == 15
    assert in_transit["fund_redeem_receivables"][order["id"]]["amount"] == 68.95
    assert in_transit["receivables"] == 68.95
    assert in_transit["cash"] == before["cash"]
    assert in_transit["custody_cash"] == before["custody_cash"]
    assert in_transit["equity"] == pytest.approx(before["equity"] - 1.05)
    assert in_transit["strategy_pnl"]["core"] == pytest.approx(-1.05)

    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda *_: None)
    ledger.reconcile({"funds"}, asof="2025-01-08", now=_now_for("2025-01-08"))
    settled = view("2025-01-08")
    assert settled["fund_redeem_receivables"] == {}
    assert settled["receivables"] == 0
    assert settled["cash"] == pytest.approx(before["cash"] + 68.95)
    assert settled["custody_cash"]["unlocated"] == pytest.approx(before["cash"] + 68.95)
    assert settled["fund_positions"]["000051"]["qty"] == 15
    assert settled["equity"] == in_transit["equity"]
    assert settled["strategy_navs"] == in_transit["strategy_navs"]
    ledger.reconcile({"funds"}, asof="2025-01-08", now=_now_for("2025-01-08"))
    assert view("2025-01-08") == settled
    assert [row["side"] for row in load(account)["events"] if row.get("pending_id") == order["id"]] == [
        "fund_redeem_confirm",
        "fund_redeem",
    ]


def test_delayed_redemption_can_return_to_transit_and_record_actual(account, monkeypatch):
    ledger = PortfolioLedger(account)

    record_event(account, event(account, "fund_buy", code="000051", qty=50, amount=100))
    order = record_event(
        account,
        event(
            account,
            "fund_redeem_pending",
            code="000051",
            qty=50,
            auto_confirm=True,
            redemption_rate=0,
            expected_cash_date="2025-01-07",
        ),
    )
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda code, day: (day, 2))
    ledger.reconcile({"funds"}, asof="2025-01-07", now=_now_for("2025-01-07"))
    receipt = load(account)["events"][-1]
    assert receipt["scheduled"] is True

    correction = event(
        account,
        "fund_redeem_reschedule",
        event_id=receipt["id"],
        date=receipt["date"],
        expected_cash_date="2025-01-09",
    )
    edit_event(account, correction)
    reopened = ledger.valuation("2025-01-07", now=_now_for("2025-01-07")).to_dict()
    assert reopened["fund_redeem_receivables"][order["id"]]["expected_cash_date"] == "2025-01-09"
    assert reopened["receivables"] == 100 and reopened["cash"] == 900
    assert reopened["fund_positions"] == {}
    assert edit_event(account, correction)["pending_id"] == order["id"]

    set_today(monkeypatch, date(2025, 1, 8))
    manual = record_event(
        account,
        event(account, "fund_redeem", pending_id=order["id"], amount=99.99, date="2025-01-08"),
    )
    assert manual["receipt_only"] and "scheduled" not in manual
    set_today(monkeypatch, date(2025, 1, 9))
    ledger.reconcile({"funds"}, asof="2025-01-09", now=_now_for("2025-01-09"))
    settled = ledger.valuation("2025-01-09", now=_now_for("2025-01-09", 16)).to_dict()
    assert settled["receivables"] == 0 and settled["cash"] == 999.99
    assert settled["fund_positions"] == {}


def test_redemption_automation_requires_exact_nav_and_credits_on_expected_date(account, monkeypatch):
    ledger = PortfolioLedger(account)

    record_event(account, event(account, "fund_buy", code="000051", qty=50, amount=100))
    automatic = record_event(
        account,
        event(
            account,
            "fund_redeem_pending",
            code="000051",
            qty=10,
            nav_date="2025-01-07",
        ),
    )
    paused = record_event(
        account,
        event(
            account,
            "fund_redeem_pending",
            code="000051",
            qty=10,
            nav_date="2025-01-07",
            expected_cash_date=None,
        ),
    )
    # Simulate a pre-unification legacy order lacking auto_confirm, redemption_rate, and nav_date.
    raw = load(account)
    raw["events"].append({
        "id": "legacy-redeem-order",
        "date": "2025-01-06",
        "side": "fund_redeem_pending",
        "strategy": "core",
        "code": "000051",
        "qty": 10,
        "trading_account": "unlocated",
        "request": {"side": "fund_redeem_pending", "date": "2025-01-06", "code": "000051", "qty": 10},
    })
    account.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    later = record_event(
        account,
        event(
            account,
            "fund_redeem_pending",
            code="000051",
            qty=10,
            nav_date="2099-01-07",
        ),
    )
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda *_: ("2025-01-06", 2))
    first = ledger.reconcile({"funds"}, asof="2025-01-07", now=_now_for("2025-01-07")).funds
    assert (first.get("redemptions_confirmed", []), first.get("redemptions_credited", [])) == (
        ["legacy-redeem-order"],
        [],
    )
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda code, day: (day, 2))
    second = ledger.reconcile({"funds"}, asof="2025-01-07", now=_now_for("2025-01-07")).funds
    assert set(second.get("redemptions_confirmed", [])) == {automatic["id"], paused["id"]}
    assert second.get("redemptions_credited", []) == []
    view_day7 = ledger.valuation("2025-01-07", now=_now_for("2025-01-07")).to_dict()
    assert set(view_day7["fund_redeem_pending"]) == {later["id"]}
    assert view_day7["receivables"] == 60 and view_day7["cash"] == 900
    assert view_day7["fund_positions"]["000051"]["qty"] == 20

    # Next trading day: only `automatic` (default T+1 expected_cash_date) auto-credits to cash.
    third = ledger.reconcile({"funds"}, asof="2025-01-08", now=_now_for("2025-01-08")).funds
    assert third.get("redemptions_confirmed", []) == []
    assert third.get("redemptions_credited", []) == [automatic["id"]]
    view = ledger.valuation("2025-01-08", now=_now_for("2025-01-08")).to_dict()
    assert set(view["fund_redeem_pending"]) == {later["id"]}
    assert set(view["fund_redeem_receivables"]) == {paused["id"], "legacy-redeem-order"}
    assert view["receivables"] == 40 and view["cash"] == 920
    assert view["fund_positions"]["000051"]["qty"] == 20


def test_reopening_redemption_does_not_invalidate_later_cash_use(account, monkeypatch):
    ledger = PortfolioLedger(account)

    record_event(account, event(account, "fund_buy", code="000051", qty=500, amount=1000))
    record_event(
        account,
        event(
            account,
            "fund_redeem_pending",
            code="000051",
            qty=500,
            auto_confirm=True,
            redemption_rate=0,
            expected_cash_date="2025-01-07",
        ),
    )
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda code, day: (day, 2))
    ledger.reconcile({"funds"}, asof="2025-01-07", now=_now_for("2025-01-07"))
    receipt = load(account)["events"][-1]
    record_event(account, event(account, "fund_buy", code="000123", qty=100, amount=100, date=receipt["date"]))
    previous = account.read_bytes()
    undo = event(
        account,
        "fund_redeem_reschedule",
        event_id=receipt["id"],
        date=receipt["date"],
        expected_cash_date=None,
    )
    with pytest.raises(ValueError, match="现金不足"):
        edit_event(account, undo)
    assert account.read_bytes() == previous


def test_initial_snapshot_and_no_overwrite(account):
    view = account_data(account)
    assert view["equity"] == 3000
    assert view["cash"] == 1000
    assert view["performance"]["nav"] == 1
    assert view["positions"][0]["count"] == 1000
    assert view["positions"][0]["cost_price"] is None
    before = account.read_bytes()
    with pytest.raises(ValueError, match="禁止覆盖"):
        PortfolioLedger.initialize(
            account,
            asof="2025-01-04",
            cash=1000,
            positions=[dict(code="588000", name="ETF", count=1000, price=2)],
        )
    assert account.read_bytes() == before


def test_reconciliation_uses_account_holdings_and_external_cash_flows(account):
    record_event(account, event(account, "deposit", amount=1000))
    record_event(account, event(account, "buy", code="600519", qty=100, price=3, fee=2))
    record_event(account, event(account, "buy", code="161725", qty=100, price=2, fee=1))
    record_event(account, event(account, "withdraw", amount=100))
    record_event(account, event(account, "dividend", amount=10))
    pending = account_data(account)
    assert pending["net_contributed"] == 3900
    assert pending["holdings_by_kind"] == {"etf": 2000, "stock": None, "other": None}
    assert pending["equity"] is None

    collect_close(account, "2025-01-06", lambda *_: {"588000": 2.5, "600519": 3.5, "161725": 2.2})
    complete = account_data(account)
    assert complete["holdings_by_kind"] == {"etf": 2500, "stock": 350, "other": 220}
    assert complete["equity"] == sum(complete["holdings_by_kind"].values()) + complete["cash"]
    assert complete["net_contributed"] == complete["equity"] - complete["pnl"] == 3900


def test_collection_gaps_missing_prices_and_never_backfills_before_initial(account):
    collect_close(account, "2025-01-03", lambda *_: pytest.fail("不得倒填期初前行情"))
    collect_close(account, "2025-01-06", lambda codes, day: {codes[0]: 3})
    view = account_data(account)
    assert view["performance"]["equity"] == 4000
    assert view["performance"]["nav"] == pytest.approx(4 / 3)
    collect_close(account, "2025-01-07", lambda *_: {})
    view = account_data(account)
    assert view["performance"]["date"] == "2025-01-06"
    assert view["history"][-1]["nav"] is None
    assert view["positions"][0]["close"] == 3
    assert view["warnings"]


def test_core_replaces_simulation_without_adding_account(account):
    from dashboard import dashboard_data

    data = dashboard_data(account.parent.parent)
    assert len(data["accounts"]) == 1
    assert data["accounts"][0]["id"] == "etf"
    assert data["strategies"][0]["account_id"] == "etf"
    assert data["accounts"][0]["equity"] == 3000
    assert all("kind" not in row for row in data["accounts"])


def test_missing_initialization_never_uses_old_core_ledger(tmp_path, monkeypatch):
    from dashboard import dashboard_data

    path = tmp_path / "data" / "etf_account.json"
    monkeypatch.setattr("src.portfolio_ledger._store.DEFAULT_PATH", path)
    monkeypatch.setattr("src.portfolio_ledger._ledger.DEFAULT_PATH", path)
    monkeypatch.setattr("src.portfolio_ledger.DEFAULT_PATH", path)
    old = path.with_name("trade_ledger.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    old.write_text(
        json.dumps(
            {
                "date": "2025-01-02",
                "code": "510300",
                "name": "旧持仓",
                "side": "buy",
                "qty": 100,
                "price": 3,
                "account": "core",
            }
        ),
        encoding="utf-8",
    )
    before = old.read_bytes()
    view = dashboard_data(tmp_path)["accounts"][0]
    assert view["error"] == "投资账户尚未初始化"
    assert not view["positions"]
    assert old.read_bytes() == before


def test_suggestions_do_not_trade_and_partial_fill_recalculates(account):
    view = account_data(account)
    assert view["strategies"][0]["suggestions"][0]["side"] == "sell"
    assert view["strategies"][0]["suggestions"][0]["qty"] == 400
    record_event(account, event(account, "sell", code="588000", name="ETF", qty=100, price=2, fee=1))
    view = account_data(account)
    assert view["positions"][0]["count"] == 900
    assert view["cash"] == 1199
    assert view["equity"] == 2999
    assert view["strategies"][0]["suggestions"][0]["qty"] == 300
    assert len(view["trades"]) == 4


def test_buy_fee_dividend_and_cashflows_are_accounted(account):
    record_event(account, event(account, "buy", code="588000", name="ETF", qty=100, price=2, fee=5))
    record_event(account, event(account, "dividend", amount=10))
    record_event(account, event(account, "deposit", amount=500))
    record_event(account, event(account, "withdraw", amount=100))
    view = account_data(account)
    assert view["positions"][0]["count"] == 1100
    assert view["cash"] == 1205
    collect_close(account, "2025-01-06", lambda codes, day: {codes[0]: 2})
    assert account_data(account)["performance"]["nav"] == pytest.approx(3005 / 3000)


def test_deposit_after_price_gain_preserves_nav(account):
    collect_close(account, "2025-01-06", lambda codes, day: {codes[0]: 3})
    record_event(account, event(account, "deposit", amount=1000, date="2025-01-07"))
    collect_close(account, "2025-01-07", lambda codes, day: {codes[0]: 3})
    assert account_data(account)["performance"]["nav"] == pytest.approx(4 / 3)


def test_retries_are_idempotent_and_conflicting_retry_is_rejected(account):
    payload = event(account, "buy", code="588000", name="ETF", qty=100, price=2, fee=1)
    record_event(account, payload)
    record_event(account, payload)
    assert len(load(account)["events"]) == 4
    with pytest.raises(ValueError, match="不一致"):
        record_event(account, {**payload, "qty": 200})
    assert account_data(account)["cash"] == 799


@pytest.mark.parametrize(
    "fields",
    [
        dict(side="buy", code="588000", name="ETF", qty=1000, price=2, fee=0),
        dict(side="sell", code="588000", name="ETF", qty=1100, price=2, fee=0),
        dict(side="buy", code="588000", name="ETF", qty=1, price=2, fee=0),
        dict(side="buy", code="588000", name="ETF", qty=100, price=float("nan"), fee=0),
        dict(side="withdraw", amount=1001),
        dict(side="deposit", amount=-1),
    ],
)
def test_invalid_event_never_changes_account(account, fields):
    before = account.read_bytes()
    with pytest.raises(ValueError):
        record_event(account, event(account, **fields))
    assert account.read_bytes() == before


def test_old_page_cannot_overwrite_new_account(account):
    old = event(account, "deposit", amount=100)
    record_event(account, event(account, "deposit", amount=200))
    with pytest.raises(ValueError, match="账户已更新"):
        record_event(account, old)
    assert account_data(account)["cash"] == 1200


def test_config_and_signal_writes_leave_ledger_revision_untouched(account):
    """目标配比与账户建议各自记账，改了它们不会让记账弹窗的修订号失效。"""
    ledger = PortfolioLedger(account)
    before = ledger.valuation().to_dict()
    portfolio_config.set_budgets(account, {"core": 0.8, "rotation": 0.2})
    configured = ledger.snapshot()
    assert configured.config_revision != before["config_revision"]
    assert configured.revision == before["revision"]
    ledger.apply(
        CommitSignal(
            expected_revision=configured.revision,
            expected_signal_revision=configured.signal_revision,
            rotation_signal={"date": "2025-01-06", "issues": "等待重新生成建议"},
        )
    )
    after = ledger.valuation().to_dict()
    assert after["revision"] == before["revision"]
    assert after["signal_revision"] != before["signal_revision"]
    with pytest.raises(ValueError, match="账户建议已更新"):
        ledger.apply(
            CommitSignal(
                expected_revision=after["revision"],
                expected_signal_revision=before["signal_revision"],
                rotation_signal={"date": "2025-01-06", "issues": "过期建议"},
            )
        )
    record_event(account, event(account, "deposit", amount=100, revision=before["revision"]))
    assert account_data(account)["cash"] == before["cash"] + 100


def test_existing_records_stay_valid_without_migration(account):
    """旧账本文件的收盘记录仍以流水修订号判定有效，拆分后无需迁移。"""
    state = load(account)
    record = state["records"][-1]
    assert record["revision"] == ledger_revision(state, asof=record["date"])
    assert record["strategy_revision"] == ledger_revision(state, asof=record["date"], include_transfers=True)
    assert account_data(account)["performance"]["date"] == record["date"]


def test_dismiss_changes_no_holdings_and_new_fill_creates_fresh_suggestion(account):
    view = account_data(account)
    PortfolioLedger(account).apply(
        DismissSuggestion(
            suggestion_id=view["strategies"][0]["suggestions"][0]["id"],
            revision=view["revision"],
        )
    )
    assert not account_data(account)["strategies"][0]["suggestions"]
    assert account_data(account)["positions"][0]["count"] == 1000
    record_event(account, event(account, "sell", code="588000", name="ETF", qty=100, price=2, fee=0))
    assert account_data(account)["strategies"][0]["suggestions"]


def test_new_trade_invalidates_same_date_close_until_recollection(account):
    collect_close(account, "2025-01-06", lambda codes, day: {codes[0]: 3})
    record_event(account, event(account, "sell", code="588000", name="ETF", qty=100, price=3, fee=1))
    assert account_data(account)["history"][-1]["nav"] is None
    collect_close(account, "2025-01-06", lambda codes, day: {codes[0]: 3})
    assert account_data(account)["performance"]["equity"] == 3999


def test_scheduled_report_recollects_changed_actual_history(account, monkeypatch):
    import portfolio_report as entry

    monkeypatch.setattr(entry, "DEFAULT_PATH", account)
    days = [date(2025, 1, 6), date(2025, 1, 7)]
    monkeypatch.setattr(entry, "closed_date", lambda now: days[-1])
    monkeypatch.setattr(entry, "get_trading_dates", lambda start, end: [d for d in days if start <= d <= end])
    monkeypatch.setattr(
        "src.portfolio_ledger._ports.TradingCalendarAdapter.trading_dates",
        lambda self, start, end: [d for d in days if start <= d <= end],
    )
    monkeypatch.setattr(
        "data_provider.closing_prices.ClosingPrices.close_prices",
        lambda self, codes, day: {c: 3 for c in codes},
    )
    monkeypatch.setattr("src.portfolio_ledger._ports.BenchmarkAdapter.daily_returns", lambda self, *_: {})
    collect_close(account, "2025-01-06", lambda codes, day: {codes[0]: 3})
    record_event(account, event(account, "sell", code="588000", name="ETF", qty=100, price=3, fee=1))
    report, errors = entry.run(backfill=True)
    assert errors == 0
    rows = load(account)["records"]
    assert next(r for r in rows if r["date"] == "2025-01-06")["equity"] == 3999
    assert rows[-1]["equity"] == 3999
    assert "投资账户" in report


def test_daily_report_refreshes_fund_nav_once_and_preserves_backfill_boundary(account, monkeypatch):
    import portfolio_report as entry

    target = date(2025, 1, 7)
    now = datetime(2025, 1, 8, 8, 30, tzinfo=entry.SHANGHAI)
    days = [date(2025, 1, 6), target]
    monkeypatch.setattr(entry, "DEFAULT_PATH", account)
    monkeypatch.setattr(entry, "closed_date", lambda _: target)
    monkeypatch.setattr(entry, "get_trading_dates", lambda start, end: [d for d in days if start <= d <= end])
    monkeypatch.setattr(
        "src.portfolio_ledger._ports.TradingCalendarAdapter.trading_dates",
        lambda self, start, end: [d for d in days if start <= d <= end],
    )
    monkeypatch.setattr(
        "data_provider.closing_prices.ClosingPrices.close_prices",
        lambda self, codes, day: {c: 2 for c in codes},
    )
    monkeypatch.setattr("src.portfolio_ledger._ports.BenchmarkAdapter.daily_returns", lambda self, *_: {})
    record_event(
        account,
        event(account, "fund_buy", code="000051", qty=100.5, amount=120.6, nav=1.2, nav_date="2025-01-06"),
    )
    order = record_event(
        account,
        event(
            account,
            "fund_pending",
            date="2025-01-07",
            code="000051",
            amount=13,
            nav_date="2025-01-07",
            subscription_fee={"kind": "none", "value": 0},
        ),
    )
    calls = []

    def fetch_fund(code, through):
        calls.append((code, through))
        return through, 1.3

    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", fetch_fund)
    assert entry.run(now=now, asof="2025-01-06")[1] == 0
    assert entry.run(now=now, backfill=True, dry_run=True)[1] == 0
    assert not calls
    assert entry.run(now=now, backfill=True)[1] == 0
    assert calls == [("000051", "2025-01-07"), ("000051", "2025-01-08")]
    state = load(account)
    assert state["events"][-1]["side"] == "fund_confirm"
    assert state["events"][-1]["pending_id"] == order["id"]
    assert state["events"][-1]["qty"] == 10
    assert state["fund_navs"]["000051"] == {"2025-01-08": 1.3}
    assert entry.run(now=now, backfill=True)[1] == 0
    assert len(calls) == 2


def test_fund_refresh_uses_latest_shares_and_keeps_same_date_confirmation(account, monkeypatch):
    for code in ("000051", "000123", "000124"):
        record_event(
            account,
            event(account, "fund_buy", code=code, qty=100, amount=120, nav=1.2, nav_date="2025-01-06"),
        )

    def fetch_fund(code, through):
        if code == "000051":
            record_event(account, event(account, "fund_redeem", code=code, qty=0.5, amount=0.6, date=through))
        elif code == "000123":
            record_event(
                account,
                event(account, "fund_buy", code=code, qty=1, amount=1.31, nav=1.31, nav_date=through, date=through),
            )
        else:
            record_event(account, event(account, "fund_redeem", code=code, qty=100, amount=120, date=through))
        return through, 1.3

    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", fetch_fund)
    result = PortfolioLedger(account).reconcile({"funds"}, asof="2025-01-07").funds
    assert result["updated"] == ["000051"]
    assert result["unchanged"] == ["000123", "000124"]
    assert result["failed"] == []
    positions = account_data(account)["fund_positions"]
    assert positions["000051"]["market_value"] == 129.35
    assert positions["000051"]["qty"] == 99.5
    assert positions["000123"]["nav"] == 1.31
    assert "000124" not in positions


def test_money_market_subscription_and_valuation_use_unit_nav(account, monkeypatch):
    from types import SimpleNamespace

    ledger = PortfolioLedger(account)

    def fetch(_, *, params, **kwargs):
        assert params["fundCode"] == "001821"
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {
                "ErrCode": 0,
                "Data": {
                    "FundType": "005",
                    "Feature": None,
                    "SYType": "每万份收益",
                    "LSJZList": [
                        {"FSRQ": "2025-01-08", "DWJZ": "0.3481", "LJJZ": "1.2800"},
                        {"FSRQ": "2025-01-07", "DWJZ": "0.3348", "LJJZ": "1.2690"},
                        {"FSRQ": "2025-01-06", "DWJZ": "0.3452", "LJJZ": "1.2700"},
                    ],
                },
            },
        )

    monkeypatch.setattr("data_provider.fund_nav.requests.get", fetch)
    record_event(account, event(account, "deposit", amount=2000, strategy="core"))
    record_event(
        account,
        event(account, "fund_buy", code="001821", qty=2321, amount=2321, nav=1, nav_date="2025-01-06"),
    )
    pending = record_event(
        account,
        event(
            account,
            "fund_pending",
            date="2025-01-07",
            code="001821",
            amount=100,
            nav_date="2025-01-07",
            subscription_fee={"kind": "none", "value": 0},
        ),
    )

    result = ledger.reconcile({"funds"}, asof="2025-01-07", now=_now_for("2025-01-07")).funds
    assert not result.get("confirmed")
    mark = ledger.preview(FundNavQuoteQuery(code="001821", day="2025-01-07"))
    assert mark == {"date": "2025-01-07", "nav": 1.0}

    result = ledger.reconcile({"funds"}, asof="2025-01-08", now=_now_for("2025-01-08")).funds
    assert result["confirmed"] == [pending["id"]]
    assert load(account)["events"][-1]["qty"] == 100
    assert result["updated"] == ["001821"]
    close = collect_close(account, "2025-01-08", lambda *_: {"588000": 2})["records"][-1]
    position = close["fund_positions"]["001821"]
    assert position["nav"] == 1.0
    assert position["qty"] == position["market_value"] == 2421
    assert close["equity"] == 5000 and close["nav"] == 1.0
    assert ledger.reconcile({"funds"}, asof="2025-01-08", now=_now_for("2025-01-08")).funds["unchanged"] == ["001821"]
    set_today(monkeypatch, date(2025, 1, 9))
    with pytest.raises(ValueError, match="买入日的单位净值暂不可用"):
        ledger.preview(FundNavQuoteQuery(code="001821", day="2025-01-09"))


def test_confirmed_fund_trades_use_core_cash_and_are_replayed_on_edit(account, monkeypatch):
    ledger = PortfolioLedger(account)

    request = event(account, "fund_buy", code="000051", qty=50.025, amount=100.05, date="2025-01-07")
    buy = record_event(account, request)
    assert record_event(account, request) == buy
    pending = account_data(account)
    assert pending["cash_by_strategy"]["core"] == 899.95
    assert pending["fund_positions"]["000051"]["market_value"] is None
    assert pending["equity"] is None and pending["valuation"]["missing_funds"] == ["000051"]

    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda code, day: (day, 2.5))
    assert ledger.reconcile({"funds"}, asof="2025-01-07").funds["updated"] == ["000051"]
    valued = account_data(account)
    assert valued["equity"] == 3025.01
    assert valued["holdings_by_kind"]["fund"] == 125.06
    assert valued["strategies"][0]["invested"] == 2125.06
    assert valued["strategies"][0]["allocation_budget"] == valued["equity"]
    assert valued["net_contributed"] == 3000
    close = collect_close(account, "2025-01-07", lambda *_: {"588000": 2})["records"][-1]
    assert close["nav"] == pytest.approx(3025.01 / 3000)
    assert ledger.preview(CashRebalancePreviewQuery(revision=valued["revision"]))["rows"][0]["deviation"] == 0

    with pytest.raises(ValueError, match="现金不足"):
        record_event(account, event(account, "fund_buy", date="2025-01-07", code="000051", qty=100, amount=1000))
    with pytest.raises(ValueError, match="可用份额"):
        record_event(account, event(account, "fund_redeem", date="2025-01-07", code="000051", qty=51, amount=50))

    sell = record_event(account, event(account, "fund_redeem", date="2025-01-07", code="000051", qty=0.025, amount=0.05))
    view = account_data(account)
    assert view["fund_positions"]["000051"]["qty"] == 50
    assert view["cash_by_strategy"]["core"] == 900
    assert view["equity"] == 3025
    edit = {
        **request,
        "event_id": buy["id"],
        "revision": view["revision"],
        "request_id": str(uuid4()),
        "qty": 0.01,
    }
    with pytest.raises(ValueError, match="第5笔"):
        edit_event(account, edit)
    assert load(account)["events"][3:] == [buy, sell]
    edit_event(account, {**edit, "qty": 50.025, "amount": 99.05})
    assert account_data(account)["cash"] == 901


def test_same_fund_is_valued_once_per_portfolio_and_redemption_checks_its_shares(account, monkeypatch):
    ledger = PortfolioLedger(account)

    record_event(account, event(account, "cash_transfer", from_strategy="core", strategy="holding_area", amount=300))
    legacy_buy = event(account, "fund_buy", code="000051", qty=100, amount=100, nav=1, nav_date="2025-01-06")
    legacy_buy.pop("strategy")
    assert record_event(account, legacy_buy)["strategy"] == "core"
    pending = record_event(
        account,
        event(
            account,
            "fund_pending",
            strategy="holding_area",
            code="000051",
            amount=200,
            nav_date="2025-01-06",
            subscription_fee={"kind": "fixed", "value": 10},
        ),
    )
    view = account_data(account)
    by_id = {row["id"]: row for row in view["strategies"]}
    assert by_id["core"]["fund_pending"] == {}
    assert list(by_id["holding_area"]["fund_pending"]) == [pending["id"]]
    assert by_id["holding_area"]["pending_fund_value"] == 200
    assert view["equity"] == 3000

    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda code, day: (day, 1.0))
    assert ledger.reconcile({"funds"}, asof="2025-01-07").funds.get("confirmed", []) == [pending["id"]]
    assert not ledger.reconcile({"funds"}, asof="2025-01-07").funds.get("confirmed", [])
    with pytest.raises(ValueError, match="可用份额"):
        record_event(
            account,
            event(
                account,
                "fund_redeem",
                date="2025-01-07",
                strategy="holding_area",
                code="000051",
                qty=200,
                amount=200,
            ),
        )
    record_event(
        account,
        event(
            account,
            "fund_redeem",
            date="2025-01-07",
            strategy="holding_area",
            code="000051",
            qty=40,
            amount=40,
        ),
    )
    view = account_data(account)
    by_id = {row["id"]: row for row in view["strategies"]}
    assert view["fund_positions"]["000051"]["qty"] == 250
    assert by_id["holding_area"]["fund_positions"]["000051"]["qty"] == 150
    assert by_id["core"]["fund_positions"]["000051"]["qty"] == 100
    assert by_id["holding_area"]["cash"] == 140 and by_id["core"]["cash"] == 600
    assert by_id["holding_area"]["pnl"] == -10 and by_id["core"]["pnl"] == 0
    assert view["equity"] == 2990


def test_fund_subscription_remembers_last_confirmed_fee_per_code(account):
    first = {"kind": "rate", "value": 0.15}
    second = {"kind": "fixed", "value": 2.5}
    for code, fee in (("000051", first), ("000123", {"kind": "none", "value": 0}), ("000051", second)):
        trade = record_event(account, event(account, "fund_buy", code=code, qty=5, amount=10, subscription_fee=fee))
        assert trade["subscription_fee"] == fee
    view = account_data(account)
    assert view["fund_subscription_fees"] == {"000051": second, "000123": {"kind": "none", "value": 0}}
    with pytest.raises(ValueError, match="费用"):
        record_event(account, event(account, "fund_buy", code="000051", qty=1, amount=2, subscription_fee=second))


def test_account_trade_fees_apply_by_security_and_side(account):
    current = portfolio_config.data(account)
    config = current["config"]
    rules = {
        "stock": {"commission_per_10000": 0.86, "min_commission": 5},
        "etf": {"commission_per_10000": 0.5, "min_commission": 0.2},
        "stock_sell_stamp_duty_per_10000": 5,
    }
    portfolio_config.update(
        account,
        {"config": {**config, "trade_fees": rules}, "revision": current["revision"]},
    )
    record_event(account, event(account, "deposit", amount=100000))
    for code, side, qty, price, expected in (
        ("600519", "buy", 100, 3, (5, 0, 5)),
        ("600519", "sell", 100, 3.1, (5, 0.16, 5.16)),
        ("588000", "buy", 100, 1, (0.2, 0, 0.2)),
        ("588000", "sell", 100, 100, (0.5, 0, 0.5)),
        ("600519", "buy", 100, 1000, (8.6, 0, 8.6)),
    ):
        trade = record_event(account, event(account, side, code=code, qty=qty, price=price))
        assert (trade["commission"], trade["stamp_duty"], trade["fee"]) == expected
    manual = record_event(account, event(account, "sell", code="600519", qty=100, price=1000, fee=7))
    assert manual["fee"] == 7 and "commission" not in manual
    stock_sale = load(account)["events"][5]
    current = portfolio_config.data(account)
    config = current["config"]
    portfolio_config.update(
        account,
        {
            "config": {**config, "trade_fees": {**rules, "stock_sell_stamp_duty_per_10000": 0}},
            "revision": current["revision"],
        },
    )
    corrected = edit_event(
        account,
        event(account, "sell", event_id=stock_sale["id"], code="600519", qty=100, price=3.1, fee=5.16),
    )
    assert (corrected["commission"], corrected["stamp_duty"], corrected["fee"]) == (5, 0.16, 5.16)


def test_pending_subscription_keeps_account_fee_at_recording(account, monkeypatch):
    current = portfolio_config.data(account)
    config = current["config"]
    free = {"kind": "none", "value": 0}
    configured = {**config, "fund_subscription_fee": free}
    portfolio_config.update(account, {"config": configured, "revision": current["revision"]})
    pending = record_event(
        account,
        event(
            account,
            "fund_pending",
            code="096001",
            amount=100,
            nav_date="2025-01-06",
            subscription_fee={"kind": "fixed", "value": 3},
        ),
    )
    assert pending["subscription_fee"] == free
    portfolio_config.update(
        account,
        {
            "config": {**config, "fund_subscription_fee": {"kind": "rate", "value": 1}},
            "revision": portfolio_config.revision(configured),
        },
    )
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda *_: ("2025-01-06", 1))
    assert PortfolioLedger(account).reconcile({"funds"}, asof="2025-01-07").funds["confirmed"] == [pending["id"]]
    assert load(account)["events"][-1]["qty"] == 100


def test_pending_subscription_is_an_asset_until_exact_nav_settles_it_once(account, monkeypatch):
    ledger = PortfolioLedger(account)

    buy_day, settle_day = "2025-01-06", "2025-01-07"
    request = event(
        account,
        "fund_pending",
        code="096001",
        nav_date=buy_day,
        amount=100.50,
        subscription_fee={"kind": "rate", "value": 0.5},
    )
    order = record_event(account, request)
    assert record_event(account, request) == order
    view = account_data(account)
    assert view["cash"] == view["cash_by_strategy"]["core"] == 899.50
    assert view["equity"] == 3000 and view["pnl"] == 0
    assert view["fund_positions"] == {}
    assert view["fund_pending"][order["id"]]["amount"] == view["pending_fund_value"] == 100.50
    assert view["fund_subscription_fees"]["096001"] == request["subscription_fee"]
    core = next(row for row in view["strategies"] if row["id"] == "core")
    assert core["assets"] == 3000 and core["invested"] == 2100.50
    assert next(row for row in core["allocation_groups"] if row["id"] == "outside-fund:096001")["market_value"] == 100.50

    record_event(account, event(account, "deposit", amount=100))
    assert ledger.valuation(settle_day, now=_now_for(settle_day)).to_dict()["units"] == 3100
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda *_: ("2025-01-05", 1.5))
    assert ledger.reconcile({"funds"}, asof=settle_day).funds.get("confirmed", []) == []
    assert order["id"] in account_data(account)["fund_pending"]

    # Two workers fetched the same NAV. Only the one that finds the pending order still open can settle.
    barrier = threading.Barrier(2)

    def fetch(code, through):
        assert code == "096001"
        if through == buy_day:
            barrier.wait(timeout=5)
        return buy_day, 2.5

    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", fetch)
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(
            workers.map(
                lambda _: PortfolioLedger(account).reconcile({"funds"}, asof=settle_day).funds.get("confirmed", []),
                range(2),
            )
        )
    assert sorted(results) == [[], [order["id"]]]

    view = account_data(account)
    assert view["fund_pending"] == {} and view["pending_fund_value"] == 0
    assert view["cash"] == 999.50 and view["equity"] == 3099.50 and view["pnl"] == -0.50
    assert view["fund_positions"]["096001"]["qty"] == 40
    assert order["id"] in ledger.valuation(buy_day, now=_now_for(buy_day, 19)).to_dict()["fund_pending"]
    confirm, *_ = view["trades"]
    assert confirm["pending_id"] == order["id"]
    with pytest.raises(ValueError, match="申购已确认"):
        ledger.preview(EditContextQuery(event_id=order["id"], revision=view["revision"]))
    edit = {
        **confirm,
        "event_id": confirm["id"],
        "revision": view["revision"],
        "request_id": str(uuid4()),
        "qty": 39.99,
    }
    assert edit_event(account, edit) == edit_event(account, edit)
    assert account_data(account)["fund_positions"]["096001"]["qty"] == 39.99


def test_old_fund_snapshot_is_excluded_from_account_ledger(account):
    state = load(account)
    state["fund_positions"] = {
        "000051": {"code": "000051", "qty": 100, "nav": 1.3, "date": "2025-01-06", "market_value": 130}
    }
    write_ledger_raw(account, state)
    view = account_data(account)
    assert view["cash"] == 1000 and view["equity"] == 3000
    assert view["fund_positions"] == {} and "fund" not in view["holdings_by_kind"]


def test_write_api_requires_auth_and_custom_header(account, monkeypatch):
    import base64
    import dashboard

    monkeypatch.setattr(dashboard, "ROOT", account.parent.parent)
    monkeypatch.setattr(dashboard, "AUTH_DELAY", 0)
    monkeypatch.setenv("TRADE_DASHBOARD_PASSWORD", "test-password")
    server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/api/etf/event"
    body = json.dumps(event(account, "deposit", amount=100)).encode()
    headers = {"Content-Type": "application/json"}
    try:
        with pytest.raises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(urllib.request.Request(url, data=body, headers=headers))
        assert denied.value.code == 401
        headers["Authorization"] = "Basic " + base64.b64encode(b"trader:test-password").decode()
        with pytest.raises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(urllib.request.Request(url, data=body, headers=headers))
        assert denied.value.code == 403
        headers["X-Trade-Request"] = "dashboard"
        with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=headers)) as response:
            assert response.status == 200
        assert account_data(account)["cash"] == 1100
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize(
    "weight,current_value,absolute_review,relative_review,trade_eligible",
    [
        # 出指令门＝破复核带(3pp 或 25%)且缺口≥400 元（MIN_TRADE_AMOUNT）。
        (0.05, 6249, False, False, False),   # 相对 24.98% 未破带
        (0.05, 6250, False, True, True),     # 相对 25% 破带，缺口 1250≥400 → 出指令
        (0.05, 3750, False, True, True),     # 低配 25% 破带，缺口 1250≥400
        (0.05, 7000, False, True, True),     # 相对 40% 破带
        (0.02, 2500, False, True, True),     # 微仓相对 25% 破带，缺口 500≥400（旧平 2pp 会冻结）
        (0.60, 62000, False, False, False),  # 绝对 2pp 未破 3pp 带、相对 3.3% 未破 25% → 不出指令
        (0.60, 63100, True, False, True),    # 绝对 3.1pp 破带
        (0, 2000, False, False, False),      # 零权重无相对带，绝对 2pp 未破 3pp → 不出指令
        (0, 3100, True, False, True),        # 零权重绝对 3.1pp 破带
    ],
)
def test_allocation_gap_drives_review_and_share_reference(
    tmp_path, weight, current_value, absolute_review, relative_review, trade_eligible
):
    path = tmp_path / "etf_account.json"
    budget = 100_000
    cash = budget - current_value
    code = "588000"
    PortfolioLedger.initialize(
        path,
        asof="2025-01-04",
        cash=cash,
        positions=[dict(code=code, count=current_value, price=1, strategy="core")],
        targets={code: weight},
        budgets={"core": 1},
        cash_allocations={"core": cash},
    )
    collect_close(path, "2025-01-06", lambda *_: {code: 1})

    core = account_data(path)["strategies"][0]
    row = next(group for group in core["allocation_groups"] if group["id"] == code)
    assert row["target_value"] == budget * weight
    assert row["gap_amount"] == current_value - row["target_value"]
    assert row["absolute_deviation"] == abs(row["gap_amount"]) / budget
    assert row["absolute_review"] is absolute_review
    assert row["relative_review"] is relative_review
    assert row["trade_eligible"] is trade_eligible
    assert (row["relative_deviation"] is None) == (weight == 0)
    if trade_eligible:
        item, = core["suggestions"]
        assert item["code"] == code
        assert item["target_value"] == row["target_value"]
        assert item["gap_amount"] == abs(row["gap_amount"])
    else:
        assert core["suggestions"] == []


def test_gap_amount_is_separate_from_rounded_trade_value(account):
    record_event(account, event(account, "deposit", amount=10))
    item = account_data(account)["strategies"][0]["suggestions"][0]
    assert item["gap_amount"] == 796
    assert item["qty"] == 300
    assert item["amount"] == 600
    assert item["price_date"] == "2025-01-06"


def test_rebalance_suggestions_use_close_prices_and_whole_lots(tmp_path):
    path = tmp_path / "etf_account.json"
    PortfolioLedger.initialize(
        path,
        asof="2025-01-04",
        cash=1000,
        positions=[
            dict(code="588000", count=350, price=8, strategy="core"),
            dict(code="159934", count=50, price=8, strategy="core"),
        ],
        targets={"588000": 0, "159934": 0, "510300": 0.1},
        budgets={"core": 1},
        cash_allocations={"core": 1000},
    )
    collect_close(path, "2025-01-06", lambda *_: {"588000": 10, "159934": 10})

    view = account_data(path)
    assert view["equity"] == 5000
    sale, = view["strategies"][0]["suggestions"]
    assert (sale["code"], sale["side"], sale["qty"], sale["price"]) == ("588000", "sell", 300, 10)

    adapters = build_production_adapters(path, close_prices=_FetcherCloseFeed(lambda *_: {"510300": 10}))
    PortfolioLedger(path, adapters=adapters).reconcile({"close_prices"}, asof="2025-01-07")

    suggestions = account_data(path)["strategies"][0]["suggestions"]
    assert {item["code"]: (item["side"], item["qty"], item["price"]) for item in suggestions} == {
        "588000": ("sell", 300, 10),
        "510300": ("buy", 100, 10),
    }


def test_stale_or_incomplete_prices_hide_reference_shares(account, monkeypatch):
    set_today(monkeypatch, date(2025, 1, 20))
    view = account_data(account)
    assert view["equity"] is None and not view["strategies"][0]["suggestions"]
    assert view["valuation"] == {"date": "2025-01-17", "missing": ["588000"]}
    set_today(monkeypatch, date(2025, 1, 7))
    collect_close(account, "2025-01-06", lambda *_: {})
    view = account_data(account)
    assert view["equity"] is None and not view["strategies"][0]["suggestions"]
    assert view["valuation"] == {"date": "2025-01-06", "missing": ["588000"]}


@pytest.mark.parametrize(
    "targets,expected",
    [
        ({"588000": 0.1, "510300": 0.9}, "需先卖出回款"),
        ({"510300": 0.9}, "现金不足"),
    ],
)
def test_buy_suggestions_do_not_treat_projected_sales_as_actual_cash(account, targets, expected):
    path = account.parent / "funding.json"
    PortfolioLedger.initialize(
        path,
        asof="2025-01-04",
        cash=0,
        positions=[
            dict(code="588000", name="ETF1", count=1000, price=2, strategy="core"),
            dict(code="510300", name="ETF2", count=100, price=2, strategy="core"),
        ],
        targets=targets,
        budgets={"core": 1},
    )
    collect_close(path, "2025-01-06", lambda codes, _: dict.fromkeys(codes, 2))
    view = account_data(path)
    buy = next(r for r in view["strategies"][0]["suggestions"] if r["side"] == "buy")
    assert expected in buy["cash_note"]
    assert view["cash"] == 0
    assert len(view["trades"]) == 4


def test_positions_and_cash_without_strategy_belong_to_holding_area(tmp_path):
    path = tmp_path / "etf_account.json"
    PortfolioLedger.initialize(
        path,
        asof="2025-01-04",
        cash=1000,
        positions=[dict(code="588000", name="ETF", count=1000, price=2)],
        targets={"588000": 0.4},
    )
    collect_close(path, "2025-01-06", lambda *_: {"588000": 2})
    view = account_data(path)
    assert view["equity"] == 3000 and view["cash"] == 1000
    assert view["strategy_positions"][0]["strategy"] == "holding_area"
    assert all(
        s["budget"] is None and s["buying_power"] is None and not s["positions"] and not s["suggestions"]
        for s in view["strategies"]
        if not s.get("holding_only")
    )
    area = next(s for s in view["strategies"] if s.get("holding_only"))
    assert area["assets"] == 3000 and area["cash"] == 1000 and area["residual_pct"] == 1
    assert not area["suggestions"]


def test_budgets_share_one_cash_pool_and_same_etf_is_aggregated(account):
    portfolio_config.set_budgets(account, {"core": 0.8, "rotation": 0.2})
    view = account_data(account)
    assert [s["buying_power"] for s in view["strategies"]] == [400, 0, None, None]
    record_event(account, event(account, "cash_assign", cash_allocations={"core": 400, "rotation": 600}))
    view = account_data(account)
    assert [s["buying_power"] for s in view["strategies"]] == [400, 600, None, None]
    assert sum(s["buying_power"] or 0 for s in view["strategies"]) == view["cash"]
    record_event(account, event(account, "buy", code="588000", name="ETF", qty=100, price=2, fee=1))
    record_event(account, event(account, "buy", strategy="rotation", code="588000", name="ETF", qty=100, price=2, fee=0))
    view = account_data(account)
    assert view["cash"] == 599
    assert view["equity"] == 2999
    assert len(view["positions"]) == 1
    assert view["positions"][0]["count"] == 1200
    assert [sum(p["count"] for p in s["positions"]) for s in view["strategies"]] == [1100, 100, 0, 0]
    assert sum(s["buying_power"] or 0 for s in view["strategies"]) <= view["cash"]


def test_assignment_changes_only_strategy_shares_not_cash_assets_or_nav(account):
    before = account_data(account)
    record_event(account, event(account, "assign", from_strategy="core", strategy="rotation", code="588000", qty=100))
    after = account_data(account)
    assert after["cash"] == before["cash"]
    assert after["equity"] == before["equity"]
    assert after["positions"][0]["count"] == before["positions"][0]["count"]
    assert after["history"] == before["history"]
    assert [sum(p["count"] for p in s["positions"]) for s in after["strategies"]] == [900, 100, 0, 0]
    preserved = account.read_bytes()
    with pytest.raises(ValueError, match="跨资产动量持仓（100 份）"):
        record_event(account, event(account, "sell", strategy="rotation", code="588000", name="ETF", qty=200, price=2, fee=0))
    assert account.read_bytes() == preserved


def test_strategy_history_includes_outgoing_transfers_and_cash_allocation(account):
    transfer = record_event(
        account,
        event(account, "assign", from_strategy="core", strategy="rotation", code="588000", qty=100),
    )
    cash = record_event(account, event(account, "cash_assign", cash_allocations={"core": 400, "rotation": 600}))
    strategies = account_data(account)["strategies"]
    for strategy in strategies:
        expected = [transfer["id"], cash["id"]] if strategy["id"] in {"core", "rotation"} else [cash["id"]]
        assert [row["id"] for row in strategy["trades"] if row["side"] in {"assign", "cash_assign"}] == expected


def test_budget_change_does_not_move_cash_positions_or_change_nav(account):
    before = account_data(account)
    portfolio_config.set_budgets(account, {"core": 0.7, "rotation": 0.3})
    after = account_data(account)
    assert after["positions"] == before["positions"]
    assert after["cash"] == before["cash"]
    assert after["history"] == before["history"]
    cfg_path = portfolio_config.path_for(account)
    saved = cfg_path.read_bytes()
    with pytest.raises(ValueError, match="不能超过100%"):
        portfolio_config.set_budgets(account, {"core": 0.8, "rotation": 0.3})
    assert cfg_path.read_bytes() == saved


def test_observation_holdings_never_enter_etf_account_or_funding(account):
    from dashboard import dashboard_data

    (account.with_name("trade_ledger_etf_rotation.jsonl")).write_text(
        json.dumps(
            {
                "date": "2025-01-02",
                "code": "510300",
                "name": "观察ETF",
                "side": "buy",
                "qty": 100000,
                "price": 2,
                "account": "etf_rotation",
            }
        ),
        encoding="utf-8",
    )
    view = dashboard_data(account.parent.parent)
    wallet = view["accounts"][0]
    rotation = next(s for s in view["strategies"] if s["id"] == "rotation")
    assert len(view["accounts"]) == 1 and wallet["id"] == "etf"
    assert wallet["equity"] == 3000 and wallet["cash"] == 1000
    assert rotation["budget"] is None and not rotation["positions"]
    assert "observation" not in rotation


def test_split_odd_shares_does_not_create_rounding_profit(tmp_path):
    path = tmp_path / "etf_account.json"
    PortfolioLedger.initialize(
        path,
        asof="2025-01-04",
        cash=0,
        positions=[dict(code="588000", name="ETF", count=2, price=2.657, strategy="core")],
    )
    collect_close(path, "2025-01-06", lambda *_: {"588000": 2.657})
    before = account_data(path)
    record_event(path, event(path, "assign", code="588000", qty=1, from_strategy="core", strategy="rotation"))
    after = account_data(path)
    assert after["equity"] == before["equity"]


def test_strategy_pnl_keeps_past_gains_at_source_when_shares_move(account, monkeypatch):
    collect_close(account, "2025-01-06", lambda codes, day: {c: 3 for c in codes})
    before = account_data(account)
    assert before["strategies"][0]["pnl"] == 1000
    record_event(account, event(account, "assign", from_strategy="core", strategy="rotation", code="588000", qty=100))
    after = account_data(account)
    assert [s["pnl"] for s in after["strategies"]] == [1000, 0, 0, 0]
    assert after["pnl"] == before["pnl"] == 1000
    collect_close(account, "2025-01-07", lambda codes, day: {c: 4 for c in codes})
    set_today(monkeypatch, date(2025, 1, 8))
    after = account_data(account)
    assert [s["pnl"] for s in after["strategies"]] == [1900, 100, 0, 0]
    assert after["pnl"] == 2000


def test_strategy_pnl_accounts_for_trades_fees_dividends_and_ignores_funding(account):
    record_event(account, event(account, "buy", code="588000", name="ETF", qty=100, price=2, fee=5))
    record_event(account, event(account, "sell", code="588000", name="ETF", qty=200, price=3, fee=2))
    record_event(account, event(account, "dividend", amount=10))
    record_event(account, event(account, "cash_assign", cash_allocations={"core": 1102, "rotation": 301}))
    record_event(account, event(account, "buy", strategy="rotation", code="588000", name="ETF", qty=100, price=3, fee=1))
    record_event(account, event(account, "deposit", amount=500))
    record_event(account, event(account, "withdraw", amount=100))
    collect_close(account, "2025-01-06", lambda *_: {"588000": 3})
    view = account_data(account)
    assert [s["pnl"] for s in view["strategies"]] == [1103, -1, 0, 0]
    assert view["pnl"] == 1102
    assert sum(s["pnl"] for s in view["strategies"]) == view["pnl"]
    assert view["cash"] == 1502
    record_event(account, event(account, "dividend", strategy="unassigned", amount=7))
    view = account_data(account)
    assert [s["pnl"] for s in view["strategies"]] == [1103, -1, 0, 7]
    assert view["strategy_pnl"]["holding_area"] == 7
    assert view["pnl"] == 1109


def test_strategy_pnl_keeps_realized_profit_after_full_exit(account):
    record_event(account, event(account, "cash_assign", cash_allocations={"core": 799, "rotation": 201}))
    record_event(account, event(account, "buy", strategy="rotation", code="588000", name="ETF", qty=100, price=2, fee=1))
    record_event(account, event(account, "sell", strategy="rotation", code="588000", name="ETF", qty=100, price=3, fee=2))
    view = account_data(account)
    rotation = view["strategies"][1]
    assert not rotation["positions"]
    assert rotation["pnl"] == 97
    assert sum(s["pnl"] for s in view["strategies"]) == view["pnl"]


def test_unassigned_holding_stays_in_account_but_outside_core_strategy(tmp_path):
    path = tmp_path / "etf_account.json"
    PortfolioLedger.initialize(
        path,
        asof="2025-01-04",
        cash=1000,
        positions=[
            dict(code="510300", name="核心ETF", count=1000, price=2, strategy="core"),
            dict(code="588000", name="未分配ETF", count=100, price=3, strategy="unassigned"),
        ],
        targets={"510300": 0.4},
        budgets={"core": 1},
    )
    collect_close(path, "2025-01-06", lambda codes, day: {"510300": 2, "588000": 4})
    view = account_data(path)
    core = view["strategies"][0]
    assert view["equity"] == 3400 and view["cash"] == 1000
    assert len(view["positions"]) == 2
    assert [p["code"] for p in core["positions"]] == ["510300"]
    assert core["invested"] == 2000 and core["pnl"] == 0
    assert view["strategy_pnl"]["holding_area"] == view["pnl"] == 100
    assert all(r["code"] != "588000" for r in core["suggestions"])


def test_cash_ownership_is_separate_from_targets_and_allocation_preserves_nav(account):
    portfolio_config.set_budgets(account, {"core": 0.8, "rotation": 0.2})
    before = account_data(account)
    assert [s["actual_pct"] for s in before["strategies"]] == [1, 0, 0, 0]
    payload = event(account, "cash_assign", cash_allocations={"core": 400, "rotation": 600})
    record_event(account, payload)
    record_event(account, payload)
    after = account_data(account)
    assert after["cash_by_strategy"] == {"core": 400, "rotation": 600, "quality": 0, "holding_area": 0}
    assert [s["actual_pct"] for s in after["strategies"]] == [0.8, 0.2, 0, 0]
    assert after["equity"] == before["equity"] and after["pnl"] == before["pnl"]
    assert after["history"] == before["history"]
    saved = account.read_bytes()
    with pytest.raises(ValueError, match="分配金额超过"):
        record_event(account, event(account, "cash_assign", cash_allocations={"core": 600, "rotation": 500}))
    assert account.read_bytes() == saved


def test_strategy_cannot_spend_another_strategy_cash(account):
    record_event(account, event(account, "cash_assign", cash_allocations={"core": 400, "rotation": 600}))
    saved = account.read_bytes()
    with pytest.raises(ValueError, match="长期配置现金不足"):
        record_event(account, event(account, "buy", code="588000", name="ETF", qty=300, price=2, fee=0))
    assert account.read_bytes() == saved
    record_event(account, event(account, "buy", code="588000", name="ETF", qty=100, price=2, fee=1))
    after = account_data(account)
    assert after["cash_by_strategy"] == {"core": 199, "rotation": 600, "quality": 0, "holding_area": 0}
    assert after["cash"] == 799


def test_internal_weights_scale_with_target_strategy_ratio(account):
    portfolio_config.set_budgets(account, {"core": 0.5})
    strategy = account_data(account)["strategies"][0]
    assert sum(strategy["target_weights"].values()) == pytest.approx(1)
    assert strategy["budget"] == 1500
    assert strategy["assets"] == 3000 and strategy["actual_pct"] == 1
    item = strategy["suggestions"][0]
    assert item["target_value"] == 600
    assert item["current_value"] == 2000
    assert item["gap_amount"] == 1400 and item["qty"] == 700


def test_holding_area_cannot_set_a_target_or_publish_orders(account):
    current = portfolio_config.data(account)
    config = current["config"]
    config["budgets"]["holding_area"] = 0.09
    with pytest.raises(ValueError, match="目标比例"):
        portfolio_config.update(account, {"config": config, "revision": current["revision"]})
    area = next(row for row in account_data(account)["strategies"] if row.get("holding_only"))
    assert area["budget"] is area["target_weights"] is area["deviation"] is None
    assert area["suggestions"] == []


def test_external_flows_update_selected_cash_ownership_without_profit(account):
    record_event(account, event(account, "deposit", strategy="rotation", amount=50))
    record_event(account, event(account, "withdraw", strategy="core", amount=1000))
    after = account_data(account)
    assert after["cash_by_strategy"] == {"core": 0, "rotation": 50, "quality": 0, "holding_area": 0}
    assert after["cash"] == 50 and after["pnl"] == 0
    assert [s["pnl"] for s in after["strategies"]] == [0, 0, 0, 0]
