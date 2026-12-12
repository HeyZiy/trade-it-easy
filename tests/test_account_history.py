"""用独立账例核对历史买入、关联资金和重算收益。"""
from datetime import date
import pytest

from src.portfolio_ledger import PortfolioLedger, RecordEvent, valid_records, BenchmarkAdapter, TradingCalendarAdapter
from src.portfolio_ledger._store import read_ledger_raw as load, write_ledger_raw as save
from src.portfolio_ledger._rebuild import rebuild_records


def replay(path, state, days, fetch):
    adapters = PortfolioLedger(path).adapters
    return rebuild_records(state, days, fetch, config=adapters.config_reader.read().config, catalog=adapters.catalog)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "etf_account.json"
    PortfolioLedger.initialize(path, asof="2025-01-06", cash=500, cash_allocations={"core": 500},
                       positions=[dict(code="588000", count=100, price=2, strategy="core")],
                       budgets={"core": 1}, targets={"588000": 1})
    monkeypatch.setattr("src.portfolio_ledger.ClosingPriceAdapter.close_prices", lambda *_: {"588000": 2.5})
    PortfolioLedger(path).reconcile({"close"}, asof="2025-01-07")
    return path


def change(path, *rows):
    return PortfolioLedger(path).correct_history({"revision": PortfolioLedger(path).snapshot().revision, "changes": list(rows)})


def test_migration_and_fee_adjusted_nav(ledger, monkeypatch):
    before = ledger.read_bytes()
    preview = PortfolioLedger(ledger).history_rows()
    assert "convert" not in preview and ledger.read_bytes() == before
    buy = next(r for r in preview["rows"] if r["side"] == "buy")
    result = change(ledger, {**buy, "date": "2025-01-03", "funding_date": "2025-01-02",
                             "price": 1.49, "fee": 1})
    assert (ledger.parent / "account_backups" / result["backup"]).read_bytes() == before
    state = load(ledger)
    assert "initial" not in state
    assert [e["amount"] for e in state["events"] if e["side"] == "deposit"] == [150, 500]
    assert "convert" not in PortfolioLedger(ledger).history_rows()
    days = [date(2025, 1, i) for i in (1, 2, 3, 6, 7)]
    monkeypatch.setattr(TradingCalendarAdapter, "trading_dates", lambda *_: days)
    fetched = []

    def fetch(codes, day):
        fetched.append((codes, day))
        return {"588000": 2}

    def returns(symbols, sessions):
        return {code: {day: .01 for day in sessions} for code in symbols}

    monkeypatch.setattr(BenchmarkAdapter, "daily_returns", lambda self, *args: returns(*args))
    PortfolioLedger(ledger).rebuild_history(days[-1], fetch=fetch)
    assert fetched == [(["588000"], "2025-01-03"), (["588000"], "2025-01-06")]
    state = load(ledger)
    _, valid = valid_records(state, "2025-01-07")
    # 支付 150 得到 200 市值，随后 500 入金按 4/3 净值增发 375 份。
    assert [r["nav"] for r in valid] == pytest.approx([1, 1, 4/3, 4/3, 750/525])
    assert valid[-1]["pnl"] == 100
    assert valid[-1]["strategy_navs"]["core"] == pytest.approx(750/525)
    assert state["benchmark_series"]["etf"]["anchor"] == "2025-01-01"
    assert state["benchmark_series"]["etf"]["navs"]["2025-01-07"] == pytest.approx(1.01**4)
    with pytest.raises(ValueError, match="账户已更新"):
        PortfolioLedger(ledger).correct_history({"revision": preview["revision"], "changes": [buy]})


def test_negative_balances_and_later_sale_are_rejected_atomically(ledger):
    PortfolioLedger(ledger).apply(RecordEvent(dict(request_id="sale-00001", date="2025-01-07", side="sell",
                         strategy="core", qty=100, price=2, code="588000", revision=PortfolioLedger(ledger).snapshot().revision)))
    before = ledger.read_bytes()
    buy = next(r for r in PortfolioLedger(ledger).history_rows()["rows"] if r["side"] == "buy")
    with pytest.raises(ValueError, match="持仓"):
        change(ledger, {**buy, "date": "2025-01-08"})
    with pytest.raises(ValueError, match="现金"):
        change(ledger, dict(date="2025-01-06", side="withdraw", strategy="core", amount=600))
    with pytest.raises(ValueError, match="关联入金"):
        change(ledger, {**buy, "funding_date": "2025-01-07"})
    assert ledger.read_bytes() == before


def test_unlink_and_supplement_before_original_start(ledger):
    funding = next(e for e in load(ledger)["events"] if e.get("linked_buy"))
    buy = next(r for r in PortfolioLedger(ledger).history_rows()["rows"] if r["id"] == funding["linked_buy"])
    change(ledger, {**buy, "unlink": True})
    flow, buy = [r for r in PortfolioLedger(ledger).history_rows()["rows"] if r["id"] in {funding["id"], buy["id"]}]
    assert "funding_date" not in buy
    change(ledger, {**flow, "date": "2025-01-02", "amount": 250},
           {**buy, "price": 2.2, "date": "2025-01-03"},
           dict(date="2025-01-03", side="buy", qty=100, price=1, code="510300", strategy="core"),
           dict(date="2025-01-03", side="deposit", amount=100, strategy="core"))
    view = PortfolioLedger(ledger).snapshot("2025-01-07").raw
    assert view["cash"] == 530
    assert {r["code"] for r in view["positions"]} == {"588000", "510300"}


def test_old_gap_reuses_closes_and_retries_only_missing(ledger):
    state = load(ledger)
    state["records"][-1]["revision"] = "expired"
    rows = replay(ledger, state, ["2025-01-07", "2025-01-08"], lambda *_: {})
    assert rows[1]["nav"] == pytest.approx(750/700)
    assert rows[-1]["nav"] is None and "588000" in rows[-1]["issues"][0]
    state["records"] = rows
    calls = []
    rows = replay(ledger, state, ["2025-01-07", "2025-01-08"],
                                   lambda codes, day: calls.append(day) or {"588000": 3})
    assert calls == ["2025-01-08"]
    assert rows[-1]["nav"] == pytest.approx(800/700)


def test_fund_close_does_not_use_later_disclosure(ledger, monkeypatch):
    PortfolioLedger(ledger).apply(RecordEvent(dict(request_id="fund-00001", date="2025-01-06", side="fund_buy",
                         code="110020", amount=100, qty=100, nav=1, nav_date="2025-01-06",
                         strategy="core", revision=PortfolioLedger(ledger).snapshot().revision)))
    monkeypatch.setattr("src.portfolio_ledger.ClosingPriceAdapter.close_prices", lambda *_: {"588000": 2})
    PortfolioLedger(ledger).reconcile({"close"}, asof="2025-01-07")
    state = load(ledger)
    state["fund_navs"] = {"110020": {"2025-01-07": 1.2}}
    rows = replay(ledger, state, ["2025-01-07", "2025-01-08"], lambda *_: {"588000": 2})
    assert rows[1]["nav"] == 1
    assert rows[2]["nav"] == pytest.approx(720/700)


def test_rebuild_does_not_overwrite_concurrent_change(ledger, monkeypatch):
    monkeypatch.setattr(TradingCalendarAdapter, "trading_dates", lambda *_: [date(2025, 1, 8)])

    def fetch(*_):
        current = load(ledger)
        current["valuation_closes"] = {"date": "2025-01-08", "prices": {"588000": 4}}
        save(ledger, current)
        return {"588000": 3}

    with pytest.raises(ValueError, match="重算期间"):
        PortfolioLedger(ledger).rebuild_history(date(2025, 1, 8), fetch=fetch)
    assert load(ledger)["valuation_closes"]["prices"]["588000"] == 4
    assert load(ledger)["records"][-1]["date"] == "2025-01-07"


def test_missing_price_before_deposit_blocks_bad_unit_calculation(ledger):
    buy = next(r for r in PortfolioLedger(ledger).history_rows()["rows"] if r["side"] == "buy")
    change(ledger, {**buy, "date": "2025-01-03", "funding_date": "2025-01-03"})
    days = ["2025-01-03", "2025-01-06", "2025-01-07"]
    state = load(ledger)
    rows = replay(ledger, state, days, lambda _, d: {} if d == days[0] else {"588000": 3})
    assert all(r["nav"] is None for r in rows[1:])
    assert "出入金份额" in rows[-1]["issues"][0]
    state["records"] = rows
    fixed = replay(ledger, state, days, lambda *_: {"588000": 3})
    assert fixed[-1]["nav"] == pytest.approx(750/(200+500/1.5))


def test_history_quotes_batch_and_reject_neighboring_date(monkeypatch):
    import pandas as pd
    from data_provider.fetchers.amazingdata import market
    from data_provider.closing_prices import HistoryPrices

    calls = []

    def fetch(codes, start, end):
        calls.append((codes, start, end))
        return {"600519": pd.DataFrame({"kline_time": ["2025-01-02", "2025-01-06"], "close": [100, 102]})}

    monkeypatch.setattr(market, "fetch_kline", fetch)
    feed = HistoryPrices("2025-01-06")
    assert feed.close_prices(["600519"], "2025-01-02") == {"600519": 100}
    assert feed.close_prices(["600519"], "2025-01-03") == {}
    assert feed.close_prices(["600519"], "2025-01-06") == {"600519": 102}
    assert calls == [(["600519"], "2025-01-02", "2025-01-06")]


def test_review_is_read_only_and_matches_saving_with_same_prices(ledger):
    original = ledger.read_bytes()
    preview = PortfolioLedger(ledger).history_rows()
    buy = next(r for r in preview["rows"] if r["side"] == "buy")
    assert buy["funding_amount"] == 200
    corrected = {**buy, "date": "2025-01-03", "funding_date": "2025-01-03", "price": 1.5, "fee": 1}
    payload = {"changes": [corrected], "revision": preview["revision"]}
    result = PortfolioLedger(ledger).review_history(payload)
    assert ledger.read_bytes() == original
    assert not (ledger.parent / "account_backups").exists()
    assert result["before"]["pnl"] == 50
    assert result["after"] == {"start": "2025-01-03", "cash": 500, "pnl": 99, "equity": 750}
    assert result["funding"][buy["id"]] == 151
    PortfolioLedger(ledger).correct_history(payload)
    assert PortfolioLedger(ledger).snapshot("2025-01-07").raw["pnl"] == 99
    with pytest.raises(ValueError, match="账户已更新"):
        PortfolioLedger(ledger).review_history(payload)


def test_review_validates_later_cash_and_shows_missing_quotes(ledger):
    original = ledger.read_bytes()
    request = {"revision": PortfolioLedger(ledger).snapshot().revision, "changes": [
        dict(date="2025-01-06", side="buy", qty=100, price=2, code="510300", strategy="core")]}
    result = PortfolioLedger(ledger).review_history(request)
    assert result["after"]["cash"] == 300
    assert result["after"]["equity"] is None and result["after"]["pnl"] is None
    request["changes"][0]["price"] = 6
    with pytest.raises(ValueError, match="现金"):
        PortfolioLedger(ledger).review_history(request)
    assert ledger.read_bytes() == original


def test_empty_account_starts_with_first_deposit(tmp_path):
    ledger = PortfolioLedger.initialize(tmp_path / "empty.json", asof="2025-01-06")
    snap = ledger.snapshot()
    assert snap.start_date is None and snap.raw["units"] == 0 and not snap.events
    assert not ledger.valuation().to_dict()["history"]
    event = dict(request_id="first-deposit", date="2025-01-03", side="deposit",
                 strategy="core", amount=800, revision=snap.revision)
    ledger.apply(RecordEvent(event))
    snap = ledger.snapshot()
    assert snap.start_date == "2025-01-03"
    assert snap.raw["cash"] == snap.raw["units"] == 800
    assert snap.raw["pnl"] == 0
    assert load(ledger.path)["records"][0]["nav"] == 1
