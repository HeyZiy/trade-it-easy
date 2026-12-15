"""Off-exchange fund holding lots (FIFO), fee-tier sell date projection, and sell reminders."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
import logging
import math
import re
from typing import Any
from uuid import uuid4

from src import portfolio_config
from src.portfolio_ledger._custody import UNKNOWN, reserved_redemption_shares
from src.portfolio_ledger._ports import TradingCalendar
from src.portfolio_ledger._replay import current_owners, fund_code, positive
from src.trading_calendar import SHANGHAI

logger = logging.getLogger(__name__)

_REMINDER_ID_RE = re.compile(r"[0-9a-f]{32}")
_PLANNED_SCOPES = frozenset({"lot", "all", "custom"})
_CONFIRM_LAGS = (1, 2)


def _next_weekdays(day: date, count: int) -> list[date]:
    days: list[date] = []
    cursor = day
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def _weekdays_between(start: date, end: date) -> list[date]:
    days: list[date] = []
    cursor = start
    while cursor <= end:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def effective_trade_day(day: date, calendar: TradingCalendar) -> date:
    """Return the first trading day on or after `day`."""
    days = calendar.trading_dates(day, day + timedelta(days=30))
    if days:
        return days[0]
    return _next_weekdays(day, 1)[0]


def nth_trading_day_after(day: date, offset: int, calendar: TradingCalendar) -> date:
    """Return the `offset`-th trading day strictly after `day` (or `effective_trade_day` if offset <= 0)."""
    if offset <= 0:
        return effective_trade_day(day, calendar)
    days = calendar.trading_dates(day + timedelta(days=1), day + timedelta(days=max(30, offset * 7 + 30)))
    if len(days) >= offset:
        return days[offset - 1]
    tail_start = (days[-1] if days else day) + timedelta(days=1)
    return _next_weekdays(tail_start, offset - len(days))[-1]


def confirm_date_for(buy_date: date, confirm_lag: int, calendar: TradingCalendar) -> date:
    """Compute fund subscription confirmation date from subscription NAV date."""
    return nth_trading_day_after(effective_trade_day(buy_date, calendar), confirm_lag, calendar)


def project_sell_date(
    buy_date: str | date,
    target_days: int,
    *,
    confirm_lag: int = 1,
    redeem_lag: int | None = None,
    confirm_date_override: str | date | None = None,
    today: date | None = None,
    calendar: TradingCalendar,
) -> dict[str, Any]:
    """Project the earliest redemption submission trading day satisfying `redeem_confirm - buy_confirm >= target_days`."""
    buy_dt = buy_date if isinstance(buy_date, date) else date.fromisoformat(buy_date)
    if type(target_days) is not int or not 0 <= target_days <= 3650:
        raise ValueError("目标持有天数须为 0 至 3650 的整数")
    if confirm_lag not in _CONFIRM_LAGS:
        raise ValueError("申购确认周期仅支持 T+1 或 T+2")
    eff_redeem_lag = confirm_lag if redeem_lag is None else redeem_lag
    if eff_redeem_lag not in _CONFIRM_LAGS:
        raise ValueError("赎回确认周期仅支持 T+1 或 T+2")

    if confirm_date_override is not None:
        confirm_dt = (
            confirm_date_override
            if isinstance(confirm_date_override, date)
            else date.fromisoformat(confirm_date_override)
        )
        if confirm_dt < buy_dt:
            raise ValueError("申购确认日不能早于买入日")
    else:
        confirm_dt = confirm_date_for(buy_dt, confirm_lag, calendar)

    min_redeem_confirm = confirm_dt + timedelta(days=target_days)
    search_end = min_redeem_confirm + timedelta(days=30)
    candidates = list(calendar.trading_dates(confirm_dt, search_end))
    probe_start = (candidates[-1] + timedelta(days=1)) if candidates else confirm_dt
    if not candidates or (
        candidates[-1] < search_end
        and not calendar.trading_dates(probe_start, search_end + timedelta(days=30))
    ):
        # Extend beyond the published calendar horizon with Mon-Fri weekdays.
        candidates.extend(_weekdays_between(probe_start, search_end))

    sell_dt = None
    redeem_confirm_dt = None
    for candidate in candidates:
        rc = nth_trading_day_after(candidate, eff_redeem_lag, calendar)
        if rc >= min_redeem_confirm:
            sell_dt = candidate
            redeem_confirm_dt = rc
            break
    if sell_dt is None or redeem_confirm_dt is None:
        cursor = (candidates[-1] if candidates else min_redeem_confirm) + timedelta(days=1)
        for _ in range(90):
            if cursor.weekday() < 5:
                rc = nth_trading_day_after(cursor, eff_redeem_lag, calendar)
                if rc >= min_redeem_confirm:
                    sell_dt = cursor
                    redeem_confirm_dt = rc
                    break
            cursor += timedelta(days=1)
    assert sell_dt is not None and redeem_confirm_dt is not None
    calendar_fallback = (
        (confirm_date_override is None and not calendar.trading_dates(confirm_dt, confirm_dt))
        or not calendar.trading_dates(sell_dt, sell_dt)
        or not calendar.trading_dates(redeem_confirm_dt, redeem_confirm_dt)
    )

    result: dict[str, Any] = {
        "buy_date": buy_dt.isoformat(),
        "confirm_date": confirm_dt.isoformat(),
        "confirm_lag": confirm_lag,
        "redeem_lag": eff_redeem_lag,
        "target_days": target_days,
        "sell_date": sell_dt.isoformat(),
        "redeem_confirm_date": redeem_confirm_dt.isoformat(),
        "holding_days_on_sell": (redeem_confirm_dt - confirm_dt).days,
        "calendar_fallback": calendar_fallback,
    }
    if today is not None:
        next_submit = effective_trade_day(today, calendar)
        next_submit_confirm = nth_trading_day_after(next_submit, eff_redeem_lag, calendar)
        result.update(
            held_days=max(0, (today - confirm_dt).days),
            holding_days_if_sold_now=max(0, (next_submit_confirm - confirm_dt).days),
            days_until_sell=(sell_dt - today).days,
            ready_now=sell_dt <= next_submit,
        )
    return result


def _consume_fifo(queue: list[dict[str, Any]], qty: Decimal) -> list[dict[str, Any]]:
    """Consume `qty` shares from the head of `queue` and return the moved/consumed slices."""
    remaining = qty
    taken: list[dict[str, Any]] = []
    while remaining > 0 and queue:
        head = queue[0]
        head_qty: Decimal = head["qty"]
        if head_qty <= remaining:
            taken.append(head)
            queue.pop(0)
            remaining -= head_qty
        else:
            taken.append({**head, "qty": remaining})
            head["qty"] = head_qty - remaining
            remaining = Decimal(0)
    return taken


def compute_fund_lots(
    state: dict[str, Any],
    *,
    calendar: TradingCalendar,
    today: date,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Derive remaining off-exchange fund lots (FIFO) and per-slice holding summaries from ledger events."""
    today_iso = today.isoformat()
    queues: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    pending_orders: dict[str, dict[str, Any]] = {}
    redeem_reserved: dict[tuple[str, str, str], Decimal] = {}

    for raw in state.get("events", ()):
        if raw["date"] > today_iso:
            continue
        event = current_owners(raw)
        side = event["side"]
        strategy = event.get("strategy", "core")
        account = event.get("trading_account", UNKNOWN)
        code = event.get("code")
        if not code:
            continue

        if side == "fund_pending":
            pending_orders[event["id"]] = event
        elif side == "fund_void":
            pending_orders.pop(event["voided_pending_id"], None)
        elif side == "fund_redeem_pending":
            key = (strategy, code, account)
            redeem_reserved[key] = redeem_reserved.get(key, Decimal(0)) + Decimal(str(event["qty"]))
        elif side == "fund_redeem_void":
            # Look up voided redemption order qty from prior events
            voided_id = event["voided_pending_id"]
            for prev in state.get("events", ()):
                if prev["id"] == voided_id:
                    key = (current_owners(prev).get("strategy", "core"), prev["code"], prev.get("trading_account", UNKNOWN))
                    redeem_reserved[key] = max(Decimal(0), redeem_reserved.get(key, Decimal(0)) - Decimal(str(prev["qty"])))
                    break
        elif side in {"fund_buy", "fund_confirm"}:
            if side == "fund_confirm":
                pending_orders.pop(event["pending_id"], None)
            buy_date_str = event.get("original_buy_date") or event.get("nav_date") or event["date"]
            qty = Decimal(str(event["qty"]))
            queues.setdefault((strategy, code, account), []).append(
                {
                    "lot_id": event.get("pending_id") or event["id"],
                    "event_id": event["id"],
                    "side": side,
                    "code": code,
                    "strategy": strategy,
                    "trading_account": account,
                    "buy_date": buy_date_str,
                    "original_qty": qty,
                    "qty": qty,
                }
            )
        elif side == "fund_redeem_confirm":
            pending_id = event["pending_id"]
            key = (strategy, code, account)
            redeem_reserved[key] = max(Decimal(0), redeem_reserved.get(key, Decimal(0)) - Decimal(str(event["qty"])))
            _consume_fifo(queues.setdefault(key, []), Decimal(str(event["qty"])))
        elif side == "fund_redeem" and not event.get("receipt_only"):
            key = (strategy, code, account)
            if "pending_id" in event:
                redeem_reserved[key] = max(Decimal(0), redeem_reserved.get(key, Decimal(0)) - Decimal(str(event["qty"])))
            _consume_fifo(queues.setdefault(key, []), Decimal(str(event["qty"])))
        elif side == "assign" and event.get("kind") == "fund":
            src_key = (event["from_strategy"], code, account)
            dst_key = (strategy, code, account)
            moved = _consume_fifo(queues.setdefault(src_key, []), Decimal(str(event["qty"])))
            for piece in moved:
                queues.setdefault(dst_key, []).append({**piece, "strategy": strategy})
        elif side == "custody_transfer" and event.get("kind") == "fund":
            src_key = (strategy, code, account)
            dst_key = (strategy, code, event["to_account"])
            moved = _consume_fifo(queues.setdefault(src_key, []), Decimal(str(event["qty"])))
            for piece in moved:
                queues.setdefault(dst_key, []).append({**piece, "trading_account": event["to_account"]})

    lots: list[dict[str, Any]] = []
    by_slice: dict[str, dict[str, Any]] = {}
    for (strategy, code, account), queue in sorted(queues.items()):
        active = [row for row in queue if row["qty"] > 0]
        if not active:
            continue
        reserved = redeem_reserved.get((strategy, code, account), Decimal(0))
        slice_lots: list[dict[str, Any]] = []
        lag = portfolio_config.fund_confirm_lag(config or {}, code)
        for row in active:
            lot_reserved = min(row["qty"], reserved)
            reserved -= lot_reserved
            available = row["qty"] - lot_reserved
            proj7 = project_sell_date(row["buy_date"], 7, confirm_lag=lag, today=today, calendar=calendar)
            formatted = {
                "lot_id": row["lot_id"],
                "event_id": row["event_id"],
                "side": row["side"],
                "code": code,
                "strategy": strategy,
                "trading_account": account,
                "buy_date": row["buy_date"],
                "confirm_date": proj7["confirm_date"],
                "confirm_lag": lag,
                "original_qty": float(row["original_qty"]),
                "qty": float(row["qty"]),
                "available_qty": float(available),
                "reserved_qty": float(lot_reserved),
                "held_days": proj7["held_days"],
                "holding_days_if_sold_now": proj7["holding_days_if_sold_now"],
                "min_7d_sell_date": proj7["sell_date"],
                "ready_7d": proj7["ready_now"],
            }
            lots.append(formatted)
            slice_lots.append(formatted)

        buy_dates = [r["buy_date"] for r in slice_lots]
        held_days = [r["held_days"] for r in slice_lots]
        all_7d_sell_dates = [r["min_7d_sell_date"] for r in slice_lots]
        by_slice[f"{strategy}|{code}|{account}"] = {
            "strategy": strategy,
            "code": code,
            "trading_account": account,
            "lot_count": len(slice_lots),
            "earliest_buy_date": min(buy_dates),
            "latest_buy_date": max(buy_dates),
            "min_held_days": min(held_days),
            "max_held_days": max(held_days),
            "all_7d_ready": all(r["ready_7d"] for r in slice_lots),
            "all_7d_sell_date": max(all_7d_sell_dates),
        }
    return {"lots": lots, "by_slice": by_slice}


def _validate_reminder_payload(
    payload: Any,
    *,
    config: dict[str, Any],
    today: date,
    calendar: TradingCalendar,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("预约卖出参数缺失")
    code = fund_code(str(payload.get("code") or "").strip())
    strategy = payload.get("strategy", "core")
    if not isinstance(strategy, str) or strategy not in portfolio_config.FUND_OWNERS:
        raise ValueError("请选择有效的场外基金所属策略")

    raw_account = payload.get("trading_account")
    trading_account = UNKNOWN
    if raw_account not in (None, "", UNKNOWN):
        settings = config.get("trading_accounts", {})
        if not isinstance(raw_account, str) or settings.get("accounts", {}).get(raw_account, {}).get("channel") != "fund":
            raise ValueError("请选择有效的场外交易账户")
        trading_account = raw_account

    buy_date_raw = str(payload.get("buy_date") or "").strip()
    try:
        buy_dt = date.fromisoformat(buy_date_raw)
    except ValueError:
        raise ValueError("请选择有效的买入日期") from None
    if buy_dt > today:
        raise ValueError("买入日期不能晚于今天")

    confirm_lag = payload.get("confirm_lag", portfolio_config.fund_confirm_lag(config, code))
    if type(confirm_lag) is not int or confirm_lag not in _CONFIRM_LAGS:
        raise ValueError("申购确认周期仅支持 T+1 或 T+2")

    target_days = payload.get("target_days", 7)
    if type(target_days) is not int or not 0 <= target_days <= 3650:
        raise ValueError("目标持有天数须为 0 至 3650 的整数")

    confirm_override = payload.get("confirm_date")
    if confirm_override in ("", None):
        confirm_override = None
    else:
        try:
            date.fromisoformat(str(confirm_override))
        except ValueError:
            raise ValueError("申购确认日格式无效") from None

    projection = project_sell_date(
        buy_dt,
        target_days,
        confirm_lag=confirm_lag,
        confirm_date_override=confirm_override,
        today=today,
        calendar=calendar,
    )

    remind_raw = str(payload.get("remind_date") or projection["sell_date"]).strip()
    try:
        remind_dt = date.fromisoformat(remind_raw)
    except ValueError:
        raise ValueError("请选择有效的提醒日期") from None

    advance_days = payload.get("advance_days", 0)
    if type(advance_days) is not int or advance_days not in (0, 1):
        raise ValueError("提前提醒天数仅支持 0 或 1")

    planned_scope = payload.get("planned_scope", "all")
    if planned_scope not in _PLANNED_SCOPES:
        raise ValueError("卖出范围无效")

    planned_qty = payload.get("planned_qty")
    if planned_qty in ("", None):
        if planned_scope == "custom":
            raise ValueError("自定义卖出份额时须填写份额")
        planned_qty_val = None
    else:
        if not positive(planned_qty) or planned_qty > 1e9 or round(planned_qty, 6) != planned_qty:
            raise ValueError("计划卖出份额须为正数，最多六位小数")
        planned_qty_val = float(planned_qty)

    target_fee_rate = payload.get("target_fee_rate")
    if target_fee_rate in ("", None):
        fee_rate_val = None
    else:
        if type(target_fee_rate) not in (int, float) or not math.isfinite(target_fee_rate) or not 0 <= target_fee_rate < 100:
            raise ValueError("目标赎回费率须在 0%（含）至 100%（不含）之间")
        fee_rate_val = float(target_fee_rate)

    note = str(payload.get("note") or "").strip()
    if len(note) > 80:
        raise ValueError("备注最多 80 字")

    lot_id = payload.get("lot_id")
    if lot_id in ("", None):
        lot_id = None
    elif not isinstance(lot_id, str) or len(lot_id) > 100:
        raise ValueError("关联批次标识无效")

    reminder_id = str(payload.get("id") or "").strip()
    if reminder_id and not _REMINDER_ID_RE.fullmatch(reminder_id):
        raise ValueError("预约提醒标识无效")

    return {
        "id": reminder_id,
        "code": code,
        "strategy": strategy,
        "trading_account": trading_account,
        "lot_id": lot_id,
        "buy_date": projection["buy_date"],
        "confirm_date": projection["confirm_date"],
        "confirm_lag": confirm_lag,
        "target_days": target_days,
        "remind_date": remind_dt.isoformat(),
        "redeem_confirm_date": projection["redeem_confirm_date"],
        "advance_days": advance_days,
        "planned_scope": planned_scope,
        "planned_qty": planned_qty_val,
        "target_fee_rate": fee_rate_val,
        "note": note,
    }


def save_reminder_in_state(
    reminders_state: dict[str, Any],
    payload: dict[str, Any],
    *,
    config: dict[str, Any],
    today: date,
    now: datetime | None = None,
    calendar: TradingCalendar,
) -> dict[str, Any]:
    """Validate and upsert a fund sell reminder inside the single ledger lock."""
    validated = _validate_reminder_payload(payload, config=config, today=today, calendar=calendar)
    reminders = reminders_state.setdefault("reminders", [])
    stamp = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI).isoformat(timespec="seconds")
    if validated["id"]:
        index = next((i for i, row in enumerate(reminders) if row.get("id") == validated["id"]), None)
        if index is None:
            raise ValueError("预约卖出提醒不存在，请刷新后核对")
        previous = reminders[index]
        if previous.get("status") != "pending":
            raise ValueError("仅待处理的预约提醒可修改")
        record = {
            **previous,
            **validated,
            "updated_at": stamp,
        }
        if record["remind_date"] != previous.get("remind_date") or record["advance_days"] != previous.get("advance_days"):
            record.pop("last_notified_date", None)
        reminders[index] = record
    else:
        record = {
            **validated,
            "id": uuid4().hex,
            "status": "pending",
            "created_at": stamp,
            "completed_event_id": None,
        }
        reminders.append(record)
    logger.info("[预约卖出] 已保存：%s 策略=%s 提醒日=%s", record["code"], record["strategy"], record["remind_date"])
    return record


def delete_reminder_in_state(reminders_state: dict[str, Any], reminder_id: str) -> bool:
    """Cancel/remove a reminder by ID; return True if modified."""
    if not reminder_id:
        raise ValueError("缺少预约提醒标识")
    reminders = reminders_state.get("reminders", [])
    remaining = [row for row in reminders if row.get("id") != reminder_id]
    if len(remaining) < len(reminders):
        reminders_state["reminders"] = remaining
        logger.info("[预约卖出] 已删除：%s", reminder_id)
        return True
    return False


def mark_reminder_executed(
    reminders_state: dict[str, Any],
    reminder_id: str,
    *,
    event_id: str,
    today: date,
) -> bool:
    """Mark a matching pending reminder as executed when the user records a redemption."""
    if not reminder_id:
        return False
    for row in reminders_state.get("reminders", ()):
        if row.get("id") == reminder_id and row.get("status") == "pending":
            row["status"] = "executed"
            row["completed_event_id"] = event_id
            row["executed_at"] = today.isoformat()
            logger.info("[预约卖出] 已完成转赎回：%s -> %s", reminder_id, event_id)
            return True
    return False


def _slice_has_shares(view: dict[str, Any], row: dict[str, Any]) -> bool:
    strategy = row.get("strategy", "core")
    code = row.get("code")
    account = row.get("trading_account", UNKNOWN)
    if account != UNKNOWN and view.get("trading_accounts"):
        held = sum(
            pos["qty"]
            for pos in view.get("custody_positions", ())
            if (pos["kind"], pos["strategy"], pos["code"], pos["account"]) == ("fund", strategy, code, account)
        )
        reserved = float(reserved_redemption_shares(view, strategy, code, account))
        pending = sum(
            order["amount"]
            for order in view.get("fund_pending", {}).values()
            if (order["strategy"], order["code"], order.get("trading_account", UNKNOWN)) == (strategy, code, account)
        )
        return round(held - reserved, 6) > 0 or pending > 0
    held = view.get("strategy_fund_positions", {}).get(strategy, {}).get(code, {}).get("qty", 0)
    reserved = sum(
        float(order["qty"])
        for order in view.get("fund_redeem_pending", {}).values()
        if (order["strategy"], order["code"]) == (strategy, code)
    )
    pending = sum(
        order["amount"]
        for order in view.get("fund_pending", {}).values()
        if (order["strategy"], order["code"]) == (strategy, code)
    )
    return round(held - reserved, 6) > 0 or pending > 0


def expire_sold_out_reminders(reminders_state: dict[str, Any], view: dict[str, Any], *, today: date) -> bool:
    """Expire pending reminders whose underlying fund slice has zero shares and no pending subscriptions."""
    dirty = False
    for row in reminders_state.get("reminders", ()):
        if row.get("status") == "pending" and not _slice_has_shares(view, row):
            row["status"] = "expired"
            row["expired_at"] = today.isoformat()
            dirty = True
    return dirty


def collect_due_reminders(
    reminders_state: dict[str, Any],
    *,
    view: dict[str, Any],
    today: date,
    calendar: TradingCalendar,
    mark_notified: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Collect due reminders for the 18:30 close window (next trading day) without spamming overdue items."""
    dirty = expire_sold_out_reminders(reminders_state, view, today=today)
    next_trade_day = nth_trading_day_after(today, 1, calendar)
    advance_day = nth_trading_day_after(today, 2, calendar)
    newly_due: list[dict[str, Any]] = []
    overdue_pending: list[dict[str, Any]] = []

    for row in reminders_state.get("reminders", ()):
        if row.get("status") != "pending":
            continue
        cutoff = advance_day if row.get("advance_days") == 1 else next_trade_day
        remind_iso = row["remind_date"]
        if remind_iso > cutoff.isoformat():
            continue
        if row.get("last_notified_date") == remind_iso:
            overdue_pending.append(dict(row))
            continue
        newly_due.append(dict(row))
        if mark_notified:
            row["last_notified_date"] = remind_iso
            dirty = True

    return newly_due, overdue_pending, dirty


def future_suppressed_codes(
    reminders_state: dict[str, Any] | None,
    *,
    through_day: str,
    strategy: str = "core",
) -> dict[str, dict[str, Any]]:
    """Map fund codes with active future sell reminders (`remind_date > through_day`) to the earliest reminder."""
    suppressed: dict[str, dict[str, Any]] = {}
    if not reminders_state:
        return suppressed
    for row in reminders_state.get("reminders", ()):
        if row.get("status") != "pending":
            continue
        if row.get("strategy") != strategy:
            continue
        if row.get("remind_date", "") <= through_day:
            continue
        code = row["code"]
        existing = suppressed.get(code)
        if existing is None or row["remind_date"] < existing["remind_date"]:
            suppressed[code] = dict(row)
    return suppressed


def active_reminders_view(
    reminders_state: dict[str, Any] | None,
    *,
    today: date,
    calendar: TradingCalendar,
) -> list[dict[str, Any]]:
    """Build enriched active reminders sorted by remind_date for dashboard display."""
    if not reminders_state:
        return []
    next_trade_day = nth_trading_day_after(today, 1, calendar).isoformat()
    today_iso = today.isoformat()
    items: list[dict[str, Any]] = []
    for row in reminders_state.get("reminders", ()):
        if row.get("status") != "pending":
            continue
        remind_iso = row["remind_date"]
        remind_dt = date.fromisoformat(remind_iso)
        proj = project_sell_date(
            row["buy_date"],
            row["target_days"],
            confirm_lag=row.get("confirm_lag", 1),
            confirm_date_override=row.get("confirm_date"),
            today=today,
            calendar=calendar,
        )
        items.append(
            {
                **row,
                "held_days": proj["held_days"],
                "holding_days_if_sold_now": proj["holding_days_if_sold_now"],
                "days_remaining": (remind_dt - today).days,
                "due_today": remind_iso <= today_iso,
                "due_next_trade_day": remind_iso <= next_trade_day,
            }
        )
    items.sort(key=lambda item: (item["remind_date"], item["code"]))
    return items
