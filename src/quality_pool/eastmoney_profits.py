"""质量动量按需读取东财 F10 单季扣非金额和同比；总时限内取不到时由调用方走 AD。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import logging
import math
import re
import time
from typing import Iterable

import requests

logger = logging.getLogger(__name__)

QUARTER_ENDS = ((3, 31), (6, 30), (9, 30), (12, 31))
F10_URL = 'https://datacenter.eastmoney.com/securities/api/data/v1/get'
AMOUNT_REPORT, AMOUNT_FIELD = 'RPT_F10_QTR_MAINFINADATA', 'DEDU_PARENT_PROFIT'
YOY_REPORT, YOY_FIELD = 'RPT_F10_FINANCE_MAINFINADATA', 'DJD_DEDUCTDPNP_YOY'
PAGE_SIZE = 500
BATCH_SIZE = 200
MAX_PAGES = 40
CONNECT_TIMEOUT = 2.5
READ_TIMEOUT = 6.0
TOTAL_TIMEOUT = 15.0
_SECURITY_CODE = re.compile(r'(?:60|00)\d{4}')
_SECUCODE = re.compile(r'(?:60\d{4}\.SH|00\d{4}\.SZ)')


@dataclass(frozen=True)
class Quarter:
    period: date
    published: date
    updated: date | None
    metrics: tuple[float, float] | None


class _EastmoneyError(RuntimeError):
    """东财响应不完整或查询超时；剩余代码由 AD 兜底。"""


def _date(value) -> date | None:
    if not isinstance(value, str) or not re.match(r'^\d{4}-\d{2}-\d{2}(?:$|[ T])', value):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _number(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _periods(asof: date) -> tuple[date, ...]:
    completed = [date(year, month, day)
                 for year in (asof.year - 1, asof.year)
                 for month, day in QUARTER_ENDS
                 if date(year, month, day) <= asof]
    return tuple(completed[-2:])  # 披露季里各公司最新可见报告期可能不同。


def _secucode(code) -> str | None:
    if not isinstance(code, str) or not _SECURITY_CODE.fullmatch(code):
        return None
    return code + ('.SH' if code.startswith('60') else '.SZ')


def _key(row: dict, periods: tuple[date, ...]) -> tuple[str, date] | None:
    match = _SECUCODE.fullmatch(str(row.get('SECUCODE', '')))
    period = _date(row.get('REPORT_DATE'))
    if match is None or period not in periods:
        return None
    return str(row['SECUCODE'])[:6], period


def _remaining(deadline: float) -> float:
    return deadline - time.monotonic()


def _query(session: requests.Session, report: str, fields: str,
           secucodes: list[str], periods: tuple[date, ...], deadline: float) -> list[dict]:
    params = dict(
        reportName=report, columns='SECUCODE,REPORT_DATE,' + fields,
        filter=('(SECUCODE in (' + ','.join(f'"{code}"' for code in secucodes) + '))'
                '(REPORT_DATE in (' + ','.join(f"'{period.isoformat()}'" for period in periods) + '))'),
        pageSize=PAGE_SIZE, sortColumns='SECUCODE,REPORT_DATE', sortTypes='1,-1',
        source='HSF10', client='PC',
    )
    expected = None
    rows: list[dict] = []
    page = 1
    while True:
        remaining = _remaining(deadline)
        if remaining <= 0.05:
            raise _EastmoneyError('东财总时限用尽')
        response = session.get(F10_URL, params={**params, 'pageNumber': page},
                               timeout=(min(CONNECT_TIMEOUT, remaining), min(READ_TIMEOUT, remaining)))
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise _EastmoneyError('东财响应不是对象')
        result = payload.get('result')
        if page == 1 and payload.get('code') == 9201 and result is None:
            return rows
        if payload.get('code') != 0 or not isinstance(result, dict):
            raise _EastmoneyError(f'东财查询失败 code={payload.get("code")}')
        count, pages, data = result.get('count'), result.get('pages'), result.get('data')
        if page == 1 and count == 0 and pages == 0 and data == []:
            return rows
        if (type(count) is not int or type(pages) is not int or count <= 0
                or pages != (count + PAGE_SIZE - 1) // PAGE_SIZE
                or not 1 <= pages <= MAX_PAGES
                or not isinstance(data, list)
                or len(data) != min(PAGE_SIZE, count - (page - 1) * PAGE_SIZE)
                or not all(isinstance(row, dict) for row in data)
                or (expected is not None and (count, pages) != expected)):
            raise _EastmoneyError('东财分页不完整')
        expected = (count, pages)
        rows.extend(data)
        if page == pages:
            return rows
        page += 1


def fetch(codes: Iterable[str], asof: date, *,
          total_timeout: float = TOTAL_TIMEOUT) -> dict[str, Quarter]:
    """按需查询给定代码的东财单季扣非金额和同比。

    只查这些代码最近两个已结束报告期的记录；整次调用受总时限约束，请求或响应
    异常即停止，不重试。未返回或未配齐的代码由调用方走 AD。
    """
    wanted = {_secucode(code) for code in codes}
    wanted.discard(None)
    if not wanted:
        return {}
    started = time.monotonic()
    deadline = started + max(0.0, total_timeout)
    periods = _periods(asof)
    amounts: dict[tuple[str, date], float | None] = {}
    latest: dict[str, tuple[tuple[date, date, date], Quarter]] = {}
    try:
        with requests.Session() as session:
            ordered = sorted(wanted)
            for start in range(0, len(ordered), BATCH_SIZE):
                chunk = ordered[start:start + BATCH_SIZE]
                for row in _query(session, AMOUNT_REPORT, AMOUNT_FIELD, chunk, periods, deadline):
                    key = _key(row, periods)
                    if key is None or _secucode(key[0]) not in wanted:
                        continue
                    amount = _number(row.get(AMOUNT_FIELD))
                    if key not in amounts:
                        amounts[key] = amount
                    elif amounts[key] != amount:
                        amounts[key] = None
                rows = _query(session, YOY_REPORT, 'NOTICE_DATE,UPDATE_DATE,' + YOY_FIELD,
                              chunk, periods, deadline)
                for row in rows:
                    key = _key(row, periods)
                    if key is None or _secucode(key[0]) not in wanted:
                        continue
                    published, updated = (_date(row.get(name)) for name in ('NOTICE_DATE', 'UPDATE_DATE'))
                    if published is None or not key[1] <= published <= asof:
                        continue
                    if updated is not None and not published <= updated <= asof:
                        updated = None
                    code, period = key
                    amount = amounts.get(key)
                    yoy = _number(row.get(YOY_FIELD))
                    metrics = ((amount, yoy) if updated is not None
                               and amount is not None and yoy is not None else None)
                    order = (period, updated or published, published)
                    previous = latest.get(code)
                    if previous is None or order > previous[0]:
                        latest[code] = (order, Quarter(period, published, updated, metrics))
                    elif order == previous[0] and previous[1].metrics != metrics:
                        latest[code] = (order, Quarter(period, published, updated, None))
    except (requests.RequestException, ValueError, _EastmoneyError) as exc:
        logger.warning('东财单季扣非按需查询中止，未取到的股票走 AD：%s', exc)
    result = {code: quarter for code, (_, quarter) in latest.items()}
    logger.info('东财单季扣非按需查询：请求 %s 只，返回 %s 只，完整配对 %s 只，用时 %.1fs',
                len(wanted), len(result), sum(q.metrics is not None for q in result.values()),
                time.monotonic() - started)
    return result
