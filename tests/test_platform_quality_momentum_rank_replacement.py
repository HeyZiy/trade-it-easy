import sys
from io import StringIO
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pandas as pd
import pytest

from jq_fake import RotationStub


SCRIPT = (Path(__file__).resolve().parents[1] / 'research/studies/quality_momentum/jq/history'
          / 'pool_rotation_rank_replacement.py')
FIVE_FACTOR_SCRIPT = SCRIPT.with_name('pool_rotation_five_factor.py')
NO_GATES_SCRIPT = SCRIPT.with_name('pool_rotation_no_gates.py')
GROWTH = 'inc_net_profit_to_shareholders_year_on_year'
REVENUE = 'total_operating_revenue'
PROFIT = 'np_parent_company_owners'


@pytest.fixture
def world(monkeypatch, request):
    monkeypatch.setitem(sys.modules, 'jqdata', ModuleType('jqdata'))
    factors = ModuleType('jqfactor')
    monkeypatch.setitem(sys.modules, 'jqfactor', factors)
    calendar = pd.bdate_range('2024-01-02', periods=280)
    codes = ['600%03d.XSHG' % i for i in range(16)]
    stub = RotationStub(calendar, {code: pd.Series(10.0, index=calendar) for code in codes}).install()
    stub.set_date_table(pd.DataFrame({
        'code': codes, GROWTH: [30.0] * 6 + [5.0] * 10,
        'statDate': '2024q3', 'pubDate': '2024-10-25',
    }, index=codes), table='indicator')
    stub.set_date_table(pd.DataFrame({
        'code': codes, 'market_cap': 80., 'pe_ratio': 25., 'pb_ratio': 3.,
    }, index=codes), table='valuation')
    stub.profits, stub.publications, stub.sectors, stub.quote_overrides = {}, {}, {}, {}

    def factor_values(securities, factors, end_date, count):
        assert pd.Timestamp(end_date) < stub.today
        assert factors == ['roe_ttm'] and count == 1
        return {'roe_ttm': pd.DataFrame(.16, index=[pd.Timestamp(end_date)], columns=securities)}

    quarters = pd.period_range('2023q2', '2024q3', freq='Q')

    def income_history(securities, fields, watch_date, count, interval, stat_by_year):
        assert watch_date == calendar[calendar.get_loc(stub.today) - 1].date()
        if stat_by_year:
            assert (count, interval, fields) == (3, '1y', ['statDate', 'pubDate', REVENUE, PROFIT])
            return pd.DataFrame([
                {'code': code, 'statDate': str(year), 'pubDate': '%d-03-15' % (year + 1),
                 REVENUE: 4e9, PROFIT: 4e8} for code in securities for year in (2021, 2022, 2023)
            ])
        assert interval == '1q'
        assert (count, fields) in [(4, ['statDate', 'pubDate', REVENUE]), (6, ['statDate', 'pubDate', PROFIT])]
        out = []
        for code in securities:
            for quarter in quarters[-count:]:
                key = code, str(quarter)
                end = quarter.end_time.normalize()
                amount = stub.profits.get(key, 120 if quarter.year == 2024 else 100)
                publication = stub.publications.get(key, end + pd.Timedelta(days=25))
                row = {REVENUE: 1e9, PROFIT: amount * 1e6, 'statDate': end, 'pubDate': publication}
                out.append(dict(code=code, **{field: row[field] for field in fields}))
        return pd.DataFrame(out)

    def industries(securities, date):
        assert pd.Timestamp(date) < stub.today
        return {code: {'sw_l1': {'industry_code': stub.sectors.get(code, code)}} for code in securities}

    get_quotes = stub._module.get_current_data

    def quotes():
        snapshot = get_quotes()
        for code, updates in stub.quote_overrides.items():
            for field, value in updates.items():
                setattr(snapshot[code], field, value)
        return snapshot

    def trades():
        return {oid: SimpleNamespace(order_id=oid, time=stub.ctx.current_dt, amount=order.filled,
                                     price=order.price) for oid, order in stub.daily_orders.items()}

    def close_snapshot(securities, end_date, count, **kwargs):
        assert count == 1 and pd.Timestamp(end_date) == stub.today
        return pd.DataFrame({code: [stub.closes[code].at[stub.today]] for code in securities}, index=[stub.today])

    factors.get_factor_values = factor_values
    stub._module.income = SimpleNamespace(**{field: field for field in ['statDate', 'pubDate', REVENUE, PROFIT]})
    stub._module.get_history_fundamentals = income_history
    stub._module.get_current_data = quotes
    stub._module.get_industry = industries
    stub._module.get_trades = trades
    stub._module.get_price = close_snapshot
    stub.today = calendar[270]
    stub.ctx.current_dt = stub.today
    strategy = stub.load_script(getattr(request, 'param', SCRIPT))
    stub.initialize()
    return stub, strategy, codes, calendar[270:]


def decision(stub, strategy, day, code):
    columns = strategy.AUDIT_COLUMNS['decisions']
    if hasattr(stub.g, 'audit_decisions'):
        row = stub.g.audit_decisions[day.date(), code]
    else:
        rows = stub.g.audit_rows['decisions']
        row = next(row for row in rows if row[0] == day.date() and row[2] == code)
    return dict(zip(columns, row))


def orders_on(stub, day):
    return [(side, code) for side, date, code, _, _ in stub.orders if date == str(day.date())]


def test_daily_ranking_protects_twelfth_and_swaps_thirteenth(world):
    stub, strategy, codes, days = world
    old, new = codes[5], codes[12]
    stub.sectors.update({codes[0]: 'shared', old: 'shared', new: 'shared'})
    stub.run_days(days[:1])
    assert strategy._held(stub.ctx) == set(codes[:6])

    financials = stub.date_tables['indicator']
    financials.loc[old, GROWTH] = 8.
    stub.profits[old, '2024Q3'] = 108
    financials.loc[codes[6:12], GROWTH] = 40.
    stub.run_days(days[1:2])
    retained = decision(stub, strategy, days[1], old)
    assert (retained['parent_yoy'], retained['score_rank'], retained['pe_used']) == (8., 12, 20.)
    assert retained['reason'] == 'within_hold_rank'
    assert orders_on(stub, days[1]) == []

    financials.loc[new, GROWTH] = 50.
    stub.run_days(days[2:3])
    assert orders_on(stub, days[2]) == [('S', old), ('B', new)]
    assert strategy._held(stub.ctx) == set(codes[:5]) | {new}
    exited = decision(stub, strategy, days[2], old)
    entered = decision(stub, strategy, days[2], new)
    assert (exited['score_rank'], exited['reason'], exited['paired_code']) == (13, 'rank_replacement', new)
    assert (entered['fresh_rank'], entered['paired_code']) == (1, old)

    assert not stub.g.audit_errors
    strategy.on_strategy_end(stub.ctx)
    prefix = strategy.OUTPUT_PREFIX
    assert set(stub.exports) == {prefix + '_' + kind + '.csv' for kind in ('decisions', 'trades', 'equity')}
    fills = pd.read_csv(StringIO(stub.exports[prefix + '_trades.csv']))
    assert fills[['side', 'code']].tail(2).values.tolist() == [['sell', old], ['buy', new]]


@pytest.mark.parametrize('world', [SCRIPT, FIVE_FACTOR_SCRIPT], indirect=True,
                         ids=['rank-replacement', 'five-factor'])
def test_vacancy_uses_full_ranking_after_industry_ma20_and_open_limits(world):
    stub, strategy, codes, days = world
    stub.date_tables['indicator'][GROWTH] = [40. - i for i in range(len(codes))]
    stub.sectors.update({code: 'shared' for code in codes[:4]})
    stub.quote_overrides[codes[0]] = {'high_limit': 10.}
    previous_day = stub.calendar[stub.calendar.get_loc(days[0]) - 1]
    stub.closes[codes[5]].loc[previous_day] = 9.6

    stub.run_days(days[:1])

    chosen = [codes[i] for i in (1, 2, 4, 6, 7, 8)]
    assert orders_on(stub, days[0]) == [('B', code) for code in chosen]
    bought = decision(stub, strategy, days[0], codes[8])
    assert bought['score_rank'] == 9 and bought['decision'] == 'buy_plan'
    assert not stub.g.audit_errors


@pytest.mark.parametrize('world', [FIVE_FACTOR_SCRIPT], indirect=True, ids=['five-factor'])
def test_five_factor_seventh_refills_after_exit_when_sixth_industry_is_full(world):
    stub, strategy, codes, days = world
    stub.sectors.update(dict.fromkeys([codes[0], codes[1], codes[6]], 'shared'))
    stub.run_days(days[:1])
    before = {code: stub.portfolio.positions[code].total_amount for code in codes[:5]}
    assert strategy._held(stub.ctx) == set(codes[:6])
    financials = stub.date_tables['indicator']
    financials.loc[codes[5:8], GROWTH] = [8., 24., 20.]

    stub.run_days(days[1:2])

    assert orders_on(stub, days[1]) == [('S', codes[5]), ('B', codes[7])]
    assert {code: stub.portfolio.positions[code].total_amount for code in before} == before
    assert decision(stub, strategy, days[1], codes[6])['reason'] == 'industry'
    assert decision(stub, strategy, days[1], codes[7])['score_rank'] == 7
    strategy.on_strategy_end(stub.ctx)
    assert strategy.OUTPUT_PREFIX == 'quality_momentum_five_factor_equal_groups_fill_vacancies'
    assert strategy.OUTPUT_PREFIX + '_decisions.csv' in stub.exports
    assert not stub.g.audit_errors


@pytest.mark.parametrize('world', [NO_GATES_SCRIPT], indirect=True, ids=['no-gates'])
def test_no_gates_variant_buys_high_volatility_below_ma20_name(world):
    stub, strategy, codes, days = world
    previous_day = stub.calendar[stub.calendar.get_loc(days[0]) - 1]
    wild = stub.closes[codes[0]]
    for offset, day in enumerate(stub.calendar[-60:]):
        wild.loc[day] = 15.0 if offset % 2 else 10.0
    wild.loc[previous_day] = 10.0

    stub.run_days(days[:1])

    assert strategy.OUTPUT_PREFIX.endswith('_novol_noma20')
    assert codes[0] in strategy._held(stub.ctx)
    row = decision(stub, strategy, days[0], codes[0])
    assert row['decision'] == 'buy_plan'
    assert row['vol60'] > 35.0
    assert not row['ma20_pass']
    assert not stub.g.audit_errors


def test_weak_holding_waits_if_no_challenger_is_buyable(world):
    stub, strategy, codes, days = world
    old = codes[5]
    stub.run_days(days[:1])
    stub.date_tables['indicator'].loc[codes[6:13], GROWTH] = 40.
    stub.date_tables['indicator'].loc[old, GROWTH] = 8.
    stub.quote_overrides.update({code: {'paused': True} for code in codes[6:13]})

    stub.run_days(days[1:2])

    row = decision(stub, strategy, days[1], old)
    assert (row['score_rank'], row['reason']) == (13, 'no_executable_replacement')
    assert orders_on(stub, days[1]) == []


def test_order_of_equal_scores_does_not_trigger_a_swap(world):
    stub, strategy, codes, days = world
    financials = stub.date_tables['indicator']
    financials[GROWTH] = [5.] * 10 + [30.] * 6
    stub.run_days(days[:1])
    assert strategy._held(stub.ctx) == set(codes[10:])
    financials[GROWTH] = 30.
    stub.run_days(days[1:2])

    incumbent = decision(stub, strategy, days[1], codes[-1])
    challenger = decision(stub, strategy, days[1], codes[0])
    assert incumbent['score_rank'] == 16 and challenger['score_rank'] == 1
    assert incumbent['entry_score'] == challenger['entry_score']
    assert orders_on(stub, days[1]) == []


def test_partial_rank_sale_waits_for_a_new_daily_decision(world):
    stub, strategy, codes, days = world
    old = codes[5]
    stub.run_days(days[:1])
    financials = stub.date_tables['indicator']
    financials.loc[codes[6:13], GROWTH] = 40.
    financials.loc[old, GROWTH] = 8.
    stub.sell_caps[old] = 100
    stub.run_days(days[1:2])

    assert orders_on(stub, days[1]) == [('S', old)]
    assert strategy._held(stub.ctx) == set(codes[:6])
    assert old not in stub.g.exit_pending
    del stub.sell_caps[old]
    financials.loc[codes[6:13], GROWTH] = 5.
    stub.run_days(days[2:3])

    assert orders_on(stub, days[2]) == []
    assert decision(stub, strategy, days[2], old)['score_rank'] == 6


@pytest.mark.parametrize(('latest', 'previous', 'unpublished', 'sell'), [
    (80, 130, False, False),
    (120, 50, False, False),
    (80, 120, False, False),
    (80, 110, True, False),
    (80, 110, False, True),
])
def test_direct_profit_exit_uses_both_amount_changes(world, latest, previous, unpublished, sell):
    stub, strategy, codes, days = world
    old = codes[0]
    stub.run_days(days[:1])
    stub.date_tables['indicator'].loc[old, GROWTH] = latest - 100.
    stub.profits[old, '2024Q3'] = latest
    stub.profits[old, '2024Q2'] = previous
    if unpublished:
        stub.publications[old, '2023Q2'] = days[1]
    stub.run_days(days[1:2])

    row = decision(stub, strategy, days[1], old)
    assert row['quarter_profit_change'] == (latest - 100) * 1e6
    if unpublished:
        assert pd.isna(row['two_quarter_profit_change'])
    else:
        assert row['two_quarter_profit_change'] == (latest + previous - 200) * 1e6
    assert orders_on(stub, days[1]) == ([('S', old)] if sell else [])
    assert (old in strategy._held(stub.ctx)) is not sell
    if sell:
        assert (row['reason'], row['paired_code']) == ('profit_contraction', '')


def test_valuation_exit_executes_when_market_ranking_fails(world):
    stub, strategy, codes, days = world
    old = codes[0]
    stub.run_days(days[:1])
    stub.date_tables['valuation'].loc[old, 'market_cap'] = 120.
    history = strategy.history
    strategy.history = lambda *args, **kwargs: history(*args, **kwargs).iloc[:-1]

    stub.run_days(days[1:2])

    assert orders_on(stub, days[1]) == [('S', old)]
    assert decision(stub, strategy, days[1], old)['reason'] == 'pe_high'
