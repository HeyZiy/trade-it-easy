"""基金买入日期修正、FIFO 持有期、预约卖出及 18:30 再平衡联动的回归测试。"""
from datetime import date, datetime, timedelta, timezone
import json
import urllib.error
import urllib.request
from uuid import uuid4

import pytest

import dashboard
import portfolio_report as entry
from data_provider import fund_names
from data_provider.closing_prices import ClosingPrices
from src import allocation_report, portfolio_config
from src.portfolio_ledger import (
    BenchmarkAdapter,
    CUSTODY_TEMPLATE,
    DeleteSellReminder,
    EditContextQuery,
    EditEvent,
    EventPreviewQuery,
    FixedClock,
    PortfolioLedger,
    RecordEvent,
    SaveDcaPlan,
    SaveSellReminder,
    SellDatePreviewQuery,
    WeekdayCalendar,
    build_production_adapters,
    project_sell_date,
    read_reminders_raw,
    reminders_path_for,
)
from src.portfolio_ledger._store import read_ledger_raw

SH = timezone(timedelta(hours=8))


class _CloseFeed:
    def __init__(self, prices=None):
        self._prices = prices or {"588000": 2.0}

    def close_prices(self, codes, asof):
        return {c: self._prices[c] for c in codes if c in self._prices}


class _HolidayCalendar(WeekdayCalendar):
    def __init__(self, holidays: set[date]):
        super().__init__()
        self._holidays = holidays

    def trading_dates(self, start: date, end: date) -> list[date]:
        return [d for d in super().trading_dates(start, end) if d not in self._holidays]


@pytest.fixture
def weekend_calendar(monkeypatch):
    cal = WeekdayCalendar()
    monkeypatch.setattr("src.portfolio_ledger._ports.TradingCalendarAdapter.trading_dates", lambda self, s, e: cal.trading_dates(s, e))
    monkeypatch.setattr("src.portfolio_ledger._ports.TradingCalendarAdapter.trading_days_lag", lambda self, s, e: cal.trading_days_lag(s, e))
    return cal


@pytest.fixture
def path(tmp_path, monkeypatch, weekend_calendar):
    monkeypatch.setattr("src.portfolio_ledger._ports.ShanghaiClock.today", lambda self: date(2025, 1, 10))
    ledger_path = tmp_path / "data" / "etf_account.json"
    adapters = build_production_adapters(
        ledger_path,
        clock=FixedClock(date(2025, 1, 10)),
        close_prices=_CloseFeed(),
        calendar=weekend_calendar,
    )
    ledger = PortfolioLedger.initialize(
        ledger_path,
        asof="2025-01-02",
        cash=5000,
        positions=[dict(code="588000", count=1000, price=2, strategy="core")],
        cash_allocations={"core": 5000},
        budgets={"core": 1},
        targets={"588000": 0.5},
        adapters=adapters,
    )
    ledger.reconcile({"close"}, asof="2025-01-06")
    return ledger_path


def _record(path, side, **fields):
    ledger = PortfolioLedger(path)
    p = {"date": "2025-01-06", "side": side, "strategy": "core", **fields}
    return ledger.apply(RecordEvent(p, request_id=str(uuid4()), revision=ledger.snapshot().revision))


def test_project_sell_date_handles_weekends_holidays_and_qdii():
    cal = WeekdayCalendar()
    # Monday 2026-12-07 -> confirm Tue 12-08 -> 7d earliest submit Mon 12-14 (confirm Tue 12-15)
    mon = project_sell_date("2026-12-07", 7, today=date(2026, 12, 10), calendar=cal)
    assert (mon["confirm_date"], mon["sell_date"], mon["redeem_confirm_date"], mon["holding_days_on_sell"]) == (
        "2026-12-08", "2026-12-14", "2026-12-15", 7
    )
    assert mon["ready_now"] is False and mon["days_until_sell"] == 4

    # Thursday 2026-12-10 -> confirm Fri 12-11 -> 7d earliest submit Thu 12-17 (confirm Fri 12-18)
    thu = project_sell_date("2026-12-10", 7, calendar=cal)
    assert (thu["confirm_date"], thu["sell_date"], thu["redeem_confirm_date"]) == (
        "2026-12-11", "2026-12-17", "2026-12-18"
    )

    # Friday 2026-12-11 -> confirm Mon 12-14 -> 7d earliest submit Fri 12-18 (confirm Mon 12-21; Thu 12-17 would only be 4d!)
    fri = project_sell_date("2026-12-11", 7, calendar=cal)
    assert (fri["confirm_date"], fri["sell_date"], fri["redeem_confirm_date"], fri["holding_days_on_sell"]) == (
        "2026-12-14", "2026-12-18", "2026-12-21", 7
    )

    # Pre-National Day holiday (Oct 1 - Oct 7 closed)
    holidays = {date(2026, 10, d) for d in range(1, 8)}
    hol_cal = _HolidayCalendar(holidays)
    pre_hol = project_sell_date("2026-09-30", 7, calendar=hol_cal)
    assert (pre_hol["confirm_date"], pre_hol["sell_date"], pre_hol["redeem_confirm_date"]) == (
        "2026-10-08", "2026-10-14", "2026-10-15"
    )


def test_project_sell_date_extends_beyond_calendar_horizon():
    class _HorizonCalendar(WeekdayCalendar):
        def trading_dates(self, start: date, end: date) -> list[date]:
            return [d for d in super().trading_dates(start, end) if d <= date(2026, 12, 31)]

    cal = _HorizonCalendar()
    proj = project_sell_date("2026-07-03", 180, confirm_lag=1, calendar=cal, today=date(2026, 12, 10))
    assert proj["confirm_date"] == "2026-07-06"
    assert proj["sell_date"] == "2027-01-01"
    assert proj["redeem_confirm_date"] == "2027-01-04"
    assert proj["holding_days_on_sell"] == 182
    assert proj["calendar_fallback"] is True

    proj_t2 = project_sell_date("2026-07-03", 180, confirm_lag=2, calendar=cal)
    assert proj_t2["confirm_date"] == "2026-07-07"
    assert proj_t2["sell_date"] == "2026-12-31"
    assert proj_t2["redeem_confirm_date"] == "2027-01-04"
    assert proj_t2["holding_days_on_sell"] == 181
    assert proj_t2["calendar_fallback"] is True

    # QDII T+2 confirmation
    qdii = project_sell_date("2026-12-07", 7, confirm_lag=2, calendar=cal)
    assert (qdii["confirm_date"], qdii["sell_date"], qdii["redeem_confirm_date"]) == (
        "2026-12-09", "2026-12-14", "2026-12-16"
    )


def test_edit_fund_confirm_and_legacy_fund_buy_and_dca_nav_date(path, monkeypatch):
    # 1. Legacy fund_buy without nav can add/edit nav_date earlier than initial date
    legacy = _record(path, "fund_buy", code="019736", qty=50.0, amount=100.0)
    ledger = PortfolioLedger(path)
    edited_legacy = ledger.apply(
        EditEvent(
            legacy["id"],
            {
                "side": "fund_buy",
                "date": "2025-01-06",
                "code": "019736",
                "qty": 50.0,
                "amount": 100.0,
                "strategy": "core",
                "nav_date": "2024-12-20",
            },
            request_id=str(uuid4()),
            revision=ledger.snapshot().revision,
        )
    )
    assert edited_legacy["nav_date"] == "2024-12-20"
    assert "nav" not in edited_legacy

    # 2. Confirmed subscription (fund_pending -> fund_confirm) allows editing nav_date + nav + qty
    pending = _record(
        path,
        "fund_pending",
        code="000051",
        amount=100.0,
        nav_date="2025-01-06",
        subscription_fee={"kind": "none", "value": 0},
    )
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda code, day: (day, 2.0) if day == "2025-01-06" else None)
    assert ledger.reconcile({"funds"}, asof="2025-01-07").funds["confirmed"] == [pending["id"]]
    confirm = ledger.snapshot().events[-1]
    assert confirm["qty"] == 50.0

    # Edit nav_date to 2025-01-07 and recalculate qty at nav=2.5 (40.0 shares), omitting subscription_fee like UI does
    updated_confirm = ledger.apply(
        EditEvent(
            confirm["id"],
            {
                "side": "fund_confirm",
                "date": confirm["date"],
                "code": "000051",
                "amount": 100.0,
                "strategy": "core",
                "nav_date": "2025-01-07",
                "nav": 2.5,
                "qty": 40.0,
            },
            request_id=str(uuid4()),
            revision=ledger.snapshot().revision,
        )
    )
    assert updated_confirm["nav_date"] == "2025-01-07"
    assert updated_confirm["qty"] == 40.0
    events = read_ledger_raw(path)["events"]
    paired_pending = next(e for e in events if e["id"] == pending["id"])
    assert paired_pending["nav_date"] == "2025-01-07"
    assert ledger.snapshot().fund_positions["000051"]["qty"] == 40.0

    # Changing code or setting nav_date > confirm.date is still rejected
    with pytest.raises(ValueError, match="仅可更正份额、净值与买入日"):
        ledger.apply(
            EditEvent(
                confirm["id"],
                {**updated_confirm, "amount": 200.0},
                request_id=str(uuid4()),
                revision=ledger.snapshot().revision,
            )
        )
    with pytest.raises(ValueError, match="净值日期不得晚于记账日"):
        ledger.apply(
            EditEvent(
                confirm["id"],
                {**updated_confirm, "nav_date": "2025-01-08"},
                request_id=str(uuid4()),
                revision=ledger.snapshot().revision,
            )
        )

    # 3. Unconfirmed DCA fund_pending allows correcting nav_date without re-triggering due installment
    plan = ledger.apply(
        SaveDcaPlan({"code": "000051", "strategy": "core", "amount": 50.0, "frequency": "daily", "enabled": True, "note": ""})
    )
    run_now = datetime(2025, 1, 10, 19, 0, tzinfo=SH)
    dca_res = ledger.reconcile({"dca"}, asof="2025-01-10", now=run_now)
    assert len(dca_res.dca_recorded) == 1
    dca_event = dca_res.dca_recorded[0]
    edited_dca = ledger.apply(
        EditEvent(
            dca_event["id"],
            {
                "side": "fund_pending",
                "date": dca_event["date"],
                "code": "000051",
                "strategy": "core",
                "amount": 50.0,
                "nav_date": "2025-01-09",
                "subscription_fee": {"kind": "none", "value": 0},
            },
            request_id=str(uuid4()),
            revision=ledger.snapshot().revision,
        )
    )
    assert edited_dca["nav_date"] == "2025-01-09"
    # Running DCA reconcile again on 2025-01-10 does not double-record
    assert ledger.reconcile({"dca"}, asof="2025-01-10", now=run_now).dca_recorded == ()


def test_t2_waits_for_calendar_and_exact_nav_then_counts_from_expected_day(path, monkeypatch):
    calendar = _HolidayCalendar({date(2025, 1, 6)})
    ledger = PortfolioLedger(path, adapters=build_production_adapters(path, calendar=calendar, clock=FixedClock(date(2025, 1, 10))))
    cfg_path = portfolio_config.path_for(path)
    cfg = portfolio_config.load(cfg_path)
    portfolio_config.save_config(cfg_path, {**cfg, "fund_confirm_lags": {"096001": 2}}, portfolio_config.revision(cfg))
    draft = dict(side="fund_pending", date="2025-01-03", code="096001", amount=100,
                 subscription_fee={"kind": "none", "value": 0})
    preview = ledger.preview(EventPreviewQuery(payload=draft))["fund"]
    assert (preview["nav_date"], preview["confirm_lag"], preview["estimated_confirm_date"]) == ("2025-01-03", 2, "2025-01-08")
    order = ledger.apply(RecordEvent(draft, request_id=str(uuid4()), revision=ledger.snapshot().revision))
    assert ledger.valuation().to_dict()["fund_pending"][order["id"]]["estimated_confirm_date"] == "2025-01-08"
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda code, day: (day, 2.0))
    assert not ledger.reconcile({"funds"}, asof="2025-01-07").funds.get("confirmed")
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda *_: ("2025-01-02", 1.0))
    assert not ledger.reconcile({"funds"}, asof="2025-01-08").funds.get("confirmed")
    assert ledger.snapshot().raw["cash"] == 4900
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda code, day: (day, 2.0))
    assert ledger.reconcile({"funds"}, asof="2025-01-09").funds["confirmed"] == [order["id"]]
    event = ledger.snapshot().events[-1]
    assert (event["date"], event["nav_date"], event["qty"]) == ("2025-01-09", "2025-01-03", 50)
    lot = ledger.valuation(include_dca=True).to_dict()["fund_lots"]["lots"][0]
    assert (lot["confirm_lag"], lot["confirm_date"], lot["held_days"]) == (2, "2025-01-08", 2)
    reminder = ledger.apply(SaveSellReminder({"code": "096001", "buy_date": "2025-01-03", "planned_scope": "all"}))
    assert reminder["confirm_lag"] == 2 and reminder["confirm_date"] == lot["confirm_date"]
    assert reminder["remind_date"] == lot["min_7d_sell_date"] == "2025-01-13"


def test_confirmation_rechecks_settings_if_lag_changes_during_nav_fetch(path, monkeypatch):
    ledger = PortfolioLedger(path)
    order = _record(path, "fund_pending", code="096001", amount=100, subscription_fee={"kind": "none", "value": 0})

    def fetch(code, day):
        cfg_path = portfolio_config.path_for(path)
        cfg = portfolio_config.load(cfg_path)
        portfolio_config.save_config(cfg_path, {**cfg, "fund_confirm_lags": {code: 2}}, portfolio_config.revision(cfg))
        return day, 2.0

    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", fetch)
    assert not ledger.reconcile({"funds"}, asof="2025-01-07").funds.get("confirmed")
    assert order["id"] in ledger.snapshot().raw["fund_pending"]
    assert ledger.reconcile({"funds"}, asof="2025-01-08", now=datetime(2025, 1, 8, 18, tzinfo=SH)).funds["confirmed"] == [order["id"]]


def test_changing_lag_reprojects_existing_lots_without_rewriting_ledger(path):
    _record(path, "fund_buy", code="096001", qty=50, amount=100, date="2025-01-03")
    ledger = PortfolioLedger(path)
    before = path.read_bytes()
    assert ledger.valuation(include_dca=True).to_dict()["fund_lots"]["lots"][0]["confirm_date"] == "2025-01-06"
    cfg_path = portfolio_config.path_for(path)
    cfg = portfolio_config.load(cfg_path)
    portfolio_config.save_config(cfg_path, {**cfg, "fund_confirm_lags": {"096001": 2}}, portfolio_config.revision(cfg))
    assert ledger.valuation(include_dca=True).to_dict()["fund_lots"]["lots"][0]["confirm_date"] == "2025-01-07"
    assert path.read_bytes() == before


def test_backdated_subscription_uses_calendar_and_moves_cash_with_order(path, monkeypatch):
    ledger = PortfolioLedger(path)
    _record(path, "dividend", amount=10, date="2025-01-07")
    draft = dict(side="fund_pending", strategy="core", date="2025-01-04", code="000051",
                 amount=100, subscription_fee={"kind": "none", "value": 0})
    preview = ledger.preview(EventPreviewQuery(payload=draft))
    assert preview["fund"]["nav_date"] == "2025-01-06"
    assert preview["owner_cash_after"] == 4900
    add = RecordEvent(draft, request_id=str(uuid4()), revision=ledger.snapshot().revision)
    order = ledger.apply(add)
    assert ledger.apply(add) == order
    assert ledger.snapshot("2025-01-04").raw["cash"] == 4900
    edit = EditEvent(order["id"], {**draft, "date": "2025-01-08"},
                     request_id=str(uuid4()), revision=ledger.snapshot().revision)
    moved = ledger.apply(edit)
    assert moved == ledger.apply(edit) == ledger.snapshot().events[-1]
    assert moved["id"] == order["id"]
    assert moved["date"] == moved["nav_date"] == "2025-01-08"
    assert ledger.snapshot("2025-01-07").raw["cash"] == 5010
    assert ledger.snapshot().raw["cash"] == 4910
    assert ledger.needs_history_rebuild()
    monkeypatch.setattr(BenchmarkAdapter, "daily_returns", lambda *args: {})
    ledger.rebuild_history(date(2025, 1, 8), fetch=lambda codes, day: {"588000": 2})
    closes = {row["date"]: row for row in ledger.snapshot().records}
    assert closes["2025-01-06"]["cash"] == 5000
    assert closes["2025-01-08"]["cash"] == 4910
    assert closes["2025-01-08"]["nav"] == pytest.approx(closes["2025-01-07"]["nav"])
    assert not ledger.needs_history_rebuild()


def test_subscription_waits_for_next_session_or_explicit_nav_date(path, monkeypatch):
    calendar = _HolidayCalendar({date(2025, 1, 10)})
    ledger = PortfolioLedger(path, adapters=build_production_adapters(path, calendar=calendar))
    draft = dict(side="fund_pending", date="2025-01-10", code="000051", amount=100,
                 subscription_fee={"kind": "none", "value": 0})
    for override, expected in [({}, "2025-01-13"), ({"nav_date": "2025-01-14"}, "2025-01-14")]:
        entry = ledger.apply(RecordEvent({**draft, **override}, request_id=str(uuid4()), revision=ledger.snapshot().revision))
        assert entry["nav_date"] == expected
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda *_: pytest.fail("提前查净值"))
    ledger.reconcile({"funds"}, asof="2025-01-10", now=datetime(2025, 1, 10, tzinfo=SH))
    assert ledger.snapshot().raw["pending_fund_value"] == 200


def test_confirmed_subscription_moves_debit_across_entries_and_checks_later_cash(path, monkeypatch):
    ledger = PortfolioLedger(path)
    _record(path, "withdraw", amount=4950, date="2025-01-06")
    _record(path, "deposit", amount=200, date="2025-01-07")
    order = _record(path, "fund_pending", date="2025-01-08", code="000051", amount=100,
                    subscription_fee={"kind": "none", "value": 0})
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda code, day: (day, 2.0))
    ledger.reconcile({"funds"}, asof="2025-01-09", now=datetime(2025, 1, 10, tzinfo=SH))
    confirm = ledger.snapshot().events[-1]
    revision = ledger.snapshot().revision
    context = ledger.preview(EditContextQuery(event_id=confirm["id"], revision=revision))
    assert context["event"]["subscription_date"] == "2025-01-08"
    assert context["min_date"] == "2025-01-02"
    draft = dict(side="fund_confirm", date=confirm["date"], code="000051", amount=100, nav=2, qty=50)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="2025-01-06.*50.00"):
        ledger.apply(EditEvent(confirm["id"], {**draft, "subscription_date": "2025-01-03"},
                               request_id=str(uuid4()), revision=revision))
    assert path.read_bytes() == before
    updated = ledger.apply(EditEvent(confirm["id"], {**draft, "subscription_date": "2025-01-07"},
                                     request_id=str(uuid4()), revision=revision))
    assert updated["date"] == "2025-01-09"
    assert updated["nav_date"] == "2025-01-07"
    early = ledger.snapshot("2025-01-07")
    assert early.raw["cash"] == 150
    assert early.raw["fund_pending"][order["id"]]["nav_date"] == "2025-01-07"
    assert not early.fund_positions
    assert ledger.snapshot().fund_positions["000051"]["qty"] == 50


def test_direct_subscription_date_moves_cash_and_shares_independently_of_valuation_day(path):
    ledger = PortfolioLedger(path)
    old = _record(path, "fund_buy", code="110020", amount=100, qty=50, nav=2, nav_date="2025-01-03")
    before = ledger.snapshot()
    assert ledger.valuation(include_dca=True).to_dict()["fund_lots"]["lots"][0]["buy_date"] == "2025-01-06"
    assert ledger.snapshot("2025-01-03").raw["cash"] == 5000
    edited = ledger.apply(EditEvent(old["id"], {**old["request"], "date": "2025-01-03"},
                                    request_id=str(uuid4()), revision=before.revision))
    assert "original_buy_date" not in edited
    assert ledger.snapshot("2025-01-03").raw["cash"] == 4900
    assert ledger.snapshot("2025-01-03").fund_positions["110020"]["qty"] == 50
    assert ledger.snapshot().raw["cash"] == before.raw["cash"]
    assert ledger.snapshot().fund_positions == before.fund_positions
    assert ledger.valuation(include_dca=True).to_dict()["fund_lots"]["lots"][0]["buy_date"] == "2025-01-03"


def test_direct_subscription_rejects_two_purchase_dates_on_create_and_edit(path):
    ledger = PortfolioLedger(path)
    fields = dict(code="110020", amount=100, qty=50)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="请直接填写申购日期"):
        _record(path, "fund_buy", **fields, original_buy_date="2025-01-03")
    assert path.read_bytes() == before
    old = _record(path, "fund_buy", **fields)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="请直接填写申购日期"):
        ledger.apply(EditEvent(old["id"], {**old["request"], "original_buy_date": "2025-01-03"},
                               request_id=str(uuid4()), revision=ledger.snapshot().revision))
    assert path.read_bytes() == before


def test_legacy_purchase_date_survives_unrelated_history_correction(path):
    ledger = PortfolioLedger(path)
    buy = _record(path, "fund_buy", code="110020", amount=100, qty=50)
    state = read_ledger_raw(path)
    legacy = next(row for row in state["events"] if row["id"] == buy["id"])
    legacy["original_buy_date"] = "2025-01-03"
    path.write_text(json.dumps(state), encoding="utf-8")
    _record(path, "fund_buy", code="000051", amount=50, qty=10, date="2025-01-02")
    lots = ledger.valuation(include_dca=True).to_dict()["fund_lots"]["lots"]
    assert next(row["buy_date"] for row in lots if row["code"] == "110020") == "2025-01-03"
    assert ledger.snapshot("2025-01-03").raw["cash"] == 4950
    assert ledger.snapshot("2025-01-06").raw["cash"] == 4850


def test_fifo_lots_preserve_buy_dates_across_redeem_assign_and_pending_redemption(path):
    _record(path, "fund_buy", date="2025-01-06", code="000051", qty=100, amount=100, nav=1, nav_date="2025-01-03")
    _record(path, "fund_buy", date="2025-01-08", code="000051", qty=100, amount=100, nav=1, nav_date="2025-01-08")
    # FIFO redeem 120 -> consumes all 100 from 01-06 and 20 from 01-08 (leaves 80 from 01-08)
    _record(path, "fund_redeem", date="2025-01-09", code="000051", qty=120, amount=120)
    # Assign 30 to holding_area -> preserves 01-08 buy_date!
    _record(path, "assign", date="2025-01-09", kind="fund", code="000051", qty=30, from_strategy="core", strategy="holding_area")
    # Pending redemption of 10 in holding_area reduces available_qty to 20
    _record(path, "fund_redeem_pending", date="2025-01-10", code="000051", qty=10, strategy="holding_area", auto_confirm=True)

    val = PortfolioLedger(path).valuation(include_dca=True).to_dict()
    lots = {(row["strategy"], row["buy_date"]): row for row in val["fund_lots"]["lots"]}
    assert lots[("core", "2025-01-08")]["qty"] == 50.0
    assert lots[("core", "2025-01-08")]["available_qty"] == 50.0
    assert lots[("holding_area", "2025-01-08")]["qty"] == 30.0
    assert lots[("holding_area", "2025-01-08")]["available_qty"] == 20.0


def test_sell_reminder_crud_auto_executes_on_redeem_and_expires_when_sold_out(path):
    lot_buy = _record(path, "fund_buy", date="2025-01-06", code="000051", qty=100, amount=100, nav=1, nav_date="2025-01-06")
    ledger = PortfolioLedger(path)
    rem = ledger.apply(
        SaveSellReminder(
            {
                "code": "000051",
                "strategy": "core",
                "lot_id": lot_buy["id"],
                "buy_date": "2025-01-06",
                "target_days": 7,
                "planned_scope": "lot",
                "planned_qty": 60,
                "target_fee_rate": 0,
                "note": "满7天免手续费",
            }
        )
    )
    assert rem["confirm_date"] == "2025-01-07"
    assert rem["remind_date"] == "2025-01-13"

    # Update remind_date manually
    updated = ledger.apply(SaveSellReminder({**rem, "remind_date": "2025-01-14"}))
    assert updated["remind_date"] == "2025-01-14"
    assert len(ledger.valuation(include_dca=True).to_dict()["sell_reminders"]) == 1

    # Recording a redemption with reminder_id marks the reminder executed atomically
    redeem = ledger.apply(
        RecordEvent(
            {
                "date": "2025-01-10",
                "side": "fund_redeem_pending",
                "strategy": "core",
                "code": "000051",
                "qty": 60,
                "auto_confirm": True,
                "redemption_rate": 0,
            },
            request_id=str(uuid4()),
            revision=ledger.snapshot().revision,
            reminder_id=rem["id"],
        )
    )
    stored = read_reminders_raw(reminders_path_for(path))["reminders"][0]
    assert stored["status"] == "executed" and stored["completed_event_id"] == redeem["id"]
    assert ledger.valuation(include_dca=True).to_dict()["sell_reminders"] == []

    # Create another reminder on remaining 40 shares, then sell them out -> reconcile expires it
    rem2 = ledger.apply(
        SaveSellReminder({"code": "000051", "strategy": "core", "buy_date": "2025-01-06", "target_days": 7, "planned_scope": "all"})
    )
    _record(path, "fund_redeem", date="2025-01-10", code="000051", qty=40, amount=40)
    ledger.reconcile({"reminders"}, asof="2025-01-10")
    rows = {r["id"]: r for r in read_reminders_raw(reminders_path_for(path))["reminders"]}
    assert rows[rem2["id"]]["status"] == "expired"

    # Delete test
    rem3_id = rem2["id"]
    ledger.apply(DeleteSellReminder(rem3_id))
    assert all(r["id"] != rem3_id for r in read_reminders_raw(reminders_path_for(path))["reminders"])


def test_1830_rebalance_suppression_and_due_wakeup_linkage(tmp_path, monkeypatch, weekend_calendar):
    path = tmp_path / "etf_account.json"
    PortfolioLedger.initialize(
        path,
        asof="2026-12-01",
        cash=1000,
        positions=[{"code": "510300", "count": 100, "price": 10, "strategy": "core"}],
        budgets={"core": 1},
        cash_allocations={"core": 1000},
    )
    config_path = portfolio_config.path_for(path)
    config = portfolio_config.load(config_path)
    expected = portfolio_config.revision(config)
    code = "006282"
    config["core"] = [
        {"code": "510300", "weight": 0.5, "asset_type": "equity", "tracked_index": None, "valuation_kind": "none", "dividend_style": False, "volatility_rank": 0},
        {"code": f"FUND:{code}", "fund_codes": [code], "weight": 0.1, "asset_type": "equity", "tracked_index": None, "valuation_kind": "none", "dividend_style": False, "volatility_rank": 0},
    ]
    portfolio_config.save_config(config_path, config, expected)

    monkeypatch.setattr(entry, "DEFAULT_PATH", path)
    monkeypatch.setattr("src.portfolio_ledger._store.DEFAULT_PATH", path)
    monkeypatch.setattr("src.portfolio_ledger._ledger.DEFAULT_PATH", path)
    monkeypatch.setattr(entry, "get_trading_dates", weekend_calendar.trading_dates)
    monkeypatch.setattr(ClosingPrices, "close_prices", lambda _, codes, day: {c: 10.0 for c in codes})
    monkeypatch.setattr(
        "src.portfolio_ledger._ports.BenchmarkAdapter.daily_returns",
        lambda self, codes, sessions: {c: {day: 0.01 for day in sessions[1:]} for c in codes},
    )
    monkeypatch.setattr("src.portfolio_ledger._ledger.PortfolioLedger._reconcile_funds", lambda *a, **kw: {"updated": [], "unchanged": [], "failed": []})
    monkeypatch.setattr("src.portfolio_ledger._ledger.PortfolioLedger._reconcile_close_prices", lambda *a, **kw: [])
    monkeypatch.setattr(fund_names, "names_for", lambda codes: {c: "测试基金" for c in codes})
    monkeypatch.chdir(tmp_path)

    sent = []
    monkeypatch.setattr(allocation_report, "notify", lambda report: sent.append(report) or True)

    # Buy fund 006282 on 2026-12-10 (Thu): overweights 006282 (weight=0.1, value=2000 vs target ~350 -> sell!),
    # while 510300 (value=1000 vs target ~1750 -> buy!) or if we make 510300 balanced first:
    # Actually let's check: cash=1000, 510300=1000, fund=2000 -> total=4000, 510300 target=2000 (buy 1000), fund target=400 (sell 1600).
    # First test pure suppression when 510300 is balanced (2000) and ONLY fund triggers sell!
    ledger = PortfolioLedger(path, adapters=build_production_adapters(path, clock=FixedClock(date(2026, 12, 10))))
    ledger.apply(RecordEvent({"date": "2026-12-10", "side": "buy", "code": "510300", "qty": 100, "price": 10, "fee": 0, "strategy": "core"}, request_id=str(uuid4()), revision=ledger.snapshot().revision))
    # Now cash=0, 510300=2000 (weight 0.5 of 4000 -> 0 deviation!), buy 006282 using deposit+buy:
    ledger.apply(RecordEvent({"date": "2026-12-10", "side": "deposit", "amount": 2000, "strategy": "core"}, request_id=str(uuid4()), revision=ledger.snapshot().revision))
    ledger.apply(RecordEvent({"date": "2026-12-10", "side": "fund_buy", "code": code, "qty": 2000, "amount": 2000, "nav": 1, "nav_date": "2026-12-10", "strategy": "core"}, request_id=str(uuid4()), revision=ledger.snapshot().revision))
    # Schedule 7d sell reminder -> buy 2026-12-10 -> confirm 12-11 -> remind_date 2026-12-17
    rem = ledger.apply(SaveSellReminder({"code": code, "strategy": "core", "buy_date": "2026-12-10", "target_days": 7, "planned_scope": "all"}))
    assert rem["remind_date"] == "2026-12-17"

    # Run 18:30 on 2026-12-10 (next_trade_day = 2026-12-11 < 2026-12-17): only deferred sell -> NO push notification!
    _, errors = entry.run(now=datetime(2026, 12, 10, 18, 30, tzinfo=SH))
    assert errors == 0
    assert sent == []
    assert "已预约延后" in (tmp_path / "reports/allocation_rebalance_20261210.md").read_text(encoding="utf-8")

    # Run 18:30 on 2026-12-16 (next_trade_day = 2026-12-17 == remind_date!): wakes up and sends ONE consolidated notification!
    monkeypatch.setattr("src.portfolio_ledger._ports.ShanghaiClock.today", lambda self: date(2026, 12, 16))
    _, errors = entry.run(now=datetime(2026, 12, 16, 18, 30, tzinfo=SH))
    assert errors == 0
    assert len(sent) == 1
    assert "基金预约卖出提醒" in sent[0]
    assert "明日（2026-12-17）15:00 前可操作" in sent[0]
    assert "当前仍触发再平衡卖出" in sent[0]
    assert "仍待处理" not in sent[0]  # wasn't marked pending while deferred!

    # Re-running at 18:35 on 2026-12-16 does not send duplicate reminder
    _, errors = entry.run(now=datetime(2026, 12, 16, 18, 35, tzinfo=SH))
    assert errors == 0 and len(sent) == 1


def test_dashboard_api_sell_reminders_and_buy_date_edit(tmp_path, monkeypatch, weekend_calendar):
    import base64
    from http.server import ThreadingHTTPServer
    import threading

    monkeypatch.setattr("src.portfolio_ledger._ports.ShanghaiClock.today", lambda self: date(2025, 1, 10))
    data = tmp_path / "data"
    path = data / "etf_account.json"
    ledger = PortfolioLedger.initialize(
        path,
        asof="2025-01-02",
        cash=1000,
        positions=[dict(code="588000", count=1000, price=2, strategy="core")],
        cash_allocations={"core": 1000},
        adapters=build_production_adapters(path, clock=FixedClock(date(2025, 1, 10)), calendar=weekend_calendar),
    )
    pending = ledger.apply(
        RecordEvent(
            {"date": "2025-01-06", "side": "fund_pending", "code": "000051", "amount": 100, "nav_date": "2025-01-06", "subscription_fee": {"kind": "none", "value": 0}},
            request_id=str(uuid4()),
            revision=ledger.snapshot().revision,
        )
    )
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda code, day: (day, 2.0))
    ledger.reconcile({"funds"}, asof="2025-01-07")
    confirm = ledger.snapshot().events[-1]

    monkeypatch.setattr(dashboard, "ROOT", tmp_path)
    monkeypatch.setattr(dashboard, "AUTH_DELAY", 0)
    monkeypatch.setenv("TRADE_DASHBOARD_PASSWORD", "secret")
    monkeypatch.delenv("TRADE_DASHBOARD_TAILSCALE_LOGIN", raising=False)
    monkeypatch.setattr(fund_names, "names_for", lambda codes: {c: f"基金{c}" for c in codes})
    server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    headers = {
        "Content-Type": "application/json",
        "X-Trade-Request": "dashboard",
        "Authorization": "Basic " + base64.b64encode(b"trader:secret").decode(),
    }

    def post(route, body):
        req = urllib.request.Request(base + route, data=json.dumps(body).encode(), headers=headers)
        with urllib.request.urlopen(req) as resp:
            return json.load(resp)

    try:
        proj = post("/api/etf/fund/sell-date-preview", {"buy_date": "2025-01-06", "target_days": 7, "confirm_lag": 1})
        assert proj["confirm_date"] == "2025-01-07"
        assert proj["sell_date"] == "2025-01-13"

        with pytest.raises(urllib.error.HTTPError) as bad:
            post("/api/etf/fund/sell-date-preview", {"buy_date": "2025-01-06", "target_days": "seven"})
        assert bad.value.code == 400

        # Edit confirmed buy date via API
        rev = PortfolioLedger(path).snapshot().revision
        assert post(
            "/api/etf/event/edit",
            {
                "event_id": confirm["id"],
                "revision": rev,
                "request_id": str(uuid4()),
                "side": "fund_confirm",
                "date": confirm["date"],
                "code": "000051",
                "amount": 100,
                "strategy": "core",
                "nav_date": "2025-01-07",
                "nav": 2.0,
                "qty": 50.0,
            },
        ) == {"ok": True}

        # Save reminder via API, inspect overview, then redeem using reminder_id
        assert post(
            "/api/etf/sell-reminders/save",
            {
                "code": "000051",
                "strategy": "core",
                "lot_id": pending["id"],
                "buy_date": "2025-01-07",
                "target_days": 7,
                "planned_scope": "lot",
                "planned_qty": 50.0,
            },
        ) == {"ok": True}
        with urllib.request.urlopen(urllib.request.Request(base + "/api/overview", headers={"Authorization": headers["Authorization"]})) as resp:
            account = json.load(resp)["accounts"][0]
        assert len(account["sell_reminders"]) == 1
        assert account["fund_lots"]["lots"][0]["buy_date"] == "2025-01-07"
        rem_id = account["sell_reminders"][0]["id"]

        assert post(
            "/api/etf/event",
            {
                "request_id": str(uuid4()),
                "revision": account["revision"],
                "side": "fund_redeem_pending",
                "strategy": "core",
                "code": "000051",
                "date": "2025-01-10",
                "qty": 50.0,
                "auto_confirm": True,
                "reminder_id": rem_id,
            },
        ) == {"ok": True}
        with urllib.request.urlopen(urllib.request.Request(base + "/api/overview", headers={"Authorization": headers["Authorization"]})) as resp:
            after = json.load(resp)["accounts"][0]
        assert after["sell_reminders"] == []
    finally:
        server.shutdown()
        server.server_close()


def test_edit_pre_custody_fund_events_after_custody_enabled_keeps_unlocated_cash(path, monkeypatch):
    from copy import deepcopy

    # Record a fund_buy and a fund_pending->fund_confirm BEFORE trading_accounts is configured
    pre_buy = _record(path, "fund_buy", date="2025-01-06", code="019736", qty=100, amount=1000, nav=10, nav_date="2025-01-06")
    pre_pending = _record(
        path,
        "fund_pending",
        date="2025-01-06",
        code="000051",
        amount=500,
        nav_date="2025-01-06",
        subscription_fee={"kind": "none", "value": 0},
    )
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda code, day: (day, 1.0))
    ledger = PortfolioLedger(path)
    ledger.reconcile({"funds"}, asof="2025-01-07")
    pre_confirm = ledger.snapshot().events[-1]
    assert "trading_account" not in pre_buy and "trading_account" not in pre_confirm

    # Now enable trading_accounts in config (defaults fund -> platform1, which has 0 cash at 2025-01-06!)
    cfg_path = portfolio_config.path_for(path)
    cfg = portfolio_config.load(cfg_path)
    cfg["trading_accounts"] = deepcopy(CUSTODY_TEMPLATE)
    portfolio_config.save_config(cfg_path, cfg, portfolio_config.current_revision(cfg_path))

    rev = ledger.snapshot().revision
    preview_buy = ledger.preview(
        EventPreviewQuery(
            payload={
                "side": "fund_buy",
                "strategy": "core",
                "code": "019736",
                "date": "2025-01-06",
                "qty": 100,
                "amount": 1000,
                "nav": 10,
                "nav_date": "2025-01-05",
            },
            event_id=pre_buy["id"],
            revision=rev,
        )
    )
    assert preview_buy["custody"]["selected"] == "unlocated"
    assert preview_buy["validation_error"] == ""

    preview_confirm = ledger.preview(
        EventPreviewQuery(
            payload={
                "side": "fund_confirm",
                "strategy": "core",
                "code": "000051",
                "date": pre_confirm["date"],
                "qty": 500,
                "amount": 500,
                "nav": 1.0,
                "nav_date": "2025-01-05",
            },
            event_id=pre_confirm["id"],
            revision=rev,
        )
    )
    assert preview_confirm["custody"]["selected"] == "unlocated"
    assert preview_confirm["validation_error"] == ""

    # Editing pre_buy with trading_account='unlocated' succeeds cleanly
    edited = ledger.apply(
        EditEvent(
            pre_buy["id"],
            {
                "side": "fund_buy",
                "strategy": "core",
                "code": "019736",
                "date": "2025-01-06",
                "qty": 100,
                "amount": 1000,
                "nav": 10,
                "nav_date": "2025-01-05",
                "trading_account": "unlocated",
            },
            request_id=str(uuid4()),
            revision=rev,
        )
    )
    assert edited["nav_date"] == "2025-01-05"
