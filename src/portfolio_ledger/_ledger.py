"""Core PortfolioLedger implementation unifying ledger state, custody, valuation, benchmarks, and DCA."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
import logging
import math
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from data_provider.codes import A_STOCK_PREFIXES, FUND_FEE_PREFIXES, canonical_stock_code, normalize_stock_code
from src import portfolio_config
from src.portfolio_ledger import _history, _rebuild
from src.portfolio_ledger._benchmarks import benchmark_name, benchmark_navs, collect_benchmarks, pending_benchmarks
from src.portfolio_ledger._custody import (
    UNKNOWN,
    custody_selection_context,
    reserved_redemption_shares,
)
from src.portfolio_ledger._dca import (
    build_installment_request,
    compute_dca_status,
    delete_plan_in_state,
    is_dca_subscription,
    record_due_in_state,
    save_plan_in_state,
    subscription_fees,
)
from src.portfolio_ledger._ports import ConfigSnapshot, LedgerAdapters, build_production_adapters
from src.portfolio_ledger._reminders import (
    active_reminders_view,
    collect_due_reminders,
    compute_fund_lots,
    confirm_date_for,
    delete_reminder_in_state,
    effective_trade_day,
    mark_reminder_executed,
    project_sell_date,
    save_reminder_in_state,
)
from src.portfolio_ledger._replay import (
    FUND_TRADES,
    SUBSCRIPTION_EVENTS,
    _subscription_fee,
    _trade_fee,
    cash_allocation,
    current_owners,
    display_event,
    fund_code,
    holding_kind,
    make_event,
    positive,
    redemption_proceeds,
    replay_edit,
    replay_snapshot,
    replay_without_subscription,
    validate_history,
    validate_day,
    money,
    net_subscription,
)
from src.portfolio_ledger._store import (
    DEFAULT_PATH,
    REDEMPTION_ORDERS,
    deleted_subscription_events,
    first_date, nav_anchor, ledger_revision,
    locked_bundle,
    plans_path_for,
    read_ledger_raw,
    read_plans_raw,
    read_reminders_raw,
    reminders_path_for,
    write_ledger_raw,
    write_plans_raw,
    write_reminders_raw,
)
from src.portfolio_ledger._valuation import (
    close_record,
    closing_prices,
    merge_closing_prices,
    valid_records,
    valuation_codes,
    valuation_day,
    valuation_view,
    valued_holdings,
)

logger = logging.getLogger(__name__)
_UNSET = object()


class LedgerError(ValueError):
    """Base error for Portfolio Ledger invariant or validation failures."""


class LedgerNotInitializedError(FileNotFoundError):
    """Raised when reading or mutating an uninitialized Portfolio Ledger."""


class LedgerAlreadyExistsError(LedgerError):
    """Raised when initializing a Portfolio Ledger that already exists."""


class StaleRevisionError(LedgerError):
    """Raised when optimistic ledger or Portfolio Config revision fails."""


class IdempotencyConflictError(LedgerError):
    """Raised when an existing request_id is reused with different parameters."""


class ValidationError(LedgerError):
    """Raised when a domain constraint or chronological rule is violated."""


class ExternalDataUnavailableError(LedgerError):
    """Raised when a fail-closed external feed or calendar is unavailable."""


@dataclass(frozen=True, slots=True)
class SignalBundle:
    """Persisted strategy signals and dismissals carried by Portfolio Ledger."""

    rotation_signal: dict[str, Any] | None
    quality_signal: dict[str, Any] | None
    quality_state: dict[str, Any] | None
    dismissed: tuple[str, ...]
    revision: str


@dataclass(frozen=True, slots=True)
class InitializeLedger:
    asof: str
    cash: float
    positions: Sequence[Mapping[str, Any]]
    cash_allocations: Mapping[str, float] | None = None


@dataclass(frozen=True, slots=True)
class RecordEvent:
    payload: Mapping[str, Any]
    request_id: str | None = None
    revision: str | None = None
    dca: Mapping[str, Any] | None = None
    reminder_id: str | None = None


@dataclass(frozen=True, slots=True)
class EditEvent:
    event_id: str
    payload: Mapping[str, Any]
    request_id: str | None = None
    revision: str | None = None


@dataclass(frozen=True, slots=True)
class DeleteSubscription:
    event_id: str
    request_id: str | None = None
    revision: str | None = None


@dataclass(frozen=True, slots=True)
class SaveDcaPlan:
    plan: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class DeleteDcaPlan:
    plan_id: str


@dataclass(frozen=True, slots=True)
class RecordDcaInstallment:
    payload: Mapping[str, Any]
    request_id: str | None = None
    revision: str | None = None


@dataclass(frozen=True, slots=True)
class DismissSuggestion:
    suggestion_id: str
    revision: str


@dataclass(frozen=True, slots=True)
class SaveSellReminder:
    reminder: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class DeleteSellReminder:
    reminder_id: str


@dataclass(frozen=True, slots=True)
class MarkRemindersNotified:
    updates: Sequence[tuple[str, str]]


@dataclass(frozen=True, slots=True)
class CommitSignal:
    expected_revision: str
    rotation_signal: Any = _UNSET
    quality_signal: Any = _UNSET
    quality_state: Any = _UNSET
    min_date: str | None = None


LedgerCommand = (
    RecordEvent
    | EditEvent
    | DeleteSubscription
    | SaveDcaPlan
    | DeleteDcaPlan
    | RecordDcaInstallment
    | SaveSellReminder
    | DeleteSellReminder
    | MarkRemindersNotified
    | DismissSuggestion
    | CommitSignal
)


@dataclass(frozen=True, slots=True)
class EditContextQuery:
    event_id: str
    revision: str


@dataclass(frozen=True, slots=True)
class DeleteSubscriptionPreviewQuery:
    event_id: str
    revision: str


@dataclass(frozen=True, slots=True)
class CashRebalancePreviewQuery:
    revision: str


@dataclass(frozen=True, slots=True)
class FundNavQuoteQuery:
    code: str | None = None
    day: str | None = None
    redemption_id: str | None = None


@dataclass(frozen=True, slots=True)
class EventPreviewQuery:
    payload: Mapping[str, Any]
    event_id: str | None = None
    revision: str | None = None
    reference_price: float | None = None
    actual_cash: float | None = None


@dataclass(frozen=True, slots=True)
class SellDatePreviewQuery:
    buy_date: str
    target_days: int = 7
    confirm_lag: int = 1
    confirm_date: str | None = None


PreviewQuery = (
    EditContextQuery
    | DeleteSubscriptionPreviewQuery
    | CashRebalancePreviewQuery
    | FundNavQuoteQuery
    | EventPreviewQuery
    | SellDatePreviewQuery
)

ReconcileStep = Literal["funds", "dca", "close", "benchmarks", "close_prices", "reminders"]
_RECONCILE_ORDER: tuple[ReconcileStep, ...] = ("funds", "dca", "close", "benchmarks", "close_prices", "reminders")


@dataclass(frozen=True, slots=True)
class LedgerSnapshot:
    """Point-in-time pure replay view of a Portfolio Ledger without market enrichment."""

    asof: str
    revision: str
    config_revision: str
    config: dict[str, Any]
    start_date: str | None
    events: tuple[dict[str, Any], ...]
    records: tuple[dict[str, Any], ...]
    signals: SignalBundle
    raw: dict[str, Any]
    _state: dict[str, Any]

    def __getattr__(self, name: str) -> Any:
        if name in self.raw:
            return self.raw[name]
        raise AttributeError(name)

    def asof_revision(self, asof: str | None = None, *, include_transfers: bool = False) -> str:
        return ledger_revision(
            self._state,
            ConfigSnapshot(self.config, self.config_revision),
            asof=asof,
            include_transfers=include_transfers,
        )

    def positions_for(self, *, sleeve: str | None = None, code: str | None = None) -> list[dict[str, Any]]:
        rows = self.raw["custody_positions"]
        return [
            row
            for row in rows
            if (sleeve is None or row["strategy"] == sleeve) and (code is None or row["code"] == code)
        ]

    def resolve_custody_account(self, name: str, *, channel: str = "listed") -> str:
        if name == "待归属":
            return UNKNOWN
        accounts = (self.config.get("trading_accounts") or {}).get("accounts", {})
        matches = [key for key, row in accounts.items() if row["channel"] == channel and row["name"].strip() == name]
        if not matches:
            raise ValidationError("请填写看板中显示的场内交易账户名称。")
        return matches[0]


@dataclass(frozen=True, slots=True)
class PortfolioValuation:
    """Complete mark-to-market Portfolio Ledger valuation and dashboard payload."""

    payload: dict[str, Any]
    _state: dict[str, Any]
    _config_snap: ConfigSnapshot

    def __getattr__(self, name: str) -> Any:
        if name in self.payload:
            return self.payload[name]
        raise AttributeError(name)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.payload)


@dataclass(frozen=True, slots=True)
class ReconcileReport:
    """Outcome summary from a split-lock reconcile run."""

    funds: dict[str, Any] = field(default_factory=lambda: {"updated": [], "unchanged": [], "failed": []})
    dca_recorded: tuple[dict[str, Any], ...] = ()
    dca_warnings: tuple[str, ...] = ()
    backfill_healed: tuple[str, ...] = ()
    backfill_lingering: tuple[str, ...] = ()
    close_record: dict[str, Any] | None = None
    benchmark_updated: tuple[str, ...] = ()
    missing_close_codes: tuple[str, ...] = ()
    valuation_date: str | None = None
    due_reminders: tuple[dict[str, Any], ...] = ()
    overdue_reminders: tuple[dict[str, Any], ...] = ()
    persisted: bool = True


def _resolve_config(adapters: LedgerAdapters, config: ConfigSnapshot | dict[str, Any] | None) -> ConfigSnapshot:
    if config is None:
        return adapters.config_reader.read()
    if isinstance(config, ConfigSnapshot):
        return config
    validated = portfolio_config.validate(config)
    return ConfigSnapshot(config=validated, revision=portfolio_config.revision(validated))


def _load_raw(path: Path) -> dict[str, Any]:
    try:
        return read_ledger_raw(path)
    except FileNotFoundError as exc:
        raise LedgerNotInitializedError("投资账户尚未初始化") from exc


def _check_revision(expected: str | None, actual: str, message: str = "账户已更新，请刷新后重新核对") -> None:
    if expected == "latest":
        return
    if expected != actual:
        raise StaleRevisionError(message)


def _missing_security_names(
    state: dict[str, Any],
    positions: list[dict[str, Any]],
    strategies: list[dict[str, Any]],
    config: dict[str, Any],
    adapters: LedgerAdapters,
) -> list[str]:
    codes = {row["code"] for row in positions}
    codes.update(
        event["code"]
        for event in state["events"]
        if event.get("code") and event["side"] not in FUND_TRADES and event.get("kind") != "fund"
    )
    codes.update(row["code"] for strategy in strategies for row in strategy.get("suggestions", ()) if row.get("code"))
    for asset in portfolio_config.allocation_rows(config):
        codes.update((asset["code"], *asset.get("etf_codes", ())))
    codes.update(row["code"] for row in config.get("rotation", {}).get("pool", ()))
    codes = {normalize_stock_code(code) for code in codes}
    listed = {code for code in codes if adapters.catalog.is_listed_code(code)}
    return sorted(listed - adapters.catalog.security_names_for(listed).keys())


def _edit_location(
    state: dict[str, Any],
    payload: Mapping[str, Any],
    config_snap: ConfigSnapshot,
    today: date,
) -> tuple[int, str, str]:
    _check_revision(payload.get("revision"), ledger_revision(state, config_snap))
    events = state["events"]
    index = next((i for i, event in enumerate(events) if event["id"] == payload.get("event_id")), None)
    if index is None:
        raise ValidationError("流水不存在")
    old = events[index]
    if old.get("linked_buy") or any(e.get("linked_buy") == old["id"] for e in events):
        raise ValidationError("请在收益曲线的历史流水中修改关联入金和买入")
    if old.get("receipt_only"):
        side = payload.get("side")
        if (side not in {None, "fund_redeem"} and not (side == "fund_redeem_reschedule" and old.get("scheduled"))) or payload.get("scheduled"):
            raise ValidationError("只可更正实收，或将自动结转退回待到账")
    elif any(
        row.get("side") in REDEMPTION_ORDERS | {"fund_redeem_confirm"}
        or (row.get("side") == "fund_redeem" and "pending_id" in row)
        for row in (old, payload)
    ):
        raise ValidationError("该赎回流水不可直接更正")
    if old.get("kind") == "pending":
        raise ValidationError("在途申购归属迁移流水不可更正")
    if old["side"] == "fund_pending":
        if any(e.get("pending_id") == old["id"] for e in events[index + 1:]):
            raise ValidationError("申购已确认，请在确认流水中更正份额或买入日")
        if any(e.get("voided_pending_id") == old["id"] for e in events[index + 1:]):
            raise ValidationError("申购已撤销，流水不可更正")
    if old["side"] == "fund_void" or payload.get("side") == "fund_void":
        raise ValidationError("撤销流水不可更正")
    if old["side"] in SUBSCRIPTION_EVENTS:
        latest = old["date"] if old["side"] == "fund_confirm" else today.isoformat()
        return index, first_date(state), latest
    min_day = events[index - 1]["date"] if index else "1990-12-19"
    max_day = events[index + 1]["date"] if index + 1 < len(events) else today.isoformat()
    return index, min_day, max_day


def _subscription_order(events, event):
    if event["side"] == "fund_confirm":
        return next(row for row in events if row["id"] == event["pending_id"])
    return event


def _subscription_nav_date(payload, today, calendar):
    if payload.get("nav_date"):
        nav_day = validate_day(payload["nav_date"], today=today, allow_future=True)
        # Leave room for the trading calendar lookup beyond the NAV day.
        if date.fromisoformat(nav_day).year == date.max.year:
            raise ValueError("净值日期超出可计算确认日的范围")
        return nav_day
    day = payload.get("subscription_date") if payload.get("side") == "fund_confirm" else payload.get("date")
    day = validate_day(day, today=today)
    return effective_trade_day(date.fromisoformat(day), calendar).isoformat()


def _subscription_deletion(
    state: dict[str, Any],
    event_id: str | None,
    *,
    today: date,
    config: dict[str, Any],
    adapters: LedgerAdapters,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    events = state["events"]
    selected = next((row for row in events if row["id"] == event_id), None)
    if selected is None:
        raise ValidationError("申购流水不存在，请刷新后核对")
    if selected["side"] not in SUBSCRIPTION_EVENTS:
        raise ValidationError("请选择一笔申购流水")
    order_id = selected["pending_id"] if selected["side"] == "fund_confirm" else selected["id"]
    removed = [
        row
        for row in events
        if row["id"] == order_id or (row["side"] == "fund_confirm" and row["pending_id"] == order_id)
    ]
    if any(row["side"] == "fund_void" and row["voided_pending_id"] == order_id for row in events):
        raise ValidationError("该申购已撤销")
    return removed, replay_without_subscription(
        state,
        {row["id"] for row in removed},
        today=today,
        config=config,
        catalog=adapters.catalog,
    )


class PortfolioLedger:
    """Deep Portfolio Ledger coordinating state, custody, valuations, DCA plans, and signals."""

    def __init__(self, path: Path | str = DEFAULT_PATH, *, adapters: LedgerAdapters | None = None) -> None:
        self.path = Path(path)
        self.adapters = adapters or build_production_adapters(self.path)

    @classmethod
    def initialize(
        cls,
        path: Path | str = DEFAULT_PATH,
        *,
        asof: str,
        cash: float = 0,
        positions: Sequence[Mapping[str, Any]] = (),
        targets: Mapping[str, float] | None = None,
        budgets: Mapping[str, float] | None = None,
        cash_allocations: Mapping[str, float] | None = None,
        adapters: LedgerAdapters | None = None,
    ) -> PortfolioLedger:
        """Create a new Portfolio Ledger and companion Portfolio Config atomically."""
        ledger_path = Path(path)
        active_adapters = adapters or build_production_adapters(ledger_path)
        today = active_adapters.clock.today()
        validate_day(asof, today=today)
        if type(cash) not in (int, float) or not math.isfinite(cash) or cash < 0:
            raise ValidationError("现金须为有限非负数")
        resolved_budgets = dict(budgets or {})
        if (
            set(resolved_budgets) - portfolio_config.STRATEGY_NAMES.keys()
            or any(type(w) not in (int, float) or not math.isfinite(w) or not 0 <= w <= 1 for w in resolved_budgets.values())
            or sum(resolved_budgets.values()) > 1
        ):
            raise ValidationError("策略预算比例无效")
        rows: list[dict[str, Any]] = []
        codes: set[tuple[str, str]] = set()
        for item in positions:
            code = canonical_stock_code(item["code"])
            count, price = item["count"], money(item["price"])
            strategy = current_owners(dict(item)).get("strategy", portfolio_config.HOLDING_AREA)
            if strategy not in portfolio_config.OWNER_NAMES:
                raise ValidationError("策略标记无效")
            if (strategy, code) in codes or not positive(count) or int(count) != count:
                raise ValidationError("代码不得重复，份额须为正整数")
            codes.add((strategy, code))
            rows.append({"code": code, "count": int(count), "price": price, "strategy": strategy})
        resolved_targets = {canonical_stock_code(c): float(w) for c, w in (targets or {}).items()}
        if any(not math.isfinite(w) or not 0 <= w <= 1 for w in resolved_targets.values()) or sum(resolved_targets.values()) > 1:
            raise ValidationError("目标权重无效")
        resolved_targets.setdefault("CASH", max(0.0, 1.0 - sum(resolved_targets.values())))
        allocations = cash_allocation(dict(cash_allocations or {}), cash)
        if round(cash, 2) != cash:
            raise ValidationError("现金最多两位小数")
        state: dict[str, Any] = {
            "schema_version": 3,
            "holding_area_version": 2,
            "events": _history.import_events(asof, rows, cash, allocations),
            "records": [],
            "dismissed": [],
        }
        legacy_seed = {**state, "targets": resolved_targets, "budgets": resolved_budgets}
        with locked_bundle(ledger_path):
            if ledger_path.exists():
                raise LedgerAlreadyExistsError("投资账户台账已存在，禁止覆盖初始化")
            config_path = portfolio_config.path_for(ledger_path)
            if config_path.exists():
                raise LedgerAlreadyExistsError("账户配置已存在，请使用迁移或已有配置初始化")
            config = portfolio_config.from_legacy(legacy_seed)
            _history.refresh_base(state, config=config, catalog=active_adapters.catalog)
            portfolio_config.create(config_path, config)
            write_ledger_raw(ledger_path, state)
        return cls(ledger_path, adapters=active_adapters)

    def snapshot(
        self,
        asof: str | date | None = None,
        *,
        config: ConfigSnapshot | dict[str, Any] | None = None,
        prices: dict[str, float] | None = None,
    ) -> LedgerSnapshot:
        """Read lightweight point-in-time replay facts without market or catalog enrichment."""
        state = _load_raw(self.path)
        config_snap = _resolve_config(self.adapters, config)
        day_str = (
            asof.isoformat()
            if isinstance(asof, date)
            else asof
            if asof is not None
            else self.adapters.clock.today().isoformat()
        )
        raw = replay_snapshot(state, day_str, config=config_snap.config, catalog=self.adapters.catalog, prices=prices)
        rev = ledger_revision(state, config_snap)
        signals = SignalBundle(
            rotation_signal=state.get("rotation_signal"),
            quality_signal=state.get("quality_signal"),
            quality_state=state.get("quality_state"),
            dismissed=tuple(state.get("dismissed", ())),
            revision=rev,
        )
        return LedgerSnapshot(
            asof=day_str,
            revision=rev,
            config_revision=config_snap.revision,
            config=config_snap.config,
            start_date=first_date(state),
            events=tuple(state["events"]),
            records=tuple(state["records"]),
            signals=signals,
            raw=raw,
            _state=state,
        )

    def valuation(
        self,
        asof: str | date | None = None,
        *,
        now: datetime | None = None,
        include_dca: bool = False,
        include_reminders: bool | None = None,
        fetch_missing_closes: bool = False,
        close_override: dict[str, Any] | None = None,
        config: ConfigSnapshot | dict[str, Any] | None = None,
    ) -> PortfolioValuation:
        """Compute full mark-to-market valuation, asset allocation, history, and optional DCA status."""
        from src import account_advice

        state = _load_raw(self.path)
        if close_override is not None:
            state["records"] = sorted(
                [r for r in state["records"] if r["date"] != close_override["date"]] + [close_override],
                key=lambda r: r["date"],
            )
        config_snap = _resolve_config(self.adapters, config)
        cfg = config_snap.config
        active_now = now or self.adapters.clock.now()
        day = (
            asof
            if isinstance(asof, date)
            else date.fromisoformat(asof)
            if isinstance(asof, str)
            else self.adapters.clock.today()
        )
        today_iso = day.isoformat()
        price_day = valuation_day(day, calendar=self.adapters.calendar, now=active_now)
        if fetch_missing_closes and price_day is not None:
            known = closing_prices(state, price_day)
            needed = valuation_codes(state, day, config=cfg, catalog=self.adapters.catalog) - known.keys()
            if needed:
                fetched = self.adapters.close_prices.close_prices(sorted(needed), price_day)
                merge_closing_prices(state, price_day, needed, fetched)
        view, names = valued_holdings(state, day, price_day, config=cfg, catalog=self.adapters.catalog)
        records, valid = valid_records(state, today_iso)
        valid_dates = {r["date"] for r in valid}
        latest = valid[-1] if valid else None
        warnings = list(records[-1]["issues"]) if records else []
        if records and (not latest or latest["date"] != records[-1]["date"]):
            warnings.append("最新成绩待重新估值，曲线保留最近有效数据。")
        grouped_values: dict[str, list[float | None]] = {"etf": [], "stock": [], "other": []}
        for row in view["positions"]:
            grouped_values[row["kind"]].append(row["market_value"])
        funds = view["fund_positions"]
        if funds:
            grouped_values["fund"] = [row["market_value"] for row in funds.values()]
        holdings_by_kind = {
            kind: round(math.fsum(values), 2) if None not in values else None
            for kind, values in grouped_values.items()
            if kind != "other" or values
        }
        net_contributed = round(
            math.fsum(
                event["amount"] if event["side"] == "deposit" else -event["amount"]
                for event in state["events"]
                if event["date"] <= today_iso and event["side"] in {"deposit", "withdraw"}
            ),
            2,
        )
        strategies = account_advice.strategy_views(
            state,
            view,
            config=cfg,
            ledger_rev=ledger_revision(state, config_snap),
            today=day,
            names=names,
            catalog=self.adapters.catalog,
        )
        fund_subscription_fees = subscription_fees(state)
        benchmark = benchmark_navs(state, "etf", nav_anchor(state)) if state["events"] else {}
        trades = []
        for e in map(display_event, reversed(state["events"])):
            row = {k: v for k, v in e.items() if k != "request"}
            if e.get("code"):
                if e["side"] in FUND_TRADES or e.get("kind") == "fund":
                    row["name"] = names.get(e["code"], f"场外基金 {e['code']}")
                else:
                    row["name"] = self.adapters.catalog.security_name(e["code"])
            trades.append(row)
        rev = ledger_revision(state, config_snap)
        payload: dict[str, Any] = {
            "id": "etf",
            "name": "投资账户",
            "can_record": True,
            **view,
            "holdings_by_kind": holdings_by_kind,
            "net_contributed": net_contributed,
            "fund_subscription_fee": cfg.get("fund_subscription_fee"),
            "fund_subscription_fees": fund_subscription_fees,
            "fund_confirm_lags": cfg.get("fund_confirm_lags", {}),
            "deleted_subscriptions": [
                {
                    "date": deletion["date"],
                    "events": [{k: v for k, v in display_event(event).items() if k != "request"} for event in deletion["events"]],
                }
                for deletion in state.get("subscription_deletions", [])
            ],
            "trade_fees": cfg.get("trade_fees", {}),
            "trade_fee_code_prefixes": {"stock": A_STOCK_PREFIXES, "etf": FUND_FEE_PREFIXES},
            "missing_security_names": _missing_security_names(state, view["positions"], strategies, cfg, self.adapters),
            "performance": latest,
            "trades": trades,
            "start_date": first_date(state),
            "revision": rev,
            "config_revision": config_snap.revision,
            "suggestions": [],
            "strategies": strategies,
            "valuation_date": price_day,
            "has_events": bool(state["events"]),
            "benchmark_name": benchmark_name("etf"),
            "warnings": warnings,
            "history_gaps": [{"date": r["date"], "issues": r["issues"] or ["流水已更正，需重算"]}
                             for r in records if r["date"] not in valid_dates],
            "history": [
                {
                    "date": r["date"],
                    "nav": r["nav"] if r["date"] in valid_dates else None,
                    "benchmark_nav": benchmark.get(r["date"]) if r["date"] in valid_dates else None,
                }
                for r in records
            ],
        }
        for order in payload["fund_pending"].values():
            lag = portfolio_config.fund_confirm_lag(cfg, order["code"])
            order["estimated_confirm_date"] = confirm_date_for(
                date.fromisoformat(order["nav_date"]), lag, self.adapters.calendar
            ).isoformat()
        if include_dca:
            plans_path = plans_path_for(self.path)
            try:
                plans_state: dict[str, Any] | None = read_plans_raw(plans_path)
            except Exception:
                logger.warning("定投计划读取失败，页面隐藏计划", exc_info=True)
                plans_state = None
            payload["dca"] = compute_dca_status(
                state,
                plans_state,
                today=day,
                config=cfg,
                calendar=self.adapters.calendar,
            )
        load_reminders = include_dca if include_reminders is None else include_reminders
        if load_reminders:
            payload["fund_lots"] = compute_fund_lots(
                state,
                config=cfg,
                calendar=self.adapters.calendar,
                today=day,
            )
            reminders_path = reminders_path_for(self.path)
            try:
                reminders_state: dict[str, Any] | None = read_reminders_raw(reminders_path)
            except Exception:
                logger.warning("预约卖出提醒读取失败，页面隐藏提醒", exc_info=True)
                reminders_state = None
            payload["sell_reminders"] = active_reminders_view(
                reminders_state,
                today=day,
                calendar=self.adapters.calendar,
            )
        return PortfolioValuation(payload=payload, _state=state, _config_snap=config_snap)

    def history_rows(self):
        return _history.preview(self)

    def review_history(self, payload):
        return _history.review(self, payload)

    def correct_history(self, payload):
        return _history.correct(self, payload)

    def needs_history_rebuild(self, *, before=None):
        return _rebuild.needs_rebuild(self.path, before=before)

    def rebuild_history(self, through: date, *, fetch=None):
        return _rebuild.rebuild(self, through, fetch)

    def preview(self, query: PreviewQuery, *, config: ConfigSnapshot | dict[str, Any] | None = None) -> dict[str, Any]:
        """Run read-only previews and what-if validations across the ledger seam."""
        config_snap = _resolve_config(self.adapters, config)
        cfg = config_snap.config
        today = self.adapters.clock.today()
        if isinstance(query, FundNavQuoteQuery):
            order = None
            if query.redemption_id is not None:
                state = _load_raw(self.path)
                snap = replay_snapshot(state, today.isoformat(), config=cfg, catalog=self.adapters.catalog)
                order = snap["fund_redeem_pending"].get(query.redemption_id) if isinstance(query.redemption_id, str) else None
                if not order or "redemption_rate" not in order or "nav_date" not in order:
                    raise ValidationError("缺少待到账赎回、费率或适用净值日")
                code, day_str = order["code"], order["nav_date"]
            else:
                code = fund_code(query.code)
                day_str = validate_day(query.day or "", today=today)
            mark = self.adapters.fund_navs.latest_nav(code, day_str)
            if mark is None or mark[0] != day_str:
                if order:
                    raise ExternalDataUnavailableError("赎回净值暂不可用，可按实际到账金额填写")
                raise ExternalDataUnavailableError("该买入日的单位净值暂不可用，请确认日期或稍后重试")
            if order:
                estimated, _ = redemption_proceeds(order["qty"], mark[1], order["redemption_rate"])
                return {"date": day_str, "nav": mark[1], "estimated_amount": estimated}
            return {"date": day_str, "nav": mark[1]}

        if isinstance(query, EditContextQuery):
            state = _load_raw(self.path)
            index, min_day, max_day = _edit_location(state, {"event_id": query.event_id, "revision": query.revision}, config_snap, today)
            event = display_event(state["events"][index])
            if event["side"] == "fund_confirm":
                event = {**event, "subscription_date": _subscription_order(state["events"], event)["date"]}
            before = {**state, "events": state["events"][:index]}
            snap = replay_snapshot(before, event["date"], config=cfg, catalog=self.adapters.catalog)
            return {
                **snap,
                "event": {k: v for k, v in event.items() if k != "request"},
                "revision": query.revision,
                "start_date": first_date(state),
                "min_date": min_day,
                "max_date": max_day,
            }

        if isinstance(query, DeleteSubscriptionPreviewQuery):
            state = _load_raw(self.path)
            _check_revision(query.revision, ledger_revision(state, config_snap))
            _subscription_deletion(state, query.event_id, today=today, config=cfg, adapters=self.adapters)
            return {"can_delete": True}

        if isinstance(query, CashRebalancePreviewQuery):
            from src import account_advice

            price_day = valuation_day(today, calendar=self.adapters.calendar, now=self.adapters.clock.now())
            with locked_bundle(self.path):
                state = _load_raw(self.path)
                _check_revision(query.revision, ledger_revision(state, config_snap))
                view = valuation_view(state, today, price_day, config=cfg, catalog=self.adapters.catalog)
                if view["equity"] is None:
                    raise ValidationError("部分持仓待估值，请先补齐估值数据再进行现金再平衡")
                strategies = {
                    key: account_advice.strategy_facts(state, view, key, config=cfg)
                    for key in portfolio_config.OWNER_NAMES
                }
                configured = set(cfg["budgets"])
                if not configured:
                    raise ValidationError("请先设置策略目标比例")
                cents = lambda value: int(round(value * 100))
                fixed = {key: cents(strategies[key]["cash"]) for key in portfolio_config.STRATEGY_NAMES if key not in configured}
                available = cents(view["cash"]) - sum(fixed.values())
                desired = {
                    key: max(
                        0,
                        cents(strategies[key]["budget"]) - cents(strategies[key]["invested"]) - cents(strategies[key]["receivables"]),
                    )
                    for key in sorted(configured)
                }
                demand = sum(desired.values())
                if demand > available:
                    allocated = {key: value * available // demand for key, value in desired.items()}
                    order = sorted(desired, key=lambda key: (-(desired[key] * available % demand), key))
                    for key in order[: available - sum(allocated.values())]:
                        allocated[key] += 1
                else:
                    allocated = dict(desired)
                allocated[portfolio_config.HOLDING_AREA] = max(0, available - demand)
                allocated.update(fixed)
                residual_budget = round(view["equity"] * strategies[portfolio_config.HOLDING_AREA]["residual_pct"], 2)
                rows = []
                for key, row in strategies.items():
                    invested = row["invested"]
                    budget = row["budget"]
                    after_cash = allocated[key] / 100
                    other_assets = invested + row["receivables"]
                    rows.append(
                        {
                            "id": key,
                            "name": row["name"],
                            "residual_budget": residual_budget if key == portfolio_config.HOLDING_AREA else None,
                            "invested": invested,
                            "receivables": row["receivables"],
                            "before_cash": view["cash_by_strategy"][key],
                            "after_cash": after_cash,
                            "change": round(after_cash - view["cash_by_strategy"][key], 2),
                            "deviation": round(other_assets + after_cash - budget, 2) if budget is not None else None,
                            "holding_overweight": budget is not None and invested > budget,
                        }
                    )
                return {
                    "cash_allocations": {key: allocated[key] / 100 for key in portfolio_config.OWNER_NAMES},
                    "rows": rows,
                    "required_cash": demand / 100,
                    "available_cash": available / 100,
                    "shortfall": max(0, demand - available) / 100,
                    "valuation": view["valuation"],
                }

        if isinstance(query, EventPreviewQuery):
            return self._preview_event(query, config_snap=config_snap, today=today)

        if isinstance(query, SellDatePreviewQuery):
            return project_sell_date(
                query.buy_date,
                query.target_days,
                confirm_lag=query.confirm_lag,
                confirm_date_override=query.confirm_date,
                today=today,
                calendar=self.adapters.calendar,
            )

        raise TypeError(f"Unsupported preview query: {type(query).__name__}")

    def apply(self, command: LedgerCommand, *, config: ConfigSnapshot | dict[str, Any] | None = None) -> Any:
        """Execute any state-mutating ledger, DCA Plan, or signal command under the single lock."""
        today = self.adapters.clock.today()
        config_snap = _resolve_config(self.adapters, config)
        cfg = config_snap.config

        if isinstance(command, RecordEvent):
            payload = dict(command.payload)
            request_id = command.request_id if command.request_id is not None else payload.get("request_id")
            expected_rev = command.revision if command.revision is not None else payload.get("revision")
            reminder_id = command.reminder_id if command.reminder_id is not None else payload.pop("reminder_id", None)
            return self._apply_record_event(
                payload,
                request_id=request_id,
                expected_rev=expected_rev,
                dca=dict(command.dca) if command.dca is not None else None,
                reminder_id=reminder_id,
                today=today,
                config_snap=config_snap,
            )

        if isinstance(command, EditEvent):
            payload = dict(command.payload)
            request_id = command.request_id if command.request_id is not None else payload.get("request_id")
            expected_rev = command.revision if command.revision is not None else payload.get("revision")
            payload = {**payload, "event_id": command.event_id, "revision": expected_rev}
            with locked_bundle(self.path):
                state = _load_raw(self.path)
                if not isinstance(request_id, str) or not 8 <= len(request_id) <= 100:
                    raise ValidationError("缺少有效的记账标识")
                previous = next((r for r in state.get("event_edits", []) if r["id"] == request_id), None)
                if previous:
                    if previous["request"] != payload:
                        raise IdempotencyConflictError("同一记账标识的内容不一致")
                    return previous["after"]
                index, min_day, max_day = _edit_location(state, payload, config_snap, today)
                old = state["events"][index]
                if payload.get("side") == "fund_redeem_reschedule":
                    expected = payload.get("expected_cash_date")
                    if payload.get("date") != old["date"] or (
                        expected is not None and validate_day(expected, today=today, allow_future=True) <= today.isoformat()
                    ):
                        raise ValidationError("退回待到账时，请选择未来的预计到账日，或留空暂停结转")
                if old["side"] == "fund_pending" and is_dca_subscription(old):
                    if payload.get("code") != old["code"]:
                        raise ValidationError("定投申购的基金不可更改，请核对原期次")
                replacement = payload
                order = _subscription_order(state["events"], old)
                if old["side"] in {"fund_pending", "fund_confirm"}:
                    replacement = dict(payload)
                    replacement.setdefault("subscription_fee", old["subscription_fee"])
                    if old["side"] == "fund_confirm":
                        replacement.setdefault("subscription_date", order["date"])
                    replacement["nav_date"] = _subscription_nav_date(replacement, today, self.adapters.calendar)
                state["events"] = replay_edit(
                    state,
                    index,
                    replacement,
                    min_day,
                    max_day,
                    today=today,
                    config=cfg,
                    catalog=self.adapters.catalog,
                )
                after = next(row for row in state["events"] if row["id"] == old["id"])
                after_order = _subscription_order(state["events"], after)
                if order["side"] in {"fund_pending", "fund_buy"} and order["date"] != after_order["date"]:
                    state["history_pending"] = True
                if index == 0 or not state["records"] or state["records"][0]["date"] != nav_anchor(state) or (
                    min(order["date"], after_order["date"]) <= nav_anchor(state)
                ):
                    _history.refresh_base(state, config=cfg, catalog=self.adapters.catalog)
                state.setdefault("event_edits", []).append(
                    {"id": request_id, "event_id": old["id"], "request": payload, "before": old, "after": after}
                )
                if old["side"] != "custody_transfer" or after["side"] != "custody_transfer":
                    state.update(self.adapters.signal_lifecycle.invalidate_after_edit(state, today.isoformat()))
                _history.backup(self.path)
                write_ledger_raw(self.path, state)
                return after

        if isinstance(command, DeleteSubscription):
            payload = {"event_id": command.event_id, "request_id": command.request_id, "revision": command.revision}
            with locked_bundle(self.path):
                state = _load_raw(self.path)
                request_id = command.request_id
                if not isinstance(request_id, str) or not 8 <= len(request_id) <= 100:
                    raise ValidationError("缺少有效的删除标识")
                deletions = state.setdefault("subscription_deletions", [])
                previous = next((row for row in deletions if row["id"] == request_id), None)
                if previous:
                    if previous["request"] != payload:
                        raise IdempotencyConflictError("同一删除标识的内容不一致")
                    return previous
                _check_revision(command.revision, ledger_revision(state, config_snap))
                removed, state["events"] = _subscription_deletion(
                    state,
                    command.event_id,
                    today=today,
                    config=cfg,
                    adapters=self.adapters,
                )
                today_iso = today.isoformat()
                deletion = {"id": request_id, "request": payload, "date": today_iso, "events": removed}
                deletions.append(deletion)
                state.update(self.adapters.signal_lifecycle.invalidate_after_edit(state, today_iso))
                _history.backup(self.path)
                write_ledger_raw(self.path, state)
                return deletion

        if isinstance(command, SaveDcaPlan):
            with locked_bundle(self.path) as plans_path:
                plans_state = read_plans_raw(plans_path)
                plan = save_plan_in_state(plans_state, dict(command.plan), config=cfg, today=today)
                write_plans_raw(plans_path, plans_state)
                return plan

        if isinstance(command, DeleteDcaPlan):
            with locked_bundle(self.path) as plans_path:
                plans_state = read_plans_raw(plans_path)
                if delete_plan_in_state(plans_state, command.plan_id):
                    write_plans_raw(plans_path, plans_state)
                return None

        if isinstance(command, RecordDcaInstallment):
            payload = dict(command.payload)
            request_id = command.request_id if command.request_id is not None else payload.get("request_id")
            expected_rev = command.revision if command.revision is not None else payload.get("revision")
            with locked_bundle(self.path) as plans_path:
                state = _load_raw(self.path)
                plans_state = read_plans_raw(plans_path)
                existing, entry, dca_meta = build_installment_request(
                    state,
                    plans_state,
                    payload,
                    today=today,
                    calendar=self.adapters.calendar,
                    request_id=request_id or "",
                )
                if existing is not None:
                    return existing
                return self._record_event_in_lock(
                    state,
                    entry,
                    request_id=entry["request_id"],
                    expected_rev=expected_rev,
                    dca=dca_meta,
                    today=today,
                    config_snap=config_snap,
                )

        if isinstance(command, SaveSellReminder):
            with locked_bundle(self.path):
                reminders_path = reminders_path_for(self.path)
                reminders_state = read_reminders_raw(reminders_path)
                saved = save_reminder_in_state(
                    reminders_state,
                    dict(command.reminder),
                    config=cfg,
                    today=today,
                    now=self.adapters.clock.now(),
                    calendar=self.adapters.calendar,
                )
                write_reminders_raw(reminders_path, reminders_state)
                return saved

        if isinstance(command, DeleteSellReminder):
            with locked_bundle(self.path):
                reminders_path = reminders_path_for(self.path)
                reminders_state = read_reminders_raw(reminders_path)
                if delete_reminder_in_state(reminders_state, command.reminder_id):
                    write_reminders_raw(reminders_path, reminders_state)
                return None

        if isinstance(command, MarkRemindersNotified):
            with locked_bundle(self.path):
                reminders_path = reminders_path_for(self.path)
                reminders_state = read_reminders_raw(reminders_path)
                targets = dict(command.updates)
                dirty = False
                for row in reminders_state.get("reminders", ()):
                    if row.get("id") in targets and row.get("last_notified_date") != targets[row["id"]]:
                        row["last_notified_date"] = targets[row["id"]]
                        dirty = True
                if dirty:
                    write_reminders_raw(reminders_path, reminders_state)
                return None

        if isinstance(command, DismissSuggestion):
            price_day = valuation_day(today, calendar=self.adapters.calendar, now=self.adapters.clock.now())
            with locked_bundle(self.path):
                state = _load_raw(self.path)
                rev = ledger_revision(state, config_snap)
                _check_revision(command.revision, rev)
                view = valuation_view(state, today, price_day, config=cfg, catalog=self.adapters.catalog)
                available = self.adapters.signal_lifecycle.active_suggestion_ids(
                    state,
                    view,
                    config=cfg,
                    today=today,
                    ledger_revision=rev,
                )
                if command.suggestion_id not in available:
                    raise ValidationError("建议已变化，请刷新后重试")
                state["dismissed"].append(command.suggestion_id)
                write_ledger_raw(self.path, state)
                return None

        if isinstance(command, CommitSignal):
            with locked_bundle(self.path):
                state = _load_raw(self.path)
                rev = ledger_revision(state, config_snap)
                _check_revision(
                    command.expected_revision,
                    rev,
                    message="账户已更新，建议未覆盖，请重新生成",
                )
                if command.min_date is not None:
                    for key in ("rotation_signal", "quality_signal"):
                        val = command.rotation_signal if key == "rotation_signal" else command.quality_signal
                        if val is not _UNSET and (existing := state.get(key)) and existing.get("date", "") > command.min_date:
                            raise StaleRevisionError("已有更新日期的账户建议，本次未覆盖")
                if command.rotation_signal is not _UNSET:
                    if command.rotation_signal is None:
                        state.pop("rotation_signal", None)
                    else:
                        state["rotation_signal"] = command.rotation_signal
                if command.quality_signal is not _UNSET:
                    if command.quality_signal is None:
                        state.pop("quality_signal", None)
                    else:
                        state["quality_signal"] = command.quality_signal
                if command.quality_state is not _UNSET:
                    if command.quality_state is None:
                        state.pop("quality_state", None)
                    else:
                        state["quality_state"] = command.quality_state
                write_ledger_raw(self.path, state)
                return ledger_revision(state, config_snap)

        raise TypeError(f"Unsupported command: {type(command).__name__}")

    def _apply_record_event(
        self,
        payload: dict[str, Any],
        *,
        request_id: Any,
        expected_rev: Any,
        dca: dict[str, Any] | None,
        reminder_id: str | None = None,
        today: date,
        config_snap: ConfigSnapshot,
    ) -> dict[str, Any]:
        with locked_bundle(self.path):
            state = _load_raw(self.path)
            event = self._record_event_in_lock(
                state,
                payload,
                request_id=request_id,
                expected_rev=expected_rev,
                dca=dca,
                today=today,
                config_snap=config_snap,
            )
            if reminder_id and event["side"] in {"fund_redeem_pending", "fund_redeem"}:
                reminders_path = reminders_path_for(self.path)
                reminders_state = read_reminders_raw(reminders_path)
                if mark_reminder_executed(reminders_state, str(reminder_id), event_id=event["id"], today=today):
                    write_reminders_raw(reminders_path, reminders_state)
            return event

    def _record_event_in_lock(
        self,
        state: dict[str, Any],
        payload: dict[str, Any],
        *,
        request_id: Any,
        expected_rev: Any,
        dca: dict[str, Any] | None,
        today: date,
        config_snap: ConfigSnapshot,
    ) -> dict[str, Any]:
        if not isinstance(request_id, str) or not 8 <= len(request_id) <= 100:
            raise ValidationError("缺少有效的记账标识")
        if request_id in deleted_subscription_events(state):
            raise IdempotencyConflictError("原申购已删除，请重新发起记账")
        duplicate = next((e for e in state["events"] if e["id"] == request_id), None)
        if duplicate:
            if duplicate["request"] != payload:
                raise IdempotencyConflictError("同一记账标识的内容不一致")
            return duplicate
        rev = ledger_revision(state, config_snap)
        _check_revision(expected_rev, rev)
        if payload.get("side") == "fund_confirm":
            raise ValidationError("待确认申购由系统按公布净值结算")
        if payload.get("side") == "fund_redeem_confirm" or payload.get("scheduled"):
            raise ValidationError("赎回自动确认与结转由系统处理")
        day = validate_day(payload.get("date", ""), today=today)
        if not state["events"] and payload.get("side") != "deposit":
            raise ValidationError("请先登记入金")
        backdated = bool(state["events"] and day < state["events"][-1]["date"])
        if backdated:
            if payload.get("side") not in {"fund_pending", "fund_buy"}:
                raise ValidationError("发生日期不能早于上笔流水")
            if day < first_date(state):
                raise ValidationError("申购日期不能早于首笔入金")
        cfg = config_snap.config
        view = replay_snapshot(state, day, config=cfg, catalog=self.adapters.catalog)
        candidate = payload
        if payload.get("side") == "fund_pending":
            candidate = {**payload, "nav_date": _subscription_nav_date(payload, today, self.adapters.calendar)}
        event = make_event(candidate, request_id, day, view, today=today, config=cfg, dca=dca)
        event["request"] = payload
        if not backdated and event["side"] != "custody_transfer":
            patch = self.adapters.signal_lifecycle.on_event(state, view, event, today, config=cfg, ledger_revision=rev)
            if patch:
                state.update(patch)
        state["events"].append(event)
        if backdated:
            state["events"].sort(key=lambda row: row["date"])
            validate_history(state, today=today, config=cfg, catalog=self.adapters.catalog)
            state["history_pending"] = True
            state.update(self.adapters.signal_lifecycle.invalidate_after_edit(state, today.isoformat()))
            _history.backup(self.path)
        if len(state["events"]) == 1 or day == nav_anchor(state):
            _history.refresh_base(state, config=cfg, catalog=self.adapters.catalog)
        write_ledger_raw(self.path, state)
        return event

    def reconcile(
        self,
        steps: set[ReconcileStep] | frozenset[ReconcileStep],
        *,
        asof: str | date | None = None,
        backfill_dates: Sequence[date] = (),
        dry_run: bool = False,
        now: datetime | None = None,
        config: ConfigSnapshot | dict[str, Any] | None = None,
    ) -> ReconcileReport:
        """Execute split-lock maintenance steps in strict topological order."""
        requested = set(steps)
        unknown = requested - set(_RECONCILE_ORDER)
        if unknown:
            raise ValueError(f"Unknown reconcile steps: {sorted(unknown)}")
        config_snap = _resolve_config(self.adapters, config)
        cfg = config_snap.config
        active_now = now or self.adapters.clock.now()
        today = active_now.date()
        through = (
            asof.isoformat()
            if isinstance(asof, date)
            else asof
            if asof is not None
            else today.isoformat()
        )
        funds_result: dict[str, Any] = {"updated": [], "unchanged": [], "failed": []}
        dca_recorded: list[dict[str, Any]] = []
        dca_warnings: list[str] = []
        healed: list[str] = []
        lingering: list[str] = []
        target_record: dict[str, Any] | None = None
        benchmark_updated: list[str] = []
        missing_closes: list[str] = []
        price_day: str | None = None
        due_reminders: list[dict[str, Any]] = []
        overdue_reminders: list[dict[str, Any]] = []

        if "funds" in requested and not dry_run:
            funds_result = self._reconcile_funds(through, today=today, config_snap=config_snap, check_revision=config is None)

        if "dca" in requested and not dry_run:
            run_day = date.fromisoformat(through) if asof is not None else today
            with locked_bundle(self.path) as plans_path:
                state = _load_raw(self.path)
                plans_state = read_plans_raw(plans_path)
                dca_recorded, dca_warnings, state_dirty, plans_dirty = record_due_in_state(
                    state,
                    plans_state,
                    run_day=run_day,
                    today=today,
                    config_snap=config_snap,
                    catalog=self.adapters.catalog,
                    calendar=self.adapters.calendar,
                    signal_lifecycle=self.adapters.signal_lifecycle,
                )
                if state_dirty:
                    write_ledger_raw(self.path, state)
                if plans_dirty:
                    write_plans_raw(plans_path, plans_state)

        if "close" in requested:
            healed, lingering, target_record = self._reconcile_close(
                through,
                backfill_dates=backfill_dates,
                dry_run=dry_run,
                config_snap=config_snap,
            )

        if "benchmarks" in requested and not dry_run:
            benchmark_updated = self._reconcile_benchmarks(through, config_snap=config_snap)

        if "close_prices" in requested and not dry_run:
            price_day = valuation_day(today, calendar=self.adapters.calendar, now=active_now)
            missing_closes = self._reconcile_close_prices(today, price_day, config_snap=config_snap)

        if "reminders" in requested:
            run_day = date.fromisoformat(through) if asof is not None else today
            with locked_bundle(self.path):
                state = _load_raw(self.path)
                reminders_path = reminders_path_for(self.path)
                reminders_state = read_reminders_raw(reminders_path)
                view = replay_snapshot(state, through, config=cfg, catalog=self.adapters.catalog)
                due_reminders, overdue_reminders, rem_dirty = collect_due_reminders(
                    reminders_state,
                    view=view,
                    today=run_day,
                    calendar=self.adapters.calendar,
                    mark_notified=False,
                )
                if rem_dirty and not dry_run:
                    write_reminders_raw(reminders_path, reminders_state)

        return ReconcileReport(
            funds=funds_result,
            dca_recorded=tuple(dca_recorded),
            dca_warnings=tuple(dca_warnings),
            backfill_healed=tuple(healed),
            backfill_lingering=tuple(lingering),
            close_record=target_record,
            benchmark_updated=tuple(benchmark_updated),
            missing_close_codes=tuple(missing_closes),
            valuation_date=price_day,
            due_reminders=tuple(due_reminders),
            overdue_reminders=tuple(overdue_reminders),
            persisted=not dry_run,
        )

    def _reconcile_funds(
        self, through: str, *, today: date, config_snap: ConfigSnapshot, check_revision: bool
    ) -> dict[str, Any]:
        cfg = config_snap.config
        result: dict[str, Any] = {"updated": [], "unchanged": [], "failed": []}

        validate_day(through, today=today)
        # 1. Confirm pending fund subscriptions (fetch outside lock, commit inside lock)
        state = _load_raw(self.path)
        pending = replay_snapshot(state, through, config=cfg, catalog=self.adapters.catalog)["fund_pending"]
        sub_marks: dict[tuple[str, str], float] = {}
        for code, buy_day in sorted({(row["code"], row["nav_date"]) for row in pending.values()}):
            lag = portfolio_config.fund_confirm_lag(cfg, code)
            if buy_day > through:
                continue
            if confirm_date_for(date.fromisoformat(buy_day), lag, self.adapters.calendar).isoformat() > through:
                continue
            try:
                mark = self.adapters.fund_navs.latest_nav(code, buy_day)
            except Exception:
                logger.exception("场外基金 %s %s 申购净值获取失败", code, buy_day)
                continue
            if mark and mark[0] == buy_day:
                sub_marks[code, buy_day] = mark[1]
        if sub_marks:
            with locked_bundle(self.path):
                state = _load_raw(self.path)
                # A settings change while fetching NAVs can postpone a confirmation.
                if check_revision and self.adapters.config_reader.read().revision != config_snap.revision:
                    sub_marks.clear()
                if state["events"] and state["events"][-1]["date"] <= through:
                    view = replay_snapshot(state, through, config=cfg, catalog=self.adapters.catalog)
                    confirmed: list[str] = []
                    for pending_id, row in view["fund_pending"].items():
                        nav = sub_marks.get((row["code"], row["nav_date"]))
                        if nav is None:
                            continue
                        net = net_subscription(row["amount"], row["subscription_fee"])
                        qty = (net / Decimal(str(nav))).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
                        if not 0 < qty <= 1e9:
                            logger.warning("待确认申购 %s 的计算份额超出记账范围", pending_id)
                            continue
                        payload = {**row, "side": "fund_confirm", "date": through, "pending_id": pending_id, "qty": float(qty), "nav": nav}
                        state["events"].append(
                            make_event(payload, str(uuid4()), through, view, today=today, config=cfg)
                        )
                        confirmed.append(pending_id)
                    if confirmed:
                        write_ledger_raw(self.path, state)
                        result["confirmed"] = confirmed

        # 2. Advance Redemption Orders (confirm NAV + credit scheduled proceeds)
        eligible = lambda order: order.get("auto_confirm") and "redemption_rate" in order and order["nav_date"] <= through
        view = replay_snapshot(_load_raw(self.path), through, config=cfg, catalog=self.adapters.catalog)
        redeem_marks: dict[tuple[str, str], float] = {}
        for code, nav_day in sorted({(row["code"], row["nav_date"]) for row in view["fund_redeem_pending"].values() if eligible(row)}):
            try:
                mark = self.adapters.fund_navs.latest_nav(code, nav_day)
            except Exception:
                logger.exception("场外基金 %s %s 赎回净值获取失败", code, nav_day)
                continue
            if mark is not None and mark[0] == nav_day:
                redeem_marks[code, nav_day] = mark[1]
        if redeem_marks or view["fund_redeem_receivables"]:
            with locked_bundle(self.path):
                state = _load_raw(self.path)
                if state["events"] and state["events"][-1]["date"] <= through:
                    view = replay_snapshot(state, through, config=cfg, catalog=self.adapters.catalog)
                    confirmed_redemptions: list[str] = []
                    credited_redemptions: list[str] = []
                    for order_id, row in view["fund_redeem_pending"].items():
                        if not eligible(row) or (nav := redeem_marks.get((row["code"], row["nav_date"]))) is None:
                            continue
                        payload = {"side": "fund_redeem_confirm", "pending_id": order_id, "nav": nav, "nav_date": row["nav_date"]}
                        try:
                            event = make_event(payload, str(uuid4()), through, view, today=today, config=cfg)
                        except ValueError as error:
                            logger.warning("赎回 %s 待核对，未自动确认：%s", order_id, error)
                            continue
                        state["events"].append(event)
                        confirmed_redemptions.append(order_id)
                    if confirmed_redemptions:
                        view = replay_snapshot(state, through, config=cfg, catalog=self.adapters.catalog)
                    for order_id, row in view["fund_redeem_receivables"].items():
                        if not (expected := row.get("expected_cash_date")) or expected > through:
                            continue
                        payload = {"side": "fund_redeem", "pending_id": order_id, "amount": row["amount"], "scheduled": True}
                        state["events"].append(
                            make_event(payload, str(uuid4()), through, view, today=today, config=cfg)
                        )
                        credited_redemptions.append(order_id)
                    if confirmed_redemptions or credited_redemptions:
                        write_ledger_raw(self.path, state)
                    if confirmed_redemptions:
                        result["redemptions_confirmed"] = confirmed_redemptions
                    if credited_redemptions:
                        result["redemptions_credited"] = credited_redemptions

        # 3. Refresh NAVs for held funds
        funds = replay_snapshot(_load_raw(self.path), through, config=cfg, catalog=self.adapters.catalog)["fund_positions"]
        marks: dict[str, tuple[str, float]] = {}
        for code, fund in funds.items():
            if fund["date"] == through:
                result["unchanged"].append(code)
                continue
            try:
                mark = self.adapters.fund_navs.latest_nav(code, through)
            except Exception:
                logger.exception("场外基金 %s 净值获取失败", code)
                mark = None
            if mark is None:
                result["failed"].append(code)
            elif mark[0] > (fund["date"] or ""):
                marks[code] = mark
            else:
                result["unchanged"].append(code)
        if marks:
            with locked_bundle(self.path):
                state = _load_raw(self.path)
                current = replay_snapshot(state, through, config=cfg, catalog=self.adapters.catalog)["fund_positions"]
                for code, (nav_date, nav) in marks.items():
                    if code not in current or (current[code]["date"] or "") >= nav_date:
                        result["unchanged"].append(code)
                        continue
                    state.setdefault("fund_navs", {}).setdefault(code, {})[nav_date] = nav
                    result["updated"].append(code)
                if result["updated"]:
                    write_ledger_raw(self.path, state)
        return result

    def _reconcile_close(
        self,
        through: str,
        *,
        backfill_dates: Sequence[date],
        dry_run: bool,
        config_snap: ConfigSnapshot,
    ) -> tuple[list[str], list[str], dict[str, Any] | None]:
        cfg = config_snap.config
        healed: list[str] = []
        lingering: list[str] = []

        def is_current(state: dict[str, Any], row: dict[str, Any] | None) -> bool:
            if row is None:
                return False
            nav = row.get("nav")
            return (
                isinstance(nav, (int, float))
                and math.isfinite(nav)
                and nav > 0
                and not row.get("issues")
                and row.get("revision") == ledger_revision(state, asof=row["date"])
            )

        def collect_one(day_str: str) -> dict[str, Any]:
            with locked_bundle(self.path):
                state = _load_raw(self.path)
                if not state["events"] or day_str <= nav_anchor(state):
                    return state
                record = close_record(
                    state,
                    day_str,
                    self.adapters.close_prices,
                    config=cfg,
                    catalog=self.adapters.catalog,
                    revision=ledger_revision(state, config_snap, asof=day_str),
                    strategy_revision=ledger_revision(state, config_snap, asof=day_str, include_transfers=True),
                )
                state["records"] = sorted(
                    [r for r in state["records"] if r["date"] != day_str] + [record],
                    key=lambda r: r["date"],
                )
                if not dry_run:
                    write_ledger_raw(self.path, state)
                return state

        state = _load_raw(self.path)
        if not state["events"]:
            return [], [], None
        first_day = date.fromisoformat(nav_anchor(state))
        target_date = date.fromisoformat(through)
        for day in backfill_dates:
            if not first_day < day < target_date:
                continue
            day_key = day.isoformat()
            existing = next((r for r in state.get("records", []) if r["date"] == day_key), None)
            if is_current(state, existing):
                continue
            try:
                state = collect_one(day_key)
            except Exception:
                logger.exception("[回补] 投资账户 %s 采集失败", day)
                lingering.append(f"{day}（采集失败）")
                continue
            row = next((r for r in state.get("records", []) if r["date"] == day_key), None)
            if is_current(state, row):
                healed.append(day_key)
            elif row is not None:
                lingering.append(f"{day}（{'；'.join(row.get('issues', [])) or '估值无效'}）")
            else:
                lingering.append(f"{day}（未生成记录）")

        final_state = collect_one(through)
        target_record = next((r for r in final_state.get("records", []) if r["date"] == through), None)
        return healed, lingering, target_record

    def _reconcile_benchmarks(self, through: str, *, config_snap: ConfigSnapshot) -> list[str]:
        cfg = config_snap.config
        with locked_bundle(self.path):
            state = _load_raw(self.path)
            changed = False
            for record in state["records"]:
                if record["date"] > through:
                    continue
                expected = ledger_revision(state, config_snap, asof=record["date"], include_transfers=True)
                if "strategy_navs" in record and record.get("strategy_revision") == expected:
                    continue
                view = replay_snapshot(
                    state,
                    record["date"],
                    config=cfg,
                    catalog=self.adapters.catalog,
                    prices=record.get("closing_prices"),
                )
                navs = view["strategy_navs"] if not record["issues"] else dict.fromkeys(portfolio_config.STRATEGY_NAMES)
                record["strategy_navs"] = navs
                record["strategy_revision"] = expected
                changed = True
            if changed:
                write_ledger_raw(self.path, state)
            plans = pending_benchmarks(state, through)
        collected = collect_benchmarks(plans, self.adapters.calendar, self.adapters.benchmark_returns)
        if not collected:
            return []
        updated_keys: list[str] = []
        with locked_bundle(self.path):
            state = _load_raw(self.path)
            current = {plan.key: plan for plan in pending_benchmarks(state, through)}
            updates = {plan.key: collected[plan.key] for plan in plans if current.get(plan.key) == plan}
            saved = state.get("benchmark_series", {})
            changed_keys = [key for key, value in updates.items() if saved.get(key) != value]
            if changed_keys:
                state["benchmark_series"] = {**saved, **updates}
                write_ledger_raw(self.path, state)
                updated_keys = changed_keys
        return updated_keys

    def _reconcile_close_prices(self, today: date, price_day: str | None, *, config_snap: ConfigSnapshot) -> list[str]:
        if price_day is None:
            raise ExternalDataUnavailableError("交易日历不可用，无法确认估值日")
        cfg = config_snap.config
        state = _load_raw(self.path)
        codes = valuation_codes(state, today, config=cfg, catalog=self.adapters.catalog)
        known = closing_prices(state, price_day)
        needed = codes - known.keys()
        if needed:
            fetched = self.adapters.close_prices.close_prices(sorted(needed), price_day)
            with locked_bundle(self.path):
                state = _load_raw(self.path)
                known, changed = merge_closing_prices(state, price_day, needed, fetched)
                if changed:
                    write_ledger_raw(self.path, state)
        return sorted(codes - known.keys())

    def _preview_event(
        self,
        query: EventPreviewQuery,
        *,
        config_snap: ConfigSnapshot,
        today: date,
    ) -> dict[str, Any]:
        """Compute authoritative fees, net shares, custody options, and validations without locking or writing."""
        cfg = config_snap.config
        state = _load_raw(self.path)
        if query.revision:
            _check_revision(query.revision, ledger_revision(state, config_snap))
        draft = current_owners(dict(query.payload))
        side = str(draft.get("side") or "buy")
        old_event: dict[str, Any] | None = None
        index = len(state["events"])
        asof = today.isoformat()
        if query.event_id:
            index, _, _ = _edit_location(
                state,
                {"event_id": query.event_id, "revision": query.revision or "latest"},
                config_snap,
                today,
            )
            old_event = display_event(state["events"][index])
            asof = old_event["date"]
        nav_date = None
        if side in {"fund_pending", "fund_confirm"} and draft.get("date"):
            if side == "fund_confirm" and old_event:
                draft.setdefault("subscription_date", _subscription_order(state["events"], old_event)["date"])
            nav_date = _subscription_nav_date(draft, today, self.adapters.calendar)
        if side in {"fund_pending", "fund_buy"} and draft.get("date"):
            asof = validate_day(draft["date"], today=today)
            # Stable date sorting keeps earlier same-day entries before the edited order.
            before = [
                row for i, row in enumerate(state["events"])
                if i != index and (row["date"], i) < (asof, index)
            ]
        else:
            before = state["events"][:index]
        preview_state = {**state, "events": before}
        view = replay_snapshot(preview_state, asof, config=cfg, catalog=self.adapters.catalog)

        trade = side in {"buy", "sell"}
        assign = side == "assign"
        cash_transfer = side == "cash_transfer"
        internal = assign or cash_transfer
        fund_side = side in FUND_TRADES
        strategy = str(draft.get("strategy") or "")
        from_strategy = str(draft.get("from_strategy") or "")
        owner = from_strategy if internal else strategy
        code = str(draft.get("code") or "").strip()
        req_kind = draft.get("kind")

        listed_pos = (
            next((r for r in view["strategy_positions"] if r["strategy"] == owner and r["code"] == code), None)
            if code and owner
            else None
        )
        fund_pos = (
            view["strategy_fund_positions"].get(owner, {}).get(code)
            if code and owner and (assign or fund_side or req_kind == "fund")
            else None
        )
        ambiguous = bool(assign and listed_pos and fund_pos)
        is_fund_hold = bool(
            fund_side
            or (side == "custody_transfer" and req_kind == "fund")
            or (assign and fund_pos and (not listed_pos or req_kind == "fund"))
        )
        effective_kind = "cash" if (side == "custody_transfer" and req_kind == "cash") else ("fund" if is_fund_hold else "listed")
        selected_fund = fund_pos if is_fund_hold else None

        custody = custody_selection_context(
            view,
            cfg.get("trading_accounts"),
            side=side,
            kind=effective_kind,
            code=code,
            strategy=owner,
            current_account=draft.get("trading_account"),
            edit_account=draft.get("_origin_trading_account")
            or (old_event.get("trading_account", UNKNOWN) if old_event else None),
            locked=bool(draft.get("_locked_custody")),
        )
        selected_acc = custody["selected"] or UNKNOWN
        raw_held = (
            custody["selected_qty"]
            if custody["visible"]
            else (
                float(selected_fund["qty"])
                if selected_fund
                else 0.0
                if ambiguous and not req_kind
                else float(listed_pos["count"])
                if listed_pos
                else 0.0
            )
        )
        exclude_pending = draft.get("pending_id") or (query.event_id if old_event else None)
        reserved = (
            float(
                reserved_redemption_shares(
                    view,
                    owner,
                    code,
                    selected_acc,
                    exclude_pending_id=exclude_pending,
                )
            )
            if effective_kind == "fund" and not draft.get("_receipt_mode")
            else 0.0
        )
        available_qty = max(0.0, round(raw_held - reserved, 6)) if effective_kind == "fund" else raw_held

        assign_choices: list[dict[str, str]] = []
        if assign and owner in portfolio_config.OWNER_NAMES:
            by_code: dict[str, str] = {
                r["code"]: r["name"] for r in view["strategy_positions"] if r["strategy"] == owner
            }
            for f_code in view["strategy_fund_positions"].get(owner, {}):
                by_code[f_code] = "场内证券 / 场外基金" if f_code in by_code else (
                    self.adapters.catalog.fund_names_for([f_code]).get(f_code) or f"场外基金 {f_code}"
                )
            assign_choices = [{"code": c, "name": label} for c, label in by_code.items()]

        code_label = None
        if len(code) == 6 and code.isdigit():
            if is_fund_hold:
                code_label = self.adapters.catalog.fund_names_for([code]).get(code)
            elif assign:
                code_label = listed_pos["name"] if listed_pos else None
            else:
                name = self.adapters.catalog.security_name(code)
                code_label = name if name and name != code else None

        qty_val = _optional_float(draft.get("qty"))
        price_val = _optional_float(draft.get("price"))
        amount_val = _optional_float(draft.get("amount"))
        nav_val = _optional_float(draft.get("nav"))
        fee_input = draft.get("fee")
        manual_fee_val = _optional_float(fee_input) if fee_input not in (None, "") else None

        amount: float | None = None
        fee: float | None = None
        commission: float | None = None
        stamp_duty: float | None = None
        automatic_fee = False
        fee_kind = holding_kind(code) if (trade and len(code) == 6 and code.isdigit()) else None
        cash_delta: float | None = None

        if trade:
            rule = None if old_event else (cfg.get("trade_fees") or {}).get(fee_kind or "")
            has_amount = qty_val is not None and qty_val > 0 and price_val is not None and price_val > 0
            amount = round(qty_val * price_val, 2) if has_amount else None
            if fee_input in (None, "") and rule is not None and has_amount:
                computed = _trade_fee(cfg.get("trade_fees", {}), code, side, qty_val, price_val)
                commission = computed.get("commission", 0.0)
                stamp_duty = computed.get("stamp_duty", 0.0)
                fee = computed.get("fee", 0.0)
                automatic_fee = True
            elif manual_fee_val is not None and manual_fee_val >= 0:
                fee = round(manual_fee_val, 2)
            elif rule is None:
                fee = 0.0
            if amount is not None and fee is not None:
                cash_delta = round(-amount - fee if side == "buy" else amount - fee, 2)
        elif side in {"deposit", "withdraw", "dividend", "cash_transfer", "fund_buy", "fund_pending", "fund_redeem"}:
            if amount_val is not None and amount_val > 0:
                amount = round(amount_val, 2)
                cash_delta = round(-amount if side in {"withdraw", "cash_transfer", "fund_buy", "fund_pending"} else amount, 2)

        owner_cash = view["cash_by_strategy"].get(owner)
        owner_cash_after = (
            round(owner_cash + cash_delta, 2)
            if owner_cash is not None and cash_delta is not None and not assign
            else None
        )
        target_cash = view["cash_by_strategy"].get(strategy)
        target_cash_after = (
            round(target_cash + amount, 2)
            if cash_transfer and target_cash is not None and amount is not None
            else None
        )

        lag = portfolio_config.fund_confirm_lag(cfg, code)
        expected_confirmation = (
            confirm_date_for(date.fromisoformat(nav_date), lag, self.adapters.calendar).isoformat()
            if nav_date and len(code) == 6 else None
        )
        # Fund net share estimation & fee summary
        account_fee = cfg.get("fund_subscription_fee") if side in {"fund_pending", "fund_buy"} and not old_event else None
        default_fee = (
            subscription_fees(preview_state).get(code)
            if side == "fund_pending" and not account_fee and len(code) == 6 and code.isdigit()
            else None
        )
        raw_sub_fee = (
            account_fee
            if account_fee is not None
            else draft.get("subscription_fee")
            if "subscription_fee" in draft
            else (old_event or {}).get("subscription_fee")
        )
        valid_fee = None
        if raw_sub_fee is not None:
            try:
                valid_fee = portfolio_config.validate_subscription_fee(raw_sub_fee)
            except ValueError:
                valid_fee = None
        estimated_qty: float | None = None
        if side in {"fund_buy", "fund_confirm"} and amount is not None and nav_val is not None and nav_val > 0 and valid_fee is not None:
            try:
                _subscription_fee(valid_fee, amount)
                net = net_subscription(amount, valid_fee)
                if net > 0:
                    qty_dec = (net / Decimal(str(nav_val))).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
                    estimated_qty = float(qty_dec)
            except ValueError:
                estimated_qty = None
        if valid_fee is None:
            fee_label = "待设置费用"
        elif valid_fee["kind"] == "none":
            fee_label = "免申购费"
        elif valid_fee["kind"] == "rate":
            fee_label = f"费率 {valid_fee['value']}%"
        else:
            fee_label = f"申购费 {valid_fee['value']:.2f} 元"

        # Cash adjust calculation
        recorded_cash = view["custody_cash"].get(selected_acc, 0.0)
        adjust_diff: float | None = None
        if side == "cash_adjust" and query.actual_cash is not None:
            adjust_diff = round(query.actual_cash - recorded_cash, 2)

        # Authoritative validation
        validation_error = ""
        validation_field: str | None = None
        if side == "cash_adjust":
            if query.actual_cash is not None:
                if adjust_diff == 0:
                    validation_error, validation_field = "与账面一致，无需校准。", "actual"
                elif round(recorded_cash + (adjust_diff or 0), 2) < 0:
                    validation_error, validation_field = "差额超过所选交易账户现金。", "actual"
        elif side == "fund_redeem_reschedule":
            expected = draft.get("expected_cash_date")
            if draft.get("_credited") and expected == today.isoformat():
                validation_error, validation_field = "请选择未来的日期，或留空。", "expected_cash_date"
        elif assign and len(code) == 6 and not raw_held and not ambiguous:
            owner_label = portfolio_config.OWNER_NAMES.get(owner, "转出组合")
            validation_error, validation_field = f"{owner_label}暂无此代码的已确认持仓。", "code"
        elif is_fund_hold and assign and selected_fund and not positive(selected_fund.get("nav")):
            validation_error, validation_field = "场外基金缺少单位净值，请先更新估值。", "code"
        elif is_fund_hold and assign and strategy and strategy not in portfolio_config.FUND_OWNERS:
            allowed_names = "和".join(
                portfolio_config.OWNER_NAMES[k] for k in portfolio_config.OWNER_NAMES if k in portfolio_config.FUND_OWNERS
            )
            validation_error, validation_field = f"场外基金只能在{allowed_names}之间划转。", "strategy"
        elif side in {"sell", "assign"} and qty_val is not None and qty_val > raw_held:
            owner_label = portfolio_config.OWNER_NAMES.get(owner, "所选策略")
            validation_error, validation_field = f"份额超过{owner_label}持仓（{raw_held:g} 份）。", "qty"
        elif side in {"fund_redeem", "fund_redeem_pending"} and not draft.get("_receipt_mode") and qty_val is not None and qty_val > available_qty:
            owner_label = portfolio_config.OWNER_NAMES.get(owner, "所选策略")
            validation_error, validation_field = f"申请份额超过{owner_label}可用份额（{available_qty:g} 份）。", "qty"
        elif side == "buy" and qty_val is not None and qty_val > 0 and qty_val % 100 != 0:
            validation_error, validation_field = "买入份额须为100份的整数倍。", "qty"
        elif internal and owner and owner == strategy:
            validation_error, validation_field = "请选择不同的划转来源和目标。", "strategy"
        elif not assign and cash_delta is not None and custody["visible"] and custody["selected"] and round(custody["selected_cash"] + cash_delta, 2) < 0:
            validation_error = f"{asof} 所选交易账户现金不足，还差 {-(custody['selected_cash'] + cash_delta):.2f} 元。"
            validation_field = "price" if trade else "amount"
        elif not assign and cash_delta is not None and owner_cash_after is not None and owner_cash_after < 0:
            owner_label = portfolio_config.OWNER_NAMES.get(owner, "所选策略")
            suffix = "，可先通过“划转现金”补充" if side in {"buy", "fund_buy", "fund_pending"} else ""
            validation_error = f"{asof} {owner_label}现金不足，还差 {-owner_cash_after:.2f} 元{suffix}。"
            validation_field = "price" if trade else "amount"
        elif _preview_submittable(side, draft, custody["visible"]):
            try:
                day = validate_day(draft.get("date", ""), today=today)
                candidate = dict(draft)
                if custody["visible"] and custody["selected"] and not candidate.get("trading_account"):
                    candidate["trading_account"] = custody["selected"]
                make_event(
                    candidate,
                    "preview",
                    day,
                    view,
                    today=today,
                    config=cfg,
                    allow_book_value=bool(old_event),
                    historical=bool(old_event and old_event.get("trading_account", UNKNOWN) == UNKNOWN),
                )
            except ValueError as err:
                validation_error = str(err)
                validation_field = _validation_field_for(side, validation_error)

        # Fat-finger guardrails
        confirmation_reason = ""
        magnitude_hint = ""
        if trade and amount is not None and price_val is not None:
            ref = query.reference_price
            if not old_event and ref is not None and math.isfinite(ref) and ref > 0:
                dev = abs(price_val - ref) / ref
                if dev > 0.05:
                    confirmation_reason = f"成交价偏离参考价 {ref:,.2f} 元 {dev * 100:.1f}%"
            if not confirmation_reason and amount >= 50000:
                confirmation_reason = "成交金额较大"
            if not validation_error and qty_val is not None and qty_val > 0 and (
                qty_val / (raw_held or 1) >= 9 or amount >= 50000
            ):
                magnitude_hint = "这笔金额不小，已按两位小数核对。"

        return {
            "mode": side,
            "valid": not validation_error,
            "validation_error": validation_error,
            "validation_field": validation_field,
            "custody": custody,
            "owner": owner,
            "owner_cash": owner_cash,
            "owner_cash_after": owner_cash_after,
            "target_cash_after": target_cash_after,
            "amount": amount,
            "fee": fee,
            "commission": commission,
            "stamp_duty": stamp_duty,
            "automatic_fee": automatic_fee,
            "fee_kind": fee_kind,
            "cash_delta": cash_delta,
            "holding": {
                "ambiguous": ambiguous,
                "kind": effective_kind,
                "held": raw_held,
                "available": available_qty,
                "share_step": "0.000001" if is_fund_hold else ("100" if side == "buy" else "1"),
                "fund_nav": selected_fund.get("nav") if selected_fund else None,
                "choices": assign_choices,
                "code_label": code_label,
            },
            "fund": {
                "nav_date": nav_date,
                "confirm_lag": lag,
                "estimated_confirm_date": expected_confirmation,
                "estimated_qty": estimated_qty,
                "account_fee": account_fee,
                "default_fee": default_fee,
                "fee_label": fee_label,
            },
            "cash_adjust": {
                "recorded": recorded_cash,
                "difference": adjust_diff,
            },
            "confirmation_reason": confirmation_reason,
            "magnitude_hint": magnitude_hint,
        }


def _optional_float(value: Any) -> float | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _preview_submittable(side: str, draft: dict[str, Any], custody_visible: bool) -> bool:
    if not draft.get("date"):
        return False
    if custody_visible and side != "cash_transfer" and not draft.get("trading_account"):
        return False
    if side in {"buy", "sell"}:
        return bool(draft.get("code") and _optional_float(draft.get("qty")) and _optional_float(draft.get("price")) and draft.get("strategy"))
    if side == "assign":
        return bool(draft.get("code") and _optional_float(draft.get("qty")) and draft.get("strategy") and draft.get("from_strategy"))
    if side in {"deposit", "withdraw", "dividend"}:
        return bool(_optional_float(draft.get("amount")) and draft.get("strategy"))
    if side == "cash_transfer":
        return bool(_optional_float(draft.get("amount")) and draft.get("strategy") and draft.get("from_strategy"))
    return False


def _validation_field_for(side: str, message: str) -> str | None:
    if "日期" in message:
        return "date"
    if "代码" in message:
        return "code"
    if "策略" in message or "来源和目标" in message or "划转" in message:
        return "strategy"
    if "份额" in message or "持仓" in message:
        return "qty"
    if "金额" in message or "现金" in message:
        return "price" if side in {"buy", "sell"} else "amount"
    if "净值" in message:
        return "nav"
    return None
