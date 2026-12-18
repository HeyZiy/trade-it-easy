"""multi_asset_cta_jq 聚宽多资产 CTA 脚本离线单测（桩替 jqdata 接口）。"""
import importlib.util
import math
import sys
import types
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'research/studies/rotation/multi_asset_cta_jq.py'


class CurrentDataLike:
    """模拟聚宽 CurrentData：仅支持下标访问，不提供 .get()。"""
    def __init__(self, mapping):
        self._mapping = mapping

    def __getitem__(self, code):
        return self._mapping[code]


@pytest.fixture
def world(monkeypatch):
    api = types.ModuleType('jqdata')
    api.g = types.SimpleNamespace()
    api.sum, api.min, api.max = np.sum, np.min, np.max
    monkeypatch.setitem(sys.modules, 'jqdata', api)
    spec = importlib.util.spec_from_file_location('multi_cta_test', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    infos, errors, records = [], [], []
    module.log = types.SimpleNamespace(
        info=infos.append, error=errors.append, set_level=lambda *a: None)
    for name in ('set_benchmark', 'set_option', 'set_order_cost', 'set_slippage', 'run_daily'):
        setattr(module, name, lambda *args, **kwargs: None)
    module.OrderCost = lambda **kwargs: kwargs
    module.FixedSlippage = lambda value: value
    module.record = lambda **kwargs: records.append(kwargs)
    module.get_trades = lambda: {}
    portfolio = types.SimpleNamespace(
        starting_cash=500000., total_value=500000., available_cash=500000., positions={})
    context = types.SimpleNamespace(
        current_dt=datetime(2026, 4, 1, 14, 40),
        portfolio=portfolio)
    module.initialize(context)
    return types.SimpleNamespace(
        module=module, context=context, infos=infos, errors=errors, records=records)


def test_compute_target_weights_caps_bond_and_leaves_cash_when_partial_uptrend(world):
    m = world.module
    # 低波国债受限于 35% 上限；仅国债和黄金趋势向上时，总仓位 60%，余下 40% 留现金
    weights = m.compute_target_weights({
        '511010.XSHG': {'vol': 0.025, 'scale': 1.0},   # 0.035/0.025 -> cap 0.35
        '518880.XSHG': {'vol': 0.14, 'scale': 1.0},    # 0.035/0.14 = 0.25
        '510300.XSHG': {'vol': 0.18, 'scale': 0.0},    # downtrend -> 0
        '159915.XSHE': {'vol': 0.28, 'scale': 0.0},    # downtrend -> 0
        '513500.XSHG': {'vol': 0.18, 'scale': 0.0},    # downtrend -> 0
    })
    assert weights['511010.XSHG'] == pytest.approx(0.35)
    assert weights['518880.XSHG'] == pytest.approx(0.25)
    assert weights['510300.XSHG'] == 0.0
    assert sum(weights.values()) == pytest.approx(0.60)


def test_compute_target_weights_normalizes_when_total_exceeds_one(world):
    m = world.module
    weights = m.compute_target_weights({
        'A': {'vol': 0.04, 'scale': 1.0},  # cap 0.35
        'B': {'vol': 0.05, 'scale': 1.0},  # cap 0.35
        'C': {'vol': 0.10, 'scale': 1.0},  # 0.35
        'D': {'vol': 0.10, 'scale': 1.0},  # 0.35
    })
    assert sum(weights.values()) == pytest.approx(1.0)
    assert all(w == pytest.approx(0.25) for w in weights.values())


def test_ma_and_donchian_trend_scales(world):
    m = world.module
    rising = np.linspace(1.0, 2.0, 120)
    assert m.ma_trend_scale(rising) == pytest.approx(1.0)
    falling = np.linspace(2.0, 1.0, 120)
    assert m.ma_trend_scale(falling) == pytest.approx(0.0)

    # 过去 20 日在 [1.0, 1.1] 震荡，今日收 1.15 突破上轨 -> 买入
    hist_breakout = np.concatenate([np.linspace(1.0, 1.1, 20), [1.15]])
    assert m.donchian_trend_scale(hist_breakout, is_held=False) == 1.0
    # 已持仓，未跌破前 10 日最低价 -> 继续持有
    hist_hold = np.concatenate([np.full(10, 1.0), np.linspace(1.05, 1.10, 10), [1.06]])
    assert m.donchian_trend_scale(hist_hold, is_held=True) == 1.0
    # 已持仓，跌破前 10 日最低价 -> 清仓
    hist_exit = np.concatenate([np.full(10, 1.0), np.full(10, 1.05), [1.04]])
    assert m.donchian_trend_scale(hist_exit, is_held=True) == 0.0


def test_execute_trade_sells_first_respects_band_and_limits(world):
    w = world
    m = w.module
    strat = w.context.portfolio

    # 设定两只标的：510300 趋势转空应清仓，518880 趋势满仓应买入，513500 涨停跳过买入
    rising = np.linspace(1.0, 1.5, 120)
    falling = np.linspace(1.5, 1.0, 120)
    series_map = {
        '510300.XSHG': falling[:-1],
        '518880.XSHG': rising[:-1],
        '513500.XSHG': rising[:-1],
        '159915.XSHE': falling[:-1],
        '511010.XSHG': falling[:-1],
    }

    def attribute_history(code, count, unit, fields, skip_paused=False, fq='pre'):
        arr = series_map[code][-count:]
        return pd.DataFrame({'close': arr})

    w.module.attribute_history = attribute_history
    quotes = CurrentDataLike({
        '510300.XSHG': types.SimpleNamespace(paused=False, last_price=1.0, high_limit=1.1, low_limit=0.9),
        '518880.XSHG': types.SimpleNamespace(paused=False, last_price=1.5, high_limit=1.65, low_limit=1.35),
        '513500.XSHG': types.SimpleNamespace(paused=False, last_price=1.5, high_limit=1.5, low_limit=1.35),  # 涨停
        '159915.XSHE': types.SimpleNamespace(paused=False, last_price=1.0, high_limit=1.1, low_limit=0.9),
        '511010.XSHG': types.SimpleNamespace(paused=True, last_price=100.0, high_limit=110.0, low_limit=90.0),
    })
    w.module.get_current_data = lambda: quotes

    # 初始持有 510300 10000 股
    strat.positions['510300.XSHG'] = types.SimpleNamespace(total_amount=10000, value=10000.0)
    strat.available_cash = 490000.0
    orders = []

    def order_target(code, qty):
        orders.append(('target', code, qty))
        if qty == 0:
            strat.positions.pop(code, None)
            strat.available_cash += 10000.0

    def order(code, qty):
        orders.append(('order', code, qty))
        strat.positions[code] = types.SimpleNamespace(total_amount=qty, value=qty * 1.5)
        strat.available_cash -= qty * 1.5

    w.module.order_target = order_target
    w.module.order = order

    m.trade_handler(w.context)
    assert ('target', '510300.XSHG', 0) in orders
    assert any(kind == 'order' and code == '518880.XSHG' and qty > 0 for kind, code, qty in orders)
    assert not any(code == '513500.XSHG' for _, code, _ in orders)

    # 第二次执行：518880 档位不变且权重几乎未偏离，缓冲带应阻止无意义小额调仓
    orders.clear()
    strat.total_value = strat.available_cash + strat.positions['518880.XSHG'].total_amount * 1.5
    m.trade_handler(w.context)
    assert orders == []
