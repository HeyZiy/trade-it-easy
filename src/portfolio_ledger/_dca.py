"""DCA Plan scheduling, due-date resolution, and ledger-coordinated installment recording."""

from __future__ import annotations

from calendar import monthrange
from datetime import date, timedelta
import logging
import re
from typing import Any
from uuid import uuid4

from src.market_calendars import CN, MARKETS, infer_market, is_market_open
from src.portfolio_ledger._custody import UNKNOWN
from src.portfolio_ledger._ports import ConfigSnapshot, TradingCalendar
from src.portfolio_ledger._replay import (
    display_event,
    fund_code,
    fund_strategy,
    make_event,
    positive,
    replay_snapshot,
)
from src.portfolio_ledger._ports import Catalog, SignalLifecycle
from src.portfolio_ledger._store import first_date, deleted_subscription_events, ledger_revision

logger = logging.getLogger(__name__)

DCA_REQUEST_PREFIX = "dca-"
FREQUENCIES = ("monthly", "weekly", "daily")
HISTORY_DAYS = 60
PLAN_TERMS = ("code", "strategy", "amount", "frequency", "anchor", "trading_account", "market")
POSTPONE_MAX_DAYS = 15
AGING_TRADING_DAYS = 5
NEXT_DUE_WINDOW_DAYS = 31 + POSTPONE_MAX_DAYS

_PLAN_ID_RE = re.compile(r"[0-9a-f]{32}")
_DCA_EVENT_RE = re.compile(
    rf"{DCA_REQUEST_PREFIX}({_PLAN_ID_RE.pattern})-(\d{{4}}-\d{{2}}-\d{{2}})(?:-r([1-9]\d*))?"
)


def extract_dca_link(event: dict[str, Any]) -> dict[str, Any] | None:
    """Return canonical DCA metadata from first-class field or legacy ID/request fields."""
    if "dca" in event and isinstance(event["dca"], dict):
        return event["dca"]
    match = _DCA_EVENT_RE.fullmatch(event.get("id", ""))
    if not match:
        return None
    manual_id = event.get("request", {}).get("dca_manual")
    return {
        "plan_id": match[1],
        "due_date": match[2],
        "attempt": int(match[3] or 0),
        "manual": bool(manual_id),
        "manual_id": manual_id,
    }


def is_dca_subscription(event: dict[str, Any] | str) -> bool:
    """Detect whether an event or event ID belongs to a DCA Plan subscription."""
    if isinstance(event, str):
        return _DCA_EVENT_RE.fullmatch(event) is not None
    return extract_dca_link(event) is not None


def validated_plan(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("定投计划参数缺失")
    code = fund_code(str(payload.get("code") or "").strip())
    amount = payload.get("amount")
    if not positive(amount) or round(amount, 2) != amount:
        raise ValueError("每期金额须为正数，最多两位小数")
    frequency = payload.get("frequency")
    if frequency not in FREQUENCIES:
        raise ValueError("扣款周期只支持每日、每周或每月")
    anchor = payload.get("anchor")
    if frequency == "daily":
        anchor = None
    elif type(anchor) is not int or not 1 <= anchor <= (31 if frequency == "monthly" else 5):
        raise ValueError("月定投扣款日须为 1-31，周定投须为周一到周五")
    note = str(payload.get("note") or "").strip()
    if len(note) > 50:
        raise ValueError("备注最多 50 字")
    enabled = payload.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("启用状态须为 true 或 false")
    plan_id = str(payload.get("id") or "").strip()
    if plan_id and not _PLAN_ID_RE.fullmatch(plan_id):
        raise ValueError("定投计划标识无效")
    market = payload.get("market")
    if market in (None, ""):
        market = None
    elif market not in MARKETS:
        raise ValueError("交易市场只支持 A股、美股或欧股")
    result = {
        "id": plan_id,
        "code": code,
        "strategy": fund_strategy(payload),
        "amount": float(amount),
        "frequency": frequency,
        "anchor": anchor,
        "enabled": enabled,
        "note": note,
    }
    if market is not None:
        result["market"] = market
    return result


def save_plan_in_state(
    plans_state: dict[str, Any],
    payload: dict[str, Any],
    *,
    config: dict[str, Any],
    today: date,
) -> dict[str, Any]:
    """Validate and upsert a DCA Plan inside an already-locked plans_state."""
    plan = validated_plan(payload)
    if payload.get("trading_account"):
        settings = config.get("trading_accounts", {})
        account = payload["trading_account"]
        if not isinstance(account, str) or settings.get("accounts", {}).get(account, {}).get("channel") != "fund":
            raise ValueError("请选择有效的场外扣款账户")
        plan["trading_account"] = account
    plans = plans_state["plans"]
    if plan["id"]:
        index = next((i for i, row in enumerate(plans) if row.get("id") == plan["id"]), None)
        if index is None:
            raise ValueError("定投计划不存在，可能已被删除，请刷新")
        previous = plans[index]
        if "trading_account" not in payload and "trading_account" in previous:
            plan["trading_account"] = previous["trading_account"]
        if "market" not in payload and "market" in previous:
            plan["market"] = previous["market"]
        if "strategy" not in payload:
            plan["strategy"] = fund_strategy(previous)
        plan["created_on"] = previous.get("created_on") or today.isoformat()
        if any(plan.get(key) != previous.get(key) for key in PLAN_TERMS) or (
            plan["enabled"] and not previous.get("enabled", True)
        ):
            plan["effective_on"] = today.isoformat()
        elif "effective_on" in previous:
            plan["effective_on"] = previous["effective_on"]
        plans[index] = plan
    else:
        plan["id"] = uuid4().hex
        plan["created_on"] = today.isoformat()
        plans.append(plan)
    logger.info("[定投] 计划已保存：%s %s 每期 %.2f 元", plan["code"], plan["frequency"], plan["amount"])
    return plan


def delete_plan_in_state(plans_state: dict[str, Any], plan_id: str) -> bool:
    """Remove a DCA Plan from plans_state; return True if modified."""
    if not plan_id:
        raise ValueError("缺少定投计划标识")
    remaining = [row for row in plans_state["plans"] if row.get("id") != plan_id]
    if len(remaining) < len(plans_state["plans"]):
        plans_state["plans"] = remaining
        plans_state.get("failures", {}).pop(plan_id, None)
        logger.info("[定投] 计划已删除：%s", plan_id)
        return True
    return False


class _MarketCalendar:
    """Intersect the A-share trading calendar with an underlying foreign market's open days."""

    def __init__(self, base: TradingCalendar, market: str) -> None:
        self._base = base
        self._market = market

    def trading_dates(self, start: date, end: date) -> list[date]:
        return [day for day in self._base.trading_dates(start, end) if is_market_open(self._market, day)]

    def latest_trading_day_on_or_before(self, day: date, *, fallback: date | None = None) -> date | None:
        days = self.trading_dates(day - timedelta(days=30), day)
        return days[-1] if days else fallback

    def trading_days_lag(self, start: date, end: date) -> int | None:
        days = self.trading_dates(start, end)
        return len(days) - 1 if days else None


def _market_names(codes: set[str], catalog: Catalog | None) -> dict[str, str]:
    if not codes or catalog is None:
        return {}
    try:
        return catalog.fund_names_for(codes)
    except Exception:
        logger.warning("读取基金简称失败，定投按 A 股交易日历处理", exc_info=True)
        return {}


def _effective_market(plan: dict[str, Any], names: dict[str, str]) -> str:
    explicit = plan.get("market")
    if explicit in MARKETS:
        return explicit
    return infer_market(names.get(plan["code"]))


def _market_calendar(base: TradingCalendar, market: str) -> TradingCalendar:
    if market == CN:
        return base
    return _MarketCalendar(base, market)


def _postponed(day: date, calendar: TradingCalendar) -> date | None:
    days = calendar.trading_dates(day, day + timedelta(days=POSTPONE_MAX_DAYS))
    return days[0] if days else None


def _created_on(plan: dict[str, Any]) -> date:
    try:
        return date.fromisoformat(plan["created_on"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("定投计划缺少有效的 created_on，请删除后重建该计划") from None


def _base_dates(plan: dict[str, Any], window_start: date, window_end: date):
    if plan["frequency"] == "monthly":
        first = window_start - timedelta(days=31)
        year, month = first.year, first.month
        while (year, month) <= (window_end.year, window_end.month):
            yield date(year, month, min(plan["anchor"], monthrange(year, month)[1]))
            month += 1
            if month == 13:
                year, month = year + 1, 1
    else:
        monday = window_start - timedelta(days=window_start.weekday() + 7)
        while monday <= window_end:
            yield monday + timedelta(days=plan["anchor"] - 1)
            monday += timedelta(days=7)


def due_dates(plan: dict[str, Any], window_start: date, window_end: date, *, calendar: TradingCalendar) -> list[date]:
    """Compute scheduled DCA due dates after plan effective_on within [window_start, window_end]."""
    effective = _created_on(plan)
    if "effective_on" in plan:
        effective = date.fromisoformat(plan["effective_on"])
    if plan["frequency"] == "daily":
        start = max(window_start, effective)
        return calendar.trading_dates(start, window_end) if start <= window_end else []
    dues: list[date] = []
    for base in _base_dates(plan, window_start, window_end):
        if base < effective:
            continue
        due = _postponed(base, calendar)
        if due is not None and window_start <= due <= window_end:
            dues.append(due)
    return sorted(set(dues))


def _request_id(plan: dict[str, Any], due: date) -> str:
    return f"{DCA_REQUEST_PREFIX}{plan['id']}-{due.isoformat()}"


def _restoration_terms(event: dict[str, Any]) -> dict[str, Any]:
    account = event.get("trading_account")
    return {
        "code": event["code"],
        "strategy": fund_strategy(event),
        "amount": event["amount"],
        "trading_account": None if account == UNKNOWN else account,
    }


def _next_due(plan: dict[str, Any], today: date, known_ids: set[str], *, calendar: TradingCalendar) -> str | None:
    if not plan.get("enabled", True):
        return None
    dues = due_dates(plan, today, today + timedelta(days=NEXT_DUE_WINDOW_DAYS), calendar=calendar)
    return next((due.isoformat() for due in dues if _request_id(plan, due) not in known_ids), None)


def _warn_aging_pendings(
    state: dict[str, Any],
    run_day: date,
    *,
    config: dict[str, Any],
    catalog: Catalog,
    calendar: TradingCalendar,
    plans: list[dict[str, Any]] = (),  # type: ignore[assignment]
) -> list[str]:
    warnings: list[str] = []
    pendings = list(replay_snapshot(state, run_day.isoformat(), config=config, catalog=catalog)["fund_pending"].values())
    if not pendings:
        return warnings
    names = _market_names({pending["code"] for pending in pendings}, catalog)
    plan_markets = {
        (row.get("code"), row.get("strategy", "core")): row["market"]
        for row in plans
        if row.get("market") in MARKETS
    }
    for pending in pendings:
        market = plan_markets.get((pending["code"], pending.get("strategy", "core"))) or infer_market(names.get(pending["code"]))
        cal = _market_calendar(calendar, market)
        lag = cal.trading_days_lag(date.fromisoformat(pending["nav_date"]), run_day)
        if lag is not None and lag > AGING_TRADING_DAYS:
            msg = f"[定投] {pending['code']} {pending['nav_date']} 扣款已 {lag} 个交易日未确认份额，请检查该日净值是否公布"
            logger.warning(msg)
            warnings.append(msg)
    return warnings


def _record_failures(plans_state: dict[str, Any], failures: dict[str, dict[str, Any]]) -> bool:
    stored = plans_state.setdefault("failures", {})
    active_ids = {plan["id"] for plan in plans_state["plans"]}
    changed = False
    for plan_id in active_ids.intersection(failures):
        failure = failures[plan_id]
        previous = stored.get(plan_id)
        newer = previous is None or (failure["due_date"], failure["date"]) >= (previous["due_date"], previous["date"])
        if newer and failure != previous:
            stored[plan_id] = failure
            changed = True
    return changed


def _subscription_payload(plan: dict[str, Any], due: date, run_day: date) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "request_id": _request_id(plan, due),
        "side": "fund_pending",
        "strategy": fund_strategy(plan),
        "code": plan["code"],
        "amount": plan["amount"],
        "date": run_day.isoformat(),
        "nav_date": due.isoformat(),
    }
    if plan.get("trading_account"):
        payload["trading_account"] = plan["trading_account"]
    return payload


def _manual_subscription_key(row: dict[str, Any]) -> tuple[str, str, str, float]:
    return (row.get("nav_date") or row["date"], row["code"], row.get("strategy", "core"), row["amount"])


def _unlinked_subscriptions(events: list[dict[str, Any]], voided_ids: set[str]) -> dict[tuple[str, str, str, float], set[str]]:
    matches: dict[tuple[str, str, str, float], set[str]] = {}
    for event in events:
        if (
            event["side"] in {"fund_pending", "fund_buy"}
            and event["id"] not in voided_ids
            and not is_dca_subscription(event)
        ):
            key = _manual_subscription_key(display_event(event))
            matches.setdefault(key, set()).add(event.get("trading_account", UNKNOWN))
    return matches


def _has_matching_manual(
    unlinked: dict[tuple[str, str, str, float], set[str]],
    plan: dict[str, Any],
    due: str,
    settings: dict[str, Any] | None,
) -> bool:
    key = (due, plan["code"], fund_strategy(plan), plan["amount"])
    accounts = unlinked.get(key, ())
    account = plan.get("trading_account")
    if not account and settings:
        account = settings["products"].get(f"fund:{plan['code']}", settings["defaults"]["fund"])
    return account in accounts or UNKNOWN in accounts


def subscription_fees(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        event["code"]: event["subscription_fee"]
        for event in state["events"]
        if event["side"] in {"fund_buy", "fund_pending"} and "subscription_fee" in event
    }


def record_due_in_state(
    state: dict[str, Any],
    plans_state: dict[str, Any],
    *,
    run_day: date,
    today: date,
    config_snap: ConfigSnapshot,
    catalog: Catalog,
    calendar: TradingCalendar,
    signal_lifecycle: SignalLifecycle,
) -> tuple[list[dict[str, Any]], list[str], bool, bool]:
    """Record due DCA Plan subscriptions in-memory inside the single ledger lock."""
    plans = plans_state["plans"]
    if not plans:
        return [], [], False, False
    config = config_snap.config
    events = state["events"]
    known_ids = {event["id"] for event in events} | deleted_subscription_events(state).keys()
    unlinked = _unlinked_subscriptions(events, {event["voided_pending_id"] for event in events if event["side"] == "fund_void"})
    recorded: list[dict[str, Any]] = []
    failures: dict[str, dict[str, Any]] = {}
    last_day = events[-1]["date"] if events else ""
    run_iso = run_day.isoformat()
    names = _market_names({plan["code"] for plan in plans if not plan.get("market")}, catalog)
    for plan in plans:
        plan_cal = _market_calendar(calendar, _effective_market(plan, names))
        if not plan.get("enabled", True) or run_day not in due_dates(plan, run_day, run_day, calendar=plan_cal):
            continue
        req_id = _request_id(plan, run_day)
        if req_id in known_ids:
            continue
        payload = _subscription_payload(plan, run_day, run_day)
        if _has_matching_manual(unlinked, plan, run_iso, config.get("trading_accounts")):
            continue
        try:
            if run_iso < last_day:
                raise ValueError("记账日期不能早于上笔流水")
            if run_day > today:
                raise ValueError("日期须有效且不能晚于今天")
            if "fund_subscription_fee" not in config:
                fee = subscription_fees(state).get(plan["code"])
                if fee is None:
                    raise ValueError("未登记申购费率，请设置账户统一申购费或登记该基金的费用")
                payload["subscription_fee"] = fee
            view = replay_snapshot(state, run_iso, config=config, catalog=catalog)
            dca_meta = {"plan_id": plan["id"], "due_date": run_iso, "attempt": 0, "manual": False, "manual_id": None}
            event = make_event(payload, req_id, run_iso, view, today=today, config=config, dca=dca_meta)
            rev = ledger_revision(state)
            patch = signal_lifecycle.on_event(state, view, event, today, config=config, ledger_revision=rev)
            if patch:
                state.update(patch)
            state["events"].append(event)
            last_day = run_iso
            known_ids.add(req_id)
            recorded.append(event)
            logger.info("[定投] 已登记 %s %s 扣款 %.2f 元", plan["code"], run_day, plan["amount"])
        except ValueError as error:
            failures[plan["id"]] = {
                "status": "failed",
                "due_date": run_iso,
                "date": run_iso,
                "reason": str(error),
            }
            logger.warning("[定投] %s %s 扣款 %.2f 元记账失败：%s", plan["code"], run_day, plan["amount"], error)
    plans_dirty = _record_failures(plans_state, failures) if failures else False
    warnings = _warn_aging_pendings(state, run_day, config=config, catalog=catalog, calendar=calendar, plans=plans)
    return recorded, warnings, bool(recorded), plans_dirty


def build_installment_request(
    state: dict[str, Any],
    plans_state: dict[str, Any],
    payload: dict[str, Any],
    *,
    today: date,
    calendar: TradingCalendar,
    request_id: str,
    catalog: Catalog | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any], dict[str, Any] | None]:
    """Validate manual DCA installment and return (existing_event, event_payload, dca_meta)."""
    date_text = payload.get("due_date")
    try:
        due = date.fromisoformat(date_text)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError("扣款日无效") from None
    if due.isoformat() != date_text:
        raise ValueError("扣款日无效")
    plan_id = payload.get("id")
    if not isinstance(request_id, str) or not 8 <= len(request_id) <= 100:
        raise ValueError("缺少有效的补记标识")
    plan = next((row for row in plans_state["plans"] if row["id"] == plan_id), None)
    if plan is None:
        raise ValueError("定投计划已更新，请刷新后核对")
    base_id = _request_id(plan, due)
    deleted = deleted_subscription_events(state)
    voided = {row["voided_pending_id"] for row in state["events"] if row["side"] == "fund_void"}
    attempts: dict[int, dict[str, Any]] = {}
    for row in (*state["events"], *deleted.values()):
        link = extract_dca_link(row)
        if link and (link["plan_id"], link["due_date"]) == (plan_id, date_text):
            attempts[link["attempt"]] = row
    attempt = max(attempts, default=-1)
    existing = attempts.get(attempt)
    if existing and existing["id"] not in deleted and existing["id"] not in voided:
        original = existing.get("request", {})
        existing_link = extract_dca_link(existing)
        if (existing_link and existing_link.get("manual_id") == request_id) or original.get("dca_manual") == request_id:
            submitted = {key: payload.get(key) for key in ("amount", "code", "strategy", "subscription_fee")}
            if (
                submitted != {key: original.get(key) for key in submitted}
                or (payload.get("plan_account") or payload.get("trading_account")) != original.get("trading_account")
            ):
                raise ValueError("同一补记标识的内容不一致")
            return existing, {}, None
        raise ValueError("该期已有流水，请刷新定投记录核对")
    if existing and any(
        (extract_dca_link(row) or {}).get("manual_id") == request_id
        or row.get("request", {}).get("dca_manual") == request_id
        for row in attempts.values()
    ):
        raise ValueError("该次补记已撤销或删除，请重新发起补记")
    terms = {**plan, **_restoration_terms(existing)} if existing else plan
    names = _market_names({plan["code"]} if not plan.get("market") else set(), catalog)
    plan_cal = _market_calendar(calendar, _effective_market(plan, names))
    start = max(today - timedelta(days=HISTORY_DAYS - 1), date.fromisoformat(first_date(state)) if state["events"] else today)
    if (
        not start <= due <= today
        or (existing is None and (not plan.get("enabled", True) or due not in due_dates(plan, due, due, calendar=plan_cal)))
        or (payload.get("code"), payload.get("strategy"), payload.get("plan_amount"), payload.get("plan_account"))
        != (terms["code"], fund_strategy(terms), terms["amount"], terms.get("trading_account"))
    ):
        raise ValueError("该期不在当前计划内，请刷新后核对")
    next_attempt = attempt + 1 if existing else 0
    # Older callers omitted date and recorded the debit on the day of entry.
    if "date" in payload and payload["date"] != date_text:
        raise ValueError("补记日期须与定投扣款日一致")
    entry = _subscription_payload(terms, due, due if "date" in payload else today)
    if existing:
        entry["request_id"] = f"{base_id}-r{next_attempt}"
    entry.update(amount=payload.get("amount"), dca_manual=request_id)
    if not terms.get("trading_account") and payload.get("trading_account"):
        entry["trading_account"] = payload["trading_account"]
    if payload.get("subscription_fee") is not None:
        entry["subscription_fee"] = payload["subscription_fee"]
    dca_meta = {
        "plan_id": plan["id"],
        "due_date": due.isoformat(),
        "attempt": next_attempt,
        "manual": True,
        "manual_id": request_id,
    }
    return None, entry, dca_meta


def compute_dca_status(
    state: dict[str, Any],
    plans_state: dict[str, Any] | None,
    *,
    today: date,
    config: dict[str, Any],
    calendar: TradingCalendar,
    catalog: Catalog | None = None,
) -> dict[str, Any]:
    """Derive 60-day DCA Plan installment status and next due dates."""
    if plans_state is None:
        plans, latest = [], {}
    else:
        plans = plans_state["plans"]
        latest = dict(plans_state.get("failures", {}))
    today_iso = today.isoformat()
    recorded_today: list[str] = []
    by_strategy: dict[str, list[str]] = {}
    events = state["events"]
    start = max(today - timedelta(days=HISTORY_DAYS - 1), date.fromisoformat(first_date(state)) if state["events"] else today)
    deleted = deleted_subscription_events(state)
    known_ids = {event["id"] for event in events} | deleted.keys()
    confirmed = {event["pending_id"] for event in events if event["side"] == "fund_confirm"}
    voided = {event["voided_pending_id"] for event in events if event["side"] == "fund_void"}
    unlinked = _unlinked_subscriptions(events, voided)
    installments: dict[str, dict[str, dict[str, Any]]] = {}
    sources: dict[str, str] = {}
    attempts: list[tuple[str, str, int, dict[str, Any], dict[str, Any]]] = []
    for event in (*events, *deleted.values()):
        link = extract_dca_link(event)
        if event["side"] == "fund_pending" and link:
            attempts.append((link["plan_id"], link["due_date"], link["attempt"], event, link))
    for plan_id, due_date, _, event, link in sorted(attempts, key=lambda row: row[:3]):
        nav_date = event["nav_date"]
        is_manual = bool(link.get("manual")) or bool(event.get("request", {}).get("dca_manual"))
        source = "manual" if is_manual else ("automatic" if event["date"] == due_date else "automatic_backfill")
        is_deleted = event["id"] in deleted
        if not is_deleted:
            sources[event["id"]] = source
        if start.isoformat() <= due_date <= today_iso:
            status = (
                "deleted"
                if is_deleted
                else "voided"
                if event["id"] in voided
                else "confirmed"
                if event["id"] in confirmed
                else "pending"
            )
            installments.setdefault(plan_id, {})[due_date] = {
                "due_date": due_date,
                "status": status,
                "source": source,
                "order_id": event["id"],
                "date": event["date"],
                "amount": event["amount"],
                "code": event["code"],
            }
            if status in {"deleted", "voided"}:
                terms = _restoration_terms(event)
                installments[plan_id][due_date].update(
                    restoration_terms=terms,
                    possible_manual=_has_matching_manual(unlinked, terms, due_date, config.get("trading_accounts")),
                )
        previous = latest.get(plan_id)
        if previous is None or due_date >= previous["due_date"]:
            result_status = "deleted" if is_deleted else ("voided" if event["id"] in voided else "recorded")
            latest[plan_id] = {"status": result_status, "due_date": due_date, "date": event["date"]}
        if not is_deleted and event["date"] == today_iso and source != "manual" and event["id"] not in voided:
            recorded_today.append(nav_date)
            by_strategy.setdefault(event.get("strategy", "core"), []).append(nav_date)
    views: list[dict[str, Any]] = []
    names = _market_names({plan["code"] for plan in plans if not plan.get("market")}, catalog)
    for plan in plans:
        market = _effective_market(plan, names)
        plan_cal = _market_calendar(calendar, market)
        rows = installments.get(plan["id"], {})
        try:
            next_due = _next_due(plan, today, known_ids, calendar=plan_cal)
            if plan.get("enabled", True) and start <= today:
                for due in due_dates(plan, start, today, calendar=plan_cal):
                    day = due.isoformat()
                    if day in rows:
                        continue
                    failure = latest.get(plan["id"], {})
                    rows[day] = {
                        "due_date": day,
                        "status": "missing",
                        "amount": plan["amount"],
                        "code": plan["code"],
                        "possible_manual": _has_matching_manual(unlinked, plan, day, config.get("trading_accounts")),
                        "reason": failure.get("reason") if failure.get("due_date") == day else None,
                    }
        except (KeyError, TypeError, ValueError):
            logger.warning("[定投] 无法计算计划 %s 的下次扣款日", plan.get("id"), exc_info=True)
            next_due = None
        views.append(
            {
                **plan,
                "effective_market": market,
                "next_due": next_due,
                "latest_result": latest.get(plan["id"]),
                "installments": [rows[day] for day in sorted(rows, reverse=True)],
            }
        )
    return {
        "plans": views,
        "recorded_today": recorded_today,
        "recorded_today_by_strategy": by_strategy,
        "sources": sources,
        "history_days": HISTORY_DAYS,
    }
