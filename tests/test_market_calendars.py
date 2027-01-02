"""Tests for algorithmic US and EU market holiday calendars."""

from datetime import date

import pytest

from src.market_calendars import CN, EU, US, infer_market, is_market_open, market_holidays


def test_us_holidays_2026_and_2027():
    assert market_holidays(US, 2026) == frozenset({
        date(2026, 1, 1),   # New Year's Day
        date(2026, 1, 19),  # MLK Day
        date(2026, 2, 16),  # Presidents' Day
        date(2026, 4, 3),   # Good Friday
        date(2026, 5, 25),  # Memorial Day
        date(2026, 6, 19),  # Juneteenth
        date(2026, 7, 3),   # Independence Day (observed)
        date(2026, 9, 7),   # Labor Day
        date(2026, 11, 26), # Thanksgiving
        date(2026, 12, 25), # Christmas
    })
    assert market_holidays(US, 2027) == frozenset({
        date(2027, 1, 1),   # New Year's Day
        date(2027, 1, 18),  # MLK Day
        date(2027, 2, 15),  # Presidents' Day
        date(2027, 3, 26),  # Good Friday
        date(2027, 5, 31),  # Memorial Day
        date(2027, 6, 18),  # Juneteenth (observed)
        date(2027, 7, 5),   # Independence Day (observed)
        date(2027, 9, 6),   # Labor Day
        date(2027, 11, 25), # Thanksgiving
        date(2027, 12, 24), # Christmas (observed)
    })
    # NYSE does not observe Saturday New Year's Day on the preceding Friday.
    assert date(2021, 12, 31) not in market_holidays(US, 2022)
    assert date(2023, 1, 2) in market_holidays(US, 2023)


def test_eu_holidays_2026():
    assert market_holidays(EU, 2026) == frozenset({
        date(2026, 1, 1),   # New Year's Day
        date(2026, 4, 3),   # Good Friday
        date(2026, 4, 6),   # Easter Monday
        date(2026, 5, 1),   # Labour Day
        date(2026, 12, 25), # Christmas Day (Dec 26 is Saturday)
    })


def test_is_market_open():
    assert is_market_open(CN, date(2026, 12, 25)) is True
    assert is_market_open(US, date(2026, 12, 25)) is False
    assert is_market_open(EU, date(2026, 12, 25)) is False
    assert is_market_open(US, date(2026, 12, 24)) is True
    assert is_market_open(US, date(2026, 12, 26)) is False  # Saturday


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("大成标普500等权重指数(QDII)C人民币", US),
        ("天弘纳斯达克100指数发起(QDII)D", US),
        ("摩根欧洲动力策略股票(QDII)A", EU),
        ("易方达沪深300ETF联接C", CN),
        (None, CN),
    ],
)
def test_infer_market(name, expected):
    assert infer_market(name) == expected
