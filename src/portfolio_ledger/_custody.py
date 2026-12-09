"""Custody Account balances, configuration validation, and Redemption Order reservations."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any

from src.portfolio_config import CUSTODY_TEMPLATE, validate_custody_config

UNKNOWN = "unlocated"


def custody_channel(event: dict[str, Any]) -> str:
    return "fund" if event["side"].startswith("fund_") or event.get("kind") == "fund" else "listed"


def prepare_custody(
    event: dict[str, Any],
    payload: dict[str, Any],
    view: dict[str, Any],
    settings: dict[str, Any] | None,
    *,
    historical: bool = False,
) -> None:
    """Resolve and validate the Custody Account on a new or replayed event."""
    side = event["side"]
    if side in ("cash_assign", "cash_transfer"):
        return
    accounts = (settings or {}).get("accounts", {})
    kind = custody_channel(event)
    owners = view["custody_positions"]
    account = payload.get("trading_account")
    pending = view["fund_pending"].get(event.get("pending_id") or event.get("voided_pending_id"))
    if pending:
        origin = pending.get("trading_account", UNKNOWN)
        if account is not None and account != origin:
            raise ValueError("确认或撤销须沿用原申购账户")
        account = origin
    elif side == "fund_redeem_confirm":
        # Redemption order already locked in its origin Custody Account.
        account = event.get("trading_account", UNKNOWN)
    owner = event.get("from_strategy", event.get("strategy"))
    held = {
        r["account"]: r["qty"]
        for r in owners
        if (r["kind"], r["strategy"], r["code"]) == (kind, owner, event.get("code"))
    }
    outgoing = side in ("assign", "sell", "fund_redeem", "fund_redeem_pending", "fund_redeem_confirm")
    if account is None:
        if historical or not settings:
            account = UNKNOWN
        elif outgoing and len(held) == 1:
            account = next(iter(held))
        elif outgoing or side in ("custody_transfer", "deposit", "withdraw", "dividend", "cash_adjust"):
            raise ValueError("请选择实际交易账户")
        else:
            account = settings["products"].get(f"{kind}:{event.get('code')}", settings["defaults"][kind])
    if not isinstance(account, str) or (account != UNKNOWN and account not in accounts):
        raise ValueError("交易账户不存在")
    if (
        account == UNKNOWN
        and settings
        and not historical
        and not (pending or outgoing or side in ("custody_transfer", "cash_adjust"))
    ):
        raise ValueError("请选择实际交易账户")
    if event.get("code") and account != UNKNOWN and accounts[account]["channel"] != kind:
        raise ValueError("交易账户与产品渠道不匹配")
    cash = view["custody_cash"].get(account, 0)
    if side == "custody_transfer":
        target = payload.get("to_account")
        if not isinstance(target, str) or target not in accounts or target == account:
            raise ValueError("请选择不同的转入账户")
        if event.get("code") and accounts[target]["channel"] != kind:
            raise ValueError("转入账户与产品渠道不匹配")
        event["to_account"] = target
    if (outgoing or (side == "custody_transfer" and event.get("code"))) and event["qty"] > held.get(account, 0):
        raise ValueError("份额超过所选交易账户持仓")
    if side == "buy":
        debit = round(event["price"] * event["qty"] + event["fee"], 2)
    elif side == "sell":
        debit = round(event["fee"] - event["price"] * event["qty"], 2)
    elif side in ("fund_buy", "fund_pending", "withdraw") or (side == "custody_transfer" and not event.get("code")):
        debit = event["amount"]
    else:
        debit = 0
    if debit > cash:
        raise ValueError("所选交易账户现金不足，请先登记入金或账户间划转")
    if account != UNKNOWN or settings or "trading_account" in payload:
        event["trading_account"] = account


def check_redemption_capacity(event: dict[str, Any], view: dict[str, Any]) -> None:
    """Ensure pending Redemption Orders do not overspend Custody Account shares."""
    owner = event.get("from_strategy", event.get("strategy"))
    account = event.get("trading_account", UNKNOWN)
    held = next(
        (
            row["qty"]
            for row in view["custody_positions"]
            if (row["kind"], row["strategy"], row["code"], row["account"]) == ("fund", owner, event["code"], account)
        ),
        0,
    )
    reserved = sum(
        Decimal(str(row["qty"]))
        for order_id, row in view["fund_redeem_pending"].items()
        if order_id != event.get("pending_id")
        and (row["strategy"], row["code"], row.get("trading_account", UNKNOWN)) == (owner, event["code"], account)
    )
    if reserved and Decimal(str(event["qty"])) + reserved > Decimal(str(held)):
        raise ValueError("已预登记的赎回占用份额，本次操作超过可用份额")


class CustodyBalances:
    """In-memory Custody Account cash and share balances accumulated during replay."""

    def __init__(self, initial: dict[str, Any]) -> None:
        self.cash: defaultdict[str, Decimal] = defaultdict(Decimal, {UNKNOWN: Decimal(str(initial["cash"]))})
        self.positions: defaultdict[tuple[str, str, str, str], Decimal] = defaultdict(Decimal)
        for row in initial["positions"]:
            self.positions[UNKNOWN, "listed", row["strategy"], row["code"]] += row["count"]

    def apply(self, event: dict[str, Any], cash_change: float) -> None:
        account = event.get("trading_account", UNKNOWN)
        side = event["side"]
        self.cash[account] += Decimal(str(round(cash_change, 2)))
        if side == "custody_transfer" and event["kind"] == "cash":
            amount = Decimal(str(event["amount"]))
            self.cash[account] -= amount
            self.cash[event["to_account"]] += amount
            return
        if event.get("receipt_only") or side not in (
            "buy",
            "sell",
            "fund_buy",
            "fund_confirm",
            "fund_redeem",
            "fund_redeem_confirm",
            "assign",
            "custody_transfer",
        ):
            return
        kind = custody_channel(event)
        strategy = event.get("strategy", "core")
        key = (account, kind, strategy, event["code"])
        qty = Decimal(str(event["qty"]))
        if side == "assign":
            self.positions[account, kind, event["from_strategy"], event["code"]] -= qty
        if side == "custody_transfer":
            self.positions[event["to_account"], kind, strategy, event["code"]] += qty
        self.positions[key] += -qty if side in ("sell", "fund_redeem", "fund_redeem_confirm", "custody_transfer") else qty

    def view(self) -> dict[str, Any]:
        return {
            "custody_cash": {k: float(v) for k, v in self.cash.items()},
            "custody_positions": [
                {"account": a, "kind": k, "strategy": s, "code": c, "qty": float(q)}
                for (a, k, s, c), q in self.positions.items()
                if q
            ],
        }
