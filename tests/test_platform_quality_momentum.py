"""验证质量动量聚宽回测的资格、补位、成交与审计。"""
import sys
from pathlib import Path
from types import ModuleType

import pandas as pd
import pytest

from jq_fake import RotationStub


BASE = Path(__file__).resolve().parents[1] / 'research/studies/quality_momentum/jq'
HISTORY = BASE / 'history'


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
        mod = stub.load_script(HISTORY / 'pool_rotation_ma20.py')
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
    strategy = stub.load_script(BASE / 'pool_rotation_adjusted_v1_2.py')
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
        'roe': 'roe_deduct_ttm_pct', 'growth': 'adjusted_yoy_pct', 'pb_ratio': 'pb'})

    ranked, local = screener.rank_pool(list(closes), closes, fundamentals)

    assert entries[0] == stocks[1] and local[names[stocks[0]]]['momentum'] > local[names[stocks[1]]]['momentum']
    assert ranked == [names[code] for code in entries]
    for code in stocks:
        assert local[names[code]] == pytest.approx({'momentum': platform[code]['momentum_pct'] / 100,
                                                   'entry_score': platform[code]['entry_score']})


def test_v1_2_risk_momentum_uses_same_window_and_keeps_vol60_gate(world):
    from io import StringIO

    stub, _, codes, cal = start(world)
    jump, steady, flat, blocked = codes[:4]
    stocks = {jump, steady, flat, blocked}
    asof = cal[269]
    stub.closes[jump].loc[cal[80]:] *= 1.4
    stub.closes[steady] = pd.Series([10 + i * .01 for i in range(len(cal))], index=cal)
    stub.closes[steady].loc[cal[260]:] *= 1.04  # 只影响近期波动率和均线
    stub.closes[blocked].loc[asof:] *= 1.4
    values = pd.DataFrame(dict(roe=16., growth=20., pe_used=12., pb_ratio=2.), index=codes[:4])
    baseline = stub.load_script(BASE / 'pool_rotation_adjusted_v1_2.py')
    original, raw = baseline._rank_entries(asof, stocks, values)
    assert original == [jump, steady, flat]

    strategy = stub.load_script(BASE / 'pool_rotation_adjusted_v1_2_risk_momentum.py')
    stub.initialize()
    entries, ranks = strategy._rank_entries(asof, stocks, values)
    assert entries == [steady, jump, flat]
    assert set(ranks) == set(raw)
    for code in entries:
        for key in ('momentum_pct', 'vol60', 'ma20_pass', 'roe_score', 'growth_score', 'pe_score', 'pb_score'):
            assert ranks[code][key] == raw[code][key]
    assert ranks[flat]['risk_momentum'] == 0.
    assert ranks[steady]['momentum_score'] == 100.
    window = stub.closes[steady].loc[cal[17]:cal[248]]
    vol = window.pct_change().std() * 250 ** .5 * 100
    expected = (window.iloc[-1] / window.iloc[0] - 1) * 100 / vol
    stub.g.last_signal_day = cal[270]
    strategy._audit_decisions(asof, set(), stocks, {}, values, ranks)
    strategy.on_strategy_end(stub.ctx)
    prefix = 'quality_momentum_adjusted_v1_2_risk_momentum_'
    assert set(stub.exports) == {prefix + kind + '.csv' for kind in strategy.AUDIT_COLUMNS}
    rows = pd.read_csv(StringIO(stub.exports[prefix + 'decisions.csv'])).set_index('code')
    assert rows.at[steady, 'momentum_vol_pct'] == pytest.approx(vol)
    assert rows.at[steady, 'risk_momentum'] == pytest.approx(expected)
    assert rows.at[steady, 'momentum_rank'] == 1
    assert rows.at[steady, 'decision'] == 'skip'

    # 盈利和增长两项抵消动量的两倍权重，综合分同分时仍优先风险调整动量。
    values.loc[jump, ['roe', 'growth']] = [22., 40.]
    tied, scores = strategy._rank_entries(asof, {jump, steady}, values)
    assert scores[jump]['entry_score'] == scores[steady]['entry_score']
    assert tied == [steady, jump]


def test_hybrid_fixed_scores_and_relative_momentum(world):
    stub, _, codes, _ = start(world)
    strategy = stub.load_script(BASE / 'pool_rotation_adjusted_v1_2_hybrid.py')
    stocks = codes[:4]
    market = pd.Series([0., 10., 10., 20.], index=stocks)
    values = pd.DataFrame(dict(roe=[12., 17.5, 25., 40.], growth=[10., 20., 50., 900.],
                               pe_used=[30., 20., 15., 8.], pb_ratio=[5., 3., 2., .6]), index=stocks)
    scores = strategy._hybrid_scores(market, values)
    assert scores.momentum_score.tolist() == [0., 50., 50., 100.]
    assert scores.roe_score.tolist() == [0., 37.5, 75., 100.]
    assert scores.growth_score.tolist() == [0., 37.5, 75., 100.]
    assert scores.pe_score.tolist() == pytest.approx([0., 25., 50., 100.])
    assert scores.pb_score.tolist() == [0., 50., 75., 100.]
    assert scores.entry_score.tolist() == pytest.approx([0., 250 / 6, 375 / 6, 100.])
    single = strategy._hybrid_scores(market.iloc[-1:], values.iloc[-1:]).iloc[0]
    assert single.momentum_score == 50.
    assert single.entry_score == pytest.approx(500 / 6)


def test_hybrid_market_reference_is_independent_of_entry_filters(world):
    from io import StringIO

    stub, strategy, codes, cal, _ = adjusted_world(world, '1_2_hybrid')
    a, b, c, paused, volatile, weak, incomplete, outside = codes
    strategy.MARKET_BATCH_SIZE = 3
    for code, price in zip(codes, [13., 11., 12., 14., 15., 10., 17., 16.]):
        stub.closes[code].loc[cal[100]:] = price
    stub.quote_overrides[paused]['paused'] = True
    stub.closes[volatile].loc[cal[269]] = 23.
    stub.closes[weak].loc[cal[269]] = 9.9
    stub.closes[incomplete].loc[cal[100]] = float('nan')
    universe = set(codes)
    pool = universe - {outside}
    values = pd.DataFrame(dict(roe=20., growth=25., pe_used=15., pb_ratio=3.), index=codes)
    asof = cal[269]
    entries, ranks = strategy._rank_entries(asof, pool, values, universe)
    assert entries == [a, c, b]
    assert set(ranks) == {a, b, c, weak}
    assert not ranks[weak]['ma20_pass']
    assert ranks[a]['momentum_pct'] == pytest.approx(30.)
    assert ranks[a]['momentum_score'] == pytest.approx(50.)
    assert ranks[b]['momentum_score'] == pytest.approx(100 / 6)
    # 将动量处在 A、B 之间的 C 移出质量池，A、B 的五项分数及综合分均应不变。
    reduced, pair = strategy._rank_entries(asof, {a, b}, values, universe)
    assert reduced == [a, b]
    for code in reduced:
        for field in [*strategy.SCORE_WEIGHTS, 'entry_score']:
            assert pair[code][field] == ranks[code][field]

    stub.g.last_signal_day = cal[270]
    strategy._audit_decisions(asof, set(), pool, {}, values, ranks)
    strategy.on_strategy_end(stub.ctx)
    prefix = 'quality_momentum_adjusted_v1_2_hybrid_'
    assert set(stub.exports) == {prefix + kind + '.csv' for kind in strategy.AUDIT_COLUMNS}
    rows = pd.read_csv(StringIO(stub.exports[prefix + 'decisions.csv'])).set_index('code')
    assert rows.at[a, 'momentum_rank'] == 1
    assert rows.at[a, 'momentum_market_rank'] == 4
    assert rows.at[a, 'momentum_market_n'] == 7
    assert rows.at[a, 'entry_score'] == pytest.approx(50.)
    assert rows.at[weak, 'reason'] == 'ma20'


def test_hybrid_rejects_incomplete_reference_batch(world):
    stub, strategy, codes, cal, _ = adjusted_world(world, '1_2_hybrid')
    strategy.MARKET_BATCH_SIZE = 4
    history = strategy.history

    def truncated(*args, **kwargs):
        block = history(*args, **kwargs)
        return block.iloc[:-1] if codes[-1] in block else block

    strategy.history = truncated
    with pytest.raises(ValueError, match='cutoff mismatch'):
        strategy._market_momentum(cal[269], set(codes), {codes[0]})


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

@pytest.mark.parametrize('version,expected', [(0, 100), (1, 0), (2, 50)])
def test_industry_valuation_rank_and_export(world, tmp_path, version, expected):
    stub, _, codes, cal = start(world)
    script = HISTORY / 'pool_rotation_five_factor.py'
    path = tmp_path / ('industry_v%d.py' % version)
    path.write_text(script.read_text(encoding='utf8').replace(
        'VALUATION_VERSION = 0', 'VALUATION_VERSION = %d' % version), encoding='utf8')
    strategy = stub.load_script(path)
    stub.initialize()
    a, b = codes[:2]
    values = pd.DataFrame({'roe': [16., 16.], 'growth': [20., 20.],
                           'pe_used': [10., 20.], 'pb_ratio': [1., 2.]}, index=[a, b])
    # A 绝对便宜，但两项都是同行中位数的两倍。B 两项都只有同行的一半。
    peers = pd.DataFrame({
        'pe_used': [10.] + [5.] * 14 + [20.] + [40.] * 14,
        'pb_ratio': [1.] + [.5] * 14 + [2.] + [4.] * 14,
        'sw_l1': ['X'] * 30, 'sw_l2': ['A'] * 15 + ['B'] * 15,
    }, index=[a] + list(range(14)) + [b] + list(range(14, 28)))
    if version:
        strategy._peer_snapshot = lambda asof, values: peers
    entries, ranks = strategy._rank_entries(cal[269], {a, b}, values)
    assert ranks[a]['pe_score'] == ranks[a]['pb_score'] == expected
    assert ranks[a]['entry_score'] == pytest.approx((200 + 2 * expected) / 6)
    assert entries == ([b, a] if version == 1 else [a, b])
    strategy.g.last_signal_day = cal[270]
    strategy._audit_decisions(cal[269], set(), {a, b}, {}, values, ranks)
    strategy._audit_entry(cal[270], a, 'buy')
    row = dict(zip(strategy.AUDIT_COLUMNS['decisions'],
                   strategy.g.audit_decisions[cal[270].date(), a], strict=True))
    assert row['decision'] == 'buy'
    if version:
        assert row['pe_premium'] == 1 and row['pb_count'] == 15
        assert row['pe_absolute_score'] == 100 and row['pe_relative_score'] == 0
        assert strategy.OUTPUT_PREFIX.endswith('industry_v%d' % version)
        peers.loc[0, 'pe_used'] = -1
        peers.loc[1, 'pb_ratio'] = float('inf')
        peers.loc[1, 'sw_l1'] = None
        _, ranks = strategy._rank_entries(cal[269], {a, b}, values)
        assert ranks[a]['pe_level'] == 'sw_l1' and ranks[a]['pe_count'] == 28
        assert ranks[a]['pb_level'] == 'sw_l1' and ranks[a]['pb_count'] == 29
        assert ranks[b]['pe_level'] == 'sw_l2'
        peers['sw_l1'] = None
        _, ranks = strategy._rank_entries(cal[269], {a, b}, values)
        assert pd.isna(ranks[a]['pe_premium']) and ranks[a]['pe_score'] == 100


def test_peer_snapshot_asof_and_profit_basis(world):
    stub, _, codes, cal = start(world)
    strategy = stub.load_script(HISTORY / 'pool_rotation_five_factor.py')
    asof = cal[269]
    a, b, c = codes[:3]
    extra = '300001.XSHE'
    values = pd.DataFrame({
        'market_cap': [100.] * 3, 'report_period': [cal[240]] * 3,
        'pe_ratio': [10., 11., 12.], 'pb_ratio': [1., 2., 3.],
        'pe_used': [15., None, None],
    }, index=[a, b, c])

    def universe(types, date):
        assert date == asof
        return pd.DataFrame(index=[a, b, c, extra])

    def financials(date, stocks, peers_only):
        assert date == asof and stocks == [extra] and peers_only
        return values.loc[[b]].drop(columns='pe_used').rename(index={b: extra})

    def normal(date, stocks):
        assert date == asof and set(stocks.index) == {b, c, extra}
        return pd.Series({b: -5., c: float('nan'), extra: 40.})

    def industries(stocks, date):
        assert date == asof and set(stocks) == {a, b, c, extra}
        return {s: {'sw_l1': {'industry_code': 'X'}, 'sw_l2': {'industry_code': 'Y'}}
                for s in stocks}

    strategy.get_all_securities = universe
    strategy._financials = financials
    strategy._normalized_pe = normal
    strategy.get_industry = industries
    peers = strategy._peer_snapshot(asof, values)
    assert peers.pe_used.to_dict() == {a: 15., b: -5., c: 12., extra: 40.}
    assert pd.isna(values.at[b, 'pe_used'])


def test_history_gate_refill_and_cutoff(world, tmp_path):
    stub, _, codes, cal = start(world)
    path = tmp_path / 'history.py'
    path.write_text((HISTORY / 'pool_rotation_five_factor.py').read_text(encoding='utf8').replace(
        'VALUATION_VERSION = 0', 'VALUATION_VERSION = 3'), encoding='utf8')
    strategy = stub.load_script(path)
    stub.initialize()
    asof = cal[269]
    calendar = strategy.get_trade_days
    strategy.get_trade_days = lambda end_date, count: (
        pd.bdate_range(end=end_date, periods=count) if count == 1300 else calendar(end_date=end_date, count=count))
    calls = []

    def snapshot(day):
        calls.append(day)
        if day == asof.date():
            return pd.Series([20., 60., 30., 40., 50.], index=codes[:5])
        assert day < asof.replace(day=1).date()
        # First two at historical highs, third exactly 90%, fourth only 35 samples.
        return pd.Series([15., 5., 35. if len(calls) <= 6 else 20.,
                          10. if len(calls) <= 35 else None, 50.], index=codes[:5])

    values = pd.DataFrame(dict(roe=16., growth=20., pe_used=15., pb_ratio=2.,
                               normalized_pe=15., pe_ratio=15., entry_without_pe=True), index=codes)
    strategy._quality = lambda *args: (set(codes), {}, values)
    strategy.get_fundamentals = lambda q, date: snapshot(date).rename('pe_ratio').rename_axis('code').reset_index()
    strategy.on_signal(stub.ctx)
    assert len(set(calls)) == 61 and calls[-1] == asof.date(), stub.logs
    assert strategy.OUTPUT_PREFIX.endswith('history_v3')

    def row(i):
        return dict(zip(strategy.AUDIT_COLUMNS['decisions'],
                        strategy.g.audit_decisions[cal[270].date(), codes[i]], strict=True))

    assert row(0)['pe_history_pct'] == 1
    assert row(0)['pe_blocked'] and row(0)['reason'] == 'history_pe'
    assert row(1)['reason'] == 'history_pe'
    assert row(2)['pe_history_pct'] == .9 and not row(2)['pe_blocked']
    assert row(3)['pe_months'] == 35 and pd.isna(row(3)['pe_history_pct'])
    assert row(4)['pe_history_pct'] == .5
    assert strategy.g.entry_plan[1] == codes[2:]
    calls.clear()
    strategy._history_filter(asof, codes, {c: {} for c in codes})
    assert calls == [asof.date()]


def adjusted_world(world, version):
    stub, _, codes, cal = start(world)
    folder = BASE if str(version).startswith('1_2') else HISTORY
    strategy = stub.load_script(folder / f'pool_rotation_adjusted_v{version}.py')
    stub.initialize()
    stub.date_tables['valuation']['market_cap'] = 1.
    strategy.income = type(stub._module.indicator)('income')
    strategy._update_paths = lambda *args: None
    amounts = dict.fromkeys(codes, 120.)

    def history(batch, fields, watch_date, count, interval, stat_by_year):
        assert watch_date == cal[cal.get_loc(stub.today) - 1].date()
        assert interval == ('1y' if stat_by_year else '1q')
        if fields[0]._table == 'indicator':
            assert count == 5 and not stat_by_year
            return pd.DataFrame([
                (code, period, pub, value)
                for code in batch
                for period, pub, value in [('2024-03-31', '2024-04-01', amounts[code]),
                                           ('2023-03-31', '2023-04-01', 100.)]
            ], columns=['code', 'statDate', 'pubDate', 'adjusted_profit'])
        dates = (['2021-12-31', '2022-12-31', '2023-12-31'] if stat_by_year else
                 ['2023-06-30', '2023-09-30', '2023-12-31', '2024-03-31'])
        assert count == len(dates)
        return pd.DataFrame([
            (code, period, '2024-04-01', 10e6, 2e6) for code in batch for period in dates
        ], columns=['code', 'statDate', 'pubDate', 'total_operating_revenue', 'np_parent_company_owners'])

    strategy.get_history_fundamentals = history
    return stub, strategy, codes, cal, amounts


def test_adjusted_v1_replaces_filter_score_and_exit(world):
    stub, strategy, codes, cal, amounts = adjusted_world(world, 1)
    a, b, c = codes[:3]
    stub.date_tables['indicator'].loc[0, strategy.GROWTH_FIELD] = -5.
    amounts.update({a: 150., b: 110., c: None})
    stub.run_days(cal[270:271])
    assert strategy._held(stub.ctx) == {a, *codes[3:]}, stub.logs
    row = dict(zip(strategy.AUDIT_COLUMNS['decisions'],
                   stub.g.audit_decisions[cal[270].date(), a], strict=True))
    assert (row['parent_yoy'], row['adjusted_yoy'], row['growth_score']) == (-5., 50., 100.)
    assert row['pe_used'] == pytest.approx(12.5)
    amounts.update({a: None, b: 125.})
    stub.run_days(cal[271:272])
    assert a in strategy._held(stub.ctx) and not stub.g.exit_pending
    amounts[a] = 110.
    stub.run_days(cal[272:273])
    assert strategy._held(stub.ctx) == {b, *codes[3:]}
    assert stub.g.audit_decisions[cal[272].date(), a][-2:] == ('sell_plan', 'adjusted_growth_low')
    strategy.on_strategy_end(stub.ctx)
    assert 'quality_momentum_adjusted_v1_adjusted_coverage.csv' in stub.exports
    assert not stub.g.audit_errors


@pytest.mark.parametrize('version', [2, 4])
def test_adjusted_floor_gates_only_new_entries_after_ranking(world, version):
    stub, strategy, codes, cal, amounts = adjusted_world(world, version)
    a, b, c = codes[:3]
    stub.date_tables['indicator'].loc[:2, strategy.GROWTH_FIELD] = [90., 80., 70.]
    amounts.update({a: 100., b: None, c: 101.})
    stub.run_days(cal[270:271])
    assert strategy._held(stub.ctx) == set(codes[2:]), stub.logs

    def decision(code):
        return dict(zip(strategy.AUDIT_COLUMNS['decisions'],
                        stub.g.audit_decisions[cal[270].date(), code], strict=True))

    assert decision(a)['reason'] == 'adjusted_nonpositive'
    assert decision(b)['reason'] == 'adjusted_missing'
    assert decision(c)['score_rank'] == 3 and decision(c)['decision'] == 'buy_plan'
    if version == 4:
        assert decision(c)['growth_score'] is None and decision(c)['parent_yoy'] == 70.
    amounts.update({a: 105., c: 80.})
    stub.run_days(cal[271:272])
    assert c in strategy._held(stub.ctx) and len(stub.g.audit_rows['adjusted_coverage']) == 1
    stub.date_tables['indicator'].loc[2, strategy.GROWTH_FIELD] = 10.
    stub.run_days(cal[272:273])
    assert strategy._held(stub.ctx) == {a, *codes[3:]}
    assert stub.g.audit_decisions[cal[272].date(), c][-1] == 'profit_growth_low'
    strategy.on_strategy_end(stub.ctx)
    assert f'quality_momentum_adjusted_v{version}_decisions.csv' in stub.exports
    assert not stub.g.audit_errors


def test_adjusted_v5_swaps_primary_exit_and_entry_floor(world):
    stub, strategy, codes, cal, amounts = adjusted_world(world, 5)
    a, b, c = codes[:3]
    parent = stub.date_tables['indicator']
    parent.loc[:2, strategy.GROWTH_FIELD] = [0., float('nan'), 8.]
    amounts[c] = 125.
    stub.run_days(cal[270:271])
    assert strategy._held(stub.ctx) == set(codes[2:]), stub.logs

    def decision(code):
        return dict(zip(strategy.AUDIT_COLUMNS['decisions'],
                        stub.g.audit_decisions[cal[270].date(), code], strict=True))

    assert decision(a)['reason'] == 'parent_nonpositive'
    assert decision(b)['reason'] == 'parent_missing'
    row = decision(c)
    assert (row['score_rank'], row['decision'], row['growth_score']) == (3, 'buy_plan', None)
    assert (row['parent_yoy'], row['adjusted_yoy']) == (8., 25.)

    # 归母在 0% 至 10% 之间、转负、缺失均不会触发持仓退出。
    stub.run_days(cal[271:272])
    parent.loc[2, strategy.GROWTH_FIELD] = -5.
    stub.run_days(cal[272:273])
    parent.loc[2, strategy.GROWTH_FIELD] = float('nan')
    amounts[c] = None
    stub.run_days(cal[273:274])
    assert c in strategy._held(stub.ctx) and not stub.g.exit_pending
    assert len(stub.orders) == 6

    parent.loc[:2, strategy.GROWTH_FIELD] = [1., 30., 50.]
    amounts.update({a: None, b: 111., c: 110.})
    stub.run_days(cal[274:275])
    assert strategy._held(stub.ctx) == {b, *codes[3:]}
    assert stub.g.audit_decisions[cal[274].date(), c][-2:] == ('sell_plan', 'adjusted_growth_low')
    strategy.on_strategy_end(stub.ctx)
    assert 'quality_momentum_adjusted_v5_decisions.csv' in stub.exports
    assert not stub.g.audit_errors


@pytest.mark.parametrize('version', [4, 5])
def test_adjusted_equal_groups_ignore_growth_after_qualification(world, version):
    stub, strategy, codes, cal, _ = adjusted_world(world, version)
    a, b, c = codes[:3]
    stub.closes[b].loc[cal[150]:] *= 1.1
    values = pd.DataFrame(dict(roe=[25., 16., 17.], growth=[11., 50., 500.],
                               pe_used=[15., 20., 10.], pb_ratio=[2., 1., 3.]), index=[a, b, c])
    entries, ranks = strategy._rank_entries(cal[269], {a, b, c}, values)
    assert entries == [a, b, c]
    for code, score in [(a, 350 / 6), (b, 300 / 6), (c, 250 / 6)]:
        assert ranks[code]['entry_score'] == pytest.approx(score)
    values['growth'] = [500., 11., 50.]
    assert strategy._rank_entries(cal[269], {a, b, c}, values) == (entries, ranks)


def test_adjusted_v1_1_requires_positive_profit_for_entry_and_hold(world):
    stub, strategy, codes, cal, _ = adjusted_world(world, '1_1')
    a, b, c = codes[:3]
    history = strategy.get_history_fundamentals
    amounts = {code: (120., 100.) for code in codes}
    amounts.update({a: (-50., -100.), b: (150., 100.), c: (120., 100.)})

    def custom_history(batch, fields, watch_date, count, interval, stat_by_year):
        if fields[0]._table == 'indicator':
            assert count == 5 and not stat_by_year
            return pd.DataFrame([
                (code, period, pub, value)
                for code in batch
                for period, pub, value in [
                    ('2024-03-31', '2024-04-01', amounts[code][0]),
                    ('2023-03-31', '2023-04-01', amounts[code][1]),
                ]
            ], columns=['code', 'statDate', 'pubDate', 'adjusted_profit'])
        return history(batch, fields, watch_date, count, interval, stat_by_year)

    strategy.get_history_fundamentals = custom_history
    stub.run_days(cal[270:271])
    assert strategy._held(stub.ctx) == {b, c, *codes[3:7]}, stub.logs
    passed, failed, values = strategy._quality(cal[269], set(codes), set(codes), set())
    assert a not in passed
    assert 'adjusted_profit_nonpos' in failed[a]
    assert (values.loc[a, 'growth'], values.loc[a, 'adjusted_profit']) == (50., -50.)

    amounts[codes[3]] = (-50., -100.)
    stub.run_days(cal[271:272])
    assert codes[3] not in strategy._held(stub.ctx)
    assert 'adjusted_profit_nonpos' in stub.g.audit_decisions[cal[271].date(), codes[3]][-1]
    strategy.on_strategy_end(stub.ctx)
    assert 'quality_momentum_adjusted_v1_1_decisions.csv' in stub.exports
    assert 'quality_momentum_adjusted_v1_1_adjusted_coverage.csv' in stub.exports
    assert not stub.g.audit_errors


@pytest.mark.parametrize('version', ['1_2', '1_2_risk_momentum', '1_2_hybrid'])
def test_adjusted_v1_2_deduct_roe_controls_entry_and_exit(world, version):
    stub, strategy, codes, cal, _ = adjusted_world(world, version)
    low, edge, added, unknown, no_parent, kept, st, high_pb = codes
    stub.date_tables['valuation']['pb_ratio'] = 2.  # 归母权益 5000 万
    stub.date_tables['valuation'].loc[7, 'pb_ratio'] = 5.
    stub.quote_overrides[st]['is_st'] = True
    parent = dict.fromkeys(codes, .16)
    parent.update({added: .10, no_parent: None})

    def factors(securities, factors, end_date, count):
        return {'roe_ttm': pd.DataFrame([{c: parent[c] for c in securities}],
                                        index=[pd.Timestamp(end_date)])}

    strategy.get_factor_values = factors
    history = strategy.get_history_fundamentals
    # 最新季同比均为正且超过 10%。只改变 TTM 利润，缺一期时仍能算同比。
    quarterly = dict.fromkeys(codes, 2e6)
    quarterly.update({low: 1e6, edge: 1.5e6})
    missing = {unknown}

    def custom_history(batch, fields, watch_date, count, interval, stat_by_year):
        if fields[0]._table != 'indicator':
            return history(batch, fields, watch_date, count, interval, stat_by_year)
        return pd.DataFrame([
            (code, period, '2024-04-01', .8e6 if period == '2023-03-31' else quarterly[code])
            for code in batch
            for period in ['2023-03-31', '2023-06-30', '2023-09-30', '2023-12-31', '2024-03-31']
            if not (code in missing and period == '2023-09-30')
        ], columns=['code', 'statDate', 'pubDate', 'adjusted_profit'])

    strategy.get_history_fundamentals = custom_history
    stub.g.last_signal_day = cal[269]
    passed, failed, values = strategy._quality(cal[269], set(codes), set(codes), set())
    assert passed == {added, no_parent, kept}
    assert passed.isdisjoint(failed)
    assert failed[low] == failed[edge] == 'roe_low'
    assert unknown not in failed and pd.isna(values.at[unknown, 'roe'])
    assert failed[st] == 'st' and failed[high_pb] == 'pb_high'

    stub.run_days(cal[270:271])
    assert strategy._held(stub.ctx) == passed, stub.logs
    coverage = dict(zip(strategy.AUDIT_COLUMNS['roe_coverage'], stub.g.audit_rows['roe_coverage'][0]))
    assert (coverage['parent_ok'], coverage['deduct_ok'], coverage['deduct_missing']) == (4, 3, 1)
    assert (coverage['dropped'], coverage['added']) == (3, 2)

    quarterly[added] = 1.5e6
    missing.add(kept)
    stub.run_days(cal[271:272])
    assert strategy._held(stub.ctx) == {kept, no_parent}
    assert stub.g.audit_decisions[cal[271].date(), added][-2:] == ('sell_plan', 'roe_low')
    assert not stub.g.audit_errors


@pytest.mark.parametrize('version', [1, '1_1', 2, 4, 5])
def test_adjusted_exact_period_visibility_and_base(world, version):
    stub, strategy, codes, cal, _ = adjusted_world(world, version)
    stub.g.last_signal_day = cal[270]
    rows = []
    for code, prior in zip(codes, [-100., 0., 100., 100., 100.]):
        rows.append((code, '2023q1', '2023-04-01', prior))
        rows.append((code, '2024q1', '2024-04-01', -80.))
    rows[5] = (codes[2], '2024q1', str(cal[270].date()), 200.)
    rows[6] = (codes[3], '2022q4', '2023-02-01', 100.)
    rows.append((codes[4], '2024q1', '2024-04-01', 150.))
    strategy.get_history_fundamentals = lambda *a, **kw: pd.DataFrame(
        rows, columns=['code', 'statDate', 'pubDate', 'adjusted_profit'])
    reports = pd.Series(pd.Timestamp('2024-03-31'), index=codes[:5])
    growth = strategy._adjusted_growth(cal[269], reports, 'test')
    assert growth.dropna().to_dict() == {codes[0]: 20.}
