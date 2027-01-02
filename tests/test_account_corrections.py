"""现金便捷划转、历史更正及收益口径的回归账例。"""
from datetime import date
from uuid import uuid4

import pytest

import portfolio_report
from src import portfolio_config
from src.portfolio_ledger import (
    CashRebalancePreviewQuery,
    DeleteSubscription,
    DeleteSubscriptionPreviewQuery,
    EditContextQuery,
    EditEvent,
    EventPreviewQuery,
    FILENAME,
    FixedClock,
    PortfolioLedger,
    RecordEvent,
    build_production_adapters,
)
from src.portfolio_ledger._store import read_ledger_raw, write_ledger_raw
from src.portfolio_ledger._valuation import asset_allocation


class _CloseFeed:
    def __init__(self, prices):
        self._prices = prices

    def close_prices(self, codes, asof):
        return self._prices


@pytest.fixture
def path(tmp_path, monkeypatch):
    monkeypatch.setattr("src.portfolio_ledger._ports.ShanghaiClock.today", lambda self: date(2025, 1, 7))
    ledger_path = tmp_path / "etf_account.json"
    adapters = build_production_adapters(
        ledger_path,
        clock=FixedClock(date(2025, 1, 7)),
        close_prices=_CloseFeed({"588000": 2}),
    )
    ledger = PortfolioLedger.initialize(
        ledger_path,
        asof="2025-01-02",
        cash=1000,
        positions=[dict(code="588000", count=1000, price=2, strategy="core")],
        cash_allocations={"core": 1000},
        budgets={"core": 1},
        targets={"588000": 1},
        adapters=adapters,
    )
    ledger.reconcile({"close"}, asof="2025-01-06")
    return ledger_path


def _record(path, side, **fields):
    ledger = PortfolioLedger(path)
    p = {"date": "2025-01-06", "side": side, "strategy": "core", **fields}
    return ledger.apply(RecordEvent(p, request_id=str(uuid4()), revision=ledger.snapshot().revision))


def _close(path, day, prices):
    ledger = PortfolioLedger(path, adapters=build_production_adapters(path, close_prices=_CloseFeed(prices)))
    return ledger.reconcile({"close"}, asof=day)


def _view(path):
    return PortfolioLedger(path).valuation().to_dict()


def test_asset_allocation_aggregates_products_and_keeps_pending_separate(path, monkeypatch):
    monkeypatch.setattr(
        "data_provider.fund_names.names_for",
        lambda codes: {"001821": "兴全天添益货币B", "588000": "测试混合基金"},
    )
    _record(path, "fund_buy", code="001821", qty=100, amount=100, nav=1, nav_date="2025-01-06")
    _record(path, "fund_buy", code="588000", qty=100, amount=100, nav=1, nav_date="2025-01-06")
    _record(path, "fund_pending", code="000051", amount=10, nav_date="2025-01-06", subscription_fee={"kind": "none", "value": 0})
    before = path.read_bytes()
    view = _view(path)
    assert view["asset_allocation"] == {"equity": 2000, "cash": 890, "mixed": 100}
    assert view["positions"][0]["asset_class"] == "equity"
    assert view["fund_positions"]["588000"]["asset_class"] == "mixed"
    assert view["fund_positions"]["001821"]["asset_class"] == "cash"
    assert sum(view["asset_allocation"].values()) + view["pending_fund_value"] == view["equity"]
    assert path.read_bytes() == before


def test_asset_allocation_uses_product_class_and_preserves_missing_values():
    config = {
        "core": [
            {"code": "518880", "asset_type": "gold", "etf_codes": ["159934"], "fund_codes": ["000001"]},
            {"code": "FUND:110020", "asset_type": "equity", "fund_codes": ["110020"]},
        ],
        "rotation": {"pool": [{"code": "511010", "group": "利率"}]},
    }
    view = {
        "cash": 50,
        "positions": [
            {"code": "159934", "kind": "etf", "market_value": 100},
            {"code": "511010", "kind": "etf", "market_value": 200},
            {"code": "600519", "kind": "stock", "market_value": 300},
            {"code": "999999", "kind": "other", "market_value": 40},
        ],
        "fund_positions": {
            code: {"code": code, "market_value": value}
            for code, value in [("000001", 10), ("110020", 20), ("001821", 30), ("111111", None)]
        },
    }
    names = {"001821": "测试货币基金", "111111": "测试债券基金"}
    assert asset_allocation(config, view, names) == {"equity": 320, "bond": None, "commodity": 110, "cash": 80, "unknown": 40}
    config["core"].pop()
    names["110020"] = "易方达沪深300ETF联接A"
    assert asset_allocation(config, view, names)["equity"] == 320
    config["core"].append({"code": "518880", "asset_type": "bond", "etf_codes": ["159934"]})
    asset_allocation(config, view, names)
    assert view["positions"][0]["asset_class"] == "unknown"


def test_same_day_deposit_keeps_known_prices_and_profit(path):
    _close(path, "2025-01-06", {"588000": 3})
    before = _view(path)
    _record(path, "deposit", amount=100)
    after = _view(path)
    assert after["equity"] == before["equity"] + 100
    assert after["pnl"] == before["pnl"] == 1000
    _close(path, "2025-01-06", {"588000": 3})
    assert _view(path)["performance"]["nav"] == pytest.approx(4 / 3)


def test_same_day_fee_change_does_not_erase_other_holdings_prices(path):
    _close(path, "2025-01-06", {"588000": 3})
    _record(path, "dividend", amount=10)
    assert _view(path)["pnl"] == 1010


def test_trade_price_does_not_revalue_old_shares_on_page(path):
    _close(path, "2025-01-06", {"588000": 3})
    _record(path, "buy", qty=100, price=4, fee=1, code="588000")
    view = _view(path)
    assert view["positions"][0]["close"] == 3
    assert view["equity"] == 3899
    assert view["pnl"] == 899
    assert view["valuation"]["date"] == "2025-01-06"


def test_new_code_without_same_day_price_is_pending_not_valued_at_trade(path):
    _record(path, "buy", qty=100, price=3, fee=1, code="510300")
    view = _view(path)
    assert view["equity"] is None and view["pnl"] is None
    assert view["valuation"]["missing"] == ["510300"]
    assert next(r for r in view["positions"] if r["code"] == "510300")["close"] is None
    assert view["cash"] == 699
    assert "待估值" in portfolio_report._render_summary(PortfolioLedger(path).valuation())


def test_cash_transfer_is_internal_and_hits_both_strategy_histories(path):
    before = _view(path)
    event = _record(path, "cash_transfer", from_strategy="core", amount=300, **{"strategy": "rotation"})
    view = _view(path)
    assert view["cash_by_strategy"]["core"] == 700
    assert view["cash_by_strategy"]["rotation"] == 300
    assert view["equity"] == before["equity"] and view["pnl"] == before["pnl"]
    assert view["history"] == before["history"]
    assert all(any(r["id"] == event["id"] for r in s["trades"]) for s in view["strategies"][:2])


def edit_payload(event, **fields):
    values = {k: v for k, v in event.items() if k not in {"request", "id", "transfer_price", "valuation_prices"}}
    return {**values, **fields}


def test_edit_replays_history_keeps_audit_and_is_idempotent(path):
    original = _record(path, "sell", code="588000", qty=100, price=3, fee=1)
    _record(path, "dividend", amount=10)
    ledger = PortfolioLedger(path)
    cmd = EditEvent(original["id"], edit_payload(original, price=4, fee=2), request_id=str(uuid4()), revision=ledger.snapshot().revision)
    result = ledger.apply(cmd)
    ledger.apply(cmd)
    state = read_ledger_raw(path)
    assert result["id"] == original["id"] and result["price"] == 4
    assert len(state["events"]) == 5 and len(state["event_edits"]) == 1
    assert state["event_edits"][0]["before"]["price"] == 3
    assert _view(path)["cash"] == 1408


def test_edit_rejects_later_insufficient_cash_without_writing(path):
    funding = _record(path, "deposit", amount=1000)
    _record(path, "buy", code="588000", qty=500, price=3, fee=1)
    before = path.read_bytes()
    ledger = PortfolioLedger(path)
    with pytest.raises(ValueError, match="第5笔"):
        ledger.apply(EditEvent(funding["id"], edit_payload(funding, amount=1), request_id=str(uuid4()), revision=ledger.snapshot().revision))
    assert path.read_bytes() == before


def test_delete_confirmed_subscription_replays_cash_shares_and_keeps_audit(path, monkeypatch):
    keep = _record(path, "fund_buy", code="019736", qty=38, amount=50, nav=1.31, nav_date="2025-01-06")
    ledger = PortfolioLedger(path)
    original_payload = dict(date="2025-01-06", side="fund_pending", strategy="core", code="019736", amount=10, nav_date="2025-01-06", subscription_fee={"kind": "none", "value": 0})
    original_req = str(uuid4())
    debit = ledger.apply(RecordEvent(original_payload, request_id=original_req, revision=ledger.snapshot().revision))
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda code, day: (day, 1.312) if day == "2025-01-06" else None)
    assert ledger.reconcile({"funds"}, asof="2025-01-07").funds["confirmed"] == [debit["id"]]
    confirmation = ledger.snapshot().events[-1]
    assert confirmation["qty"] == 7.62
    before = ledger.snapshot("2025-01-07")
    assert before.raw["cash_by_strategy"]["core"] == before.raw["custody_cash"]["unlocated"] == 940
    assert before.fund_positions["019736"]["qty"] == pytest.approx(45.62)

    req_id = str(uuid4())
    before_preview = path.read_bytes()
    assert ledger.preview(DeleteSubscriptionPreviewQuery(confirmation["id"], before.revision)) == {"can_delete": True}
    assert path.read_bytes() == before_preview
    del_cmd = DeleteSubscription(confirmation["id"], request_id=req_id, revision=before.revision)
    deletion = ledger.apply(del_cmd)
    assert deletion["events"] == [debit, confirmation]
    assert ledger.apply(del_cmd) == deletion
    state = read_ledger_raw(path)
    assert state["events"][3:] == [keep] and state["subscription_deletions"] == [deletion]
    after = ledger.snapshot("2025-01-07")
    assert after.raw["cash"] == after.raw["cash_by_strategy"]["core"] == after.raw["custody_cash"]["unlocated"] == 950
    assert after.raw["pending_fund_value"] == 0
    assert after.fund_positions["019736"]["qty"] == 38
    assert after.fund_positions["019736"]["nav"] == 1.31
    with pytest.raises(ValueError, match="原申购已删除"):
        ledger.apply(RecordEvent(original_payload, request_id=original_req, revision=after.revision))


@pytest.mark.parametrize("side", ["fund_buy", "fund_pending"])
def test_delete_single_subscription_from_ledger(path, side):
    fields = {"qty": 7.62, "nav": 1.312} if side == "fund_buy" else {"subscription_fee": {"kind": "none", "value": 0}}
    ledger = PortfolioLedger(path)
    before = ledger.snapshot().revision
    entry = _record(path, side, code="019736", amount=10, nav_date="2025-01-06", **fields)
    ledger.apply(DeleteSubscription(entry["id"], request_id=str(uuid4()), revision=ledger.snapshot().revision))
    after = ledger.snapshot("2025-01-07")
    assert len(after.events) == 3 and after.revision != before
    assert after.raw["cash"] == 1000 and after.raw["pending_fund_value"] == 0 and not after.fund_positions


def test_delete_subscription_rejects_dependent_redemption_atomically(path):
    entry = _record(path, "fund_buy", code="019736", qty=100, amount=100, nav=1, nav_date="2025-01-06")
    _record(path, "fund_redeem_pending", code="019736", qty=80)
    before = path.read_bytes()
    ledger = PortfolioLedger(path)
    rev = ledger.snapshot().revision
    with pytest.raises(ValueError, match="删除申购会使第5笔流水"):
        ledger.preview(DeleteSubscriptionPreviewQuery(entry["id"], rev))
    with pytest.raises(ValueError, match="删除申购会使第5笔流水"):
        ledger.apply(DeleteSubscription(entry["id"], request_id=str(uuid4()), revision=rev))
    assert path.read_bytes() == before


def test_delete_pending_while_nav_fetch_is_in_progress(path, monkeypatch):
    entry = _record(path, "fund_pending", code="019736", amount=10, nav_date="2025-01-06", subscription_fee={"kind": "none", "value": 0})
    ledger = PortfolioLedger(path)

    def fetch(code, day):
        ledger.apply(DeleteSubscription(entry["id"], request_id=str(uuid4()), revision=ledger.snapshot().revision))
        return day, 1.312

    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", fetch)
    assert ledger.reconcile({"funds"}, asof="2025-01-07").funds.get("confirmed", []) == []
    assert len(ledger.snapshot().events) == 3


def test_edit_rejects_later_overselling_and_stale_revision(path):
    first = _record(path, "sell", code="588000", qty=500, price=3, fee=1)
    ledger = PortfolioLedger(path)
    stale_rev = ledger.snapshot().revision
    _record(path, "sell", code="588000", qty=500, price=3, fee=1)
    with pytest.raises(ValueError, match="账户已更新"):
        ledger.apply(EditEvent(first["id"], edit_payload(first, qty=600), request_id=str(uuid4()), revision=stale_rev))
    before = path.read_bytes()
    with pytest.raises(ValueError, match="第5笔"):
        ledger.apply(EditEvent(first["id"], edit_payload(first, qty=600), request_id=str(uuid4()), revision=ledger.snapshot().revision))
    assert path.read_bytes() == before


def test_edit_invalidates_nav_and_old_plans_but_preserves_close_price(path):
    first = _record(path, "sell", code="588000", qty=100, price=3, fee=1)
    _close(path, "2025-01-06", {"588000": 3})
    state = read_ledger_raw(path)
    state["rotation_signal"] = {"date": "2025-01-06"}
    write_ledger_raw(path, state)
    ledger = PortfolioLedger(path)
    ledger.apply(EditEvent(first["id"], edit_payload(first, fee=2), request_id=str(uuid4()), revision=ledger.snapshot().revision))
    view = _view(path)
    assert view["history"][-1]["nav"] is None
    assert view["positions"][0]["close"] == 3
    assert view["valuation"]["date"] == "2025-01-06"
    assert "更正" in read_ledger_raw(path)["rotation_signal"]["issues"]


def test_edit_context_uses_balance_before_original_sale(path):
    first = _record(path, "sell", code="588000", qty=1000, price=3, fee=1)
    ledger = PortfolioLedger(path)
    context = ledger.preview(EditContextQuery(first["id"], ledger.snapshot().revision))
    assert context["strategy_positions"][0]["count"] == 1000
    assert context["cash"] == 1000


def test_all_history_can_be_edited_beyond_twenty_rows(path):
    for _ in range(22):
        _record(path, "deposit", amount=1)
    assert len(_view(path)["trades"]) == 25


def test_cash_transfer_rejects_overdraft_and_same_strategy(path):
    before = path.read_bytes()
    for fields in ({"amount": 1001, "strategy": "quality"}, {"amount": 1, "strategy": "core"}):
        with pytest.raises(ValueError):
            _record(path, "cash_transfer", from_strategy="core", **fields)
        assert path.read_bytes() == before


def test_edit_cash_transfer_and_allocation(path):
    first = _record(path, "cash_transfer", from_strategy="core", strategy="quality", amount=200)
    ledger = PortfolioLedger(path)
    ledger.apply(EditEvent(first["id"], edit_payload(first, amount=300), request_id=str(uuid4()), revision=ledger.snapshot().revision))
    assert _view(path)["cash_by_strategy"]["quality"] == 300
    allocation = _record(path, "cash_assign", cash_allocations={"core": 500, "quality": 500})
    ledger.apply(
        EditEvent(
            allocation["id"],
            edit_payload(allocation, cash_allocations={"core": 400, "rotation": 100, "quality": 500}),
            request_id=str(uuid4()),
            revision=ledger.snapshot().revision,
        )
    )
    assert _view(path)["cash_by_strategy"]["rotation"] == 100


def test_edit_preserves_future_transfer_valuation_and_rejects_conflicting_retry(path):
    first = _record(path, "deposit", amount=100)
    transfer = _record(path, "assign", from_strategy="core", strategy="rotation", code="588000", qty=100)
    ledger = PortfolioLedger(path)
    req_id = str(uuid4())
    rev = ledger.snapshot().revision
    ledger.apply(EditEvent(first["id"], edit_payload(first, amount=200), request_id=req_id, revision=rev))
    assert ledger.snapshot().events[-1] == transfer
    with pytest.raises(ValueError, match="内容不一致"):
        ledger.apply(EditEvent(first["id"], edit_payload(first, amount=300), request_id=req_id, revision=rev))


def test_edit_replays_same_day_close_and_next_day_availability(path):
    purchase = _record(path, "buy", code="510300", qty=100, price=3, fee=0)
    transfer = _record(path, "assign", from_strategy="core", strategy="rotation", code="510300", qty=100)
    assert transfer["transfer_price"] == 3
    _close(path, "2025-01-06", {"588000": 2, "510300": 4})
    sale = _record(path, "sell", date="2025-01-07", strategy="rotation", code="510300", qty=100, price=5, fee=0)
    ledger = PortfolioLedger(path)
    ledger.apply(EditEvent(purchase["id"], edit_payload(purchase, price=3.5), request_id=str(uuid4()), revision=ledger.snapshot().revision))

    snap = ledger.snapshot("2025-01-07")
    assert list(snap.events[-2:]) == [transfer, sale]
    assert snap.events[-3]["id"] == purchase["id"]

    def position_before(event):
        view = ledger.preview(EditContextQuery(event["id"], snap.revision))
        return next(row for row in view["strategy_positions"] if row["code"] == "510300")

    before_transfer = position_before(transfer)
    before_sale = position_before(sale)
    assert (before_transfer["avail_count"], before_transfer["close"]) == (0, 4)
    assert (before_sale["avail_count"], before_sale["close"]) == (100, 4)
    assert snap.raw["cash_by_strategy"] == {"core": 650, "rotation": 500, "quality": 0, "holding_area": 0}
    assert snap.raw["strategy_pnl"] == {"core": -50, "rotation": 200, "quality": 0, "holding_area": 0}


def test_fund_assignment_preserves_account_value_and_moves_future_pnl(path):
    _record(path, "cash_transfer", from_strategy="core", strategy="holding_area", amount=500)
    purchase = _record(path, "fund_buy", strategy="holding_area", code="110020", qty=375.78, amount=300, nav=1.1, nav_date="2025-01-06")
    before = _view(path)
    ledger = PortfolioLedger(path)
    req_id = str(uuid4())
    move_cmd = RecordEvent(
        dict(date="2025-01-06", side="assign", kind="fund", code="110020", qty=100.125, from_strategy="holding_area", strategy="core"),
        request_id=req_id,
        revision=before["revision"],
    )
    move = ledger.apply(move_cmd)
    assert ledger.apply(move_cmd) == move
    assert move["transfer_price"] == 1.1
    assert move["kind"] == "fund"

    after = _view(path)
    for key in ("cash_by_strategy", "equity", "pnl", "history", "strategy_pnl", "fund_positions"):
        assert after[key] == before[key]
    assert after["strategy_navs"] == pytest.approx(before["strategy_navs"])
    assert after["strategy_fund_positions"]["core"]["110020"]["qty"] == 100.125
    assert after["strategy_fund_positions"]["holding_area"]["110020"]["qty"] == 275.655
    assert all(
        any(row["id"] == move["id"] for row in strategy["trades"])
        for strategy in after["strategies"]
        if strategy["id"] in {"core", "holding_area"}
    )

    state = read_ledger_raw(path)
    state["fund_navs"] = {"110020": {"2025-01-07": 1.3}}
    write_ledger_raw(path, state)
    after_repricing = ledger.snapshot("2025-01-07")
    assert after_repricing.raw["strategy_pnl"]["core"] == 20.02
    assert after_repricing.raw["strategy_pnl"]["holding_area"] == 168.49
    state.pop("fund_navs")
    write_ledger_raw(path, state)

    context = ledger.preview(EditContextQuery(move["id"], ledger.snapshot().revision))
    assert context["strategy_fund_positions"]["holding_area"]["110020"]["qty"] == 375.78
    original = path.read_bytes()
    with pytest.raises(ValueError, match="第6笔"):
        ledger.apply(EditEvent(purchase["id"], edit_payload(purchase, qty=100), request_id=str(uuid4()), revision=ledger.snapshot().revision))
    assert path.read_bytes() == original
    ledger.apply(EditEvent(move["id"], edit_payload(move, qty=375.78), request_id=str(uuid4()), revision=ledger.snapshot().revision))
    edited = _view(path)
    assert edited["strategy_fund_positions"]["core"]["110020"]["qty"] == 375.78
    assert "holding_area" not in edited["strategy_fund_positions"]
    assert edited["strategy_pnl"] == before["strategy_pnl"]


def test_fund_assignment_preserves_total_value_when_shares_split_a_cent(path):
    _record(path, "fund_buy", code="110020", qty=10.01, amount=10.01, nav=1, nav_date="2025-01-06")
    before = _view(path)
    _record(path, "assign", kind="fund", code="110020", qty=5.005, from_strategy="core", strategy="holding_area")
    after = _view(path)
    assert after["equity"] == before["equity"]
    assert after["fund_positions"]["110020"]["market_value"] == 10.01
    assert after["strategy_pnl"] == before["strategy_pnl"]


def test_fund_assignment_checks_confirmed_shares_scope_and_valuation(path):
    _record(path, "fund_buy", code="110020", qty=25.78, amount=25.78)
    _record(path, "fund_pending", code="000051", amount=10, nav_date="2025-01-06", subscription_fee={"kind": "none", "value": 0})
    ledger = PortfolioLedger(path)
    base_payload = dict(date="2025-01-06", side="assign", kind="fund", code="110020", qty=25.78, from_strategy="core", strategy="holding_area")
    with pytest.raises(ValueError, match="单位净值"):
        ledger.apply(RecordEvent(base_payload, request_id=str(uuid4()), revision=ledger.snapshot().revision))
    state = read_ledger_raw(path)
    state["fund_navs"] = {"110020": {"2025-01-06": 1}}
    write_ledger_raw(path, state)
    before = path.read_bytes()
    for fields, error in [
        ({"qty": 25.790001}, "份额超过长期配置持仓"),
        ({"qty": 1.0000001}, "六位小数"),
        ({"strategy": "rotation"}, "配置"),
        ({"code": "000051"}, "暂无此代码的已确认持仓"),
        ({"from_strategy": "holding_area"}, "不同"),
    ]:
        with pytest.raises(ValueError, match=error):
            ledger.apply(RecordEvent({**base_payload, **fields}, request_id=str(uuid4()), revision=ledger.snapshot().revision))
        assert path.read_bytes() == before

    _record(path, "buy", code="110020", qty=100, price=1, fee=0)
    _record(path, "assign", code="110020", qty=100, from_strategy="core", strategy="rotation")
    view = _view(path)
    assert view["strategy_fund_positions"]["core"]["110020"]["qty"] == 25.78
    assert any(row["strategy"] == "rotation" and row["code"] == "110020" for row in view["strategy_positions"])


def test_edit_cannot_cross_neighbor_dates(path):
    first = _record(path, "deposit", amount=100, date="2025-01-05")
    _record(path, "dividend", amount=1, date="2025-01-06")
    ledger = PortfolioLedger(path)
    with pytest.raises(ValueError, match="相邻流水"):
        ledger.apply(EditEvent(first["id"], edit_payload(first, date="2025-01-07"), request_id=str(uuid4()), revision=ledger.snapshot().revision))


def test_correction_api_context_and_edit_are_authenticated_and_idempotent(path, monkeypatch):
    import base64
    from http.server import ThreadingHTTPServer
    import json
    import threading
    import urllib.error
    import urllib.request
    from unittest.mock import Mock
    import dashboard

    # Verify dispatch without leaving a market-data worker running beyond the fixture.
    rebuild = Mock()
    monkeypatch.setattr(dashboard.HISTORY, "start", rebuild)
    original = _record(path, "deposit", amount=100)
    monkeypatch.setattr(dashboard, "ROOT", path.parent)
    data = path.parent / "data"
    data.mkdir(exist_ok=True)
    path.rename(data / FILENAME)
    portfolio_config.path_for(path).rename(data / "etf_config.json")
    api_path = data / FILENAME
    monkeypatch.setenv("TRADE_DASHBOARD_PASSWORD", "test-password")
    monkeypatch.setattr(dashboard, "AUTH_DELAY", 0)
    server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    headers = {
        "Content-Type": "application/json",
        "X-Trade-Request": "dashboard",
        "Authorization": "Basic " + base64.b64encode(b"trader:test-password").decode(),
    }

    def post(route, value, request_headers=headers):
        request = urllib.request.Request(url + route, data=json.dumps(value).encode(), headers=request_headers)
        with urllib.request.urlopen(request) as response:
            return json.load(response)

    try:
        with pytest.raises(urllib.error.HTTPError) as denied:
            post("/api/etf/event/context", {}, {"Content-Type": "application/json"})
        assert denied.value.code == 401
        api_ledger = PortfolioLedger(api_path)
        context = post("/api/etf/event/context", {"event_id": original["id"], "revision": api_ledger.snapshot().revision})
        assert context["cash"] == 1000
        plan = post("/api/etf/cash/rebalance", {"revision": api_ledger.snapshot().revision})
        assert plan["cash_allocations"]["core"] == 1100
        change = {"event_id": original["id"], "request_id": str(uuid4()), "revision": api_ledger.snapshot().revision, **edit_payload(original, amount=200)}
        assert post("/api/etf/event/edit", change) == {"ok": True}
        rebuild.assert_called_with(api_path, changed=True)
        assert post("/api/etf/event/edit", change) == {"ok": True}
        assert _view(api_path)["cash"] == 1200
        subscription = _record(api_path, "fund_buy", code="019736", qty=7.62, amount=10, nav=1.312, nav_date="2025-01-06")
        delete_route = "/api/etf/event/delete-subscription"
        deletion = {"request_id": str(uuid4()), "event_id": subscription["id"], "revision": api_ledger.snapshot().revision}
        with pytest.raises(urllib.error.HTTPError) as denied:
            post(delete_route, deletion, {"Content-Type": "application/json"})
        assert denied.value.code == 401
        assert post(delete_route, deletion) == post(delete_route, deletion) == {"ok": True}
        assert _view(api_path)["cash"] == 1200
        classified = {"revision": _view(api_path)["config_revision"], "kind": "listed", "code": "588000", "asset_class": "commodity"}
        raw_bytes = api_path.read_bytes()
        assert post("/api/etf/asset/classify", classified) == {"ok": True}
        assert _view(api_path)["positions"][0]["asset_class"] == "commodity"
        assert api_path.read_bytes() == raw_bytes
    finally:
        server.shutdown()
        server.server_close()


def rebalance(path, budgets):
    portfolio_config.set_budgets(path, budgets)
    before = path.read_bytes()
    ledger = PortfolioLedger(path)
    plan = ledger.preview(CashRebalancePreviewQuery(ledger.snapshot().revision))
    assert path.read_bytes() == before
    return plan


def test_cash_rebalance_fills_all_strategy_gaps_and_changes_no_holdings(path):
    plan = rebalance(path, {"core": 0.8, "rotation": 0.1, "quality": 0.1})
    assert plan["cash_allocations"] == {"core": 400, "rotation": 300, "quality": 300, "holding_area": 0}
    assert plan["shortfall"] == 0
    assert {row["id"]: row["deviation"] for row in plan["rows"]} == {"core": 0, "rotation": 0, "quality": 0, "holding_area": None}
    before = _view(path)
    _record(path, "cash_assign", cash_allocations=plan["cash_allocations"])
    after = _view(path)
    assert after["positions"] == before["positions"]
    assert after["equity"] == before["equity"] and after["pnl"] == before["pnl"]
    assert {s["id"]: s["deviation"] for s in after["strategies"]} == {"core": 0, "rotation": 0, "quality": 0, "holding_area": None}


def test_cash_rebalance_cannot_sell_overweight_holdings_and_distributes_shortfall(path):
    plan = rebalance(path, {"core": 0.5, "rotation": 0.3, "quality": 0.2})
    assert plan["cash_allocations"] == {"core": 0, "rotation": 600, "quality": 400, "holding_area": 0}
    assert plan["shortfall"] == 500
    assert plan["rows"][0]["holding_overweight"]
    assert [r["deviation"] for r in plan["rows"][:3]] == [500, -300, -200]


def test_cash_rebalance_allocates_to_cents_without_losing_money(path):
    plan = rebalance(path, {"core": 0.5, "rotation": 1 / 3, "quality": 1 / 6})
    assert plan["cash_allocations"] == {"core": 0, "rotation": 666.67, "quality": 333.33, "holding_area": 0}
    assert sum(round(r["after_cash"] * 100) for r in plan["rows"]) == 100000


def test_cash_shortfall_explains_assets_outside_strategy_budgets(path):
    _record(path, "assign", code="588000", qty=300, from_strategy="core", strategy="holding_area")
    plan = rebalance(path, {"core": 0.7, "rotation": 0.1, "quality": 0.1})
    assert (plan["required_cash"], plan["available_cash"], plan["shortfall"]) == (1300, 1000, 300)
    assert sum(round(row["deviation"] * 100) for row in plan["rows"] if row["deviation"] is not None) == -30000


def test_holding_area_sale_and_legacy_unassigned_cash_fund_strategy_budgets(path):
    _record(path, "assign", code="588000", qty=100, from_strategy="core", strategy="holding_area")
    _record(path, "sell", code="588000", qty=100, price=2, fee=0, strategy="holding_area")
    _record(path, "cash_assign", cash_allocations={"core": 900})
    state = read_ledger_raw(path)
    state["events"][-1]["cash_allocations"].update(holding_area=200, unassigned=100)
    write_ledger_raw(path, state)
    before = _view(path)
    assert before["cash_by_strategy"]["holding_area"] == 300
    assert "unassigned" not in before["cash_by_strategy"]
    plan = rebalance(path, {"core": 0.8, "rotation": 0.1})
    assert plan["cash_allocations"] == {"core": 600, "rotation": 300, "quality": 0, "holding_area": 300}
    plan = rebalance(path, {"core": 0.8, "rotation": 0.2})
    assert plan["cash_allocations"]["holding_area"] == 0
    _record(path, "cash_assign", cash_allocations=plan["cash_allocations"])
    after = _view(path)
    assert after["cash_by_strategy"]["rotation"] == 600
    assert (after["equity"], after["pnl"], after["positions"]) == (before["equity"], before["pnl"], before["positions"])


def test_cash_rebalance_preserves_cash_of_unconfigured_strategy(path):
    _record(path, "cash_assign", cash_allocations={"core": 800, "quality": 200})
    plan = rebalance(path, {"core": 0.8, "rotation": 0.1})
    assert plan["cash_allocations"] == {"core": 400, "rotation": 300, "quality": 200, "holding_area": 100}
    assert plan["rows"][-1]["after_cash"] == 100


def test_cash_rebalance_requires_full_valuation_and_current_revision(path):
    ledger = PortfolioLedger(path)
    stale = ledger.snapshot().revision
    _record(path, "buy", code="510300", qty=100, price=3, fee=0)
    with pytest.raises(ValueError, match="账户已更新"):
        ledger.preview(CashRebalancePreviewQuery(stale))
    with pytest.raises(ValueError, match="待估值"):
        ledger.preview(CashRebalancePreviewQuery(ledger.snapshot().revision))


def test_external_fund_buy_moves_before_anchor_and_deletes_cleanly(path):
    ledger = PortfolioLedger(path)
    before = ledger.snapshot("2025-01-07")
    target = _record(
        path,
        "fund_buy",
        date="2025-01-06",
        strategy="holding_area",
        code="163406",
        amount=600,
        qty=300,
        nav=2,
        nav_date="2025-01-06",
        funding="external",
    )
    after_buy = ledger.snapshot("2025-01-07")
    assert after_buy.raw["cash"] == before.raw["cash"]
    assert after_buy.raw["cash_by_strategy"]["holding_area"] == 0.0
    assert after_buy.raw["strategy_pnl"]["holding_area"] == 0.0

    rev = after_buy.revision
    ctx = ledger.preview(EditContextQuery(target["id"], rev))
    assert ctx["min_date"] == "1990-12-19"

    payload = {
        "side": "fund_buy",
        "strategy": "holding_area",
        "code": "163406",
        "date": "2024-12-20",
        "amount": 600,
        "qty": 300,
        "nav": 2,
        "nav_date": "2024-12-20",
        "funding": "external",
    }
    preview = ledger.preview(EventPreviewQuery(event_id=target["id"], payload=payload, revision=rev))
    assert preview["valid"] is True
    assert preview["cash_delta"] == 0.0

    after_event = ledger.apply(EditEvent(target["id"], payload, request_id=str(uuid4()), revision=rev))
    assert after_event["date"] == "2024-12-20"
    assert after_event["funding"] == "external"
    raw = read_ledger_raw(path)
    assert raw["history_pending"] is True
    assert raw["events"][0]["id"] == target["id"]

    after_move = ledger.snapshot("2025-01-07")
    assert after_move.raw["cash"] == before.raw["cash"]
    assert after_move.raw["strategy_pnl"]["holding_area"] == 0.0
    assert after_move.fund_positions["163406"]["qty"] == 300.0

    ledger.apply(DeleteSubscription(target["id"], request_id=str(uuid4()), revision=after_move.revision))
    after_delete = ledger.snapshot("2025-01-07")
    assert after_delete.raw["cash"] == before.raw["cash"]
    assert not after_delete.fund_positions


def test_external_listed_buy_skips_cash_and_tracks_fee_pnl(path):
    ledger = PortfolioLedger(path)
    before = ledger.snapshot("2025-01-07")
    assert before.raw["cash_by_strategy"]["rotation"] == 0.0
    preview = ledger.preview(
        EventPreviewQuery(
            payload={
                "side": "buy",
                "strategy": "rotation",
                "code": "510300",
                "date": "2025-01-06",
                "qty": 100,
                "price": 5.0,
                "fee": 5.0,
                "funding": "external",
            },
            revision=before.revision,
        )
    )
    assert preview["valid"] is True
    assert preview["cash_delta"] == 0.0
    _record(
        path,
        "buy",
        date="2025-01-06",
        strategy="rotation",
        code="510300",
        qty=100,
        price=5.0,
        fee=5.0,
        funding="external",
    )
    after = ledger.snapshot("2025-01-07")
    assert after.raw["cash"] == before.raw["cash"]
    assert after.raw["cash_by_strategy"]["rotation"] == 0.0
    assert after.raw["strategy_pnl"]["rotation"] == -5.0


def test_external_fund_pending_confirm_edit_and_void(path, monkeypatch):
    monkeypatch.setattr("data_provider.fund_nav.latest_fund_nav", lambda code, day: (day, 2.0))
    ledger = PortfolioLedger(path)
    before = ledger.snapshot("2025-01-07")
    order = _record(
        path,
        "fund_pending",
        date="2025-01-06",
        strategy="holding_area",
        code="163406",
        amount=400,
        nav_date="2025-01-06",
        subscription_fee={"kind": "none", "value": 0},
        funding="external",
    )
    assert ledger.snapshot("2025-01-07").raw["cash"] == before.raw["cash"]
    ledger.reconcile({"funds"}, asof="2025-01-07")
    confirm = next(row for row in read_ledger_raw(path)["events"] if row["side"] == "fund_confirm")
    rev = ledger.snapshot().revision
    ctx = ledger.preview(EditContextQuery(confirm["id"], rev))
    assert ctx["min_date"] == "1990-12-19"
    assert ctx["event"]["funding"] == "external"
    ledger.apply(
        EditEvent(
            confirm["id"],
            {
                "side": "fund_confirm",
                "strategy": "holding_area",
                "code": "163406",
                "date": confirm["date"],
                "subscription_date": "2024-12-28",
                "amount": 400,
                "qty": confirm["qty"],
                "nav": 2.0,
                "nav_date": "2024-12-28",
                "funding": "external",
            },
            request_id=str(uuid4()),
            revision=rev,
        )
    )
    assert next(row for row in read_ledger_raw(path)["events"] if row["id"] == order["id"])["date"] == "2024-12-28"
    assert ledger.snapshot("2025-01-07").raw["cash"] == before.raw["cash"]

    # Voiding an external pending subscription must also leave cash untouched.
    void_order = _record(
        path,
        "fund_pending",
        date="2025-01-07",
        strategy="holding_area",
        code="001821",
        amount=300,
        nav_date="2025-01-07",
        subscription_fee={"kind": "none", "value": 0},
        funding="external",
    )
    _record(path, "fund_void", date="2025-01-07", strategy="holding_area", code="001821", voided_pending_id=void_order["id"])
    after_void = ledger.snapshot("2025-01-07")
    assert after_void.raw["cash"] == before.raw["cash"]
    assert after_void.raw["cash_by_strategy"]["holding_area"] == 0.0
    assert "001821" not in after_void.raw["fund_pending"]


def test_external_funding_rejects_invalid_sides_and_values(path):
    with pytest.raises(ValueError, match="仅买入或申购"):
        _record(path, "sell", code="588000", qty=100, price=2, fee=0, funding="external")
    with pytest.raises(ValueError, match="资金来源无效"):
        _record(
            path,
            "fund_buy",
            date="2025-01-06",
            strategy="holding_area",
            code="163406",
            amount=100,
            qty=50,
            nav=2,
            nav_date="2025-01-06",
            funding="card",
        )


def test_edit_fund_buy_switches_cash_to_external_and_backdates(path):
    ledger = PortfolioLedger(path)
    _record(path, "deposit", date="2025-01-06", amount=500, strategy="holding_area")
    target = _record(
        path,
        "fund_buy",
        date="2025-01-06",
        strategy="holding_area",
        code="163406",
        amount=500,
        qty=250,
        nav=2,
        nav_date="2025-01-06",
    )
    rev = ledger.snapshot().revision
    payload = {
        "side": "fund_buy",
        "strategy": "holding_area",
        "code": "163406",
        "date": "2025-01-03",
        "amount": 500,
        "qty": 250,
        "nav": 2,
        "nav_date": "2025-01-03",
    }
    cash_preview = ledger.preview(EventPreviewQuery(event_id=target["id"], payload=payload, revision=rev))
    assert cash_preview["valid"] is False
    assert "现金不足" in cash_preview["validation_error"]
    ext_preview = ledger.preview(EventPreviewQuery(event_id=target["id"], payload={**payload, "funding": "external"}, revision=rev))
    assert ext_preview["valid"] is True
    assert ext_preview["cash_delta"] == 0.0
    ledger.apply(EditEvent(target["id"], {**payload, "funding": "external"}, request_id=str(uuid4()), revision=rev))
    after = ledger.snapshot("2025-01-07")
    assert after.raw["cash_by_strategy"]["holding_area"] == 500.0
    assert after.fund_positions["163406"]["date"] == "2025-01-03"


def test_same_day_external_fund_buys_use_pre_trade_nav(path):
    ledger = PortfolioLedger(path)
    before = ledger.snapshot("2025-01-07")
    # Two same-day external buys whose amount != qty * nav (e.g. fee or historical cost).
    _record(
        path,
        "fund_buy",
        date="2025-01-06",
        strategy="holding_area",
        code="006567",
        amount=1200.0,
        qty=400.0,
        nav=2.9,
        nav_date="2025-01-06",
        funding="external",
    )
    _record(
        path,
        "fund_buy",
        date="2025-01-06",
        strategy="holding_area",
        code="020884",
        amount=600.0,
        qty=400.0,
        nav=1.55,
        nav_date="2025-01-06",
        funding="external",
    )
    after = ledger.snapshot("2025-01-07")
    assert after.raw["cash"] == before.raw["cash"]
    assert after.raw["cash_by_strategy"]["holding_area"] == 0.0
    expected_units = before.raw["units"] + 1800.0 / (before.raw["equity"] / before.raw["units"])
    assert after.raw["units"] == pytest.approx(expected_units, abs=1e-9)
