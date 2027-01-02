"""Algorithmic market holiday calendars for QDII DCA scheduling (zero external deps)."""

from __future__ import annotations

from calendar import monthrange
from datetime import date, timedelta
from functools import lru_cache

CN = "cn"
US = "us"
EU = "eu"

MARKETS: dict[str, str] = {
    CN: "A股",
    US: "美股",
    EU: "欧股",
}

_US_KEYWORDS = ("标普", "纳斯达克", "纳指", "道琼斯", "美股", "美国", "S&P", "NASDAQ", "SP500")
_EU_KEYWORDS = ("欧洲", "欧股", "德国", "法国", "英国", "DAX", "CAC", "FTSE")


def infer_market(fund_name: str | None) -> str:
    """Infer underlying equity market from a fund's Chinese display name."""
    if not fund_name:
        return CN
    upper = fund_name.upper()
    if any(keyword in upper for keyword in _US_KEYWORDS):
        return US
    if any(keyword in upper for keyword in _EU_KEYWORDS):
        return EU
    return CN


def _easter_sunday(year: int) -> date:
    """Return Gregorian Easter Sunday using the anonymous Gregorian algorithm."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month, day = divmod(h + ell - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _nth_weekday(year: int, month: int, weekday: int, occurrence: int) -> date:
    """Return the nth weekday (1-indexed) or last weekday (occurrence=-1) of a month."""
    if occurrence > 0:
        first = date(year, month, 1)
        offset = (weekday - first.weekday()) % 7
        return first + timedelta(days=offset + 7 * (occurrence - 1))
    last = date(year, month, monthrange(year, month)[1])
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def _observed_us(day: date, *, shift_saturday: bool = True) -> date | None:
    if day.weekday() == 5:
        return day - timedelta(days=1) if shift_saturday else None
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


@lru_cache(maxsize=32)
def market_holidays(market: str, year: int) -> frozenset[date]:
    """Return full-day weekday market closures for the given market and calendar year."""
    if market == CN:
        return frozenset()
    easter = _easter_sunday(year)
    good_friday = easter - timedelta(days=2)
    if market == US:
        fixed = (
            # NYSE does not observe New Year's Day on the preceding Dec 31 when Jan 1 is Saturday.
            _observed_us(date(year, 1, 1), shift_saturday=False),
            _observed_us(date(year, 6, 19)) if year >= 2022 else None,
            _observed_us(date(year, 7, 4)),
            _observed_us(date(year, 12, 25)),
        )
        floating = (
            _nth_weekday(year, 1, 0, 3),   # MLK Day
            _nth_weekday(year, 2, 0, 3),   # Presidents' Day
            good_friday,
            _nth_weekday(year, 5, 0, -1),  # Memorial Day
            _nth_weekday(year, 9, 0, 1),   # Labor Day
            _nth_weekday(year, 11, 3, 4),  # Thanksgiving Day
        )
        return frozenset(d for d in (*fixed, *floating) if d is not None)
    if market == EU:
        candidates = (
            date(year, 1, 1),
            good_friday,
            easter + timedelta(days=1),    # Easter Monday
            date(year, 5, 1),              # Labour Day
            date(year, 12, 25),            # Christmas Day
            date(year, 12, 26),            # Boxing Day
        )
        return frozenset(d for d in candidates if d.weekday() < 5)
    raise ValueError(f"不支持的市场标识：{market}")


def is_market_open(market: str, day: date) -> bool:
    """Return True when the given market is open on `day` (always True for CN; A-share calendar checks CN)."""
    if market == CN:
        return True
    return day.weekday() < 5 and day not in market_holidays(market, day.year)
