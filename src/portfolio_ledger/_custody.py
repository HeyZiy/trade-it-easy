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
    if side in {"buy", "fund_buy", "fund_pending"} and event.get("funding") == "external":
        debit = 0
    elif side == "buy":
        debit = round(event["price"] * event["qty"] + event["fee"], 2)
    elif side == "sell":
        debit = round(event["fee"] - event["price"] * event["qty"], 2)
    elif side in ("fund_buy", "fund_pending", "withdraw") or (side == "custody_transfer" and not event.get("code")):
        debit = event["amount"]
    else:
        debit = 0
    if debit > cash:
        raise ValueError(f"{event['date']} 所选交易账户现金不足，还差 {debit - cash:.2f} 元")
    if account != UNKNOWN or settings or "trading_account" in payload:
        event["trading_account"] = account


def reserved_redemption_shares(
    view: dict[str, Any],
    owner: str | None,
    code: str | None,
    trading_account: str | None = UNKNOWN,
    *,
    exclude_pending_id: str | None = None,
) -> Decimal:
    """Total share quantity currently reserved by pending Redemption Orders.

    Pass trading_account=None to sum across all Custody Accounts.
    """
    return sum(
        (
            Decimal(str(row["qty"]))
            for order_id, row in view.get("fund_redeem_pending", {}).items()
            if order_id != exclude_pending_id
            and (row["strategy"], row["code"]) == (owner, code)
            and (trading_account is None or row.get("trading_account", UNKNOWN) == trading_account)
        ),
        Decimal(0),
    )


def custody_selection_context(
    view: dict[str, Any],
    settings: dict[str, Any] | None,
    *,
    side: str,
    kind: str,
    code: str,
    strategy: str,
    current_account: str | None = None,
    edit_account: str | None = None,
    locked: bool = False,
) -> dict[str, Any]:
    """Resolve permitted Custody Accounts, balances, and default selection for UI/preview."""
    visible = bool(settings and side and side != "cash_transfer")
    if not visible:
        return {
            "visible": False,
            "locked": False,
            "options": [],
            "selected": "",
            "selected_qty": 0.0,
            "selected_cash": 0.0,
            "target_options": [],
        }
    accounts = settings.get("accounts", {})
    outgoing = side in ("sell", "assign", "fund_redeem", "fund_redeem_pending")
    cash_op = side in ("deposit", "withdraw", "dividend")
    held_by_acc = {
        row["account"]: row["qty"]
        for row in view["custody_positions"]
        if (row["kind"], row["strategy"], row["code"]) == (kind, strategy, code)
    }
    if side == "cash_adjust":
        ids = list(accounts)
    elif outgoing:
        ids = list(held_by_acc)
    else:
        ids = [acc_id for acc_id, row in accounts.items() if cash_op or row["channel"] == kind]
    is_locked = bool(locked or side == "fund_confirm")
    if edit_account and (edit_account == UNKNOWN or is_locked) and edit_account not in ids:
        ids.append(edit_account)
    options = [
        {
            "id": acc_id,
            "name": accounts.get(acc_id, {}).get("name", "待归属"),
            "qty": held_by_acc.get(acc_id, 0.0),
            "cash": view["custody_cash"].get(acc_id, 0.0),
        }
        for acc_id in ids
    ]
    if current_account is not None and current_account in ids:
        selected = current_account
    else:
        preferred = edit_account or (
            None
            if outgoing or cash_op or side == "custody_transfer"
            else (settings["products"].get(f"{kind}:{code}") or settings["defaults"].get(kind))
        )
        if preferred and preferred in ids:
            selected = preferred
        elif len(ids) == 1:
            selected = ids[0]
        else:
            selected = ""
    selected_row = next((opt for opt in options if opt["id"] == selected), None)
    target_options = (
        [
            {"id": acc_id, "name": row["name"]}
            for acc_id, row in accounts.items()
            if acc_id != selected and (kind == "cash" or row["channel"] == kind)
        ]
        if side == "custody_transfer"
        else []
    )
    return {
        "visible": True,
        "locked": is_locked,
        "options": options,
        "selected": selected,
        "selected_qty": selected_row["qty"] if selected_row else 0.0,
        "selected_cash": selected_row["cash"] if selected_row else 0.0,
        "target_options": target_options,
    }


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
    reserved = reserved_redemption_shares(
        view, owner, event["code"], account, exclude_pending_id=event.get("pending_id")
    )
    if reserved and Decimal(str(event["qty"])) + reserved > Decimal(str(held)):
        raise ValueError("已预登记的赎回占用份额，本次操作超过可用份额")


class CustodyBalances:
    """In-memory Custody Account cash and share balances accumulated during replay."""

    def __init__(self) -> None:
        self.cash: defaultdict[str, Decimal] = defaultdict(Decimal, {UNKNOWN: Decimal(0)})
        self.positions: defaultdict[tuple[str, str, str, str], Decimal] = defaultdict(Decimal)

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
