# -*- coding: utf-8 -*-
"""pytest 根路径注入：保证 `python -m pytest` 从仓库任意目录运行都能 import src.*。"""
from datetime import date, datetime, timedelta, timezone
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def isolate_core_account(tmp_path, tmp_path_factory, monkeypatch):
    """测试不得探测或修改开发机/生产机上的ETF账户台账。"""
    unused = tmp_path / "unused-core-account.json"
    monkeypatch.setattr("src.portfolio_ledger._store.DEFAULT_PATH", unused)
    monkeypatch.setattr("src.portfolio_ledger._ledger.DEFAULT_PATH", unused)
    monkeypatch.setattr("src.portfolio_ledger.DEFAULT_PATH", unused)
    monkeypatch.setattr("data_provider.security_names.CACHE_PATH", tmp_path / "security_names.sqlite3")

    def previous_weekday(self, day, *, fallback=None):
        while day.weekday() >= 5:
            day -= timedelta(days=1)
        return day

    monkeypatch.setattr(
        "src.portfolio_ledger._ports.TradingCalendarAdapter.latest_trading_day_on_or_before",
        previous_weekday,
    )
    fixed = datetime(2025, 1, 7, 10, 0, tzinfo=timezone(timedelta(hours=8)))
    monkeypatch.setattr("src.portfolio_ledger._ports.ShanghaiClock.now", lambda self: fixed)

    from src import portfolio_config

    config_path = tmp_path_factory.mktemp("settings") / "etf_config.json"
    monkeypatch.setattr(portfolio_config, "DEFAULT_PATH", config_path)
    config_path.write_text(portfolio_config.EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")


@pytest.fixture(autouse=True)
def isolate_eastmoney_profits(monkeypatch):
    """单元测试默认不请求东财按需接口；专项用例自行覆盖。"""
    monkeypatch.setattr("src.quality_pool.eastmoney_profits.fetch",
                        lambda codes, asof, **kwargs: {})


@pytest.fixture(autouse=True)
def isolate_mx_zixuan(monkeypatch):
    """单元测试默认不请求或修改妙想自选股；专项用例自行覆盖。"""
    from src.mx_zixuan import SyncResult

    monkeypatch.setattr(
        "src.mx_zixuan.sync_watchlist",
        lambda codes, **kwargs: SyncResult(status="skipped", error="测试环境已隔离"),
    )
