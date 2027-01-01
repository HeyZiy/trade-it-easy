"""Round-trip tests for the shared booking-command grammar."""

from datetime import datetime, timedelta, timezone

import pytest

from src import booking_command, portfolio_config, trading_calendar


def test_listed_command_round_trip():
    line = booking_command.format_listed_command("rotation", "buy", "510300", 2400).lstrip("\n")
    assert line == "记账指令：buy r 510300 2400 〔成交价〕"
    body = line.removeprefix(booking_command.COMMAND_PREFIX).replace("〔成交价〕", "4.125")
    order, account = booking_command.parse_booking_command(body)
    assert order == {"side": "buy", "strategy": "rotation", "code": "510300", "qty": 2400, "price": 4.125}
    assert account == []


def test_fund_command_round_trip():
    buy_line = booking_command.format_fund_command("core", "buy", "110020", 1200.5).lstrip("\n")
    assert buy_line == "记账指令：buy c 110020 1200.50"
    order, account = booking_command.parse_booking_command(buy_line.removeprefix(booking_command.COMMAND_PREFIX))
    assert order == {"side": "fund_pending", "strategy": "core", "code": "110020", "amount": 1200.5}
    assert account == []

    sell_line = booking_command.format_fund_command("core", "sell", "110020", 434.98).lstrip("\n")
    assert sell_line == "记账指令：sell c 110020 434.98"
    order, account = booking_command.parse_booking_command(sell_line.removeprefix(booking_command.COMMAND_PREFIX))
    assert order == {"side": "fund_redeem_pending", "strategy": "core", "code": "110020", "qty": 434.98}
    assert account == []


def test_is_trading_day_defaults_to_shanghai_today(monkeypatch):
    from datetime import date

    sh_day = date(2025, 1, 6)
    monkeypatch.setattr(trading_calendar, "_ensure_loaded", lambda: None)
    monkeypatch.setattr(trading_calendar, "_trading_dates", [sh_day])
    monkeypatch.setattr(trading_calendar, "shanghai_today", lambda: sh_day)
    assert trading_calendar.is_trading_day() is True


def test_set_budgets_accepts_float_sum_equal_to_one(tmp_path):
    account = tmp_path / "etf_account.json"
    cfg_path = portfolio_config.path_for(account)
    cfg_path.write_text(portfolio_config.EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    # 0.1 + 0.2 + 0.7 in IEEE-754 floats exceeds 1.0 slightly (1.0000000000000002? No: 0.7+0.2+0.1 == 1.0, use 0.3+0.6+0.1 -> 1.0 or 0.1+0.2+0.3+0.4)
    budgets = {"core": 0.6, "rotation": 0.3, "quality": 0.1}
    assert sum(budgets.values()) == pytest.approx(1.0)
    portfolio_config.set_budgets(account, budgets)
    assert portfolio_config.load(cfg_path)["budgets"] == budgets


def test_classify_asset_reads_once_and_checks_revision(tmp_path):
    account = tmp_path / "etf_account.json"
    cfg_path = portfolio_config.path_for(account)
    cfg_path.write_text(portfolio_config.EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    cfg = portfolio_config.load(cfg_path)
    rev = portfolio_config.revision(cfg)
    portfolio_config.classify_asset(account, {"kind": "listed", "code": "510300", "asset_class": "equity", "revision": rev})
    assert portfolio_config.load(cfg_path)["asset_classes"]["listed:510300"] == "equity"
    with pytest.raises(ValueError, match="刷新"):
        portfolio_config.classify_asset(account, {"kind": "listed", "code": "510300", "asset_class": "bond", "revision": rev})
