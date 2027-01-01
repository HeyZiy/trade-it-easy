from copy import deepcopy
from datetime import date
from uuid import uuid4

import pytest

from src import portfolio_config
from src.portfolio_ledger import (
    CUSTODY_TEMPLATE,
    EditEvent,
    FixedClock,
    PortfolioLedger,
    RecordEvent,
    SaveDcaPlan,
    WeekdayCalendar,
    build_production_adapters,
)

DAY = "2025-01-06"


class _FixedNavFeed:
    def latest_nav(self, code, through):
        return (through, 1.0)


@pytest.fixture
def ledger_obj(tmp_path):
    path = tmp_path / "etf_account.json"
    adapters = build_production_adapters(
        path,
        clock=FixedClock(date.fromisoformat(DAY)),
        calendar=WeekdayCalendar(),
        fund_navs=_FixedNavFeed(),
    )
    ledger = PortfolioLedger.initialize(
        path,
        asof=DAY,
        cash=2000,
        cash_allocations={"core": 2000},
        positions=[{"code": "510300", "count": 100, "price": 1, "strategy": "core"}],
        adapters=adapters,
    )
    cp = portfolio_config.path_for(path)
    config = portfolio_config.load(cp)
    config["trading_accounts"] = deepcopy(CUSTODY_TEMPLATE)
    portfolio_config.save_config(cp, config, portfolio_config.current_revision(cp))
    return ledger


def post(ledger: PortfolioLedger, side: str, **kw):
    return ledger.apply(
        RecordEvent(
            dict(date=DAY, side=side, strategy="core") | kw,
            request_id=str(uuid4()),
            revision=ledger.snapshot().revision,
        )
    )


def move(ledger: PortfolioLedger, amount: float, target: str):
    return post(ledger, "custody_transfer", kind="cash", trading_account="unlocated", to_account=target, amount=amount)


def test_two_platforms_reconcile_through_confirmation_and_refund(ledger_obj):
    move(ledger_obj, 300, "platform1")
    move(ledger_obj, 500, "platform2")
    fee = {"kind": "none", "value": 0}
    pending = post(ledger_obj, "fund_pending", code="000001", nav_date="2025-01-03", amount=100, subscription_fee=fee)
    order = post(ledger_obj, "fund_pending", code="000001", nav_date=DAY, amount=150, subscription_fee=fee, trading_account="platform2")
    void = post(ledger_obj, "fund_void", voided_pending_id=order["id"])
    assert void["trading_account"] == "platform2"
    cp = portfolio_config.path_for(ledger_obj.path)
    config = portfolio_config.load(cp)
    config["trading_accounts"]["products"]["fund:000001"] = "platform2"
    portfolio_config.save_config(cp, config, portfolio_config.current_revision(cp))

    assert ledger_obj.reconcile({"funds"}, asof=DAY).funds["confirmed"] == [pending["id"]]
    assert ledger_obj.snapshot().events[-1]["trading_account"] == "platform1"
    assert post(ledger_obj, "fund_buy", code="000001", qty=200, amount=200)["trading_account"] == "platform2"
    with pytest.raises(ValueError, match="实际交易账户"):
        post(ledger_obj, "fund_redeem", code="000001", qty=1, amount=1)
    with pytest.raises(ValueError, match="可用份额"):
        post(ledger_obj, "fund_redeem", code="000001", qty=101, amount=101, trading_account="platform1")
    post(ledger_obj, "fund_redeem", code="000001", qty=10, amount=10, trading_account="platform2")
    post(ledger_obj, "assign", code="000001", qty=10, kind="fund", from_strategy="core", trading_account="platform2", strategy="holding_area")

    view = ledger_obj.snapshot(DAY).raw
    assert view["fund_positions"]["000001"]["qty"] == 290
    assert view["custody_cash"] == {"unlocated": 1200, "platform1": 200, "platform2": 310}
    assert sum(view["custody_cash"].values()) == view["cash"]
    assert view["equity"] == 2100 and view["units"] == 2100
    assert {(r["account"], r["strategy"]): r["qty"] for r in view["custody_positions"] if r["kind"] == "fund"} == {
        ("platform1", "core"): 100,
        ("platform2", "core"): 180,
        ("platform2", "holding_area"): 10,
    }


def test_redemption_reservation_and_receipt_stay_at_origin_platform(ledger_obj):
    for platform in ("platform1", "platform2"):
        move(ledger_obj, 100, platform)
        post(ledger_obj, "fund_buy", code="000001", qty=100, amount=100, trading_account=platform, nav=1, nav_date=DAY)
    order = post(ledger_obj, "fund_redeem_pending", code="000001", qty=90, trading_account="platform1")
    post(ledger_obj, "fund_redeem_pending", code="000001", qty=100, trading_account="platform2")
    with pytest.raises(ValueError, match="可用份额"):
        post(ledger_obj, "custody_transfer", kind="fund", code="000001", qty=11, trading_account="platform1", to_account="platform2")
    with pytest.raises(ValueError, match="可用份额"):
        post(ledger_obj, "assign", kind="fund", code="000001", qty=11, trading_account="platform1", from_strategy="core", strategy="holding_area")
    with pytest.raises(ValueError, match="沿用原赎回"):
        post(ledger_obj, "fund_redeem", pending_id=order["id"], amount=89, trading_account="platform2")
    receipt = post(ledger_obj, "fund_redeem", pending_id=order["id"], amount=89)
    assert receipt["trading_account"] == "platform1"
    view = ledger_obj.snapshot(DAY).raw
    assert view["custody_cash"]["platform1"] == 89
    assert view["custody_cash"]["platform2"] == 0


def test_automatic_redemption_keeps_platform_after_full_exit_and_receipt_correction(ledger_obj):
    for platform in ("platform1", "platform2"):
        move(ledger_obj, 100, platform)
        post(ledger_obj, "fund_buy", code="000001", qty=100, amount=100, trading_account=platform)
    day8_adapters = build_production_adapters(
        ledger_obj.path,
        clock=FixedClock(date(2025, 1, 8)),
        calendar=WeekdayCalendar(),
        fund_navs=_FixedNavFeed(),
    )
    day8_ledger = PortfolioLedger(ledger_obj.path, adapters=day8_adapters)
    order = day8_ledger.apply(
        RecordEvent(
            dict(date=DAY, side="fund_redeem_pending", strategy="core", code="000001", qty=100, trading_account="platform1", auto_confirm=True, redemption_rate=1.5, expected_cash_date="2025-01-07"),
            request_id=str(uuid4()),
            revision=day8_ledger.snapshot().revision,
        )
    )
    day8_ledger.apply(
        RecordEvent(
            dict(date=DAY, side="fund_redeem_reschedule", strategy="core", pending_id=order["id"], expected_cash_date="2025-01-08"),
            request_id=str(uuid4()),
            revision=day8_ledger.snapshot().revision,
        )
    )

    f1 = day8_ledger.reconcile({"funds"}, asof="2025-01-07").funds
    assert (f1.get("redemptions_confirmed", []), f1.get("redemptions_credited", [])) == ([order["id"]], [])
    assert day8_ledger.snapshot("2025-01-07").raw["custody_cash"]["platform1"] == 0
    f2 = day8_ledger.reconcile({"funds"}, asof="2025-01-08").funds
    assert (f2.get("redemptions_confirmed", []), f2.get("redemptions_credited", [])) == ([], [order["id"]])

    snap = day8_ledger.snapshot("2025-01-08")
    receipt = snap.events[-1]
    update = dict(date=receipt["date"], side="fund_redeem", amount=98.49)
    with pytest.raises(ValueError, match="沿用原赎回"):
        day8_ledger.apply(EditEvent(receipt["id"], {**update, "trading_account": "platform2"}, request_id=str(uuid4()), revision=snap.revision))
    req = str(uuid4())
    corrected = day8_ledger.apply(EditEvent(receipt["id"], update, request_id=req, revision=snap.revision))
    assert "scheduled" not in corrected
    view = day8_ledger.snapshot("2025-01-08").raw
    assert view["custody_cash"]["platform1"] == 98.49 and view["custody_cash"]["platform2"] == 0
    assert [(row["account"], row["qty"]) for row in view["custody_positions"] if row["kind"] == "fund"] == [("platform2", 100)]


def test_claim_transfer_and_historical_correction(ledger_obj):
    rev = ledger_obj.snapshot().asof_revision(DAY, include_transfers=True)
    transfer = move(ledger_obj, 300, "broker")
    post(ledger_obj, "custody_transfer", kind="listed", code="510300", qty=80, trading_account="unlocated", to_account="broker")
    assert ledger_obj.snapshot().asof_revision(DAY, include_transfers=True) == rev
    with pytest.raises(ValueError, match="交易账户现金不足"):
        post(ledger_obj, "buy", code="510300", qty=100, price=4)
    post(ledger_obj, "buy", code="510300", qty=100, price=2)
    before = ledger_obj.snapshot(DAY).raw
    with pytest.raises(ValueError, match="交易账户现金不足"):
        ledger_obj.apply(
            EditEvent(
                transfer["id"],
                {**transfer, "amount": 100},
                request_id=str(uuid4()),
                revision=ledger_obj.snapshot().revision,
            )
        )
    post(ledger_obj, "custody_transfer", kind="cash", amount=50, trading_account="broker", to_account="platform1")
    post(ledger_obj, "deposit", amount=30, trading_account="platform1")
    post(ledger_obj, "withdraw", amount=10, trading_account="platform1")
    view = ledger_obj.snapshot(DAY).raw
    assert view["custody_cash"] == {"unlocated": 1700, "broker": 50, "platform1": 70}
    assert view["cash"] == 1820 and view["pnl"] == before["pnl"]
    assert view["equity"] - before["equity"] == 20


def test_cash_adjust_spreads_difference_by_cash_share_without_touching_nav(ledger_obj):
    move(ledger_obj, 300, "platform1")
    post(ledger_obj, "cash_transfer", from_strategy="core", strategy="holding_area", amount=600)
    before = ledger_obj.snapshot(DAY).raw
    adjustment = post(ledger_obj, "cash_adjust", trading_account="unlocated", amount=3.17)
    assert adjustment["amount"] == 3.17
    view = ledger_obj.snapshot(DAY).raw
    assert view["custody_cash"] == {"unlocated": 1703.17, "platform1": 300}
    assert view["cash"] == 2003.17
    assert view["cash_by_strategy"] == {"core": 1402.22, "rotation": 0, "quality": 0, "holding_area": 600.95}
    assert sum(view["cash_by_strategy"].values()) == view["cash"]
    assert view["units"] == before["units"] and view["equity"] == before["equity"] + 3.17
    assert view["pnl"] == before["pnl"] + 3.17
    for key in view["strategy_pnl"]:
        assert view["strategy_pnl"][key] == pytest.approx(before["strategy_pnl"][key] + view["cash_by_strategy"][key] - before["cash_by_strategy"][key])


def test_cash_adjust_negative_difference_cannot_push_cash_below_zero(ledger_obj):
    move(ledger_obj, 300, "platform1")
    with pytest.raises(ValueError, match="账面现金"):
        post(ledger_obj, "cash_adjust", trading_account="unlocated", amount=-2500)
    with pytest.raises(ValueError, match="所选交易账户现金"):
        post(ledger_obj, "cash_adjust", trading_account="platform1", amount=-301)
    with pytest.raises(ValueError, match="非零"):
        post(ledger_obj, "cash_adjust", trading_account="unlocated", amount=0)
    negative = post(ledger_obj, "cash_adjust", trading_account="unlocated", amount=-40)
    assert negative["amount"] == -40
    view = ledger_obj.snapshot(DAY).raw
    assert view["cash"] == 1960 and view["custody_cash"] == {"unlocated": 1660, "platform1": 300}
    assert view["cash_by_strategy"] == {"core": 1960, "rotation": 0, "quality": 0, "holding_area": 0}


def test_cash_adjust_can_be_corrected_and_replayed(ledger_obj):
    move(ledger_obj, 300, "platform1")
    first = post(ledger_obj, "cash_adjust", trading_account="unlocated", amount=3.17)
    edit_payload = {**{k: v for k, v in first.items() if k != "request"}, "amount": 5}
    req_id = str(uuid4())
    edit_cmd = EditEvent(first["id"], edit_payload, request_id=req_id, revision=ledger_obj.snapshot().revision)
    corrected = ledger_obj.apply(edit_cmd)
    assert corrected["amount"] == 5
    view = ledger_obj.snapshot(DAY).raw
    assert view["cash"] == 2005 and view["custody_cash"] == {"unlocated": 1705, "platform1": 300}
    assert ledger_obj.apply(edit_cmd) == corrected
    post(ledger_obj, "cash_transfer", from_strategy="core", strategy="holding_area", amount=1000)
    before = ledger_obj.snapshot().events
    with pytest.raises(ValueError, match="账面现金"):
        ledger_obj.apply(
            EditEvent(
                first["id"],
                {**edit_payload, "amount": -2500},
                request_id=str(uuid4()),
                revision=ledger_obj.snapshot().revision,
            )
        )
    assert ledger_obj.snapshot().events == before


def test_two_recurring_plans_charge_their_own_platforms_once(ledger_obj):
    cp = portfolio_config.path_for(ledger_obj.path)
    config = portfolio_config.load(cp)
    config["fund_subscription_fee"] = {"kind": "none", "value": 0}
    portfolio_config.save_config(cp, config, portfolio_config.current_revision(cp))
    for account in ("platform1", "platform2"):
        move(ledger_obj, 200, account)
        ledger_obj.apply(SaveDcaPlan({"code": "000001", "amount": 50, "frequency": "daily", "trading_account": account}))
    events = ledger_obj.reconcile({"dca"}, asof=DAY).dca_recorded
    assert {e["trading_account"] for e in events} == {"platform1", "platform2"}
    assert ledger_obj.reconcile({"dca"}, asof=DAY).dca_recorded == ()
    view = ledger_obj.snapshot("2025-01-07").raw
    assert view["custody_cash"] == {"unlocated": 1600, "platform1": 150, "platform2": 150}
    assert view["pending_fund_value"] == 100 and view["equity"] == 2100
