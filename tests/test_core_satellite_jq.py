"""core_partial_timing_jq 聚宽部分择时对照脚本离线单测。"""
import importlib.util
import sys
import types
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
PARTIAL_SCRIPT = ROOT / 'research/studies/core_allocation/core_partial_timing_jq.py'


class CurrentDataLike:
    """模拟聚宽 CurrentData：仅支持下标访问，不提供 .get()。"""
    def __init__(self, mapping):
        self._mapping = mapping

    def __getitem__(self, code):
        return self._mapping[code]


@pytest.fixture
def partial_world(monkeypatch):
    api = types.ModuleType('jqdata')
    api.g = types.SimpleNamespace()
    api.sum, api.min, api.max, api.abs = np.sum, np.min, np.max, abs
    monkeypatch.setitem(sys.modules, 'jqdata', api)
    spec = importlib.util.spec_from_file_location('core_partial_test', PARTIAL_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    infos, records = [], []
    module.log = types.SimpleNamespace(
        info=infos.append, error=infos.append, set_level=lambda *a: None)
    for name in ('set_benchmark', 'set_option', 'set_order_cost', 'set_slippage', 'run_daily'):
        setattr(module, name, lambda *args, **kwargs: None)
    module.OrderCost = lambda **kwargs: kwargs
    module.PriceRelatedSlippage = lambda value: value
    module.record = lambda **kwargs: records.append(kwargs)
    module.get_trades = lambda: {}
    portfolio = types.SimpleNamespace(
        starting_cash=1000000., total_value=1000000., available_cash=1000000., positions={})
    context = types.SimpleNamespace(
        current_dt=datetime(2026, 4, 1, 14, 50),
        portfolio=portfolio)
    module.initialize(context)
    return types.SimpleNamespace(module=module, context=context, infos=infos, records=records)


def test_core_partial_timing_signals(partial_world):
    m = partial_world.module
    highs = np.full(20, 1.10)
    lows = np.full(20, 1.00)
    assert m.donchian_scale(highs, lows, 1.11, prev_scale=0.0) == 1.0
    assert m.donchian_scale(highs, lows, 1.05, prev_scale=0.0) == 0.0
    assert m.donchian_scale(highs, lows, 1.02, prev_scale=1.0) == 1.0
    assert m.donchian_scale(highs, lows, 0.99, prev_scale=1.0) == 0.0

    closes = np.linspace(1.0, 2.0, 119)
    assert m.ma_trend_scale(closes, 2.05) == pytest.approx(1.0)
    assert m.ma_trend_scale(closes, 0.95) == pytest.approx(0.0)


def test_core_partial_timing_splits_base_and_timing_slice(partial_world):
    w = partial_world
    m = w.module

    assert m.effective_row_weight(0.16, 0.0, is_bond=False) == pytest.approx(0.16 * 0.90)
    assert m.effective_row_weight(0.16, 1.0, is_bond=False) == pytest.approx(0.16)
    # 债券行在 APPLY_TO_BONDS=False 时保持原配比不动
    assert m.effective_row_weight(0.15, 0.0, is_bond=True) == pytest.approx(0.15)

    m.get_security_info = lambda code: types.SimpleNamespace(start_date=date(2020, 1, 1))
    quotes = CurrentDataLike({
        row['code']: types.SimpleNamespace(paused=False, last_price=2.0)
        for row in m.ROWS
    })
    m.get_current_data = lambda: quotes

    # 全部上涨突破 -> 初始建仓全员满配 84.5%
    m.attribute_history = lambda code, count, unit, fields, skip_paused=True, fq='pre': pd.DataFrame({
        'high': np.full(count, 1.9),
        'low': np.full(count, 1.5),
        'close': np.full(count, 1.7),
    })

    def order(code, qty):
        pos = w.context.portfolio.positions.get(code)
        prev_qty = pos.total_amount if pos else 0
        new_qty = prev_qty + qty
        w.context.portfolio.positions[code] = types.SimpleNamespace(
            total_amount=new_qty, value=new_qty * 2.0)
        w.context.portfolio.available_cash -= qty * 2.0
        return types.SimpleNamespace(filled=abs(qty), price=2.0)

    m.order = order
    m.run_allocation(w.context)
    assert w.module.g.started is True
    assert w.context.portfolio.positions['513500.XSHG'].total_amount == 80000

    # 第二日：非债资产全部跌破 10 日低点 -> 只卖出各自 10% 择时仓，90% 底仓不动，债券不动
    m.attribute_history = lambda code, count, unit, fields, skip_paused=True, fq='pre': pd.DataFrame({
        'high': np.full(count, 2.5),
        'low': np.full(count, 2.1),
        'close': np.full(count, 2.2),
    })
    m.run_allocation(w.context)
    assert w.context.portfolio.positions['513500.XSHG'].total_amount == 72000
    assert w.context.portfolio.positions['511360.XSHG'].total_amount == 75000
