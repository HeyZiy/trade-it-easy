"""File-locked JSON persistence and revision hashing for PortfolioLedger."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
from typing import Any, Iterator

from src.json_store import locked as _json_locked, save as _json_save
from src.portfolio_ledger._ports import ConfigSnapshot

FILENAME = "etf_account.json"
DEFAULT_PATH = Path("data") / FILENAME
PLANS_FILENAME = "fund_plans.json"
REMINDERS_FILENAME = "fund_sell_reminders.json"
REDEMPTION_ORDERS = frozenset({"fund_redeem_pending", "fund_redeem_void", "fund_redeem_reschedule"})
_TRANSIENT_KEYS = frozenset({"targets", "budgets", "_config", "_config_revision"})


def plans_path_for(ledger_path: Path | str) -> Path:
    """Resolve the sibling DCA Plan file path under the same directory."""
    path = Path(ledger_path)
    if path.name == FILENAME:
        return path.with_name(PLANS_FILENAME)
    return path.with_suffix(".plans.json")


def reminders_path_for(ledger_path: Path | str) -> Path:
    """Resolve the sibling Sell Reminder file path under the same directory."""
    path = Path(ledger_path)
    if path.name == FILENAME:
        return path.with_name(REMINDERS_FILENAME)
    return path.with_suffix(".reminders.json")


def read_ledger_raw(path: Path | str) -> dict[str, Any]:
    """Read pure Portfolio Ledger JSON without injecting Portfolio Config."""
    ledger_path = Path(path)
    if not ledger_path.exists():
        raise FileNotFoundError("投资账户尚未初始化")
    state = json.loads(ledger_path.read_text(encoding="utf-8"))
    if state.get("schema_version") != 3 or "initial" in state:
        raise ValueError("账本格式不兼容，请先将旧账本迁移至流水账本 v3")
    return {k: v for k, v in state.items() if k not in _TRANSIENT_KEYS}


def write_ledger_raw(path: Path | str, state: dict[str, Any]) -> None:
    """Persist pure Portfolio Ledger JSON, stripping any transient fields."""
    if state.get("schema_version") != 3 or "initial" in state:
        raise ValueError("只能写入流水账本 v3")
    clean = {k: v for k, v in state.items() if k not in _TRANSIENT_KEYS}
    _json_save(path, clean)


def read_plans_raw(plans_path: Path | str) -> dict[str, Any]:
    """Read sibling DCA Plan JSON; missing file yields empty plans."""
    path = Path(plans_path)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"plans": []}
    if not isinstance(state, dict) or not isinstance(state.get("plans"), list):
        raise ValueError("定投计划文件损坏，请修复或删除 fund_plans.json")
    return state


def write_plans_raw(plans_path: Path | str, state: dict[str, Any]) -> None:
    """Persist DCA Plan JSON atomically."""
    _json_save(plans_path, state)


def read_reminders_raw(reminders_path: Path | str) -> dict[str, Any]:
    """Read sibling Sell Reminder JSON; missing file yields empty reminders."""
    path = Path(reminders_path)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"reminders": []}
    if not isinstance(state, dict) or not isinstance(state.get("reminders"), list):
        raise ValueError("预约卖出提醒文件损坏，请修复或删除 fund_sell_reminders.json")
    return state


def write_reminders_raw(reminders_path: Path | str, state: dict[str, Any]) -> None:
    """Persist Sell Reminder JSON atomically."""
    _json_save(reminders_path, state)


@contextmanager
def locked_bundle(ledger_path: Path | str) -> Iterator[Path]:
    """Acquire the single exclusive lock governing both the ledger and its DCA plans."""
    path = Path(ledger_path)
    with _json_locked(path):
        yield plans_path_for(path)


def deleted_subscription_events(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Index archived fund subscription deletions by original event ID."""
    return {
        event["id"]: event
        for deletion in state.get("subscription_deletions", [])
        for event in deletion["events"]
    }


def _counted(event: dict[str, Any], asof: str | None, include_transfers: bool) -> bool:
    if asof is None:
        return True
    return (
        event["date"] <= asof
        and event["side"] not in {"custody_transfer", *REDEMPTION_ORDERS}
        and (include_transfers or event["side"] not in {"assign", "cash_assign", "cash_transfer"})
    )


def ledger_revision(
    state: dict[str, Any],
    config_snap: ConfigSnapshot | None = None,
    *,
    asof: str | None = None,
    include_transfers: bool = False,
) -> str:
    """Compute the SHA-256 fingerprint of ledger state and optional Portfolio Config snapshot."""
    facts: dict[str, Any] = {
        "schema_version": 3,
        "events": [e for e in state["events"] if _counted(e, asof, include_transfers)],
    }
    if asof is None:
        if state.get("subscription_deletions"):
            facts["subscription_deletions"] = [row["id"] for row in state["subscription_deletions"]]
        if config_snap is not None:
            config = config_snap.config
            facts["budgets"] = config["budgets"]
            facts["targets"] = {r["code"]: r["weight"] for r in config["core"]}
            facts["configuration"] = config_snap.revision
        else:
            facts["budgets"] = {}
            facts["targets"] = {}
        for key in ("quality_signal", "quality_state", "rotation_signal"):
            if key in state:
                facts[key] = state[key]
    return hashlib.sha256(json.dumps(facts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def first_date(state):
    """最早流水日。空账本没有业务起算日期。"""
    return state["events"][0]["date"] if state["events"] else None


def nav_anchor(state):
    """已交收持仓按导入日估值；普通入金从上一日净值 1 计算当天收益。"""
    day = first_date(state)
    if not day:
        return None
    if any(e.get("settled") and e["side"] == "buy" and e["date"] == day for e in state["events"]):
        return day
    return (date.fromisoformat(day) - timedelta(days=1)).isoformat()
