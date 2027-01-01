from datetime import datetime
import json
from types import SimpleNamespace

from feishu_book import handle_message
from src import portfolio_config
from src.portfolio_ledger import CUSTODY_TEMPLATE, PortfolioLedger, RecordEvent
from src.trading_calendar import SHANGHAI


def message(text, *, message_id="om_buy", open_id="ou_owner", chat_type="p2p"):
    sent = round(datetime(2025, 1, 7, 0, 30, tzinfo=SHANGHAI).timestamp() * 1000)
    return SimpleNamespace(
        sender=SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id=open_id), tenant_key="tenant"),
        message=SimpleNamespace(
            message_id=message_id,
            create_time=sent,
            chat_type=chat_type,
            message_type="text",
            content=json.dumps({"text": text}),
        ),
    )


def test_feishu_buy_sell_and_redelivery_use_shared_ledger(tmp_path):
    path = tmp_path / "etf_account.json"
    ledger = PortfolioLedger.initialize(
        path,
        asof="2025-01-06",
        cash=500,
        positions=[dict(code="510300", count=100, price=2, strategy="core")],
        cash_allocations={"core": 500},
    )
    buy = message("buy c 510300 100 2.125")
    sell = message("sell c 510300 100 2.5", message_id="om_sell")
    buy_receipt = handle_message(buy, path=path, allowed_open_id="ou_owner")
    assert "已记账　2025-01-07" in buy_receipt
    assert "买入 510300 100 份 @ 2.125 元" in buy_receipt
    assert "已记账" in handle_message(sell, path=path, allowed_open_id="ou_owner")
    assert handle_message(buy, path=path, allowed_open_id="ou_owner") == buy_receipt
    too_much = message("sell c 510300 200 2.5", message_id="om_over")
    assert "份额超过长期配置持仓（100 份）" in handle_message(too_much, path=path, allowed_open_id="ou_owner")
    snap = ledger.snapshot("2025-01-07")
    assert [e["side"] for e in snap.events[3:]] == ["buy", "sell"]
    assert snap.positions_for()[0]["qty"] == 100


def test_trade_command_requires_price(tmp_path):
    path = tmp_path / "etf_account.json"
    PortfolioLedger.initialize(
        path,
        asof="2025-01-06",
        cash=500,
        positions=[dict(code="510300", count=100, price=2, strategy="core")],
        cash_allocations={"core": 500},
    )
    reply = handle_message(message("buy c 510300 100", message_id="om_noprice"), path=path, allowed_open_id="ou_owner")
    assert "未记账" in reply


def test_fund_commands_book_pending_purchase_and_redemption(tmp_path):
    path = tmp_path / "etf_account.json"
    ledger = PortfolioLedger.initialize(
        path,
        asof="2025-01-06",
        cash=5000,
        cash_allocations={"core": 5000},
    )
    config_path = portfolio_config.path_for(path)
    config = portfolio_config.load(config_path)
    config["fund_subscription_fee"] = {"kind": "none", "value": 0}
    portfolio_config.save_config(config_path, config, portfolio_config.current_revision(config_path))
    ledger.apply(RecordEvent(
        dict(date="2025-01-06", side="fund_buy", strategy="core", code="110020",
             qty=1000, amount=1000, nav=1, nav_date="2025-01-06"),
        request_id="seed-fund", revision=ledger.snapshot().revision,
    ))
    options = dict(path=path, allowed_open_id="ou_owner")
    buy = handle_message(message("buy c 110020 500", message_id="om_fund_buy"), **options)
    assert "已记账　2025-01-07　长期配置" in buy
    assert "场外申购 110020 500.00 元" in buy
    sell = handle_message(message("sell c 110020 300.5", message_id="om_fund_sell"), **options)
    assert "已记账" in sell
    assert "场外赎回 110020 300.5 份" in sell
    assert "费率 0%" in sell and "待净值确认转在途" in sell and "预计 2025-01-08 到账" in sell
    auto_sell = handle_message(message("sell c 110020 100 0.5%", message_id="om_fund_sell_auto"), **options)
    assert "已记账" in auto_sell
    assert "费率 0.5%" in auto_sell and "待净值确认转在途" in auto_sell and "预计 2025-01-08 到账" in auto_sell
    dated_sell = handle_message(message("sell c 110020 50 0 2025-01-08", message_id="om_fund_sell_dated"), **options)
    assert "已记账" in dated_sell and "净值日 2025-01-08" in dated_sell and "费率 0%" in dated_sell and "预计 2025-01-09 到账" in dated_sell
    dated_buy = handle_message(message("buy c 110020 300 2025-01-08", message_id="om_fund_buy_dated"), **options)
    assert "已记账" in dated_buy and "净值日 2025-01-08" in dated_buy
    bad_rate = handle_message(message("sell c 110020 100 100%", message_id="om_fund_bad_rate"), **options)
    assert "未记账" in bad_rate and "赎回费率" in bad_rate
    too_much = handle_message(message("sell c 110020 800", message_id="om_fund_over"), **options)
    assert "未记账" in too_much and "可用份额" in too_much
    snap = ledger.snapshot("2025-01-07")
    assert [e["side"] for e in snap.events[-5:]] == [
        "fund_pending", "fund_redeem_pending", "fund_redeem_pending", "fund_redeem_pending", "fund_pending"
    ]
    assert snap.events[-5]["amount"] == 500 and snap.events[-5]["nav_date"] == "2025-01-07"
    assert (
        snap.events[-4]["qty"] == 300.5
        and snap.events[-4]["auto_confirm"] is True
        and snap.events[-4]["redemption_rate"] == 0.0
        and snap.events[-4]["nav_date"] == "2025-01-07"
        and snap.events[-4]["expected_cash_date"] == "2025-01-08"
    )
    assert (
        snap.events[-3]["qty"] == 100
        and snap.events[-3]["auto_confirm"] is True
        and snap.events[-3]["redemption_rate"] == 0.5
        and snap.events[-3]["expected_cash_date"] == "2025-01-08"
    )
    assert (
        snap.events[-2]["qty"] == 50
        and snap.events[-2]["nav_date"] == "2025-01-08"
        and snap.events[-2]["expected_cash_date"] == "2025-01-09"
        and snap.events[-2]["redemption_rate"] == 0.0
    )
    assert snap.events[-1]["amount"] == 300 and snap.events[-1]["nav_date"] == "2025-01-08"


def test_fund_commands_support_trading_day_offset(tmp_path, monkeypatch):
    from datetime import date

    path = tmp_path / "etf_account.json"
    ledger = PortfolioLedger.initialize(
        path,
        asof="2025-01-06",
        cash=5000,
        cash_allocations={"core": 5000},
    )
    config_path = portfolio_config.path_for(path)
    config = portfolio_config.load(config_path)
    config["fund_subscription_fee"] = {"kind": "none", "value": 0}
    portfolio_config.save_config(config_path, config, portfolio_config.current_revision(config_path))
    ledger.apply(RecordEvent(
        dict(date="2025-01-06", side="fund_buy", strategy="core", code="110020",
             qty=1000, amount=1000, nav=1, nav_date="2025-01-06"),
        request_id="seed-fund-offset", revision=ledger.snapshot().revision,
    ))
    # Message day is 2025-01-07; pretend 2025-01-08 is a holiday so +1 jumps to 2025-01-09.
    monkeypatch.setattr(
        "src.portfolio_ledger._ports.TradingCalendarAdapter.trading_dates",
        lambda self, s, e: [d for d in (date(2025, 1, 7), date(2025, 1, 9), date(2025, 1, 10)) if s <= d <= e],
    )
    options = dict(path=path, allowed_open_id="ou_owner")
    sell = handle_message(message("sell c 110020 50 0.5% +1", message_id="om_off_sell"), **options)
    assert "已记账" in sell and "净值日 2025-01-09" in sell and "费率 0.5%" in sell
    buy = handle_message(message("buy c 110020 300 +1", message_id="om_off_buy"), **options)
    assert "已记账" in buy and "净值日 2025-01-09" in buy
    neg = handle_message(message("sell c 110020 50 0.5% -1", message_id="om_off_neg"), **options)
    assert "未记账" in neg and "+1" in neg
    zero = handle_message(message("sell c 110020 50 0.5% +0", message_id="om_off_zero"), **options)
    assert "未记账" in zero and "+1" in zero
    snap = ledger.snapshot("2025-01-07")
    assert snap.events[-2]["nav_date"] == "2025-01-09"
    assert snap.events[-2]["expected_cash_date"] == "2025-01-10"
    assert snap.events[-1]["nav_date"] == "2025-01-09"


def test_position_query_reads_book_by_owner_and_trading_account(tmp_path):
    path = tmp_path / "etf_account.json"
    day = "2025-01-06"
    ledger = PortfolioLedger.initialize(
        path,
        asof=day,
        cash=0,
        positions=[
            dict(code="510300", count=300, price=2, strategy="core"),
            dict(code="510300", count=100, price=2, strategy="rotation"),
        ],
    )
    config_path = portfolio_config.path_for(path)
    config = portfolio_config.load(config_path)
    config["trading_accounts"] = CUSTODY_TEMPLATE
    portfolio_config.save_config(config_path, config, portfolio_config.current_revision(config_path))
    ledger.apply(
        RecordEvent(
            dict(
                date=day,
                side="custody_transfer",
                kind="listed",
                strategy="core",
                code="510300",
                trading_account="unlocated",
                to_account="broker",
                qty=100,
            ),
            request_id="custody-transfer",
            revision=ledger.snapshot().revision,
        )
    )
    before = path.read_bytes()
    options = dict(path=path, allowed_open_id="ou_owner")
    reply = handle_message(message("pos 510300"), **options)
    assert "长期配置 · 券商 · 100 份" in reply
    assert "长期配置 · 待归属 · 200 份" in reply
    assert "跨资产动量 · 待归属 · 100 份" in reply
    assert "无账面持仓" in handle_message(message("pos 510500"), **options)
    assert handle_message(message("pos 510300", open_id="ou_other"), **options) is None
    assert path.read_bytes() == before


def test_only_owner_private_messages_can_book_and_identity_mode_cannot_write(tmp_path):
    path = tmp_path / "etf_account.json"
    text = "buy c 510300 100 2.125"
    assert handle_message(message(text, open_id="ou_other"), path=path, allowed_open_id="ou_owner") is None
    assert handle_message(message(text, chat_type="group"), path=path, allowed_open_id="ou_owner") is None
    assert handle_message(message(text), path=path, allowed_open_id=None, identify=True) is None
    assert "ou_owner" in handle_message(message("身份"), path=path, allowed_open_id=None, identify=True)
    assert not path.exists()


def test_only_documented_command_names_are_accepted(tmp_path):
    path = tmp_path / "etf_account.json"
    options = dict(path=path, allowed_open_id="ou_owner")
    help_text = handle_message(message("help"), **options)
    assert all(command in help_text for command in ("pos 510300", "buy r", "sell r"))
    for content in (
        "b c 510300 100 2",
        "s c 510300 100 2",
        "买入 长期配置 510300 100 2",
        "卖出 长期配置 510300 100 2",
        "持仓 510300",
        "/help",
    ):
        assert handle_message(message(content), **options) == "未知指令，发送 help 查看用法。"
    assert not path.exists()


BROKER_FILL = (
    "成交回报提示\n"
    "证券名称：A500基金\n"
    "证券代码：563360\n"
    "买卖标识：证券卖出  委托已经成交\n"
    "成交价格：1.086\n"
    "成交数量：3000\n"
    "成交时间：20250106 14:39 流水尾号768327"
)


def test_broker_fill_books_by_fill_time_and_dedupes_by_tail(tmp_path):
    path = tmp_path / "etf_account.json"
    ledger = PortfolioLedger.initialize(
        path,
        asof="2025-01-06",
        cash=0,
        positions=[dict(code="563360", count=3000, price=1.1, strategy="core")],
    )
    options = dict(path=path, allowed_open_id="ou_owner")
    # 消息发送于 2025-01-07，记账日须取成交时间。
    reply = handle_message(message(BROKER_FILL + " c", message_id="om_fill"), **options)
    assert "已记账　2025-01-06　长期配置" in reply
    assert "卖出 563360 3000 份 @ 1.086 元" in reply
    assert handle_message(message(BROKER_FILL + " c", message_id="om_fill_again"), **options) == reply
    sells = [e for e in ledger.snapshot("2025-01-06").events if e["side"] == "sell"]
    assert [(e["date"], e["qty"], e["price"]) for e in sells] == [("2025-01-06", 3000, 1.086)]


def test_broker_fill_rejects_missing_strategy_and_unfilled_status(tmp_path):
    path = tmp_path / "etf_account.json"
    ledger = PortfolioLedger.initialize(
        path,
        asof="2025-01-06",
        cash=0,
        positions=[dict(code="563360", count=3000, price=1.1, strategy="core")],
    )
    options = dict(path=path, allowed_open_id="ou_owner")
    no_strategy = handle_message(message(BROKER_FILL, message_id="om_no_strategy"), **options)
    assert "未记账" in no_strategy and "策略简称" in no_strategy
    unfilled = handle_message(
        message(BROKER_FILL.replace("委托已经成交", "委托已提交") + " c", message_id="om_unfilled"), **options)
    assert "未记账" in unfilled and "委托已经成交" in unfilled
    incomplete = handle_message(
        message(BROKER_FILL.replace("成交数量：3000\n", "") + " c", message_id="om_incomplete"), **options)
    assert "未记账" in incomplete and "成交数量" in incomplete
    assert not [e for e in ledger.snapshot("2025-01-06").events if e["side"] == "sell"]
