"""Single grammar for formatting and parsing manual booking commands (记账指令)."""

from __future__ import annotations

import re
from typing import Any

from data_provider.security_names import is_listed_code
from src import portfolio_config

COMMAND_PREFIX = "记账指令："
TRADE_COMMANDS = frozenset({"buy", "sell"})
SHORTCUT_TO_OWNER = {shortcut: key for key, shortcut in portfolio_config.OWNER_SHORTCUTS.items()}
NAME_TO_OWNER = {name: key for key, name in portfolio_config.OWNER_NAMES.items()}


def format_listed_command(sleeve: str, side: str, code: str, qty: int | float) -> str:
    """Format a listed buy/sell booking command line with a leading newline."""
    shortcut = portfolio_config.OWNER_SHORTCUTS.get(sleeve)
    if not shortcut or not isinstance(qty, (int, float)) or qty <= 0 or not float(qty).is_integer():
        return ""
    command = "sell" if side == "sell" else "buy"
    return f"\n{COMMAND_PREFIX}{command} {shortcut} {code} {int(qty)} 〔成交价〕"


def format_fund_command(sleeve: str, side: str, code: str, value: int | float) -> str:
    """Format an off-exchange fund subscription (amount) or redemption (shares) command line."""
    shortcut = portfolio_config.OWNER_SHORTCUTS.get(sleeve)
    if not shortcut or not isinstance(value, (int, float)) or value <= 0:
        return ""
    command = "sell" if side == "sell" else "buy"
    text = f"{value:.2f}" if side == "buy" else f"{round(value, 6):g}"
    return f"\n{COMMAND_PREFIX}{command} {shortcut} {code} {text}"


def parse_booking_command(content: str, *, usage: str = "记账指令格式无效") -> tuple[dict[str, Any], list[str]]:
    """Parse one single-line booking command into ledger event fields and optional account tokens."""
    fields = content.strip().split(maxsplit=6)
    if len(fields) < 4 or len(content) > 200 or len(content.strip().splitlines()) != 1:
        raise ValueError(usage)
    side, owner, code, value, *rest = fields
    strategy = SHORTCUT_TO_OWNER.get(owner.lower()) or NAME_TO_OWNER.get(owner)
    if side not in TRADE_COMMANDS or not strategy or not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError(usage)
    if is_listed_code(code):
        if not rest:
            raise ValueError(usage)
        qty, price, *account = [value, *rest]
        if len(account) > 1:
            account = [" ".join(account)]
        if not re.fullmatch(r"[0-9]{1,12}", qty) or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,8})?", price):
            raise ValueError("份额请填正整数，成交价请填正数。")
        return dict(side=side, strategy=strategy, code=code, qty=int(qty), price=float(price)), account
    if side == "buy":
        if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", value):
            raise ValueError("申购金额请填正数，最多两位小数。")
        order: dict[str, Any] = dict(side="fund_pending", strategy=strategy, code=code, amount=float(value))
    else:
        if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,6})?", value):
            raise ValueError("赎回份额请填正数，最多六位小数。")
        order = dict(side="fund_redeem_pending", strategy=strategy, code=code, qty=float(value))
        if rest and re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,4})?%?", rest[0]):
            rate = float(rest[0].rstrip("%"))
            if not 0 <= rate < 100:
                raise ValueError("赎回费率须在 0%（含）至 100%（不含）之间。")
            order["redemption_rate"] = rate
            rest = rest[1:]
    if rest and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", rest[0]):
        order["nav_date"] = rest[0]
        rest = rest[1:]
    elif rest and re.fullmatch(r"[+-][0-9]{1,2}", rest[0]):
        offset = int(rest[0])
        if offset <= 0:
            raise ValueError("净值日偏移仅支持 +1 等正整数（留空即当天，补记历史请在看板操作）。")
        order["nav_day_offset"] = offset
        rest = rest[1:]
    if len(rest) > 1:
        rest = [" ".join(rest)]
    return order, rest
