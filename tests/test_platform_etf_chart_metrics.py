"""聚宽副图按实际成交和持仓统计，不改变交易或年度收益口径。"""
import importlib.util
import math
import sys
import types
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest


SCRIPT = Path(__file__).resolve().parents[1] / 'research/studies/rotation/unified.py'


@pytest.fixture
def world(monkeypatch):
    api = types.ModuleType('jqdata')
    api.g = types.SimpleNamespace()
    api.sum, api.min, api.max = np.sum, np.min, np.max
    monkeypatch.setitem(sys.modules, 'jqdata', api)
    spec = importlib.util.spec_from_file_location('chart_test', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    errors, records = [], []
    module.log = types.SimpleNamespace(info=lambda *args: None, error=errors.append)
    for name in ('set_benchmark', 'set_option', 'set_order_cost', 'set_slippage',
                 'run_daily'):
        setattr(module, name, lambda *args, **kwargs: None)
    module.OrderCost = lambda **kwargs: kwargs
    module.FixedSlippage = module.PriceRelatedSlippage = lambda value: value
    module.record = lambda **kwargs: records.append(kwargs)
    module.get_trades = lambda: {}
    portfolio = types.SimpleNamespace(starting_cash=100000., total_value=100000.,
                                      positions={})
    context = types.SimpleNamespace(current_dt=datetime(2024, 1, 2, 15, 1),
                                    portfolio=portfolio)
    module.initialize(context)
    return types.SimpleNamespace(module=module, context=context,
                                 records=records, errors=errors)


@pytest.mark.parametrize('amounts,expected', [([], 0), ([100000], 50),
                                           ([100000, 100000], 100),
                                           ([3000, 7000, 10000], 10)])
def test_turnover_uses_actual_fills_and_previous_equity(world, amounts, expected):
    w = world
    w.module.get_trades = lambda: {
        i: types.SimpleNamespace(price=1., amount=amount)
        for i, amount in enumerate(amounts)
    }
    # 当天净值与前收不同，分母仍须用前收；实际仓位也不能由目标仓位推算。
    w.context.portfolio.total_value = 120000.
    w.context.portfolio.positions = {
        'A': types.SimpleNamespace(total_amount=100, value=30000.),
        'B': types.SimpleNamespace(total_amount=0, value=99999.),
    }
    w.module.after_market_close(w.context)
    assert w.records[-1] == {'单边换手%': expected, '实际仓位%': 25.}
    performance = w.module.g.yearly_performance[2024]
    assert performance['start_value'] == 100000.
    assert performance['end_value'] == 120000.
    assert not w.errors


def test_failed_trade_read_is_unknown_and_does_not_stop_annual_stats(world):
    def unavailable():
        raise RuntimeError('trades unavailable')

    w = world
    w.module.get_trades = unavailable
    w.module.after_market_close(w.context)
    assert math.isnan(w.records[-1]['单边换手%'])
    assert w.records[-1]['实际仓位%'] == 0.
    assert 'trades unavailable' in w.errors[-1]
    assert w.module.g.stats_last_total_value == 100000.


def test_missing_held_value_does_not_fabricate_cash_exposure(world):
    w = world
    w.context.portfolio.positions = {
        'A': types.SimpleNamespace(total_amount=100, value=float('nan')),
    }
    w.module.record_execution_metrics(w.context, 100000.)
    assert w.records[-1]['单边换手%'] == 0.
    assert math.isnan(w.records[-1]['实际仓位%'])
    assert w.errors


@pytest.mark.parametrize('cash,price,expected', [
    (10000., 1.0, 9900),
    (500., 1.0, 400),
    (5.0, 1.0, 0),
    (10000., 0.0, 0),
    (10000., float('nan'), 0),
])
def test_affordable_shares_handles_jqdata_min_and_invalid_inputs(world, cash, price, expected):
    assert world.module.affordable_shares(cash, price) == expected


def test_equal_weight_trend_score_applies_r2_penalty_and_zero_for_flat(world):
    score_fn = world.module.equal_weight_trend_score
    assert score_fn(np.full(21, 10.0)) == 0.0

    smooth = np.array([10.0 * (1.005 ** i) for i in range(21)])
    assert score_fn(smooth) == pytest.approx(math.log(1.005), rel=1e-9)

    # 末段陡峭脉冲：终点涨幅相同但线性拟合度差，应明显低于平滑趋势
    spiky = np.array([10.0] * 19 + [10.0 * (1.005 ** 10), 10.0 * (1.005 ** 20)])
    assert 0.0 < score_fn(spiky) < score_fn(smooth)

    # 关闭 R² 惩罚后回到纯斜率口径，应与账户版 trend_slope 一致，且大于带 R² 惩罚得分
    from src.etf.rotation import trend_slope
    pure_slope = score_fn(spiky, use_r2_penalty=False)
    assert pure_slope == pytest.approx(trend_slope(spiky[:-1], float(spiky[-1])))
    assert pure_slope > score_fn(spiky, use_r2_penalty=True)


def test_use_r2_penalty_flag_controls_strategy_scoring(world, monkeypatch):
    import pandas as pd

    spiky = np.array([10.0] * 19 + [10.0 * (1.005 ** 10), 10.0 * (1.005 ** 20)])
    world.module.attribute_history = lambda *args, **kwargs: pd.DataFrame({'close': spiky[:-1]})

    monkeypatch.setattr(world.module, 'USE_R2_PENALTY', True)
    with_r2 = world.module.EtfRotationStrategy(pool_mode='A').calculate_momentum_score(
        '510300.XSHG', float(spiky[-1]))

    monkeypatch.setattr(world.module, 'USE_R2_PENALTY', False)
    without_r2 = world.module.EtfRotationStrategy(pool_mode='A').calculate_momentum_score(
        '510300.XSHG', float(spiky[-1]))

    assert with_r2 == pytest.approx(world.module.equal_weight_trend_score(spiky, True))
    assert without_r2 == pytest.approx(world.module.equal_weight_trend_score(spiky, False))
    assert without_r2 > with_r2


def test_single_eligible_candidate_caps_allocation_at_half(world):
    w = world
    w.module.get_current_data = lambda: {
        '510300.XSHG': types.SimpleNamespace(last_price=1.0),
        '513100.XSHG': types.SimpleNamespace(last_price=1.0),
    }
    w.module.g.strategy.etf_pool = ['510300.XSHG', '513100.XSHG']
    w.module.g.strategy.calculate_momentum_score = lambda code, _: (
        0.01 if code == '510300.XSHG' else -0.01
    )
    orders = []
    w.module.order_target = lambda code, qty: orders.append(('target', code, qty))
    w.module.order = lambda code, qty: orders.append(('buy', code, qty))
    w.context.portfolio.available_cash = 100000.

    w.module.trade_handler(w.context)
    # 总资产 10 万，仅 1 只合格时单只上限 5 万（扣佣后 49,900 份）
    assert orders == [('buy', '510300.XSHG', 49900)]


def test_schedule_tasks_aligns_trade_time_to_1440(world, monkeypatch):
    scheduled = []
    monkeypatch.setattr(world.module, 'run_daily',
                        lambda fn, time, **kwargs: scheduled.append((fn.__name__, time)))
    world.module.schedule_tasks()
    assert ('trade_handler', '14:40') in scheduled


@pytest.mark.parametrize('mode,expected_count', [('BASE', 16), ('A', 12), ('B', 32)])
def test_pool_modes_are_unique_and_valid(world, mode, expected_count):
    strategy = world.module.EtfRotationStrategy(pool_mode=mode)
    assert len(strategy.etf_pool) == expected_count
    assert len(set(strategy.etf_pool)) == expected_count
    assert all(code.endswith(('.XSHG', '.XSHE')) for code in strategy.etf_pool)


def test_unknown_pool_mode_raises(world):
    with pytest.raises(ValueError, match='POOL_MODE'):
        world.module.EtfRotationStrategy(pool_mode='UNKNOWN')
