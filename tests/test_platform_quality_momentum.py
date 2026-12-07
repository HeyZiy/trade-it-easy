"""验证质量动量聚宽回测的资格、补位、成交与审计。"""
import sys
from pathlib import Path
from types import ModuleType

import pandas as pd
import pytest

from jq_fake import RotationStub


BASE = Path(__file__).resolve().parents[1] / 'research/studies/quality_momentum'


@pytest.fixture
def world(monkeypatch):
    # 安装桩会替换平台模块；使用monkeypatch恢复其他测试原有的模块。
    monkeypatch.setitem(sys.modules, 'jqdata', ModuleType('jqdata'))
    factors = ModuleType('jqfactor')
    monkeypatch.setitem(sys.modules, 'jqfactor', factors)
    cal = pd.bdate_range('2024-01-02', periods=360)

    def create():
        codes = ['600%03d.XSHG' % i for i in range(8)]
        closes = {c: pd.Series(10.0, index=cal) for c in codes}
        stub = RotationStub(cal, closes).install()
        stub.set_date_table(pd.DataFrame({
            'code': codes, 'inc_net_profit_year_on_year': [20.0] * len(codes),
            'inc_net_profit_to_shareholders_year_on_year': [20.0] * len(codes),
            'statDate': ['2024-03-31'] * len(codes), 'pubDate': ['2024-04-01'] * len(codes),
        }), table='indicator')
        stub.set_date_table(pd.DataFrame({
            'code': codes, 'pe_ratio': [20.0] * len(codes), 'pb_ratio': [3.0] * len(codes),
        }), table='valuation')

        def factor_values(securities, factors, end_date, count):
            assert pd.Timestamp(end_date) < stub.today
            assert factors == ['roe_ttm'] and count == 1
            return {'roe_ttm': pd.DataFrame({c: [.16] for c in securities},
                                             index=[pd.Timestamp(end_date)])}

        factors.get_factor_values = factor_values
        stub._module.get_industry = lambda securities, date: {
            c: {'sw_l1': {'industry_code': c, 'industry_name': c}} for c in securities}
        stub.quote_overrides = {}
        original_quotes = stub._module.get_current_data

        def quotes():
            cd = original_quotes()
            # 默认解除涨跌停，专门的受阻场景另行设置。
            for c in codes:
                cd[c].low_limit, cd[c].high_limit = 0.0, 1e9
                for field, value in stub.quote_overrides.get(c, {}).items():
                    setattr(cd[c], field, value)
            return cd

        stub._module.get_current_data = quotes

        def cancel(order):
            for oid, candidate in list(stub.live_orders.items()):
                if candidate is order:
                    del stub.live_orders[oid]
            return order

        stub._module.cancel_order = cancel
        stub._module.get_trades = lambda: {}
        stub.today = cal[270]
        stub.ctx.current_dt = cal[270] + pd.Timedelta(hours=9)
        mod = stub.load_script(BASE / 'pool_rotation_ma20.py')
        stub.initialize()
        return stub, mod, codes

    return create, cal


def start(world):
    create, calendar = world
    stub, strategy, codes = create()
    for code in codes:
        stub.quote_overrides[code] = {'low_limit': .01}
    return stub, strategy, codes, calendar


def test_volatility_filters_new_entries_and_existing_positions_drift(world):
    stub, strategy, codes, calendar = start(world)
    # 第一名在建仓前已有高波动；第二名在建仓后才出现同样的波动。
    stub.closes[codes[0]].loc[calendar[269]:] *= .65
    stub.closes[codes[1]].loc[calendar[270]:] *= .65
    # 第二名的首日信号用第 269 日收盘，新的波动到下一轮才进入日线窗口。
    stub.run_days(calendar[270:292])

    assert strategy._held(stub.ctx) == set(codes[1:7])
    assert [row[0] for row in stub.orders] == ['B'] * 6
    assert not stub.exports and not stub.records


def test_financial_exit_refills_only_after_full_sale(world):
    stub, strategy, codes, calendar = start(world)
    code = codes[0]
    stub.run_days(calendar[270:271])
    assert strategy._held(stub.ctx) == set(codes[:6])
    stub.date_tables['indicator'].loc[0, 'inc_net_profit_to_shareholders_year_on_year'] = 5.
    stub.sell_caps[code] = 100

    stub.run_days(calendar[271:272])
    assert strategy._held(stub.ctx) == set(codes[:6])
    assert stub.orders[-1][:3] == ('S', str(calendar[271].date()), code)
    assert code in stub.g.exit_pending

    stub.sell_caps.clear()
    stub.run_days(calendar[272:273])
    assert strategy._held(stub.ctx) == set(codes[1:7])
    assert [row[:3] for row in stub.orders[-2:]] == [
        ('S', str(calendar[272].date()), code),
        ('B', str(calendar[272].date()), codes[6]),
    ]


def test_confirmed_exit_survives_missing_entry_history(world):
    stub, strategy, codes, calendar = start(world)
    stub.run_days(calendar[270:271])
    stub.date_tables['indicator'].loc[0, 'inc_net_profit_to_shareholders_year_on_year'] = 5.
    history = strategy.history
    strategy.history = lambda *args, **kwargs: history(*args, **kwargs).iloc[:-1]

    stub.run_days(calendar[271:272])

    assert strategy._held(stub.ctx) == set(codes[1:6])
    assert stub.orders[-1][:3] == ('S', str(calendar[271].date()), codes[0])


def test_ma20_defers_new_entry_without_extending_top_six_or_selling_holdings(world):
    stub, strategy, codes, calendar = start(world)
    stub.closes[codes[0]].loc[calendar[269]] = 9.0
    stub.closes[codes[1]].loc[calendar[270]] = 9.0

    stub.run_days(calendar[270:271])
    assert strategy._held(stub.ctx) == set(codes[1:6])

    stub.run_days(calendar[271:272])
    assert strategy._held(stub.ctx) == set(codes[:6])
    assert [row[0] for row in stub.orders] == ['B'] * 6


def test_ma20_uses_visible_parent_growth_for_admission_and_exit(world):
    stub, strategy, codes, cal = start(world)
    finance = stub.date_tables['indicator']
    parent = 'inc_net_profit_to_shareholders_year_on_year'
    finance.loc[0, parent] = 9.9  # 合并同比达标，归母同比不达标。
    finance.loc[1, 'inc_net_profit_year_on_year'] = 9.9  # 反向对照。
    finance.loc[7, 'pubDate'] = str(cal[270].date())

    values = strategy._financials(cal[269], codes)
    assert values.loc[codes[:2], 'growth'].tolist() == [9.9, 20.0]
    assert values.loc[codes[4], ['roe', 'pe_ratio', 'pb_ratio']].tolist() == [16., 20., 3.]
    assert pd.isna(values.at[codes[7], 'growth'])
    stub.run_days(cal[270:271])
    assert strategy._held(stub.ctx) == set(codes[1:7])
    finance.loc[1, parent] = 10.0
    finance.loc[2, parent] = float('nan')
    stub.run_days(cal[271:272])
    assert codes[2] in strategy._held(stub.ctx)
    assert [(o[0], o[2]) for o in stub.orders[6:]] == [('S', codes[1]), ('B', codes[7])]


def test_account_five_factor_scores_match_joinquant_for_identical_inputs(world):
    from src.quality_pool import screener

    stub, _, codes, cal = start(world)
    strategy = stub.load_script(BASE / 'pool_rotation_five_factor.py')
    stocks = codes[:4]
    asof = cal[269]
    for code, rise in zip(stocks, [0.012, 0.006, 0.004, 0.004]):
        stub.closes[code] = pd.Series([10 + i * rise for i in range(len(cal))], index=cal)
    values = pd.DataFrame({'roe': [14., 30., 18., 18.], 'growth': [12., 40., 20., 20.],
                           'pe_used': [29., 12., 19., 19.], 'pb_ratio': [3., 1., 2., 2.]}, index=stocks)
    entries, platform = strategy._rank_entries(asof, set(stocks), values)
    names = {code: code.split('.')[0] for code in stocks}
    closes = pd.DataFrame({names[code]: stub.closes[code].loc[:asof].tail(253) for code in stocks})
    fundamentals = values.rename(index=names, columns={
        'roe': 'roe_ttm_pct', 'growth': 'np_yoy_pct', 'pb_ratio': 'pb'})

    ranked, local = screener.rank_pool(list(closes), closes, fundamentals)

    assert entries[0] == stocks[1] and local[names[stocks[0]]]['momentum'] > local[names[stocks[1]]]['momentum']
    assert ranked == [names[code] for code in entries]
    for code in stocks:
        assert local[names[code]] == pytest.approx({'momentum': platform[code]['momentum_pct'] / 100,
                                                   'entry_score': platform[code]['entry_score']})


def test_audit_exports_actual_fills_and_growth_decisions(world):
    from io import StringIO
    from types import SimpleNamespace

    stub, strategy, codes, cal = start(world)
    finance = stub.date_tables['indicator']
    finance.loc[0, 'inc_net_profit_to_shareholders_year_on_year'] = 5.
    finance.loc[6, 'inc_net_profit_year_on_year'] = 5.

    def fills():
        assert all(order.security != codes[0] for order in stub.daily_orders.values())
        order_id = next(iter(stub.daily_orders))
        order = stub.daily_orders[order_id]
        return {i: SimpleNamespace(order_id=order_id, time=stub.today + pd.Timedelta(minutes=i),
                                   amount=100, price=order.price + i / 10) for i in (1, 2)}

    strategy.get_trades = fills
    stub.run_days(cal[270:271])
    assert strategy._held(stub.ctx) == set(codes[1:7])
    strategy.on_strategy_end(stub.ctx)

    def table(kind):
        return pd.read_csv(StringIO(stub.exports['quality_momentum_' + kind + '.csv']))

    decisions = table('decisions').set_index('code')
    assert codes[0] not in decisions.index
    assert decisions.at[codes[6], 'decision'] == 'buy_plan'
    assert decisions.at[codes[6], 'parent_yoy'] == 20.
    trades = table('trades')
    assert trades.code.tolist() == [codes[1], codes[1]]
    assert trades.price.tolist() == [10.1, 10.2]
    assert trades.shares.tolist() == [100, 100]
    assert table('equity').equity.tolist() == [stub.portfolio.total_value]
