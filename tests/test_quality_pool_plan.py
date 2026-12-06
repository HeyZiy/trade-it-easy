# -*- coding: utf-8 -*-
"""验证持久化名单的执行日和数据截止日。"""
from datetime import date

from src.quality_pool.signal import SignalPlan


def _raw(**over):
    base = {"signal_day": "2026-10-01", "execute_day": "2026-10-01",
            "asof": "2026-09-30", "selected": ["600001"],
            "deferred": [], "industries": {"600001": "银行"},
            "kept": ["600002"], "exit_reasons": {"600003": "out_of_pool"}}
    base.update(over)
    return base


def _prev_always(monkeypatch, prev="2026-09-30"):
    monkeypatch.setattr("src.trading_calendar.latest_trading_day_on_or_before",
                        lambda day, **kw: date.fromisoformat(prev))


def test_none_yields_none(monkeypatch):
    _prev_always(monkeypatch)
    assert SignalPlan.from_stored(None, "2026-10-01") is None


def test_fresh_plan_round_trips(monkeypatch):
    _prev_always(monkeypatch)
    raw = _raw()
    plan = SignalPlan.from_stored(raw, "2026-10-01")
    assert plan is not None
    assert plan.to_dict() == raw


def test_legacy_version_is_ignored(monkeypatch):
    _prev_always(monkeypatch)
    plan = SignalPlan.from_stored(_raw(strategy_version=6), "2026-10-01")
    assert plan is not None and plan.to_dict() == _raw()


def test_execute_day_mismatch_drops(monkeypatch):
    _prev_always(monkeypatch)
    assert SignalPlan.from_stored(_raw(), "2026-10-02") is None


def test_asof_mismatch_drops(monkeypatch):
    _prev_always(monkeypatch, prev="2026-09-29")
    assert SignalPlan.from_stored(_raw(), "2026-10-01") is None
