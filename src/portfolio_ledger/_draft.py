"""Shared ledger event draft: one resolution and one validation pass for preview and submit."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
import math
from typing import Any

from src import portfolio_config
from src.portfolio_ledger._custody import (
    UNKNOWN,
    custody_selection_context,
    reserved_redemption_shares,
)
from src.portfolio_ledger._replay import (
    FUND_TRADES,
    SUBSCRIPTION_EVENTS,
    _ALL_SIDES,
    _trade_fee,
    current_owners,
    holding_kind,
    make_event,
    positive,
    validate_day,
)


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    """One blocking problem on a draft, tagged with the form field it belongs to."""

    field: str | None
    message: str


@dataclass(frozen=True, slots=True)
class ValidationResult:
    """Outcome of one draft validation; ``event`` is set only when nothing blocks submission."""

    issue: ValidationIssue | None = None
    event: dict[str, Any] | None = None

    @property
    def valid(self) -> bool:
        return self.issue is None

    @property
    def error(self) -> str:
        return self.issue.message if self.issue else ""

    @property
    def field(self) -> str | None:
        return self.issue.field if self.issue else None


def _optional_float(value: Any) -> float | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _awaiting_input(side: str, payload: Mapping[str, Any], custody_visible: bool) -> bool:
    """Whether the form is still missing values the user has to fill in before a submit can be judged."""
    if not payload.get("date"):
        return True
    if custody_visible and side != "cash_transfer" and not payload.get("trading_account"):
        return True
    if side in {"buy", "sell"}:
        return not (
            payload.get("code")
            and _optional_float(payload.get("qty"))
            and _optional_float(payload.get("price"))
            and payload.get("strategy")
        )
    if side == "assign":
        return not (
            payload.get("code")
            and _optional_float(payload.get("qty"))
            and payload.get("strategy")
            and payload.get("from_strategy")
        )
    if side in {"deposit", "withdraw", "dividend"}:
        return not (_optional_float(payload.get("amount")) and payload.get("strategy"))
    if side == "cash_transfer":
        return not (
            _optional_float(payload.get("amount")) and payload.get("strategy") and payload.get("from_strategy")
        )
    return False


def _field_for(side: str, message: str) -> str | None:
    """Map an error raised by event construction to the form field the dashboard should highlight."""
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


class EventDraft:
    """A single ledger event draft resolved against pre-event state.

    Both the preview endpoint and the submit path build this object and ask it to
    validate, so a draft that preview calls valid is exactly the draft submit records.
    Resolution exposes the display facts (fees, cash delta, custody selection) that the
    preview returns; validation returns one :class:`ValidationResult` instead of a
    separate set of preview checks plus an event-construction fallback.
    """

    def __init__(
        self,
        payload: Mapping[str, Any],
        *,
        view: dict[str, Any],
        today: date,
        asof: str,
        config: Mapping[str, Any] | None = None,
        historical: bool = False,
        allow_book_value: bool = False,
        dca: dict[str, Any] | None = None,
        request_id: str = "draft",
        history: Sequence[Mapping[str, Any]] | None = None,
        editing: bool = False,
        origin_account: str | None = None,
        edit_window: tuple[str, str, str] | None = None,
        actual_cash: float | None = None,
        exclude_event_id: str | None = None,
    ) -> None:
        self.payload = dict(current_owners(dict(payload)))
        self.view = view
        self.today = today
        self.asof = asof
        self.config = config
        self.historical = historical
        self.allow_book_value = allow_book_value
        self.dca = dca
        self.request_id = request_id
        self.history = history
        self.editing = editing
        self.origin_account = origin_account
        self.edit_window = edit_window
        self.actual_cash = actual_cash
        self.exclude_event_id = exclude_event_id
        self.backdated = bool(
            history
            and isinstance(self.payload.get("date"), str)
            and self.payload["date"] < history[-1]["date"]
        )
        self._resolve()

    # ------------------------------------------------------------------ resolution

    def _resolve(self) -> None:
        payload, view = self.payload, self.view
        self.side = str(payload.get("side") or "")
        self.from_strategy = str(payload.get("from_strategy") or "")
        self.req_kind = payload.get("kind")
        self.code = str(payload.get("code") or "").strip()
        self.trade = self.side in {"buy", "sell"}
        self.assign = self.side == "assign"
        self.cash_transfer = self.side == "cash_transfer"
        self.internal = self.assign or self.cash_transfer
        self.fund_side = self.side in FUND_TRADES
        self.strategy = str(payload.get("strategy") or "") or self._fund_strategy_default()
        self.owner = self.from_strategy if self.internal else self.strategy

        self.listed_position = (
            next(
                (r for r in view["strategy_positions"] if r["strategy"] == self.owner and r["code"] == self.code),
                None,
            )
            if self.code and self.owner
            else None
        )
        self.fund_position = (
            view["strategy_fund_positions"].get(self.owner, {}).get(self.code)
            if self.code and self.owner and (self.assign or self.fund_side or self.req_kind == "fund")
            else None
        )
        self.ambiguous = bool(self.assign and self.listed_position and self.fund_position)
        self.is_fund_hold = bool(
            self.fund_side
            or (self.side == "custody_transfer" and self.req_kind == "fund")
            or (self.assign and self.fund_position and (not self.listed_position or self.req_kind == "fund"))
        )
        self.kind = (
            "cash"
            if (self.side == "custody_transfer" and self.req_kind == "cash")
            else ("fund" if self.is_fund_hold else "listed")
        )
        self.fund_holding = self.fund_position if self.is_fund_hold else None
        self.custody = custody_selection_context(
            view,
            (self.config or {}).get("trading_accounts"),
            side=self.side,
            kind=self.kind,
            code=self.code,
            strategy=self.owner,
            current_account=payload.get("trading_account"),
            edit_account=payload.get("_origin_trading_account") or self.origin_account,
            locked=bool(payload.get("_locked_custody")),
        )
        self.account = self.custody["selected"] or UNKNOWN
        self.held = self._held_shares()
        excluded = payload.get("pending_id") or self.exclude_event_id
        self.reserved = (
            float(
                reserved_redemption_shares(
                    view,
                    self.owner,
                    self.code,
                    self.account,
                    exclude_pending_id=excluded,
                )
            )
            if self.kind == "fund" and not payload.get("_receipt_mode")
            else 0.0
        )
        self.available = max(0.0, round(self.held - self.reserved, 6)) if self.kind == "fund" else self.held
        self.recorded_cash = view["custody_cash"].get(self.account, 0.0)
        self.incomplete = _awaiting_input(self.side, payload, self.custody["visible"])
        self._resolve_amounts()
        owner_cash = view["cash_by_strategy"].get(self.owner)
        self.owner_cash = owner_cash
        self.owner_cash_after = (
            round(owner_cash + self.cash_delta, 2)
            if owner_cash is not None and self.cash_delta is not None and not self.assign
            else None
        )
        target_cash = view["cash_by_strategy"].get(self.strategy)
        self.target_cash_after = (
            round(target_cash + self.amount, 2)
            if self.cash_transfer and target_cash is not None and self.amount is not None
            else None
        )

    def _fund_strategy_default(self) -> str:
        """Ownership of a fund side falls back to the order it continues, then to the long-term sleeve."""
        if not self.fund_side:
            return ""
        reference = self.payload.get("pending_id") or self.payload.get("voided_pending_id")
        order = None
        if isinstance(reference, str):
            order = (
                self.view["fund_redeem_pending"].get(reference)
                or self.view["fund_redeem_receivables"].get(reference)
                or self.view["fund_pending"].get(reference)
            )
        return (order or {}).get("strategy") or "core"

    def _held_shares(self) -> float:
        if self.custody["visible"]:
            return float(self.custody["selected_qty"])
        if self.fund_holding:
            return float(self.fund_holding["qty"])
        if self.ambiguous and not self.req_kind:
            return 0.0
        if self.listed_position:
            return float(self.listed_position["count"])
        return 0.0

    def _resolve_amounts(self) -> None:
        payload = self.payload
        side = self.side
        self.qty = _optional_float(payload.get("qty"))
        self.price = _optional_float(payload.get("price"))
        self.amount_input = _optional_float(payload.get("amount"))
        self.nav = _optional_float(payload.get("nav"))
        fee_input = payload.get("fee")
        self.manual_fee = _optional_float(fee_input) if fee_input not in (None, "") else None
        self.amount: float | None = None
        self.fee: float | None = None
        self.commission: float | None = None
        self.stamp_duty: float | None = None
        self.automatic_fee = False
        self.fee_kind = holding_kind(self.code) if (self.trade and len(self.code) == 6 and self.code.isdigit()) else None
        self.cash_delta: float | None = None
        rules = (self.config or {}).get("trade_fees", {})
        external = side in {"buy", "fund_buy", "fund_pending"} and payload.get("funding") == "external"
        if self.trade:
            rule = None if self.editing else rules.get(self.fee_kind or "")
            has_amount = self.qty is not None and self.qty > 0 and self.price is not None and self.price > 0
            self.amount = round(self.qty * self.price, 2) if has_amount else None
            if fee_input in (None, "") and rule is not None and has_amount:
                computed = _trade_fee(rules, self.code, side, self.qty, self.price)
                self.commission = computed.get("commission", 0.0)
                self.stamp_duty = computed.get("stamp_duty", 0.0)
                self.fee = computed.get("fee", 0.0)
                self.automatic_fee = True
            elif self.manual_fee is not None and self.manual_fee >= 0:
                self.fee = round(self.manual_fee, 2)
            elif rule is None:
                self.fee = 0.0
            if self.amount is not None and self.fee is not None:
                self.cash_delta = (
                    0.0
                    if external
                    else round(-self.amount - self.fee if side == "buy" else self.amount - self.fee, 2)
                )
        elif side in {
            "deposit",
            "withdraw",
            "dividend",
            "cash_transfer",
            "fund_buy",
            "fund_pending",
            "fund_redeem",
        }:
            if self.amount_input is not None and self.amount_input > 0:
                self.amount = round(self.amount_input, 2)
                self.cash_delta = (
                    0.0
                    if external
                    else round(
                        -self.amount
                        if side in {"withdraw", "cash_transfer", "fund_buy", "fund_pending"}
                        else self.amount,
                        2,
                    )
                )

    # ------------------------------------------------------------------ validation

    def validate(self, *, allow_incomplete: bool = False) -> ValidationResult:
        """Return the single validation result shared by preview and submit.

        ``allow_incomplete`` keeps previews quiet while the user is still typing; the
        submit path always validates the full draft.
        """
        issue = self._issue()
        if issue is not None:
            return ValidationResult(issue=issue)
        if allow_incomplete and self.incomplete:
            return ValidationResult()
        issue = self._edit_window_issue()
        if issue is not None:
            return ValidationResult(issue=issue)
        try:
            day = validate_day(self.payload.get("date", ""), today=self.today)
        except ValueError as err:
            return ValidationResult(issue=ValidationIssue("date", str(err)))
        try:
            event = make_event(
                dict(self.payload),
                self.request_id,
                day,
                self.view,
                today=self.today,
                config=self.config,
                historical=self.historical,
                allow_book_value=self.allow_book_value,
                dca=self.dca,
            )
        except ValueError as err:
            message = str(err)
            return ValidationResult(issue=ValidationIssue(_field_for(self.side, message), message))
        self._sync_from_event(event)
        return ValidationResult(event=event)

    def _issue(self) -> ValidationIssue | None:
        """Draft-level rules, evaluated before event construction so both paths word them the same."""
        payload, side = self.payload, self.side
        if side and side not in _ALL_SIDES:
            return ValidationIssue(None, "不支持的记账类型")
        issue = self._history_issue()
        if issue is not None:
            return issue
        if self.internal and self.owner and self.owner == self.strategy:
            return ValidationIssue("strategy", "请选择不同的划转来源和目标。")
        if side == "cash_adjust" and self.actual_cash is not None:
            difference = round(self.actual_cash - self.recorded_cash, 2)
            if difference == 0:
                return ValidationIssue("actual", "与账面一致，无需校准。")
            if round(self.recorded_cash + difference, 2) < 0:
                return ValidationIssue("actual", "差额超过所选交易账户现金。")
        if side == "fund_redeem_reschedule":
            expected = payload.get("expected_cash_date")
            if payload.get("_credited") and expected == self.today.isoformat():
                return ValidationIssue("expected_cash_date", "请选择未来的日期，或留空。")
        if self.assign and len(self.code) == 6 and not self.held and not self.ambiguous:
            owner_label = portfolio_config.OWNER_NAMES.get(self.owner, "转出组合")
            return ValidationIssue("code", f"{owner_label}暂无此代码的已确认持仓。")
        if self.is_fund_hold and self.assign and self.fund_holding and not positive(self.fund_holding.get("nav")):
            return ValidationIssue("code", "场外基金缺少单位净值，请先更新估值。")
        if self.is_fund_hold and self.assign and self.strategy and self.strategy not in portfolio_config.FUND_OWNERS:
            allowed_names = "和".join(
                portfolio_config.OWNER_NAMES[key]
                for key in portfolio_config.OWNER_NAMES
                if key in portfolio_config.FUND_OWNERS
            )
            return ValidationIssue("strategy", f"场外基金只能在{allowed_names}之间划转。")
        shares_resolved = (
            (not self.custody["visible"] or bool(self.custody["selected"]))
            and not (self.ambiguous and not self.req_kind)
        )
        if side in {"sell", "assign"} and shares_resolved and self.qty is not None and self.qty > self.held:
            owner_label = portfolio_config.OWNER_NAMES.get(self.owner, "所选策略")
            return ValidationIssue("qty", f"份额超过{owner_label}持仓（{self.held:g} 份）。")
        if (
            side in {"fund_redeem", "fund_redeem_pending"}
            and not payload.get("_receipt_mode")
            and not payload.get("pending_id")
            and shares_resolved
            and self.qty is not None
            and self.qty > self.available
        ):
            owner_label = portfolio_config.OWNER_NAMES.get(self.owner, "所选策略")
            return ValidationIssue("qty", f"申请份额超过{owner_label}可用份额（{self.available:g} 份）。")
        if side == "buy" and self.qty is not None and self.qty > 0 and self.qty % 100 != 0:
            return ValidationIssue("qty", "买入份额须为100份的整数倍。")
        custody = self.custody
        if "funding" in payload and payload.get("funding") not in (None, "", "cash", "external"):
            return ValidationIssue("funding", "资金来源无效")
        if (
            not self.assign
            and self.cash_delta is not None
            and custody["visible"]
            and custody["selected"]
            and round(custody["selected_cash"] + self.cash_delta, 2) < 0
        ):
            shortfall = -(custody["selected_cash"] + self.cash_delta)
            return ValidationIssue(
                "price" if self.trade else "amount",
                f"{self.asof} 所选交易账户现金不足，还差 {shortfall:.2f} 元。",
            )
        if (
            not self.assign
            and self.cash_delta is not None
            and self.owner_cash_after is not None
            and self.owner_cash_after < 0
        ):
            owner_label = portfolio_config.OWNER_NAMES.get(self.owner, "所选策略")
            suffix = "，可先通过“划转现金”补充" if side in {"buy", "fund_buy", "fund_pending"} else ""
            return ValidationIssue(
                "price" if self.trade else "amount",
                f"{self.asof} {owner_label}现金不足，还差 {-self.owner_cash_after:.2f} 元{suffix}。",
            )
        return None

    def _history_issue(self) -> ValidationIssue | None:
        """Placement rules that depend on the events already recorded before this draft."""
        if self.history is None:
            return None
        day = self.payload.get("date")
        if not isinstance(day, str):
            return ValidationIssue("date", "请选择有效日期")
        if not self.history:
            return (
                None
                if self.side == "deposit"
                or (self.side in {"buy", "fund_buy", "fund_pending"} and self.payload.get("funding") == "external")
                else ValidationIssue(None, "请先登记入金")
            )
        if day < self.history[-1]["date"]:
            if self.side not in {"fund_pending", "fund_buy"}:
                return ValidationIssue("date", "发生日期不能早于上笔流水")
            if day < self.history[0]["date"] and self.payload.get("funding") != "external":
                return ValidationIssue("date", "申购日期不能早于首笔入金")
        return None

    def _edit_window_issue(self) -> ValidationIssue | None:
        """Correction dates must stay between the neighbouring events, as replay enforces on submit."""
        if self.edit_window is None:
            return None
        min_day, max_day, original_side = self.edit_window
        if original_side in SUBSCRIPTION_EVENTS:
            return None
        day = self.payload.get("date")
        if isinstance(day, str) and day and not min_day <= day <= max_day:
            return ValidationIssue("date", "更正日期须在相邻流水日期之间")
        return None

    def _sync_from_event(self, event: dict[str, Any]) -> None:
        """Adopt the recorded numbers so a valid preview cannot quote a different fee than submit stores."""
        if not self.trade:
            return
        self.amount = round(event["price"] * event["qty"], 2)
        self.fee = float(event["fee"])
        if "commission" in event or "stamp_duty" in event:
            self.commission = event.get("commission", 0.0)
            self.stamp_duty = event.get("stamp_duty", 0.0)
            self.automatic_fee = True
        self.cash_delta = (
            0.0
            if self.side == "buy" and event.get("funding") == "external"
            else round(-self.amount - self.fee if self.side == "buy" else self.amount - self.fee, 2)
        )
        if self.owner_cash is not None:
            self.owner_cash_after = round(self.owner_cash + self.cash_delta, 2)
