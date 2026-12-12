"""Composite daily-weight benchmark calculation for PortfolioLedger."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, timedelta
import math
from typing import Any

from src.portfolio_ledger._ports import BenchmarkFeed, TradingCalendar
from src.portfolio_ledger._replay import positive
from src.portfolio_ledger._store import ledger_revision
from src.portfolio_ledger._valuation import valid_records
from src.trading_calendar import TRADING_DAY_LOOKBACK_DAYS

CSI_300 = "H00300"
CSI_BOND = "H11001"
DEFINITIONS: dict[str, tuple[str, dict[str, float]]] = {
    "etf": ("沪深300全收益60% + 中证全债40%", {CSI_300: 0.60, CSI_BOND: 0.40}),
    "core": (
        "沪深300全收益30% + 标普500 ETF净值35% + 黄金ETF净值5% + 货币30%",
        {CSI_300: 0.30, "513500": 0.35, "159934": 0.05, "001821": 0.30},
    ),
    "rotation": ("沪深300全收益", {CSI_300: 1.0}),
    "quality": ("中证800全收益", {"H00906": 1.0}),
}
METHOD = "cn-close-daily-weights-v1"


def benchmark_name(key: str) -> str:
    return DEFINITIONS[key][0]


def benchmark_navs(state: dict[str, Any], key: str, anchor: str) -> dict[str, float]:
    saved = state.get("benchmark_series", {}).get(key, {})
    if (
        saved.get("anchor") == anchor
        and saved.get("method") == METHOD
        and saved.get("weights") == DEFINITIONS[key][1]
    ):
        return saved["navs"]
    return {}


@dataclass
class PendingBenchmark:
    key: str
    anchor: str
    known: dict[str, float]
    missing: tuple[str, ...]
    start: str


def pending_benchmarks(state: dict[str, Any], through: str) -> list[PendingBenchmark]:
    """Identify per-Sleeve benchmark intervals needing calculation up to through."""
    _, valid = valid_records(state, through)
    dates: dict[str, list[str]] = {key: [] for key in DEFINITIONS}
    for row in valid:
        day = row["date"]
        dates["etf"].append(day)
        if row.get("strategy_revision") == ledger_revision(state, asof=day, include_transfers=True):
            for key, nav in row.get("strategy_navs", {}).items():
                if key in dates and positive(nav):
                    dates[key].append(day)

    plans: list[PendingBenchmark] = []
    for key, days in dates.items():
        if not days:
            continue
        anchor = days[0]
        known = benchmark_navs(state, key, anchor)
        missing = tuple(day for day in days if day not in known)
        if missing:
            start = max((day for day in known if day < missing[0]), default=anchor)
            plans.append(PendingBenchmark(key, anchor, known, missing, start))
    return plans


def collect_benchmarks(
    plans: list[PendingBenchmark],
    calendar: TradingCalendar,
    feed: BenchmarkFeed,
) -> dict[str, dict[str, Any]]:
    """Fetch benchmark returns via BenchmarkFeed outside lock and compound missing NAVs."""
    if not plans:
        return {}
    first = min(date.fromisoformat(plan.start) for plan in plans)
    through = max(date.fromisoformat(plan.missing[-1]) for plan in plans)
    sessions = [
        day.isoformat()
        for day in calendar.trading_dates(first - timedelta(days=TRADING_DAY_LOOKBACK_DAYS), through)
    ]
    start_index = bisect_right(sessions, first.isoformat()) - 1
    sessions = sessions[start_index:] if start_index >= 0 else []
    symbols = {symbol for plan in plans if plan.missing[-1] > plan.start for symbol in DEFINITIONS[plan.key][1]}
    returns = feed.daily_returns(sorted(symbols), sessions) if symbols and len(sessions) > 1 else {}

    results: dict[str, dict[str, Any]] = {}
    for plan in plans:
        weights = DEFINITIONS[plan.key][1]
        navs: dict[str, float] = {**plan.known, plan.anchor: 1.0}
        level: float | None = navs[plan.start]
        missing = set(plan.missing)
        for day in sessions[bisect_right(sessions, plan.start):]:
            if day > plan.missing[-1]:
                break
            if day in navs:
                level = navs[day]
                continue
            daily = [returns.get(symbol, {}).get(day) for symbol in weights]
            if level is None or not all(value is not None and math.isfinite(value) and value > -1 for value in daily):
                level = None
                continue
            level *= 1 + math.fsum(weight * value for weight, value in zip(weights.values(), daily))
            if day in missing:
                navs[day] = level
        results[plan.key] = {"method": METHOD, "weights": weights, "anchor": plan.anchor, "navs": navs}
    return results
