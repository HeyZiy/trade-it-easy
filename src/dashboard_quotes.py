"""看板后台补查场内收盘价和场外单位净值。"""

from copy import deepcopy
import logging
from pathlib import Path
import threading
import time

from src.portfolio_ledger import PortfolioLedger, valuation_day

logger = logging.getLogger(__name__)


class QuoteRefresh:
    def __init__(self):
        self._lock = threading.Lock()
        self._state = {}
        self._request = None
        self._last_start = float("-inf")

    def read(self, path):
        with self._lock:
            return deepcopy(self._state) if self._request and self._request[0] == Path(path).resolve() else {}

    def start(self, path, today, *, now=None, ledger: PortfolioLedger | None = None):
        """合并重复点击；记账或配置变化后允许立即刷新新增标的。"""
        path = Path(path).resolve()
        active_ledger = ledger or PortfolioLedger(path)
        snap = active_ledger.snapshot(today)
        price_day = valuation_day(today, calendar=active_ledger.adapters.calendar, now=now)
        orders = {
            row["code"]
            for key in ("fund_pending", "fund_redeem_pending", "fund_redeem_receivables")
            for row in snap.raw[key].values()
        }
        fund_codes = tuple(sorted(snap.fund_positions.keys() | orders))
        request = (path, today, price_day, snap.revision, fund_codes)
        with self._lock:
            if self._state.get("running") or self._state.get("funds", {}).get("running"):
                return
            if request == self._request and time.monotonic() - self._last_start < 15:
                return
            self._request = request
            self._last_start = time.monotonic()
            self._state = {
                "running": True,
                "date": price_day,
                "error": None,
                "funds": {"running": True} if fund_codes else {},
            }
            threading.Thread(target=self._fetch, args=(active_ledger, today, now), daemon=True).start()
            if fund_codes:
                threading.Thread(target=self._fetch_funds, args=(active_ledger, today, fund_codes), daemon=True).start()

    def _fetch(self, ledger: PortfolioLedger, today, now):
        try:
            ledger.reconcile({"close_prices"}, asof=today, now=now)
            error = None
        except Exception:
            logger.exception("网页收盘价刷新失败")
            error = "收盘价暂时无法更新，请稍后重试。"
        with self._lock:
            self._state.update(running=False, error=error)

    def _fetch_funds(self, ledger: PortfolioLedger, today, codes):
        try:
            result = ledger.reconcile({"funds"}, asof=today).funds
        except Exception:
            logger.exception("网页场外净值刷新失败")
            result = {"updated": [], "unchanged": [], "failed": list(codes)}
        with self._lock:
            self._state["funds"] = {"running": False, **result}
