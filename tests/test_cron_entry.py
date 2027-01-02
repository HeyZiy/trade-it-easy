# -*- coding: utf-8 -*-
"""cron 入口装具（src/cron_entry.py）直测：交易日闸门与非交易日只读降级。"""
import src.cron_entry as cron_entry
from src.cron_entry import resolve_run_gate


class TestResolveRunGate:
    def test_non_trading_without_force_skips(self):
        assert resolve_run_gate(force=False, trading_day=False) == (True, False)

    def test_non_trading_without_force_keeps_explicit_dry_run(self):
        assert resolve_run_gate(force=False, dry_run=True,
                                trading_day=False) == (True, True)

    def test_trading_day_runs_normally(self):
        assert resolve_run_gate(force=False, trading_day=True) == (False, False)
        assert resolve_run_gate(force=True, trading_day=True) == (False, False)

    def test_non_trading_force_derives_readonly(self):
        assert resolve_run_gate(force=True, trading_day=False) == (False, True)

    def test_readonly_derivation_composes_with_explicit_dry_run(self):
        assert resolve_run_gate(force=True, dry_run=True,
                                trading_day=False) == (False, True)

    def test_default_trading_day_from_calendar(self, monkeypatch):
        monkeypatch.setattr(cron_entry, "is_trading_day", lambda: False)
        assert resolve_run_gate(force=False) == (True, False)
        monkeypatch.setattr(cron_entry, "is_trading_day", lambda: True)
        assert resolve_run_gate(force=False) == (False, False)
