"""External adapter seams and production wiring for PortfolioLedger."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class ConfigSnapshot:
    """Read-only Portfolio Config snapshot paired with its revision digest."""

    config: dict[str, Any]
    revision: str


class Clock(Protocol):
    def now(self) -> datetime: ...
    def today(self) -> date: ...


class TradingCalendar(Protocol):
    def trading_dates(self, start: date, end: date) -> list[date]: ...
    def latest_trading_day_on_or_before(self, day: date, *, fallback: date | None = None) -> date | None: ...
    def trading_days_lag(self, start: date, end: date) -> int | None: ...


class ClosePriceFeed(Protocol):
    def close_prices(self, codes: Sequence[str], asof: str) -> dict[str, float]: ...


class FundNavFeed(Protocol):
    def latest_nav(self, code: str, through: str) -> tuple[str, float] | None: ...


class Catalog(Protocol):
    def security_name(self, code: str) -> str: ...
    def security_names_for(self, codes: Iterable[str]) -> dict[str, str]: ...
    def is_listed_code(self, code: str) -> bool: ...
    def fund_names_for(self, codes: Iterable[str]) -> dict[str, str]: ...


class BenchmarkFeed(Protocol):
    def daily_returns(self, symbols: Sequence[str], sessions: Sequence[str]) -> dict[str, dict[str, float]]: ...


class ConfigReader(Protocol):
    def read(self) -> ConfigSnapshot: ...


class SignalLifecycle(Protocol):
    def on_event(
        self,
        state: dict[str, Any],
        view: dict[str, Any],
        event: dict[str, Any],
        today: date,
        *,
        config: dict[str, Any],
        ledger_revision: str,
    ) -> dict[str, Any] | None: ...

    def invalidate_after_edit(self, signals: dict[str, Any], day: str) -> dict[str, Any]: ...

    def active_suggestion_ids(
        self,
        state: dict[str, Any],
        view: dict[str, Any],
        *,
        config: dict[str, Any],
        today: date,
        ledger_revision: str,
    ) -> set[str]: ...


class ShanghaiClock:
    """Wall-clock adapter anchored to Asia/Shanghai."""

    def now(self) -> datetime:
        from src.trading_calendar import SHANGHAI

        return datetime.now(SHANGHAI)

    def today(self) -> date:
        from src.trading_calendar import shanghai_today

        return shanghai_today()


class FixedClock:
    """Deterministic clock adapter for tests and replays."""

    def __init__(self, current: datetime | date) -> None:
        from src.trading_calendar import SHANGHAI

        if isinstance(current, datetime):
            self._now = current.astimezone(SHANGHAI) if current.tzinfo else current.replace(tzinfo=SHANGHAI)
        else:
            self._now = datetime(current.year, current.month, current.day, 10, 0, tzinfo=SHANGHAI)

    def now(self) -> datetime:
        return self._now

    def today(self) -> date:
        return self._now.date()


class TradingCalendarAdapter:
    """Production trading calendar adapter."""

    def trading_dates(self, start: date, end: date) -> list[date]:
        from src.trading_calendar import get_trading_dates

        return get_trading_dates(start, end)

    def latest_trading_day_on_or_before(self, day: date, *, fallback: date | None = None) -> date | None:
        from src.trading_calendar import latest_trading_day_on_or_before

        return latest_trading_day_on_or_before(day, fallback=fallback)

    def trading_days_lag(self, start: date, end: date) -> int | None:
        from src.trading_calendar import trading_days_lag

        return trading_days_lag(start, end)


class WeekdayCalendar:
    """Offline weekday-only trading calendar adapter for tests."""

    def __init__(self, sessions: Iterable[date] | None = None) -> None:
        self._sessions = sorted(set(sessions)) if sessions is not None else None

    def trading_dates(self, start: date, end: date) -> list[date]:
        if start > end:
            return []
        if self._sessions is not None:
            return [day for day in self._sessions if start <= day <= end]
        return [
            day for i in range((end - start).days + 1)
            if (day := start + timedelta(days=i)).weekday() < 5
        ]

    def latest_trading_day_on_or_before(self, day: date, *, fallback: date | None = None) -> date | None:
        if self._sessions is not None:
            eligible = [d for d in self._sessions if d <= day]
            return eligible[-1] if eligible else fallback
        while day.weekday() >= 5:
            day -= timedelta(days=1)
        return day

    def trading_days_lag(self, start: date, end: date) -> int | None:
        if end < start:
            return None
        days = self.trading_dates(start, end)
        return len(days) - 1 if days else None


class ClosingPriceAdapter:
    """Production closing price feed adapter."""

    def close_prices(self, codes: Sequence[str], asof: str) -> dict[str, float]:
        from data_provider.closing_prices import ClosingPrices

        return ClosingPrices().close_prices(list(codes), asof)


class FundNavAdapter:
    """Production off-exchange fund NAV feed adapter."""

    def latest_nav(self, code: str, through: str) -> tuple[str, float] | None:
        from data_provider.fund_nav import latest_fund_nav

        return latest_fund_nav(code, through)


class CatalogAdapter:
    """Production security and fund name catalog adapter."""

    def security_name(self, code: str) -> str:
        from data_provider.security_names import security_name

        return security_name(code)

    def security_names_for(self, codes: Iterable[str]) -> dict[str, str]:
        from data_provider.security_names import names_for

        return names_for(codes)

    def is_listed_code(self, code: str) -> bool:
        from data_provider.security_names import is_listed_code

        return is_listed_code(code)

    def fund_names_for(self, codes: Iterable[str]) -> dict[str, str]:
        from data_provider import fund_names

        return fund_names.names_for(codes)


class BenchmarkAdapter:
    """Production benchmark return feed adapter."""

    def daily_returns(self, symbols: Sequence[str], sessions: Sequence[str]) -> dict[str, dict[str, float]]:
        from data_provider.benchmark_returns import benchmark_returns

        return benchmark_returns(list(symbols), list(sessions))


class FileConfigReader:
    """Reads Portfolio Config from the companion configuration file without locking the ledger."""

    def __init__(self, config_path: Path | str) -> None:
        self._config_path = Path(config_path)

    def read(self) -> ConfigSnapshot:
        from src import portfolio_config

        config = portfolio_config.load(self._config_path)
        return ConfigSnapshot(config=config, revision=portfolio_config.revision(config))


class StaticConfigReader:
    """In-memory ConfigReader adapter for tests."""

    def __init__(self, config: dict[str, Any], revision: str | None = None) -> None:
        from src import portfolio_config

        validated = portfolio_config.validate(config)
        self._snapshot = ConfigSnapshot(
            config=validated,
            revision=revision or portfolio_config.revision(validated),
        )

    def read(self) -> ConfigSnapshot:
        return self._snapshot


class NoOpSignalLifecycle:
    """No-op SignalLifecycle adapter when strategy coordination is disabled."""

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
        return None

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
        return set()


@dataclass(frozen=True, slots=True)
class LedgerAdapters:
    """All external ports injected at PortfolioLedger's seam."""

    clock: Clock
    calendar: TradingCalendar
    close_prices: ClosePriceFeed
    fund_navs: FundNavFeed
    catalog: Catalog
    benchmark_returns: BenchmarkFeed
    config_reader: ConfigReader
    signal_lifecycle: SignalLifecycle


def _default_signal_lifecycle() -> SignalLifecycle:
    from src import account_advice

    return account_advice.LedgerSignalLifecycle()


def build_production_adapters(
    ledger_path: Path | str,
    *,
    clock: Clock | None = None,
    calendar: TradingCalendar | None = None,
    close_prices: ClosePriceFeed | None = None,
    fund_navs: FundNavFeed | None = None,
    catalog: Catalog | None = None,
    benchmark_returns: BenchmarkFeed | None = None,
    config_reader: ConfigReader | None = None,
    signal_lifecycle: SignalLifecycle | None = None,
) -> LedgerAdapters:
    """Build default production adapters for a ledger path, allowing selective overrides."""
    from src import portfolio_config

    resolved_config = portfolio_config.path_for(ledger_path)
    return LedgerAdapters(
        clock=clock or ShanghaiClock(),
        calendar=calendar or TradingCalendarAdapter(),
        close_prices=close_prices or ClosingPriceAdapter(),
        fund_navs=fund_navs or FundNavAdapter(),
        catalog=catalog or CatalogAdapter(),
        benchmark_returns=benchmark_returns or BenchmarkAdapter(),
        config_reader=config_reader or FileConfigReader(resolved_config),
        signal_lifecycle=signal_lifecycle or _default_signal_lifecycle(),
    )
