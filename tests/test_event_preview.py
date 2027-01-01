import base64
from copy import deepcopy
from datetime import date
from http.server import ThreadingHTTPServer
import json
import threading
import urllib.request
from uuid import uuid4

import pytest

import dashboard
from src import portfolio_config
from src.portfolio_ledger import (
    CUSTODY_TEMPLATE,
    EditEvent,
    EventPreviewQuery,
    FixedClock,
    PortfolioLedger,
    RecordEvent,
    WeekdayCalendar,
    build_production_adapters,
)

DAY = "2025-01-06"


@pytest.fixture
def preview_ledger(tmp_path):
    path = tmp_path / "data" / "etf_account.json"
    adapters = build_production_adapters(
        path,
        clock=FixedClock(date.fromisoformat(DAY)),
        calendar=WeekdayCalendar(),
    )
    ledger = PortfolioLedger.initialize(
        path,
        asof="2025-01-04",
        cash=50000,
        cash_allocations={"core": 50000},
        positions=[
            {"code": "600519", "name": "贵州茅台", "count": 200, "price": 100, "strategy": "core"},
            {"code": "588000", "name": "科创50ETF", "count": 1000, "price": 2, "strategy": "core"},
        ],
        adapters=adapters,
    )
    cfg_path = portfolio_config.path_for(path)
    cfg = portfolio_config.load(cfg_path)
    expected_rev = portfolio_config.revision(cfg)
    cfg["trade_fees"] = {
        "stock": {"commission_per_10000": 0.86, "min_commission": 5},
        "etf": {"commission_per_10000": 0.5, "min_commission": 0.2},
        "stock_sell_stamp_duty_per_10000": 5,
    }
    portfolio_config.update(path, {"config": cfg, "revision": expected_rev})
    return ledger


def test_stock_sell_preview_includes_stamp_duty_and_commission(preview_ledger):
    rev = preview_ledger.snapshot().revision
    res = preview_ledger.preview(
        EventPreviewQuery(
            payload={"side": "sell", "strategy": "core", "code": "600519", "qty": 100, "price": 100, "date": DAY},
            revision=rev,
        )
    )
    assert res["valid"] is True
    assert res["fee_kind"] == "stock"
    assert res["automatic_fee"] is True
    assert res["commission"] == 5.0
    assert res["stamp_duty"] == 5.0
    assert res["fee"] == 10.0
    assert res["cash_delta"] == 9990.0
    assert res["owner_cash_after"] == 59990.0


def test_buy_preview_validates_lot_size_cash_and_guardrails(preview_ledger):
    rev = preview_ledger.snapshot().revision
    bad_lot = preview_ledger.preview(
        EventPreviewQuery(
            payload={"side": "buy", "strategy": "core", "code": "588000", "qty": 50, "price": 2, "date": DAY},
            revision=rev,
        )
    )
    assert bad_lot["valid"] is False
    assert bad_lot["validation_field"] == "qty"
    assert "100份" in bad_lot["validation_error"]

    deviated = preview_ledger.preview(
        EventPreviewQuery(
            payload={"side": "buy", "strategy": "core", "code": "588000", "qty": 1000, "price": 2.2, "date": DAY},
            revision=rev,
            reference_price=2.0,
        )
    )
    assert deviated["valid"] is True
    assert "偏离参考价" in deviated["confirmation_reason"]
    assert deviated["fee_kind"] == "etf"
    assert deviated["stamp_duty"] == 0.0
    assert deviated["commission"] == 0.2


def test_fund_preview_computes_exact_decimal_qty_and_reserved_redemption_shares(preview_ledger):
    rev = preview_ledger.snapshot().revision
    preview_ledger.apply(
        RecordEvent(
            dict(
                date=DAY,
                side="fund_buy",
                strategy="core",
                code="000051",
                qty=100,
                amount=200,
                nav=2.0,
                nav_date=DAY,
                subscription_fee={"kind": "rate", "value": 0.5},
            ),
            request_id=str(uuid4()),
            revision=rev,
        )
    )
    preview_ledger.apply(
        RecordEvent(
            dict(date=DAY, side="fund_redeem_pending", strategy="core", code="000051", qty=35),
            request_id=str(uuid4()),
            revision=preview_ledger.snapshot().revision,
        )
    )
    rev = preview_ledger.snapshot().revision

    buy_preview = preview_ledger.preview(
        EventPreviewQuery(
            payload={
                "side": "fund_buy",
                "strategy": "core",
                "code": "000051",
                "amount": 100.50,
                "nav": 2.5,
                "nav_date": DAY,
                "date": DAY,
                "subscription_fee": {"kind": "rate", "value": 0.5},
            },
            revision=rev,
        )
    )
    assert buy_preview["fund"]["estimated_qty"] == 40.0

    redeem_preview = preview_ledger.preview(
        EventPreviewQuery(
            payload={"side": "fund_redeem_pending", "strategy": "core", "code": "000051", "qty": 70, "date": DAY},
            revision=rev,
        )
    )
    assert redeem_preview["holding"]["held"] == 100.0
    assert redeem_preview["holding"]["available"] == 65.0
    assert redeem_preview["fund"]["expected_cash_date"]
    assert redeem_preview["valid"] is False
    assert "可用份额" in redeem_preview["validation_error"]


def test_custody_options_cash_adjust_and_edit_slice_preview(preview_ledger):
    cfg_path = portfolio_config.path_for(preview_ledger.path)
    cfg = portfolio_config.load(cfg_path)
    custody = deepcopy(CUSTODY_TEMPLATE)
    custody["products"] = {"fund:000051": "platform2"}
    cfg["trading_accounts"] = custody
    portfolio_config.save_config(cfg_path, cfg, portfolio_config.current_revision(cfg_path))

    rev = preview_ledger.snapshot().revision
    deposit_res = preview_ledger.preview(
        EventPreviewQuery(
            payload={"side": "fund_pending", "strategy": "core", "code": "000051", "date": DAY},
            revision=rev,
        )
    )
    assert deposit_res["custody"]["visible"] is True
    assert [opt["id"] for opt in deposit_res["custody"]["options"]] == ["platform1", "platform2"]
    assert deposit_res["custody"]["selected"] == "platform2"

    transfer_res = preview_ledger.preview(
        EventPreviewQuery(
            payload={"side": "custody_transfer", "kind": "fund", "trading_account": "platform1"},
            revision=rev,
        )
    )
    assert [opt["id"] for opt in transfer_res["custody"]["target_options"]] == ["platform2"]

    adjust_zero = preview_ledger.preview(
        EventPreviewQuery(
            payload={"side": "cash_adjust", "trading_account": "broker", "date": DAY},
            actual_cash=0.0,
            revision=rev,
        )
    )
    assert adjust_zero["cash_adjust"]["difference"] == 0.0
    assert "一致" in adjust_zero["validation_error"]

    first = preview_ledger.apply(
        RecordEvent(
            dict(date=DAY, side="deposit", strategy="core", trading_account="broker", amount=1000),
            request_id=str(uuid4()),
            revision=rev,
        )
    )
    edit_preview = preview_ledger.preview(
        EventPreviewQuery(
            payload={"side": "deposit", "strategy": "core", "trading_account": "broker", "amount": 500, "date": DAY},
            event_id=first["id"],
            revision=preview_ledger.snapshot().revision,
        )
    )
    assert edit_preview["valid"] is True
    assert edit_preview["owner_cash"] == 50000.0
    assert edit_preview["owner_cash_after"] == 50500.0


def test_http_event_preview_endpoint_returns_fee_and_validation(preview_ledger, monkeypatch):
    monkeypatch.setattr(dashboard, "ROOT", preview_ledger.path.parent.parent)
    monkeypatch.setattr(dashboard, "AUTH_DELAY", 0)
    monkeypatch.setenv("TRADE_DASHBOARD_PASSWORD", "pw")
    server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Basic " + base64.b64encode(b"trader:pw").decode(),
            "X-Trade-Request": "dashboard",
        }
        body = json.dumps(
            {
                "revision": preview_ledger.snapshot().revision,
                "payload": {"side": "sell", "strategy": "core", "code": "600519", "qty": 100, "price": 100, "date": DAY},
            }
        ).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/etf/event/preview",
            data=body,
            headers=headers,
        )
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode())
        assert data["fee_kind"] == "stock"
        assert data["stamp_duty"] == 5.0
        assert data["fee"] == 10.0
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_edit_preview_pre_custody_event_after_holding_transfer(tmp_path):
    """Pre-custody events retain unlocated cash during edit preview even after moving holdings/cash to core."""
    path = tmp_path / "etf_account.json"
    adapters = build_production_adapters(path, clock=FixedClock(date.fromisoformat(DAY)), calendar=WeekdayCalendar())
    ledger = PortfolioLedger.initialize(
        path,
        asof="2025-01-02",
        cash=5000.0,
        cash_allocations={"holding_area": 5000.0},
        positions=[{"code": "510300", "count": 100, "price": 1.0, "strategy": "core"}],
        adapters=adapters,
    )
    rev = ledger.snapshot().revision
    fund_ev = ledger.apply(
        RecordEvent(
            dict(date="2025-01-03", side="fund_buy", strategy="holding_area", code="000001", qty=1000, nav=1.0, amount=1000, nav_date="2025-01-03"),
            request_id=str(uuid4()),
            revision=rev,
        )
    )
    buy_ev = ledger.apply(
        RecordEvent(
            dict(date="2025-01-03", side="buy", strategy="holding_area", code="510300", qty=100, price=2.0, fee=0.0),
            request_id=str(uuid4()),
            revision=ledger.snapshot().revision,
        )
    )
    ledger.apply(
        RecordEvent(
            dict(date=DAY, side="assign", from_strategy="holding_area", strategy="core", kind="fund", code="000001", qty=1000),
            request_id=str(uuid4()),
            revision=ledger.snapshot().revision,
        )
    )
    ledger.apply(
        RecordEvent(
            dict(date=DAY, side="cash_transfer", from_strategy="holding_area", strategy="core", amount=3800.0),
            request_id=str(uuid4()),
            revision=ledger.snapshot().revision,
        )
    )

    cp = portfolio_config.path_for(path)
    cfg = portfolio_config.load(cp)
    cfg["trading_accounts"] = deepcopy(CUSTODY_TEMPLATE)
    portfolio_config.save_config(cp, cfg, portfolio_config.current_revision(cp))
    latest_rev = ledger.snapshot().revision

    fund_preview = ledger.preview(
        EventPreviewQuery(
            event_id=fund_ev["id"],
            payload={
                "side": "fund_buy",
                "strategy": "holding_area",
                "code": "000001",
                "date": "2025-01-03",
                "qty": 1000,
                "nav": 1.0,
                "amount": 1000,
                "nav_date": "2025-01-02",
                "_origin_trading_account": "unlocated",
            },
            revision=latest_rev,
        )
    )
    assert fund_preview["valid"] is True
    assert fund_preview["custody"]["selected"] == "unlocated"
    assert fund_preview["custody"]["selected_cash"] == 5000.0

    buy_preview = ledger.preview(
        EventPreviewQuery(
            event_id=buy_ev["id"],
            payload={
                "side": "buy",
                "strategy": "holding_area",
                "code": "510300",
                "date": "2025-01-03",
                "qty": 100,
                "price": 2.0,
                "fee": 0.0,
                "trading_account": "unlocated",
            },
            revision=latest_rev,
        )
    )
    assert buy_preview["valid"] is True
    assert buy_preview["custody"]["selected"] == "unlocated"
    assert buy_preview["custody"]["selected_cash"] == 4000.0


def test_preview_and_submit_report_the_same_validation_issue(preview_ledger):
    rev = preview_ledger.snapshot().revision
    cases = [
        ({"side": "buy", "strategy": "core", "code": "588000", "qty": 50, "price": 2, "date": DAY}, "qty"),
        ({"side": "buy", "strategy": "core", "code": "588000", "qty": 30000, "price": 2, "date": DAY}, "price"),
        ({"side": "sell", "strategy": "core", "code": "600519", "qty": 300, "price": 100, "date": DAY}, "qty"),
        ({"side": "assign", "from_strategy": "core", "strategy": "core", "code": "600519", "qty": 100, "date": DAY}, "strategy"),
        ({"side": "withdraw", "strategy": "core", "amount": 60000, "date": DAY}, "amount"),
    ]
    for payload, field in cases:
        preview = preview_ledger.preview(EventPreviewQuery(payload=payload, revision=rev))
        assert preview["valid"] is False, payload
        assert preview["validation_field"] == field, payload
        with pytest.raises(ValueError) as rejected:
            preview_ledger.apply(RecordEvent(dict(payload), request_id=str(uuid4()), revision=rev))
        assert str(rejected.value) == preview["validation_error"], payload
    assert preview_ledger.snapshot().revision == rev


def test_preview_and_submit_agree_on_ledger_placement_rules(preview_ledger, tmp_path):
    buy = {"side": "buy", "strategy": "core", "code": "588000", "qty": 100, "price": 2, "date": DAY}
    empty = PortfolioLedger.initialize(
        tmp_path / "empty" / "etf_account.json",
        asof="2025-01-04",
        adapters=build_production_adapters(
            tmp_path / "empty" / "etf_account.json",
            clock=FixedClock(date.fromisoformat(DAY)),
            calendar=WeekdayCalendar(),
        ),
    )
    first = empty.preview(EventPreviewQuery(payload=buy, revision=empty.snapshot().revision))
    assert first["valid"] is False and first["validation_error"] == "请先登记入金"
    with pytest.raises(ValueError, match="请先登记入金"):
        empty.apply(RecordEvent(dict(buy), request_id=str(uuid4()), revision=empty.snapshot().revision))

    rev = preview_ledger.snapshot().revision
    preview_ledger.apply(
        RecordEvent(dict(date=DAY, side="deposit", strategy="core", amount=1000), request_id=str(uuid4()), revision=rev)
    )
    rev = preview_ledger.snapshot().revision
    backdated = {**buy, "date": "2025-01-03"}
    late = preview_ledger.preview(EventPreviewQuery(payload=backdated, revision=rev))
    assert late["valid"] is False
    assert late["validation_field"] == "date"
    assert late["validation_error"] == "发生日期不能早于上笔流水"
    with pytest.raises(ValueError, match="发生日期不能早于上笔流水"):
        preview_ledger.apply(RecordEvent(dict(backdated), request_id=str(uuid4()), revision=rev))


def test_preview_fee_matches_recorded_trade_fee(preview_ledger):
    rev = preview_ledger.snapshot().revision
    payload = {"side": "sell", "strategy": "core", "code": "600519", "qty": 100, "price": 100, "date": DAY}
    preview = preview_ledger.preview(EventPreviewQuery(payload=payload, revision=rev))
    assert preview["valid"] is True
    event = preview_ledger.apply(RecordEvent(dict(payload), request_id=str(uuid4()), revision=rev))
    assert event["fee"] == preview["fee"] == 10.0
    assert event["commission"] == preview["commission"]
    assert event["stamp_duty"] == preview["stamp_duty"]


def test_edit_preview_fee_matches_replayed_correction(preview_ledger):
    rev = preview_ledger.snapshot().revision
    buy = preview_ledger.apply(
        RecordEvent(
            dict(date=DAY, side="buy", strategy="core", code="588000", qty=1000, price=2.0, fee=0.0),
            request_id=str(uuid4()),
            revision=rev,
        )
    )
    correction = dict(date=DAY, side="buy", strategy="core", code="588000", qty=1000, price=2.0)
    preview = preview_ledger.preview(
        EventPreviewQuery(payload=correction, event_id=buy["id"], revision=preview_ledger.snapshot().revision)
    )
    assert preview["valid"] is True
    assert preview["fee"] == 0.2
    corrected = preview_ledger.apply(
        EditEvent(buy["id"], correction, request_id=str(uuid4()), revision=preview_ledger.snapshot().revision)
    )
    assert corrected["fee"] == preview["fee"]
