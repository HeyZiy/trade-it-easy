"""Strategy signal publishing and LedgerSignalLifecycle adapter."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import date
import logging
from pathlib import Path
from typing import Any, Callable

from src import booking_command, portfolio_config
from src.portfolio_ledger import (
    CommitSignal,
    ConfigSnapshot,
    DEFAULT_PATH,
    LedgerNotInitializedError,
    PortfolioLedger,
    strategy_facts,
    strategy_views,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class StrategyCycleResult:
    """Structured outcome returned by strategy entry scripts."""

    status: str
    message: str
    text: str
    report: Path | None = None


@dataclass(frozen=True, slots=True)
class RotationCycleReport:
    """Structured output of one cross-asset rotation cycle without Markdown re-parsing."""

    text: str
    issue: str | None = None
    has_actionable_orders: bool = False


def render_orders(suggestions, status, *, strategy=None) -> str:
    """Render strategy order suggestions and booking commands for reports and chat."""
    lines = [status]
    for item in suggestions:
        action = "卖出" if item["side"] == "sell" else "买入"
        lines.append(
            f"- {action} {item['name']}({item['code']}) 约 {item['qty']:,} 份"
            f" · 约 {item['amount']:,.2f} 元"
        )
        command = booking_command.format_listed_command(strategy, item["side"], item["code"], item["qty"])
        if command:
            lines.append(command.lstrip("\n"))
    return "\n".join(lines)


def publish_rotation_cycle(
    day: str,
    rows,
    prices,
    diag,
    *,
    path: Path | str = DEFAULT_PATH,
    ledger: PortfolioLedger | None = None,
    dry_run: bool = False,
    error: str | None = None,
    publication_guard: Callable[[], None] | None = None,
) -> RotationCycleReport:
    """Publish a cross-asset rotation signal using optimistic revision checks on PortfolioLedger."""
    from src.etf import rotation_advice
    from src.portfolio_ledger import StaleRevisionError
    from src.trade_fees import rule_or_default

    active_ledger = ledger or PortfolioLedger(path)
    for attempt in range(3):
        try:
            snap = active_ledger.snapshot(day)
        except LedgerNotInitializedError:
            if publication_guard is not None:
                raise ValueError("投资账户尚未初始化，未更新正式建议。") from None
            return RotationCycleReport("投资账户尚未初始化", issue="投资账户尚未初始化")
        signal = rotation_advice.make_signal(day, rows, prices, diag, error, previous=snap.signals.rotation_signal)
        if signal is None:
            if publication_guard is not None:
                raise ValueError("已有更新日期的账户建议，本次未覆盖。")
            return RotationCycleReport("已有更新日期的账户建议，本次未覆盖", issue="已有更新日期的账户建议，本次未覆盖")
        if publication_guard is not None and signal.get("issues"):
            raise ValueError(f"{signal['issues']}，未更新正式建议。")
        strategy = snap.sleeve_facts("rotation")
        suggestions_list, status = rotation_advice.advice(
            signal,
            strategy,
            date.fromisoformat(day),
            account_revision=snap.revision,
            dismissed=list(snap.signals.dismissed),
            fee_rule=rule_or_default(snap.config, "etf"),
        )
        if publication_guard is not None:
            publication_guard()
        if not dry_run and signal != snap.signals.rotation_signal:
            try:
                active_ledger.apply(
                    CommitSignal(
                        expected_revision=snap.revision,
                        expected_signal_revision=snap.signal_revision,
                        rotation_signal=signal,
                    ),
                    config=ConfigSnapshot(snap.config, snap.config_revision),
                )
            except StaleRevisionError:
                if attempt == 2:
                    raise
                continue
        return RotationCycleReport(
            text=render_orders(suggestions_list, status, strategy="rotation"),
            issue=signal.get("issues"),
            has_actionable_orders=any(item.get("side") in {"buy", "sell"} for item in suggestions_list),
        )
    raise RuntimeError("unreachable")


def publish_rotation(
    day: str,
    rows,
    prices,
    diag,
    *,
    path: Path | str = DEFAULT_PATH,
    ledger: PortfolioLedger | None = None,
    dry_run: bool = False,
    error: str | None = None,
    publication_guard: Callable[[], None] | None = None,
) -> str:
    """Publish a cross-asset rotation signal and return rendered advice text."""
    return publish_rotation_cycle(
        day,
        rows,
        prices,
        diag,
        path=path,
        ledger=ledger,
        dry_run=dry_run,
        error=error,
        publication_guard=publication_guard,
    ).text


@dataclass(frozen=True, slots=True)
class QualityCycleReport:
    """Structured output of one Quality Pool daily cycle without Markdown re-parsing."""

    advice_text: str
    screening_text: str | None
    notify_text: str
    full_text: str
    has_actionable_orders: bool
    watchlist_codes: tuple[str, ...] | None = None
    reused: bool = False
    issue: str | None = None
    changed: bool | None = None


def preview_quality(
    day: date, *, path: Path | str = DEFAULT_PATH, full_pool: bool = False, feed: Any = None,
) -> tuple[str, bool]:
    """Run screening with completed data; never use live execution or publish state."""
    from src.quality_pool import signal

    try:
        snap = PortfolioLedger(path).snapshot()
    except LedgerNotInitializedError:
        return "投资账户尚未初始化。", False
    strategy = snap.sleeve_facts("quality")
    held = {p["code"] for p in strategy["positions"]}
    if not held and not full_pool:
        return "当前没有质量动量持仓；可改用全池排名查看候选。", True
    state = signal.empty_state()
    state["exit_queue"] = dict((snap.signals.quality_state or {}).get("exit_queue") or {})
    text = signal.run_signal(
        day, dry_run=True, state=state, held_codes=held, state_writer=None,
        holdings_only=not full_pool, observe_full_pool=full_pool, feed=feed or signal.PreviewQualityFeed(),
    )
    return text, not state.get("signal_retry") and (not full_pool or state.get("preview_ranked", False))


def publish_quality_cycle(
    day: str,
    *,
    path: Path | str = DEFAULT_PATH,
    ledger: PortfolioLedger | None = None,
    dry_run: bool = False,
    feed: Any = None,
    recalculate: bool = False,
    publication_guard: Callable[[], None] | None = None,
) -> QualityCycleReport:
    """Publish quality-momentum advice and return structured sections."""
    from src.quality_pool import account_advice, config, signal
    from src.trade_fees import rule_or_default

    def _msg(text: str) -> QualityCycleReport:
        return QualityCycleReport(
            advice_text=text,
            screening_text=None,
            notify_text=text,
            full_text=text,
            has_actionable_orders=False,
            issue=text,
        )

    active_ledger = ledger or PortfolioLedger(path)
    try:
        snap = active_ledger.snapshot(day)
    except LedgerNotInitializedError:
        return _msg("投资账户尚未初始化")
    expected = snap.revision
    signal_expected = snap.signal_revision
    config_snap = ConfigSnapshot(snap.config, snap.config_revision)
    fee_rule = rule_or_default(snap.config, "stock")
    previous = snap.signals.quality_signal
    if previous and previous["date"] > day:
        return _msg("已有更新日期的质量池建议，本次未覆盖")
    strategy = snap.sleeve_facts("quality")
    if not strategy["budget"]:
        return _msg("请先设置质量动量目标比例")
    state = signal.restore_state(deepcopy(snap.signals.quality_state or signal.empty_state()))
    if recalculate:
        for key in ("pending_plan", "screening_report", "watchlist_snapshot"):
            state.pop(key, None)
    cached_screening = (
        state["screening_report"]["text"]
        if isinstance(state.get("screening_report"), dict) and state["screening_report"].get("date") == day
        else None
    )
    snapshot = state.get("watchlist_snapshot")
    cached_watchlist = (
        tuple(snapshot["codes"])
        if isinstance(snapshot, dict) and snapshot.get("date") == day and isinstance(snapshot.get("codes"), list)
        else None
    )
    if not recalculate and state.get("ruleset") == config.RULESET_VERSION and account_advice.is_current(previous, day):
        rows, status = account_advice.advice(
            previous,
            strategy,
            date.fromisoformat(day),
            dismissed=list(snap.signals.dismissed),
            fee_rule=fee_rule,
        )
        advice_section = f"## 投资账户建议\n\n{render_orders(rows, status, strategy='quality')}"
        full_text = (
            f"{advice_section}\n\n## 持有资格与候选\n\n{cached_screening}"
            if cached_screening
            else advice_section
        )
        return QualityCycleReport(
            advice_text=advice_section,
            screening_text=cached_screening,
            notify_text=advice_section,
            full_text=full_text,
            has_actionable_orders=any(row.get("side") in {"buy", "sell"} for row in rows),
            watchlist_codes=cached_watchlist,
            reused=True,
        )

    def commit(value: dict[str, Any], published: dict[str, Any] | None = None) -> None:
        nonlocal signal_expected
        if dry_run:
            return
        signal_expected = active_ledger.apply(
            CommitSignal(
                expected_revision=expected,
                expected_signal_revision=signal_expected,
                quality_state=deepcopy(value),
                quality_signal=published or {"date": day, "issues": "质量动量名单更新中，暂停建议"},
            ),
            config=config_snap,
        )

    signal_report = None
    watchlist_codes: tuple[str, ...] | None = None
    try:
        signal_report = signal.run_signal(
            date.fromisoformat(day),
            dry_run=dry_run or publication_guard is not None,
            state=state,
            held_codes={p["code"] for p in strategy["positions"]},
            state_writer=commit,
            feed=feed,
            total_budget=strategy["budget"],
            position_values={p["code"]: p.get("market_value") for p in strategy["positions"]},
        )
        if state.get("signal_retry"):
            raise ValueError("质量动量数据不完整，本轮暂停，等待重试")
        if signal_report and not signal_report.startswith("- 今日名单已生成"):
            state["screening_report"] = {"date": day, "text": signal_report}
            state.pop("watchlist_snapshot", None)
        plan = signal.SignalPlan.from_stored(state.get("pending_plan"), day)
        execution_snapshot = signal.build_snapshot(
            day,
            plan.entries if plan else [],
            account_facts=strategy,
            feed=feed,
            fee_rule=fee_rule,
        )
        if publication_guard is not None:
            required_prices = execution_snapshot.counts.keys() | set(plan.entries if plan else ())
            if execution_snapshot.unavailable or required_prices - execution_snapshot.prices.keys():
                return _msg("实时行情或交易状态不完整，未更新正式建议。")
            publication_guard()
        published = account_advice.make_signal(day, state, execution_snapshot, plan=plan)
        if plan and plan.entry_complete and not published.get("issues"):
            watchlist_codes = tuple(plan.selected)
            state["watchlist_snapshot"] = {"date": day, "codes": list(plan.selected)}
    except Exception as exc:
        logger.exception("质量动量账户版建议更新失败")
        if publication_guard is not None:
            return _msg(f"本轮暂停，未更新正式建议：{exc}")
        published = {"date": day, "issues": str(exc)}
        watchlist_codes = None
    commit(state, published)
    rows, status = account_advice.advice(
        published,
        strategy,
        date.fromisoformat(day),
        dismissed=list(snap.signals.dismissed),
        fee_rule=fee_rule,
    )
    advice_report = render_orders(rows, status, strategy='quality')
    screening_text = (
        signal_report
        if signal_report and not signal_report.startswith("- 今日名单已生成")
        else cached_screening
    )
    advice_section = f"## 投资账户建议\n\n{advice_report}"
    if signal_report:
        full_text = f"{advice_section}\n\n## 持有资格与候选\n\n{signal_report}"
    elif cached_screening:
        full_text = f"{advice_section}\n\n## 持有资格与候选\n\n{cached_screening}"
    else:
        full_text = advice_report
    return QualityCycleReport(
        advice_text=advice_section,
        screening_text=screening_text,
        notify_text=advice_section if signal_report or cached_screening else advice_report,
        full_text=full_text,
        has_actionable_orders=any(row.get("side") in {"buy", "sell"} for row in rows),
        watchlist_codes=watchlist_codes,
        issue=published.get("issues"),
        changed=(any(published.get(k) != previous.get(k) for k in ("orders", "blocked"))
                 if previous and previous.get("date") == day and not previous.get("issues")
                 and not published.get("issues") else None),
    )


def publish_quality(
    day: str,
    *,
    path: Path | str = DEFAULT_PATH,
    ledger: PortfolioLedger | None = None,
    dry_run: bool = False,
    feed: Any = None,
) -> str:
    """Publish quality-momentum advice while releasing the ledger lock during market data fetching."""
    return publish_quality_cycle(
        day,
        path=path,
        ledger=ledger,
        dry_run=dry_run,
        feed=feed,
    ).full_text


class LedgerSignalLifecycle:
    """Adapter bridging PortfolioLedger events and edits with strategy advice state."""

    def on_event(
        self,
        state: dict[str, Any],
        view: dict[str, Any],
        event: dict[str, Any],
        today: date,
        *,
        config: dict[str, Any],
        ledger_revision: str,
    ) -> dict[str, Any] | None:
        side = event["side"]
        patch: dict[str, Any] = {}
        if event.get("strategy") == "rotation":
            from src.etf.rotation_advice import on_event as rotation_on_event
            from src.trade_fees import rule_or_default

            signal = rotation_on_event(
                state.get("rotation_signal"),
                event,
                strategy_facts(state, view, "rotation", config=config),
                today,
                account_revision=ledger_revision,
                dismissed=state["dismissed"],
                fee_rule=rule_or_default(config, "etf"),
            )
            if signal is not None:
                patch["rotation_signal"] = signal
        if event.get("strategy") == "quality" or event.get("from_strategy") == "quality":
            from src.quality_pool.account_advice import on_event as quality_on_event

            if state.get("quality_signal"):
                patch["quality_signal"] = quality_on_event(state["quality_signal"], event)
            quality_state = state.get("quality_state")
            if quality_state and quality_state.get("pending_plan") and side in {"buy", "sell", "assign"}:
                patch["quality_state"] = {**quality_state, "pending_plan": None, "signal_retry": True}
        return patch or None

    def invalidate_after_edit(self, signals: dict[str, Any], day: str) -> dict[str, Any]:
        patch: dict[str, Any] = {"dismissed": []}
        for key in ("rotation_signal", "quality_signal"):
            if key in signals:
                patch[key] = {"date": day, "issues": "历史流水已更正，等待重新生成建议"}
        if signals.get("quality_state"):
            patch["quality_state"] = {**signals["quality_state"], "pending_plan": None, "signal_retry": True}
        return patch

    def active_suggestion_ids(
        self,
        state: dict[str, Any],
        view: dict[str, Any],
        *,
        config: dict[str, Any],
        today: date,
        ledger_revision: str,
    ) -> set[str]:
        views = strategy_views(state, view, config=config, ledger_rev=ledger_revision, today=today)
        return {row["id"] for strategy in views for row in strategy["suggestions"]}
