"""dynamic_rotation_jq 聚宽动态池脚本离线行为验证（桩替 jqdata 接口）。"""
import importlib.util
import math
import sys
import types
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'research/studies/rotation/dynamic_rotation_jq.py'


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
    spec = importlib.util.spec_from_file_location('dyn_rot_test', SCRIPT)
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
        starting_cash=300000., total_value=300000., available_cash=300000., positions={})
    context = types.SimpleNamespace(
        current_dt=datetime(2026, 4, 1, 14, 40),
        previous_date=date(2026, 3, 31),
        portfolio=portfolio)
    module.initialize(context)
    return types.SimpleNamespace(
        module=module, context=context, infos=infos, errors=errors, records=records)


def _setup_pool_world(w, secs, maps, money_map, close_map):
    class Field:
        def in_(self, values):
            self.codes = list(values)
            return self

        def __le__(self, value):
            self.cutoff = value
            return self

    table = types.SimpleNamespace(code=Field(), pub_date=Field())

    def run_query(q):
        out = maps.copy()
        for field in q:
            if hasattr(field, 'codes'):
                out = out[out['code'].isin(field.codes)]
            if hasattr(field, 'cutoff'):
                out = out[pd.to_datetime(out['pub_date']) <= pd.Timestamp(field.cutoff)]
        return out

    w.module.finance = types.SimpleNamespace(FUND_INVEST_TARGET=table, run_query=run_query)
    w.module.query = lambda t: types.SimpleNamespace(filter=lambda *filters: filters)
    w.module.get_all_securities = lambda types_list, date: secs

    def get_price(codes, **kwargs):
        fields = kwargs['fields']
        rows = []
        source = money_map if fields == ['money'] else close_map
        for code in codes:
            series = source[code]
            for ts, val in series.items():
                rows.append({'time': ts, 'code': code, fields[0]: float(val)})
        return pd.DataFrame(rows)

    w.module.get_price = get_price


def test_dynamic_pool_dedupes_index_and_high_correlation_and_keeps_manual_gold(world):
    w = world
    sessions = pd.bdate_range(end='2026-03-31', periods=121)
    rng = np.random.default_rng(7)
    r_base = rng.normal(0.0005, 0.015, size=121)
    r_gold = rng.normal(0.0003, 0.010, size=121)
    r_clone = 0.96 * r_base + rng.normal(0, 0.002, size=121)

    def to_price(r):
        return pd.Series(10.0 * np.exp(np.cumsum(r)), index=sessions)

    secs = pd.DataFrame({
        'type': 'etf',
        'display_name': ['沪深300ETF', '沪深300增强', 'A500高度相关', '黄金ETF', '货币ETF'],
        'start_date': pd.Timestamp('2020-01-01'),
    }, index=['510300.XSHG', '510310.XSHG', '510500.XSHG', '518880.XSHG', '511990.XSHG'])
    maps = pd.DataFrame([
        {'code': '510300.XSHG', 'pub_date': '2025-01-01', 'start_date': '2025-01-01',
         'end_date': None, 'traced_index_code': '000300.XSHG', 'traced_index_name': '沪深300'},
        {'code': '510310.XSHG', 'pub_date': '2025-01-01', 'start_date': '2025-01-01',
         'end_date': None, 'traced_index_code': '000300', 'traced_index_name': '沪深300'},
        {'code': '510500.XSHG', 'pub_date': '2025-01-01', 'start_date': '2025-01-01',
         'end_date': None, 'traced_index_code': '000510', 'traced_index_name': '中证A500'},
        {'code': '518880.XSHG', 'pub_date': '2025-01-01', 'start_date': '2025-01-01',
         'end_date': None, 'traced_index_code': None, 'traced_index_name': None},
        {'code': '511990.XSHG', 'pub_date': '2025-01-01', 'start_date': '2025-01-01',
         'end_date': None, 'traced_index_code': None, 'traced_index_name': None},
    ])
    money = {
        '510300.XSHG': pd.Series(2e8, index=sessions[-20:]),
        '510310.XSHG': pd.Series(5e7, index=sessions[-20:]),   # 同指数均额更低 → 淘汰
        '510500.XSHG': pd.Series(1e8, index=sessions[-20:]),   # 与 510300 高相关 → 淘汰
        '518880.XSHG': pd.Series(1.5e8, index=sessions[-20:]), # manual 黄金 → 保留
        '511990.XSHG': pd.Series(9e9, index=sessions[-20:]),   # 货币 → 淘汰
    }
    closes = {
        '510300.XSHG': to_price(r_base),
        '510310.XSHG': to_price(r_base),
        '510500.XSHG': to_price(r_clone),
        '518880.XSHG': to_price(r_gold),
        '511990.XSHG': pd.Series(100.0, index=sessions),
    }
    _setup_pool_world(w, secs, maps, money, closes)
    codes, stats = w.module.build_dynamic_pool(date(2026, 3, 31))
    assert codes == ['510300.XSHG', '518880.XSHG']
    assert stats['index_rep'] == 3
    assert stats['corr_dropped'] == 1
    assert stats['final'] == 2


def test_execute_trade_handles_current_data_without_get_and_skips_paused_or_limit(world):
    w = world
    w.module.g.strategy.pool_quarter = (2026, 2)
    w.module.g.strategy.etf_pool = ['A', 'B', 'C', 'D']
    w.module.g.strategy.calculate_momentum_score = lambda code, _: {
        'A': 0.04, 'B': 0.03, 'C': 0.02, 'D': 0.01}[code]

    quotes = CurrentDataLike({
        'A': types.SimpleNamespace(last_price=1.0, paused=False, high_limit=1.1),
        'B': types.SimpleNamespace(last_price=1.1, paused=False, high_limit=1.1),  # 涨停跳过买
        'C': types.SimpleNamespace(last_price=1.0, paused=True, high_limit=1.1),   # 停牌跳过排名
        'D': types.SimpleNamespace(last_price=1.0, paused=False, high_limit=1.1),
    })
    w.module.get_current_data = lambda: quotes
    orders = []
    w.module.order_target = lambda code, qty: orders.append(('target', code, qty))
    w.module.order = lambda code, qty: orders.append(('buy', code, qty))

    w.module.trade_handler(w.context)
    # C 停牌不入围 → targets=[A, B, D]；每只上限 10 万（扣万二佣金 99,900 份）；B 涨停不买
    assert orders == [('buy', 'A', 99900), ('buy', 'D', 99900)]
    assert not w.errors
