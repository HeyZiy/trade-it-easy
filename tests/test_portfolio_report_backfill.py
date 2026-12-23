"""盘前收盘补采限于投资账户。"""

from datetime import date, datetime, timedelta, timezone

import pytest

import portfolio_report as entry
from data_provider import fund_names, security_names
from data_provider.closing_prices import ClosingPrices
from src import allocation_report, portfolio_config
from src.portfolio_ledger import PortfolioLedger, RecordEvent, SaveSellReminder
from src.portfolio_ledger._store import read_ledger_raw

NOW = datetime(2026, 9, 24, 8, 30, tzinfo=timezone(timedelta(hours=8)))


def calendar(start, end):
    return [
        start + timedelta(days=i)
        for i in range((end - start).days + 1)
        if (start + timedelta(days=i)).weekday() < 5
    ]


@pytest.fixture
def account(tmp_path, monkeypatch):
    path = tmp_path / "etf_account.json"
    PortfolioLedger.initialize(
        path,
        asof="2026-09-21",
        cash=1000,
        positions=[{"code": "510300", "count": 100, "price": 10, "strategy": "core"}],
    )
    monkeypatch.setattr("src.portfolio_ledger._store.DEFAULT_PATH", path)
    monkeypatch.setattr("src.portfolio_ledger._ledger.DEFAULT_PATH", path)
    monkeypatch.setattr("src.portfolio_ledger.DEFAULT_PATH", path)
    monkeypatch.setattr(entry, "DEFAULT_PATH", path)
    monkeypatch.setattr(entry, "get_trading_dates", calendar)
    monkeypatch.setattr("src.portfolio_ledger._ports.TradingCalendarAdapter.trading_dates", lambda self, s, e: calendar(s, e))
    monkeypatch.setattr(
        "src.portfolio_ledger._ports.BenchmarkAdapter.daily_returns",
        lambda self, codes, sessions: {code: {day: 0.01 for day in sessions[1:]} for code in codes},
    )
    monkeypatch.setattr("src.portfolio_ledger._ledger.PortfolioLedger._reconcile_funds", lambda *a, **kw: {"updated": [], "unchanged": [], "failed": []})
    monkeypatch.setattr("src.portfolio_ledger._ledger.PortfolioLedger._reconcile_close_prices", lambda *a, **kw: [])
    monkeypatch.setattr(ClosingPrices, "close_prices", lambda _, codes, day: {c: 10.0 for c in codes})
    return path


def test_next_morning_repairs_previous_gap_and_keeps_old_simulation_results(account):
    PortfolioLedger(account).reconcile({"close"}, asof="2026-09-22")
    # Simulate an incomplete gap record on 2026-09-22.
    state = read_ledger_raw(account)
    state["records"][-1]["issues"] = ["缺少当日收盘价：510300"]
    state["records"][-1]["nav"] = None
    from src.portfolio_ledger._store import write_ledger_raw

    write_ledger_raw(account, state)
    old_ledger = account.with_name("trade_ledger_etf_rotation.jsonl")
    old_ledger.write_text("retired simulation", encoding="utf-8")

    report, errors = entry.run(now=NOW, backfill=True)

    saved = read_ledger_raw(account)
    recent = [r for r in saved["records"] if r["date"] > "2026-09-21"]
    assert [(r["date"], r["nav"]) for r in recent] == [
        ("2026-09-22", pytest.approx(1.0)),
        ("2026-09-23", pytest.approx(1.0)),
    ]
    assert errors == 0 and "已补齐" in report
    assert saved["benchmark_series"]["etf"]["navs"]["2026-09-23"] == pytest.approx(1.01**2)
    assert old_ledger.read_text(encoding="utf-8") == "retired simulation"
    assert not old_ledger.with_suffix(".performance.json").exists()


def test_only_target_day_is_refetched_when_backfill_is_complete(account, monkeypatch):
    entry.run(now=NOW, backfill=True)
    calls = []

    def fetch(_, codes, asof):
        calls.append(asof)
        return {c: 10.0 for c in codes}

    monkeypatch.setattr(ClosingPrices, "close_prices", fetch)
    _, errors = entry.run(now=NOW, backfill=True)
    assert calls == ["2026-09-23"] and errors == 0


def test_close_reports_allocation_actions_and_reprices_pending_suggestions(account, tmp_path, monkeypatch):
    path = tmp_path / "allocation_account.json"
    PortfolioLedger.initialize(
        path,
        asof="2026-09-21",
        cash=5000,
        positions=[{"code": "510300", "count": 500, "price": 10, "strategy": "core"}],
        budgets={"core": 1},
        targets={"510300": 0.1},
        cash_allocations={"core": 1000, "holding_area": 4000},
    )
    config_path = portfolio_config.path_for(path)
    config = portfolio_config.load(config_path)
    expected = portfolio_config.revision(config)
    config["core"] += [
        {
            "code": "FUND:110020",
            "fund_codes": ["110020"],
            "label": "场外固收",
            "weight": 0.25,
            "asset_type": "bond",
            "tracked_index": None,
            "valuation_kind": "none",
            "dividend_style": False,
            "volatility_rank": 0,
        }
    ]
    portfolio_config.save_config(config_path, config, expected)
    monkeypatch.setattr(entry, "DEFAULT_PATH", path)
    monkeypatch.setattr(ClosingPrices, "close_prices", lambda _, codes, day: {code: 10 if day == "2026-09-24" else 12 for code in codes})
    monkeypatch.chdir(tmp_path)
    sent = []
    monkeypatch.setattr(allocation_report, "notify", lambda report: sent.append(report) or True)

    close = NOW.replace(hour=18)
    preview, errors = entry.run(now=close, dry_run=True)
    assert not errors and "收盘再平衡建议" in preview
    assert not sent and not (tmp_path / "reports").exists()
    assert entry.run(now=close)[1] == entry.run(now=close)[1] == 0
    assert len(sent) == 1
    assert "长期配置" in sent[0] and "400 份，约 4,000.00 元" in sent[0]
    assert "记账指令：sell c 510300 400 〔成交价〕" in sent[0]
    assert "记账指令：buy c 110020 2500.00" in sent[0]
    assert sent[0].count("记账指令") == 2
    assert "买入 场外固收（110020）约 2,500.00 元" in sent[0]
    assert "仍待处理" not in sent[0]

    assert entry.run(now=close + timedelta(days=1))[1] == 0
    assert len(sent) == 2 and sent[1].count("仍待处理") == 2
    assert "约 4,800.00 元" in sent[1] and "约 2,750.00 元" in sent[1]
    assert (tmp_path / "reports/allocation_rebalance_20260925.md").read_text(encoding="utf-8") == sent[1]


def test_outside_fund_clearance_respects_reservations_and_reminders(account, tmp_path, monkeypatch):
    monkeypatch.setattr("src.portfolio_ledger._ports.ShanghaiClock.today", lambda self: date(2026, 9, 30))
    path = tmp_path / "outside.json"
    ledger = PortfolioLedger.initialize(
        path, asof="2026-09-21", cash=80000,
        positions=[dict(code="510300", count=8000, price=10, strategy="core")],
        budgets={"core": 1}, targets={"510300": 0.5}, cash_allocations={"core": 80000},
    )
    monkeypatch.setattr(entry, "DEFAULT_PATH", path)
    monkeypatch.setattr(fund_names, "names_for", lambda codes: {c: "鹏华成长先锋混合A" for c in codes})
    monkeypatch.chdir(tmp_path)
    sent = []
    monkeypatch.setattr(allocation_report, "notify", lambda report: sent.append(report) or True)
    code = "020884"

    def record(side, day="2026-09-22", **fields):
        ledger.apply(RecordEvent(
            dict(date=day, side=side, strategy="core", code=code, **fields),
            request_id=side, revision=ledger.snapshot().revision,
        ))

    record("fund_buy", qty=434.98, amount=634.85, nav=1.4595, nav_date="2026-09-22")
    close = NOW.replace(hour=18)
    preview, errors = entry.run(now=close, dry_run=True)
    assert not errors and "清仓 鹏华成长先锋混合A（020884）" in preview
    assert "634.85 元" in preview and "目标外持仓" in preview
    assert "记账指令：sell c 020884 434.98" in preview
    ledger.apply(SaveSellReminder(dict(
        code=code, strategy="core", buy_date="2026-09-22", target_days=7, planned_scope="all",
    )))
    assert entry.run(now=close)[1] == 0 and not sent
    assert "已预约延后" in (tmp_path / "reports/allocation_rebalance_20260924.md").read_text(encoding="utf-8")

    due = close.replace(day=28)
    assert entry.run(now=due)[1] == 0
    assert entry.run(now=due)[1] == 0 and len(sent) == 1
    assert "清仓" in sent[0] and "当前仍触发再平衡卖出" in sent[0]
    assert "记账指令：sell c 020884 434.98" in sent[0]
    record("fund_redeem_pending", day="2026-09-29", qty=200)
    record("fund_pending", day="2026-09-29", amount=500, nav_date="2026-09-29",
           subscription_fee={"kind": "none", "value": 0})
    assert entry.run(now=close.replace(day=29))[1] == 0 and len(sent) == 1


@pytest.mark.parametrize("price,expected", [(3.9999, False), (4, True), (50, True)])
def test_outside_listed_clearance_uses_amount_only(account, tmp_path, monkeypatch, price, expected):
    path = tmp_path / "listed.json"
    ledger = PortfolioLedger.initialize(
        path, asof="2026-09-21", cash=80000,
        positions=[dict(code="588000", count=100, price=price, strategy="core")],
        budgets={"core": 1}, targets={"510300": 0.5}, cash_allocations={"core": 80000},
    )
    monkeypatch.setattr(ClosingPrices, "close_prices", lambda _, codes, day: {c: price for c in codes})
    ledger.reconcile({"close"}, asof="2026-09-22")
    val = ledger.valuation("2026-09-22", now=NOW.replace(day=22, hour=19))
    actions = allocation_report.allocation_actions(val)
    assert ("core:588000:卖出" in actions) is expected
    if expected:
        assert "清仓" in actions["core:588000:卖出"][1]
        assert "记账指令：sell c 588000 100 〔成交价〕" in actions["core:588000:卖出"][1]


def test_grouped_target_sells_follow_member_order_with_commands(tmp_path, monkeypatch):
    monkeypatch.setattr(ClosingPrices, "close_prices", lambda _, codes, day: {code: 1.0 for code in codes})
    monkeypatch.setattr("src.portfolio_ledger._ports.TradingCalendarAdapter.trading_dates", lambda self, s, e: calendar(s, e))
    path = tmp_path / "group.json"
    ledger = PortfolioLedger.initialize(
        path,
        asof="2026-09-21",
        cash=1000,
        positions=[
            dict(code="510300", count=3000, price=1, strategy="core"),
            dict(code="510500", count=3000, price=1, strategy="core"),
        ],
        budgets={"core": 1},
        cash_allocations={"core": 1000},
    )
    ledger.apply(RecordEvent(
        {"date": "2026-09-22", "side": "fund_buy", "strategy": "core", "code": "110020",
         "qty": 1000, "amount": 1000, "nav": 1.0, "nav_date": "2026-09-22"},
        request_id="group-fund", revision=ledger.snapshot().revision,
    ))
    config_path = portfolio_config.path_for(path)
    config = portfolio_config.load(config_path)
    expected = portfolio_config.revision(config)
    config["core"] = [
        {
            "code": "510300", "etf_codes": ["510500"], "fund_codes": ["110020"],
            "label": "宽基组合", "weight": 0.3, "asset_type": "equity",
            "tracked_index": None, "valuation_kind": "none",
            "dividend_style": False, "volatility_rank": 0,
            "sell_order": ["fund:110020", "listed:510500"],
        }
    ]
    portfolio_config.save_config(config_path, config, expected)
    ledger.reconcile({"close"}, asof="2026-09-22")
    val = ledger.valuation("2026-09-22", now=NOW.replace(day=22, hour=19))
    action = allocation_report.allocation_actions(val)["core:510300:卖出"][1]
    assert "按组内卖出顺序" in action and "需确认交易品种" not in action
    plan_text = action.split("按组内卖出顺序", 1)[1]
    assert "先卖 （" not in plan_text and "再卖 （" not in plan_text
    assert plan_text.index("110020") < plan_text.index("510500") < plan_text.index("510300")
    assert "记账指令：sell c 110020 1000" in action
    assert "记账指令：sell c 510500 3000 〔成交价〕" in action
    assert "记账指令：sell c 510300 900 〔成交价〕" in action
    assert "可卖份额不足" not in action

    current = portfolio_config.load(config_path)
    updated = portfolio_config.validate(current)
    updated["core"][0].pop("sell_order")
    portfolio_config.save_config(config_path, updated, portfolio_config.revision(current))
    val = ledger.valuation("2026-09-22", now=NOW.replace(day=22, hour=19))
    action = allocation_report.allocation_actions(val)["core:510300:卖出"][1]
    plan_text = action.split("按组内卖出顺序", 1)[1]
    assert plan_text.index("510300") < plan_text.index("510500") and "110020" not in plan_text


def test_close_report_names_an_existing_off_exchange_fund(tmp_path, monkeypatch):
    path = tmp_path / "fund_account.json"
    ledger = PortfolioLedger.initialize(
        path,
        asof="2026-09-21",
        cash=5000,
        positions=[{"code": "510300", "count": 100, "price": 10, "strategy": "core"}],
        budgets={"core": 1},
        cash_allocations={"core": 5000},
    )
    config_path = portfolio_config.path_for(path)
    config = portfolio_config.load(config_path)
    expected = portfolio_config.revision(config)
    code = "006282"
    config["core"] = [
        {
            "code": f"FUND:{code}",
            "fund_codes": [code],
            "weight": 0.5,
            "asset_type": "equity",
            "tracked_index": None,
            "valuation_kind": "none",
            "dividend_style": False,
            "volatility_rank": 0,
        }
    ]
    portfolio_config.save_config(config_path, config, expected)
    ledger.apply(
        RecordEvent(
            {
                "date": "2026-09-22",
                "side": "fund_buy",
                "code": code,
                "qty": 100,
                "amount": 100,
                "nav": 1,
                "nav_date": "2026-09-22",
            },
            request_id="buy-fund",
            revision=ledger.snapshot().revision,
        )
    )
    monkeypatch.setattr(ClosingPrices, "close_prices", lambda *_: {"510300": 10})
    ledger.reconcile({"close"}, asof="2026-09-22")
    target = date(2026, 9, 22)
    action_key = f"core:FUND:{code}:买入"
    monkeypatch.setattr(fund_names, "lookup", lambda codes: {})
    val = ledger.valuation(target, now=datetime(2026, 9, 22, 19, 0, tzinfo=NOW.tzinfo))
    assert f"买入 场外基金（{code}）" in allocation_report.allocation_actions(val)[action_key][1]

    name = "摩根欧洲动力策略股票(QDII)A"
    security_names.remember({code: name}, path=fund_names._cache_path())
    val = ledger.valuation(target, now=datetime(2026, 9, 22, 19, 0, tzinfo=NOW.tzinfo))
    assert f"买入 {name}（{code}）" in allocation_report.allocation_actions(val)[action_key][1]
    assert f"记账指令：buy c {code} 2900.00" in allocation_report.allocation_actions(val)[action_key][1]


def test_close_report_stays_quiet_without_actions_and_retries_failed_delivery(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(allocation_report, "notify", lambda report: sent.append(report) or len(sent) > 1)
    actions = {"core:510300:买入": ("权益组合", "买入约 800 元")}

    assert allocation_report.publish("2026-09-22", {}, reports_dir=tmp_path)
    assert not sent
    assert not allocation_report.publish("2026-09-23", actions, reports_dir=tmp_path)
    assert allocation_report.publish("2026-09-23", actions, reports_dir=tmp_path)
    assert sent[0] == sent[1]
    assert allocation_report.publish("2026-09-24", {}, reports_dir=tmp_path)
    assert len(sent) == 2
    assert allocation_report.publish("2026-09-25", actions, reports_dir=tmp_path)
    assert "仍待处理" not in sent[2]


def test_expired_close_outside_five_day_window_is_replayed(account, monkeypatch):
    """只修改旧流水，原有收盘价足够时不再请求该日行情。"""
    from data_provider.closing_prices import HistoryPrices
    from src.portfolio_ledger._store import write_ledger_raw, ledger_revision
    monkeypatch.setattr(ClosingPrices, "close_prices", lambda *_: {"510300": 11})
    PortfolioLedger(account).reconcile({"close"}, asof="2026-09-22")
    state = read_ledger_raw(account)
    state["records"][-1]["revision"] = "expired"
    state["records"][-1]["nav"] = 99
    write_ledger_raw(account, state)
    calls = []

    def prices(_, codes, day):
        calls.append(day)
        return {code: 10 for code in codes}

    monkeypatch.setattr(HistoryPrices, "close_prices", prices)
    _, errors = entry.run(now=NOW + timedelta(days=12), backfill=True)
    assert errors == 0
    saved = read_ledger_raw(account)
    old = next(r for r in saved["records"] if r["date"] == "2026-09-22")
    assert old["nav"] == pytest.approx(2100 / 2000)
    assert old["revision"] == ledger_revision(saved, asof=old["date"])
    assert calls and "2026-09-22" not in calls


def test_sell_reminder_command_scopes_held_and_reserved_to_same_custody_account(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(allocation_report.fund_names, "lookup", lambda codes: {code: "测试基金" for code in codes})
    val = SimpleNamespace(
        fund_names={"020884": "测试基金"},
        _config_snap=SimpleNamespace(config={"trading_accounts": {"accounts": {
            "acc_a": {"name": "账户A"},
            "acc_b": {"name": "账户B"},
        }}}),
        payload={
            "strategy_fund_positions": {"core": {"020884": {"qty": 300.0}}},
            "fund_redeem_pending": {
                "p1": {"strategy": "core", "code": "020884", "trading_account": "acc_a", "qty": 100.0},
                "p2": {"strategy": "core", "code": "020884", "trading_account": "acc_b", "qty": 50.0},
            },
        },
    )
    custody_view = {
        **val.payload,
        "custody_positions": [
            {"kind": "fund", "strategy": "core", "code": "020884", "account": "acc_a", "qty": 100.0},
            {"kind": "fund", "strategy": "core", "code": "020884", "account": "acc_b", "qty": 200.0},
        ],
    }
    reminders = [
        {"code": "020884", "strategy": "core", "trading_account": "acc_a",
         "remind_date": "2026-09-23", "buy_date": "2026-09-10", "target_days": 7, "planned_scope": "all"},
        {"code": "020884", "strategy": "core", "trading_account": "acc_b",
         "remind_date": "2026-09-23", "buy_date": "2026-09-10", "target_days": 7, "planned_scope": "all"},
    ]
    scoped = allocation_report.render_sell_reminders_section(reminders, valuation=val, view=custody_view)
    assert "记账指令：sell c 020884 150" in scoped
    assert "记账指令：sell c 020884 200" not in scoped
    assert "记账指令：sell c 020884 250" not in scoped

    # Stripped payload without custody_positions must still subtract all-account reserved shares (300 - 150 = 150).
    fallback = allocation_report.render_sell_reminders_section([reminders[0]], valuation=val)
    assert "记账指令：sell c 020884 150" in fallback
    assert "记账指令：sell c 020884 200" not in fallback
