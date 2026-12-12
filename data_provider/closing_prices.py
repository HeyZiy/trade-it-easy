"""收盘成绩供料：原始价格、指定日期、拒绝缺价/陈旧日期/未来日期替代。"""

import logging
import math

from data_provider import bars
from data_provider.bars import listed_close_prices
from data_provider.codes import is_listed_fund_code, normalize_stock_code

logger = logging.getLogger(__name__)


def holding_closes(codes, asof, fetch):
    """返回指定日期的有效收盘价与缺价持仓，保留持仓顺序。"""
    prices = {code: price for code, price in fetch(codes, asof).items()
              if type(price) in (int, float) and math.isfinite(price) and price > 0}
    return prices, [code for code in codes if code not in prices]


class ClosingPrices:
    """单次估值任务内缓存指定日的收盘价，也记住本次查不到的代码。"""

    def __init__(self):
        self._prices = {}

    def close_prices(self, codes, asof):
        pending = list(dict.fromkeys(code for code in codes if (code, asof) not in self._prices))
        if pending:
            prices = listed_close_prices(pending, asof)
            self._prices.update({(code, asof): prices.get(code) for code in pending})
        return {c: self._prices[c, asof] for c in codes if self._prices.get((c, asof)) is not None}


class HistoryPrices:
    """按缺口成批请求未复权行情，同一标的的历史区间只加载一次。"""

    def __init__(self, through):
        self.through = through
        self.frames = {}
        self.fallbacks = {}

    def close_prices(self, codes, asof):
        pending = [c for c in codes if c not in self.frames]
        if pending:
            from data_provider.fetchers.amazingdata.market import fetch_kline
            try:
                frames = fetch_kline([normalize_stock_code(c) for c in pending], asof, self.through)
            except Exception:
                logger.exception("无法批量读取历史收盘价")
                frames = {}
            self.frames.update({c: frames.get(normalize_stock_code(c)) for c in pending})
        result = {}
        for code in codes:
            value = bars.close_on_date(self.frames[code], asof, "kline_time")
            if value is None and is_listed_fund_code(code):
                if code not in self.fallbacks:
                    try:
                        frame = bars.get_etf_daily_em(code, self.through, begin_date=asof, adjust="raw")
                    except Exception:
                        logger.warning("东财历史行情不可用 %s", code)
                        frame = None
                    self.fallbacks[code] = [frame]
                frames = self.fallbacks[code]
                value = bars.close_on_date(frames[0], asof)
                if value is None:
                    if len(frames) == 1:
                        try:
                            frames.append(bars.get_etf_daily(code))
                        except Exception:
                            logger.warning("新浪历史行情不可用 %s", code)
                            frames.append(None)
                    value = bars.close_on_date(frames[1], asof)
            if value is not None:
                result[code] = value
        return result
