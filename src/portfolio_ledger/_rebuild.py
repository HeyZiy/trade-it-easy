"""看板重算历史收盘。行情请求在锁外执行，只提交同一版本的计算结果。"""
from datetime import date, datetime, timedelta
import logging
from pathlib import Path
import threading

from data_provider.closing_prices import HistoryPrices
from src.portfolio_ledger import _benchmarks, _valuation
from src.portfolio_ledger._history import backup
from src.portfolio_ledger._replay import daily_views, is_external_funding, positive
from src.portfolio_ledger._store import nav_anchor, ledger_revision, locked_bundle, read_ledger_raw, write_ledger_raw
from src.trading_calendar import SHANGHAI

logger = logging.getLogger(__name__)


def rebuild_records(state, sessions, fetch, *, config, catalog):
    """复用原始收盘，不沿用失效的历史持仓、市值或回放时的成交价。"""
    anchor = nav_anchor(state)
    if not anchor:
        return []
    old = {r["date"]: r for r in state["records"]}
    days = sorted({d for d in sessions if d > anchor})
    flows = [e for e in state["events"] if e["side"] in {"deposit", "withdraw"} or is_external_funding(e)]
    dependency = None
    # 旧记录中的 positions 可能含缺价时的账面价格，禁止它们进入下一日的入金估值。
    source = {**state, "records": [old[anchor]],
              "_observed_navs": {day: row.get("fund_positions", {}) for day, row in old.items()}}
    results = [old[anchor]]
    for day, replay in daily_views(source, days, config=config, catalog=catalog):
        previous = results[-1]
        if previous["issues"] and not dependency:
            missing_prices = {r["code"] for r in previous["positions"]} - previous["closing_prices"].keys()
            if any(previous["date"] < e["date"] <= day and missing_prices - e.get("valuation_prices", {}).keys()
                   for e in flows):
                dependency = f'{previous["date"]} 缺收盘价，出入金份额待重算'

        def quotes(codes, asof):
            known = _valuation.closing_prices(state, asof)
            missing = sorted(set(codes) - known.keys())
            if missing:
                try:
                    fetched = fetch(missing, asof)
                    known.update({c: fetched[c] for c in missing if positive(fetched.get(c))})
                except Exception:
                    logger.exception("历史行情获取失败 %s", asof)
            return {c: known[c] for c in codes if c in known}

        row = _valuation.value_close(
            day, quotes, lambda prices: replay.view(day, prices), ledger_revision(state, asof=day),
            ledger_revision(state, asof=day, include_transfers=True))
        if dependency:
            row["issues"].append(dependency)
            row.update(nav=None, strategy_navs=dict.fromkeys(row["strategy_navs"]))
        replay.day_closes = row["closing_prices"]
        results.append(row)
    return results


def needs_rebuild(path, *, before=None):
    state = read_ledger_raw(path)
    return state.get("history_pending", False) or any(
        r["source"] == "收盘行情" and (before is None or r["date"] < before)
        and r["revision"] != ledger_revision(state, asof=r["date"]) for r in state["records"]
    )


def rebuild(ledger, through, fetch=None):
    path = ledger.path
    config_snap = ledger.adapters.config_reader.read()
    state = read_ledger_raw(path)
    if fetch is None:
        fetch = HistoryPrices(through.isoformat()).close_prices
    if not state["events"]:
        return "尚无流水，请先登记入金"
    start = date.fromisoformat(nav_anchor(state))
    sessions = {d.isoformat() for d in ledger.adapters.calendar.trading_dates(start, through)}
    existing = {r["date"] for r in state["records"] if r["date"] > start.isoformat()}
    days = sessions | existing
    if not sessions and state.get("history_edits") and start < through:
        raise ValueError("交易日历不可用，无法确认新增日期，请稍后重试")
    if not days and start < through:
        raise ValueError("交易日历不可用，未覆盖原记录")
    records = rebuild_records(state, days, fetch, config=config_snap.config, catalog=ledger.adapters.catalog)
    with locked_bundle(path):
        current = read_ledger_raw(path)
        current_config = ledger.adapters.config_reader.read()
        if (ledger_revision(current) != ledger_revision(state) or
                current_config.revision != config_snap.revision or
                any(current.get(k) != state.get(k) for k in ("records", "fund_navs", "valuation_closes"))):
            raise ValueError("重算期间账本或行情已更新，请重试")
        pending = any(r["issues"] for r in records)
        if current["records"] != records or bool(current.get("history_pending")) != pending:
            backup(path)
            current["records"] = records
            current["history_pending"] = pending
            write_ledger_raw(path, current)
    notes = []
    if not sessions and start < through:
        notes.append("交易日历不可用，仅重算已有日期")
    try:
        ledger.reconcile({"benchmarks"}, asof=through)
        updated = read_ledger_raw(path)
        navs = _benchmarks.benchmark_navs(updated, "etf", start.isoformat())
        if any(r["date"] not in navs for r in records if not r["issues"]):
            notes.append("基准行情未齐")
    except Exception:
        logger.exception("历史基准更新失败")
        notes.append("基准行情更新失败")
    missing = sum(bool(r["issues"]) for r in records)
    return " · ".join([f"已重算 {len(records)-1} 个收盘日", *([f"{missing} 日缺价"] if missing else []), *notes])


class HistoryJobs:
    """同一账本只运行一个任务。重算期间又发生编辑时，追加一次最新版本回放。"""
    def __init__(self):
        self.lock = threading.Lock()
        self.jobs = {}

    def read(self, path):
        with self.lock:
            return dict(self.jobs.get(Path(path).resolve(), {}))

    def start(self, path, *, changed=False):
        path = Path(path).resolve()
        with self.lock:
            job = self.jobs.setdefault(path, {})
            if job.get("running"):
                if changed:
                    job["again"] = True
                return
            job.update(running=True, message="正在补行情并重算收益…")
            threading.Thread(target=self._run, args=(path, job), daemon=True).start()

    def _run(self, path, job):
        while True:
            try:
                now = datetime.now(SHANGHAI)
                through = now.date() if now.time() >= _valuation.VALUATION_CUTOFF else now.date() - timedelta(days=1)
                from src.portfolio_ledger._ledger import PortfolioLedger
                message = PortfolioLedger(path).rebuild_history(through)
            except ValueError as error:
                message = f"重算未完成：{error}"
            except Exception:
                logger.exception("重算历史收益失败")
                message = "重算失败，请检查行情服务并重试"
            with self.lock:
                if not job.pop("again", False):
                    job.update(running=False, message=message)
                    return
