"""账户版执行检查只读取账户持仓及当日候选。"""

import pandas as pd

from src.quality_pool import feeds, signal
from test_quality_pool_state import env, _patch_execute_data


def test_snapshot_uses_account_cash_budget_and_only_current_codes(env):
    px = {"600001": 10.0, "600002": 20.0, "600099": 99.0}
    _patch_execute_data(env, px, suspended={"600001"})
    requested = []

    def prices(codes):
        requested.extend(codes)
        return {c: px[c] for c in codes}

    def unexpected_historical_closes(*args):
        raise AssertionError("执行时使用官方涨跌停价，无需重取候选的昨收")

    env.setattr(feeds, "fetch_realtime_prices", prices)
    env.setattr(feeds, "raw_closes_at", unexpected_historical_closes)
    facts = {
        "positions": [{"code": "600001", "count": 500, "avail_count": 300}],
        "cash": 1000.0,
        "budget": 20000.0,
    }
    snap = signal.build_snapshot("2026-10-02", ["600002"], account_facts=facts)

    assert requested == ["600001", "600002"]
    assert snap.counts == {"600001": 500} and snap.avail == {"600001": 300}
    assert snap.cash == 1000.0 and snap.equity == 20000.0
    assert snap.suspended["600001"] and not snap.suspended["600002"]
