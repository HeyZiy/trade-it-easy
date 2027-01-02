# -*- coding: utf-8 -*-
"""场外基金定投计划和记账。"""

from datetime import date, timedelta
import logging
from uuid import uuid4

import pytest

from src import portfolio_config
from src.portfolio_ledger import (
    DeleteDcaPlan,
    DeleteSubscription,
    EditContextQuery,
    FixedClock,
    PortfolioLedger,
    RecordDcaInstallment,
    RecordEvent,
    SaveDcaPlan,
    WeekdayCalendar,
    build_production_adapters,
)
from src.portfolio_ledger._dca import due_dates
from src.portfolio_ledger._store import plans_path_for, read_plans_raw


class _CloseFeed:
    def close_prices(self, codes, asof):
        return {"588000": 2}


@pytest.fixture(autouse=True)
def account_day(monkeypatch):
    monkeypatch.setattr("src.portfolio_ledger._ports.ShanghaiClock.today", lambda self: date(2025, 1, 7))


@pytest.fixture
def account(tmp_path):
    path = tmp_path / "data" / "etf_account.json"
    adapters = build_production_adapters(path, clock=FixedClock(date(2025, 1, 7)), close_prices=_CloseFeed())
    ledger = PortfolioLedger.initialize(
        path,
        asof="2025-01-04",
        cash=1000,
        positions=[dict(code="588000", name="ETF", count=1000, price=2, strategy="core")],
        targets={"588000": 0.4},
        budgets={"core": 1},
        cash_allocations={"core": 1000},
        adapters=adapters,
    )
    ledger.reconcile({"close"}, asof="2025-01-06")
    return path


@pytest.fixture
def weekend_calendar(monkeypatch):
    """以固定周末判定模拟交易日历（周末休市，其余全开市）；滞后计数同口径。"""
    cal = WeekdayCalendar()
    monkeypatch.setattr("src.portfolio_ledger._ports.TradingCalendarAdapter.trading_dates", lambda self, s, e: cal.trading_dates(s, e))
    monkeypatch.setattr("src.portfolio_ledger._ports.TradingCalendarAdapter.trading_days_lag", lambda self, s, e: cal.trading_days_lag(s, e))
    return cal


def _ledger(path, *, today=None):
    if today is None:
        return PortfolioLedger(path)
    return PortfolioLedger(path, adapters=build_production_adapters(path, clock=FixedClock(today)))


def save(account, *, today=None, **fields):
    return _ledger(account, today=today).apply(
        SaveDcaPlan(dict(code="000051", amount=100.0, frequency="monthly", anchor=5, enabled=True, note="") | fields)
    )


def save_backdated(account, created_on="2024-12-01", **fields):
    return save(account, today=date.fromisoformat(created_on), **({"anchor": 7} | fields))


def fee_event(path, side="fund_buy", **fields):
    ledger = PortfolioLedger(path)
    payload = dict(
        date="2025-01-06",
        side=side,
        strategy="core",
        code="000051",
        qty=1,
        amount=10,
        nav=1,
        nav_date="2025-01-06",
        subscription_fee={"kind": "none", "value": 0},
    ) | fields
    return ledger.apply(RecordEvent(payload, request_id=str(uuid4()), revision=ledger.snapshot().revision))


def void_event(path, pending_id, **fields):
    ledger = PortfolioLedger(path)
    payload = dict(date="2025-01-07", side="fund_void", voided_pending_id=pending_id) | fields
    return ledger.apply(RecordEvent(payload, request_id=str(uuid4()), revision=ledger.snapshot().revision))


def _load_plans(account):
    return read_plans_raw(plans_path_for(account))


def _dca_status(account, *, today=None):
    return _ledger(account, today=today).valuation(include_dca=True).payload["dca"]


def _record_due(account, *, run_day=None):
    return list(PortfolioLedger(account).reconcile({"dca"}, asof=run_day).dca_recorded)


def _any_plan_id(account):
    return _load_plans(account)["plans"][0]["id"]


# ---------- 计划 CRUD ----------


def test_save_and_update_plan_roundtrip(account):
    saved = save(account, note="沪深300")
    assert len(saved["id"]) == 32
    assert saved["created_on"] == "2025-01-07"
    assert _load_plans(account)["plans"] == [saved]

    PortfolioLedger(account).apply(SaveDcaPlan(saved | {"note": "改备注"}))
    updated = _load_plans(account)["plans"]
    assert updated == [{**saved, "note": "改备注"}]


def test_plan_validation_rejects_bad_fields(account):
    bad = [
        dict(code="51"),
        dict(amount=0),
        dict(frequency="yearly"),
        dict(frequency="monthly", anchor=32),
        dict(frequency="weekly", anchor=6),
    ]
    for field in bad:
        with pytest.raises(ValueError):
            save(account, **field)
    assert _load_plans(account)["plans"] == []


def test_switching_to_daily_starts_the_new_schedule_on_save(account, weekend_calendar):
    weekly = save_backdated(account, frequency="weekly", anchor=5)
    daily = PortfolioLedger(account).apply(SaveDcaPlan(weekly | {"frequency": "daily"}))
    assert daily["anchor"] is None
    assert daily["created_on"] == weekly["created_on"]

    day8 = _ledger(account, today=date(2025, 1, 8))
    updated = day8.apply(SaveDcaPlan(daily | {"note": "改备注"}))
    assert due_dates(updated, date(2025, 1, 1), date(2025, 1, 8), calendar=weekend_calendar) == [
        date(2025, 1, 7),
        date(2025, 1, 8),
    ]

    switched_back = day8.apply(SaveDcaPlan(updated | {"frequency": "weekly", "anchor": 5}))
    assert due_dates(switched_back, date(2025, 1, 1), date(2025, 1, 10), calendar=weekend_calendar) == [
        date(2025, 1, 10)
    ]


def test_delete_plan_is_idempotent_and_keeps_events(account, weekend_calendar):
    save_backdated(account)
    fee_event(account)
    assert len(_record_due(account)) == 1
    events_before = len(PortfolioLedger(account).snapshot().events)
    plan_id = _any_plan_id(account)
    assert PortfolioLedger(account).apply(DeleteDcaPlan(plan_id)) is None
    assert PortfolioLedger(account).apply(DeleteDcaPlan(plan_id)) is None
    assert _load_plans(account)["plans"] == []
    assert len(PortfolioLedger(account).snapshot().events) == events_before


# ---------- 到期日推算 ----------


def test_next_due_skips_a_recorded_installment(account, weekend_calendar):
    save(account, frequency="daily")
    fee_event(account)
    assert _dca_status(account)["plans"][0]["next_due"] == "2025-01-07"
    _record_due(account)
    assert _dca_status(account)["plans"][0]["next_due"] == "2025-01-08"


def test_next_due_uses_month_end_and_holiday_postponement(account, weekend_calendar, monkeypatch):
    save(account, anchor=31)
    monkeypatch.setattr("src.portfolio_ledger._ports.ShanghaiClock.today", lambda self: date(2025, 8, 31))
    assert _dca_status(account, today=date(2025, 8, 31))["plans"][0]["next_due"] == "2025-09-01"


def test_monthly_anchor_collapses_to_month_end(weekend_calendar):
    plan = dict(frequency="monthly", anchor=31, created_on="2025-01-01")
    assert due_dates(plan, date(2025, 2, 1), date(2025, 4, 30), calendar=weekend_calendar) == [
        date(2025, 2, 28),
        date(2025, 3, 31),
        date(2025, 4, 30),
    ]


def test_monthly_anchor_postpones_after_created_on(weekend_calendar):
    plan = dict(frequency="monthly", anchor=4, created_on="2024-12-01")
    assert due_dates(plan, date(2025, 1, 1), date(2025, 2, 28), calendar=weekend_calendar) == [
        date(2025, 1, 6),
        date(2025, 2, 4),
    ]


def test_weekly_anchor_lands_on_friday(weekend_calendar):
    plan = dict(frequency="weekly", anchor=5, created_on="2025-01-01")
    assert due_dates(plan, date(2025, 1, 6), date(2025, 1, 20), calendar=weekend_calendar) == [
        date(2025, 1, 10),
        date(2025, 1, 17),
    ]


def test_due_dates_respect_created_on(weekend_calendar):
    plan = dict(frequency="monthly", anchor=10, created_on="2025-03-15")
    assert due_dates(plan, date(2025, 1, 1), date(2025, 4, 30), calendar=weekend_calendar) == [date(2025, 4, 10)]


# ---------- 记账 ----------


def test_record_is_silent_noop_without_plans_file(account, monkeypatch):
    fetched = []

    def fetch(code, day):
        fetched.append((code, day))
        return day, 1.0

    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", fetch)
    assert _record_due(account) == []
    assert fetched == []
    assert _load_plans(account)["plans"] == []


def test_dca_confirmation_waits_two_trading_days_for_configured_fund(account, weekend_calendar, monkeypatch):
    save_backdated(account, anchor=5)
    fee_event(account)
    cfg_path = portfolio_config.path_for(account)
    cfg = portfolio_config.load(cfg_path)
    portfolio_config.save_config(cfg_path, {**cfg, "fund_confirm_lags": {"000051": 2}}, portfolio_config.revision(cfg))
    pending = _record_due(account, run_day=date(2025, 1, 6))[0]
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda code, day: (day, 2.0))
    ledger = _ledger(account, today=date(2025, 1, 8))
    assert not ledger.reconcile({"funds"}, asof="2025-01-07").funds.get("confirmed")
    assert ledger.reconcile({"funds"}, asof="2025-01-08").funds["confirmed"] == [pending["id"]]
    assert ledger.snapshot().events[-1]["qty"] == 50
    assert ledger.snapshot().raw["cash"] == 890


def test_record_due_subscription_with_fee_and_postponement(account, weekend_calendar):
    save_backdated(account, anchor=5)
    fee_event(account, subscription_fee={"kind": "rate", "value": 0.5})
    recorded = _record_due(account, run_day=date(2025, 1, 6))
    assert len(recorded) == 1
    event = recorded[0]
    assert event["side"] == "fund_pending"
    assert event["code"] == "000051" and event["amount"] == 100.0
    assert event["nav_date"] == "2025-01-06"
    assert event["date"] == "2025-01-06"
    assert event["subscription_fee"] == {"kind": "rate", "value": 0.5}
    view = PortfolioLedger(account).valuation().to_dict()
    assert view["cash_by_strategy"]["core"] == 890.0
    assert view["pending_fund_value"] == 100.0


def test_same_fund_dca_charges_each_plan_strategy_and_void_refunds_its_cash(account, weekend_calendar):
    save_backdated(account, strategy="core")
    plan = save_backdated(account, strategy="holding_area", amount=150)
    plan.pop("strategy")
    assert PortfolioLedger(account).apply(SaveDcaPlan(plan | {"note": "待定持仓"}))["strategy"] == "holding_area"
    fee_event(account)
    ledger = PortfolioLedger(account)
    ledger.apply(
        RecordEvent(
            dict(date="2025-01-06", side="cash_transfer", from_strategy="core", strategy="holding_area", amount=200),
            request_id=str(uuid4()),
            revision=ledger.snapshot().revision,
        )
    )
    recorded = {row["strategy"]: row for row in _record_due(account)}
    assert set(recorded) == {"core", "holding_area"}
    assert _record_due(account) == []
    view = ledger.valuation().to_dict()
    assert view["cash_by_strategy"]["core"] == 690
    assert view["cash_by_strategy"]["holding_area"] == 50
    status = _dca_status(account)
    assert status["recorded_today_by_strategy"] == {"core": ["2025-01-07"], "holding_area": ["2025-01-07"]}
    with pytest.raises(ValueError, match="属于其他策略"):
        void_event(account, recorded["holding_area"]["id"], strategy="core")
    assert void_event(account, recorded["holding_area"]["id"])["strategy"] == "holding_area"
    view = ledger.valuation().to_dict()
    assert view["cash_by_strategy"]["core"] == 690
    assert view["cash_by_strategy"]["holding_area"] == 200
    assert list(view["fund_pending"]) == [recorded["core"]["id"]]


def test_account_fee_covers_first_subscription_for_dca(account, weekend_calendar):
    config = PortfolioLedger(account).snapshot().config
    fee = {"kind": "none", "value": 0}
    portfolio_config.update(account, {"config": {**config, "fund_subscription_fee": fee}, "revision": portfolio_config.revision(config)})
    save_backdated(account, code="999999")
    recorded, = _record_due(account)
    assert recorded["subscription_fee"] == fee
    assert recorded["code"] == "999999"


def test_record_is_idempotent_across_reruns(account, weekend_calendar):
    save_backdated(account)
    fee_event(account)
    assert len(_record_due(account)) == 1
    assert _record_due(account) == []
    pendings = [e for e in PortfolioLedger(account).snapshot().events if e["side"] == "fund_pending"]
    assert len(pendings) == 1
    assert pendings[0]["id"].startswith("dca-")


@pytest.mark.parametrize("dated", [False, True])
def test_missed_day_is_listed_and_can_be_recorded_manually(account, weekend_calendar, dated):
    plan = save_backdated(account, anchor=6)
    fee_event(account, date="2025-01-07" if dated else "2025-01-06")
    ledger = PortfolioLedger(account)
    before = ledger.snapshot()
    assert _record_due(account) == []
    assert ledger.snapshot().events == before.events
    installment = next(row for row in _dca_status(account)["plans"][0]["installments"] if row["due_date"] == "2025-01-06")
    assert installment["status"] == "missing"

    payload = dict(
        id=plan["id"],
        due_date="2025-01-06",
        request_id=str(uuid4()),
        code=plan["code"],
        strategy="core",
        plan_amount=plan["amount"],
        amount=95,
        revision=before.revision,
        subscription_fee={"kind": "none", "value": 0},
    )
    with pytest.raises(ValueError, match="不在当前计划内"):
        ledger.apply(RecordDcaInstallment(payload | {"due_date": "2025-01-05"}))
    if dated:
        payload["date"] = payload["due_date"]
    recorded = ledger.apply(RecordDcaInstallment(payload))
    assert recorded["date"] == ("2025-01-06" if dated else "2025-01-07")
    assert recorded["nav_date"] == "2025-01-06"
    if dated:
        assert ledger.snapshot("2025-01-06").raw["cash"] == 905
    assert ledger.apply(RecordDcaInstallment(payload)) == recorded
    with pytest.raises(ValueError, match="同一补记标识的内容不一致"):
        ledger.apply(RecordDcaInstallment(payload | {"amount": 96}))
    with pytest.raises(ValueError, match="已有流水"):
        ledger.apply(RecordDcaInstallment(payload | {"request_id": str(uuid4())}))
    view = ledger.snapshot("2025-01-07")
    assert view.raw["cash"] == 895 and view.raw["pending_fund_value"] == 95
    status = _dca_status(account)
    assert status["sources"][recorded["id"]] == "manual" and status["recorded_today"] == []
    assert status["plans"][0]["installments"][0]["status"] == "pending"
    assert status["plans"][0]["installments"][0]["amount"] == 95
    void_event(account, recorded["id"])
    assert _dca_status(account)["plans"][0]["installments"][0]["status"] == "voided"
    assert ledger.snapshot("2025-01-07").raw["cash"] == 990


@pytest.mark.parametrize("removed_status", ["voided", "deleted"])
def test_removed_installment_can_be_recorded_again(account, weekend_calendar, removed_status):
    plan = save_backdated(account, amount=100)
    fee_event(account)
    ledger = PortfolioLedger(account)
    original, = _record_due(account)
    current = original
    for expected_amount in (95, 90):
        if removed_status == "voided":
            void_event(account, current["id"])
        else:
            ledger.apply(DeleteSubscription(current["id"], request_id=str(uuid4()), revision=ledger.snapshot().revision))
        row = _dca_status(account)["plans"][0]["installments"][0]
        assert row["status"] == removed_status
        assert _dca_status(account)["plans"][0]["latest_result"]["status"] == removed_status
        terms = row["restoration_terms"]
        payload = dict(
            id=plan["id"],
            due_date=row["due_date"],
            request_id=str(uuid4()),
            code=terms["code"],
            strategy=terms["strategy"],
            plan_amount=terms["amount"],
            plan_account=terms["trading_account"],
            amount=expected_amount,
            revision=ledger.snapshot().revision,
            subscription_fee={"kind": "none", "value": 0},
        )
        restored = ledger.apply(RecordDcaInstallment(payload))
        assert restored["id"] != current["id"] and restored["nav_date"] == original["nav_date"]
        assert ledger.apply(RecordDcaInstallment(payload)) == restored
        with pytest.raises(ValueError, match="已有流水"):
            ledger.apply(RecordDcaInstallment(payload | {"request_id": str(uuid4())}))
        assert _record_due(account) == []
        row = _dca_status(account)["plans"][0]["installments"][0]
        assert (row["status"], row["amount"]) == ("pending", expected_amount)
        assert ledger.snapshot("2025-01-07").raw["pending_fund_value"] == expected_amount
        current = restored


def test_automatic_run_records_only_today(account, weekend_calendar):
    save_backdated(account, anchor=6)
    save_backdated(account, anchor=7)
    fee_event(account)
    today, = _record_due(account)
    assert today["side"] == "fund_pending"
    assert today["nav_date"] == today["date"] == "2025-01-07"
    assert _record_due(account) == []


def test_deleted_dca_installment_stays_deleted_after_scheduler_retry(account, weekend_calendar):
    save_backdated(account)
    fee_event(account)
    entry, = _record_due(account)
    ledger = PortfolioLedger(account)
    ledger.apply(DeleteSubscription(entry["id"], request_id=str(uuid4()), revision=ledger.snapshot().revision))
    assert _record_due(account) == []
    assert ledger.snapshot("2025-01-07").raw["cash"] == 990
    status = _dca_status(account)
    assert status["recorded_today"] == []
    assert status["plans"][0]["installments"][0]["status"] == "deleted"


def test_same_day_manual_records_require_reconciliation_and_do_not_double_charge(account, weekend_calendar):
    plan = save_backdated(account)
    fee_event(account, date="2025-01-07", nav_date="2025-01-07", amount=100)
    status = _dca_status(account)
    assert status["plans"][0]["installments"][0]["possible_manual"]
    assert _record_due(account) == []
    ledger = PortfolioLedger(account)
    assert ledger.snapshot("2025-01-07").raw["cash"] == 900

    payload = dict(
        id=plan["id"],
        due_date="2025-01-07",
        request_id=str(uuid4()),
        code=plan["code"],
        strategy="core",
        plan_amount=plan["amount"],
        amount=100,
        revision=ledger.snapshot().revision,
        subscription_fee={"kind": "none", "value": 0},
    )
    entry = ledger.apply(RecordDcaInstallment(payload))
    assert _record_due(account) == []
    assert ledger.snapshot("2025-01-07").raw["cash"] == 800
    assert _dca_status(account)["sources"][entry["id"]] == "manual"


def test_daily_plan_lists_missed_trading_days_without_recording_them(account, weekend_calendar, monkeypatch):
    plan = save(account, today=date(2024, 12, 31), code="000051", amount=100, frequency="daily")
    assert plan["anchor"] is None
    cal = WeekdayCalendar()
    monkeypatch.setattr(
        "src.portfolio_ledger._ports.TradingCalendarAdapter.trading_dates",
        lambda self, start, end: [day for day in cal.trading_dates(start, end) if day != date(2025, 1, 1)],
    )
    fee_event(account)

    events = _record_due(account)
    assert [event["nav_date"] for event in events] == ["2025-01-07"]
    installments = _dca_status(account)["plans"][0]["installments"]
    assert [(row["due_date"], row["status"]) for row in installments] == [
        ("2025-01-07", "pending"),
        ("2025-01-06", "missing"),
    ]
    assert _record_due(account) == []


def test_two_plans_same_code_both_recorded(account, weekend_calendar):
    save_backdated(account, amount=100.0, note="A")
    save_backdated(account, amount=200.0, note="B")
    fee_event(account)
    recorded = _record_due(account)
    assert [row["amount"] for row in recorded] == [100.0, 200.0]


def test_unknown_fee_fail_closed_with_warning(account, weekend_calendar, caplog):
    save_backdated(account, code="999999")
    with caplog.at_level(logging.WARNING, logger="src.portfolio_ledger._dca"):
        assert _record_due(account) == []
    assert any("申购费率" in row.message for row in caplog.records)
    assert not [e for e in PortfolioLedger(account).snapshot().events if e["side"] == "fund_pending"]


def test_latest_result_tracks_failure_and_retry_per_plan(account, weekend_calendar):
    first = save_backdated(account)
    second = save_backdated(account, amount=950)

    def results():
        return {plan["id"]: plan["latest_result"] for plan in _dca_status(account)["plans"]}

    assert results() == {first["id"]: None, second["id"]: None}
    assert _record_due(account) == []
    assert "申购费率" in results()[first["id"]]["reason"]
    fee_event(account)
    assert len(_record_due(account)) == 1
    latest = results()
    assert latest[first["id"]] == {"status": "recorded", "due_date": "2025-01-07", "date": "2025-01-07"}
    assert latest[second["id"]]["status"] == "failed"
    assert "现金不足" in latest[second["id"]]["reason"]
    save(account, id=second["id"], amount=950, note="保留失败原因")
    assert results()[second["id"]] == latest[second["id"]]


def test_cash_shortage_fails_one_plan_others_continue(account, weekend_calendar, caplog):
    save_backdated(account, code="000051", amount=600.0, note="A")
    save_backdated(account, code="000124", amount=600.0, note="B")
    fee_event(account)
    fee_event(account, code="000124", qty=2, amount=20)
    with caplog.at_level(logging.WARNING, logger="src.portfolio_ledger._dca"):
        recorded = _record_due(account)
    assert len(recorded) == 1
    assert recorded[0]["amount"] == 600.0
    assert any("现金不足" in row.message for row in caplog.records)
    assert sum(e["amount"] for e in PortfolioLedger(account).snapshot().events if e["side"] == "fund_pending") == 600.0


def test_disabled_plan_is_skipped(account, weekend_calendar):
    save_backdated(account, enabled=False)
    fee_event(account)
    assert _record_due(account) == []
    assert _dca_status(account)["plans"][0]["next_due"] is None


# ---------- 作废 ----------


def test_void_pending_restores_cash(account, weekend_calendar):
    save_backdated(account, amount=100.0)
    fee_event(account, subscription_fee={"kind": "rate", "value": 0.5})
    pending_id = _record_due(account)[0]["id"]
    ledger = PortfolioLedger(account)
    assert ledger.valuation().cash == 890.0
    void = void_event(account, pending_id)
    assert void["code"] == "000051" and void["amount"] == 100.0
    view = ledger.valuation().to_dict()
    assert view["cash"] == view["cash_by_strategy"]["core"] == 990.0
    assert view["fund_pending"] == {} and view["pending_fund_value"] == 0
    with pytest.raises(ValueError, match="不存在或已确认"):
        void_event(account, pending_id)


def test_voided_pending_blocks_edit_of_original(account, weekend_calendar):
    save_backdated(account, amount=100.0)
    fee_event(account)
    pending_id = _record_due(account)[0]["id"]
    void_event(account, pending_id)
    ledger = PortfolioLedger(account)
    with pytest.raises(ValueError, match="已撤销"):
        ledger.preview(EditContextQuery(pending_id, ledger.snapshot().revision))


def test_void_then_snapshot_replay_is_consistent(account, weekend_calendar):
    save_backdated(account, amount=100.0)
    fee_event(account)
    pending_id = _record_due(account)[0]["id"]
    ledger = PortfolioLedger(account)
    before = ledger.snapshot("2025-01-07")
    assert before.raw["pending_fund_value"] == 100.0 and before.raw["cash"] == 890.0
    void_event(account, pending_id)
    after = ledger.snapshot("2025-01-07")
    assert after.raw["pending_fund_value"] == 0 and after.raw["cash"] == 990.0
    assert after.raw["cash_by_strategy"]["core"] == 990.0 and after.raw["fund_pending"] == {}


# ---------- 告警与日期边界 ----------


def test_aging_pending_warns_after_threshold(account, weekend_calendar, caplog):
    save_backdated(account, anchor=5)
    ledger = PortfolioLedger(account)
    ledger.apply(
        RecordEvent(
            dict(
                date="2025-01-07",
                side="fund_pending",
                code="000051",
                amount=50,
                nav_date="2024-12-20",
                subscription_fee={"kind": "none", "value": 0},
            ),
            request_id=str(uuid4()),
            revision=ledger.snapshot().revision,
        )
    )
    with caplog.at_level(logging.WARNING, logger="src.portfolio_ledger._dca"):
        _record_due(account)
    assert any("未确认份额" in row.message for row in caplog.records)


@pytest.mark.parametrize("frequency", ["monthly", "daily"])
def test_calendar_unavailable_skips_recording(account, weekend_calendar, monkeypatch, frequency):
    save_backdated(account, anchor=5, frequency=frequency)
    fee_event(account)
    monkeypatch.setattr("src.portfolio_ledger._ports.TradingCalendarAdapter.trading_dates", lambda self, start, end: [])
    assert _record_due(account) == []
    assert not [e for e in PortfolioLedger(account).snapshot().events if e["side"] == "fund_pending"]
    assert _dca_status(account)["plans"][0]["next_due"] is None


def test_us_qdii_plan_skips_christmas_even_when_a_share_is_open(tmp_path, monkeypatch):
    path = tmp_path / "data" / "etf_account.json"
    cal = WeekdayCalendar()
    monkeypatch.setattr("src.portfolio_ledger._ports.TradingCalendarAdapter.trading_dates", lambda self, s, e: cal.trading_dates(s, e))
    monkeypatch.setattr("src.portfolio_ledger._ports.TradingCalendarAdapter.trading_days_lag", lambda self, s, e: cal.trading_days_lag(s, e))
    monkeypatch.setattr("data_provider.fund_names.names_for", lambda codes: {code: "摩根纳斯达克100指数(QDII)人民币C" for code in codes if code == "019173"})
    adapters = build_production_adapters(path, clock=FixedClock(date(2026, 12, 24)), close_prices=_CloseFeed())
    ledger = PortfolioLedger.initialize(
        path,
        asof="2026-12-20",
        cash=1000,
        positions=[dict(code="588000", name="ETF", count=1000, price=2, strategy="core")],
        targets={"588000": 0.4},
        budgets={"core": 1},
        cash_allocations={"core": 1000},
        adapters=adapters,
    )
    cfg = ledger.snapshot().config
    portfolio_config.update(path, {"config": {**cfg, "fund_subscription_fee": {"kind": "none", "value": 0}}, "revision": portfolio_config.revision(cfg)})
    ledger.apply(SaveDcaPlan(dict(code="019173", amount=50.0, frequency="daily", enabled=True, note="")))
    ledger.apply(SaveDcaPlan(dict(code="019173", strategy="holding_area", amount=50.0, frequency="daily", market="cn", enabled=True, note="")))
    ledger.apply(SaveDcaPlan(dict(code="006282", amount=50.0, frequency="monthly", anchor=25, market="eu", enabled=True, note="")))

    # Christmas Day 2026-12-25 (Friday): A-share open, US/EU closed.
    dec25 = PortfolioLedger(path, adapters=build_production_adapters(path, clock=FixedClock(date(2026, 12, 25))))
    dec25.apply(RecordEvent(dict(date="2026-12-24", side="cash_transfer", from_strategy="core", strategy="holding_area", amount=200), request_id=str(uuid4()), revision=dec25.snapshot().revision))
    recorded = dec25.reconcile({"dca"}, asof="2026-12-25").dca_recorded
    assert [(row["code"], row["strategy"]) for row in recorded] == [("019173", "holding_area")]

    status = dec25.valuation(include_dca=True).payload["dca"]
    by_key = {(plan["code"], plan["strategy"]): plan for plan in status["plans"]}
    # Auto-detected US plan jumps from Dec 25 to Monday Dec 28.
    assert by_key[("019173", "core")]["effective_market"] == "us"
    assert by_key[("019173", "core")]["next_due"] == "2026-12-28"
    # Explicit market="cn" override records on Christmas.
    assert by_key[("019173", "holding_area")]["effective_market"] == "cn"
    # EU monthly plan anchored on 25 postpones to Dec 28.
    assert by_key[("006282", "core")]["effective_market"] == "eu"
    assert by_key[("006282", "core")]["next_due"] == "2026-12-28"

    # Monday Dec 28 records both the daily US plan and the postponed EU monthly plan.
    dec28 = PortfolioLedger(path, adapters=build_production_adapters(path, clock=FixedClock(date(2026, 12, 28))))
    dec28_recorded = dec28.reconcile({"dca"}, asof="2026-12-28").dca_recorded
    assert {(row["code"], row["strategy"]) for row in dec28_recorded} == {
        ("019173", "core"),
        ("019173", "holding_area"),
        ("006282", "core"),
    }


def test_invalid_market_rejected(account):
    with pytest.raises(ValueError, match="交易市场"):
        save(account, market="jp")
