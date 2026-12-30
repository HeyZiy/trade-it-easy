"""扣非 V1.2：固定准入，只改变动量的横截面排名及同分顺序。"""
from io import StringIO
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from research.studies.quality_momentum.experiments.entry import build_gated_momentum
from test_platform_quality_momentum import BASE, start, world as world


def load(stub, tmp_path, mode):
    source = build_gated_momentum.render(mode)
    assert '.to_numpy(' not in source and 'from research.' not in source
    script = tmp_path / ('strategy_' + mode + '.py')
    script.write_text(source, encoding='utf-8')
    return stub.load_script(script)


def test_control_matches_base_and_rejects_wrong_cutoff(world, tmp_path):
    stub, _, codes, cal = start(world)
    values = pd.DataFrame(dict(roe=16., growth=20., pe_used=12., pb_ratio=2.), index=codes)
    stub.closes[codes[1]].loc[cal[248]] = 10.6
    stub.closes[codes[2]].loc[cal[249]:] = 10.8
    stub.closes[codes[3]].loc[cal[269]] = 9.
    base = stub.load_script(BASE / 'pool_rotation_adjusted_v1_2.py')
    expected, before = base._rank_entries(cal[269], set(codes), values)
    control = load(stub, tmp_path, '12_1')
    entries, after = control._rank_entries(cal[269], set(codes), values)
    assert entries == expected and set(before) == set(after)
    assert after[codes[1]]['momentum_input'] == pytest.approx(6.)
    assert after[codes[2]]['momentum_input'] == 0.
    for code, raw in before.items():
        assert {k: after[code][k] for k in raw} == raw
    for mode in build_gated_momentum.PRESETS:
        script = load(stub, tmp_path, mode)
        with pytest.raises(ValueError, match='cutoff'):
            script._rank_entries(cal[268], set(codes), values)


@pytest.mark.parametrize('mode, end_price', [('6_1', 10.25), ('6_0', 10.5)])
def test_six_month_changes_tie_break_without_widening_pool(world, tmp_path, mode, end_price):
    stub, _, codes, cal = start(world)
    old, new, high_vol, paused, short, weakening = codes[:6]
    asof = cal[269]
    stub.closes[old].loc[cal[90]:] = 15.
    # t = 269。两个窗口共用 t−126 的起点，t−21 和 t 的价格刻意不同。
    stub.closes[new].loc[cal[143]] = 9.
    stub.closes[new].loc[cal[248]] = 10.25
    stub.closes[new].loc[cal[269]] = 10.5
    stub.closes[new].loc[cal[270]:] = 2.
    stub.closes[high_vol].loc[asof] = 14.
    stub.quote_overrides[paused]['paused'] = True
    stub.closes[short].loc[cal[17]] = np.nan
    stub.closes[weakening].loc[asof] = 9.5
    values = pd.DataFrame(dict(roe=16., growth=20., pe_used=12., pb_ratio=2.), index=codes[:6])
    values.loc[old, ['roe', 'growth']] = [22., 40.]
    values.loc[weakening, ['roe', 'growth']] = [13., 11.]
    base = stub.load_script(BASE / 'pool_rotation_adjusted_v1_2.py')
    original, raw = base._rank_entries(asof, set(values.index), values)
    assert original == [old, new] and set(raw) == {old, new, weakening}
    script = load(stub, tmp_path, mode)
    picks, scores = script._rank_entries(asof, set(values.index), values)
    assert set(scores) == set(raw) and picks == [new, old]
    assert scores[new]['momentum_input'] == pytest.approx((end_price / 9 - 1) * 100)
    assert scores[new]['momentum_rank'] == 1 and scores[new]['momentum_score'] == 100.
    for code in scores:
        for field in ('momentum_pct', 'vol60', 'ma20_pass', 'roe_score', 'growth_score', 'pe_score', 'pb_score'):
            assert scores[code][field] == raw[code][field]
    tied, two = script._rank_entries(asof, {old, new}, values)
    assert two[new]['entry_score'] == two[old]['entry_score'] and tied == [new, old]


@pytest.mark.parametrize('mode', ['slope120_r2', 'slope120_r'])
def test_log_slope_uses_exactly_120_completed_closes(world, tmp_path, mode):
    stub, _, codes, cal = start(world)
    up, down, flat = codes[:3]
    t = np.arange(120)
    y = .002 * t + .04 * np.sin(t / 7.)
    for code, move in [(up, y), (down, -y)]:
        stub.closes[code].iloc[149] = 20.   # 窗口前一天
        stub.closes[code].iloc[150:270] = 10 * np.exp(move)
        stub.closes[code].iloc[270] = 100.  # 下单日
    values = pd.DataFrame(dict(roe=16., growth=20., pe_used=12., pb_ratio=2.), index=codes[:3])
    script = load(stub, tmp_path, mode)
    _, ranks = script._rank_entries(cal[269], set(values.index), values)
    assert set(ranks) == {up, down, flat}
    for code, move in [(up, y), (down, -y)]:
        slope = np.polyfit(t, move, 1)[0]
        r = np.corrcoef(t, move)[0, 1]
        assert ranks[code]['slope120'] == pytest.approx(slope)
        assert ranks[code]['r120'] == pytest.approx(r)
        assert ranks[code]['r2_120'] == pytest.approx(r ** 2)
        assert ranks[code]['momentum_input'] == pytest.approx(slope * (r ** 2 if mode == 'slope120_r2' else r))
    assert ranks[flat]['momentum_input'] == ranks[flat]['r120'] == 0.
    last = down if mode == 'slope120_r2' else flat
    assert ranks[last]['momentum_rank'] == 3
    assert script.OUTPUT_PREFIX == 'quality_momentum_adjusted_v1_2_mom_' + mode


@pytest.mark.parametrize('mode', ['12_1', '6_1', '6_0', 'slope120_r2', 'slope120_r'])
def test_v12_orders_and_csv_follow_deducted_roe_and_selected_signal(world, tmp_path, mode):
    stub, _, codes, cal = start(world)
    old, new, edge, paused, high, weak, low_growth, nonpositive = codes
    stub.closes[old].loc[cal[90]:] = 15.
    stub.closes[new].iloc[150:270] = np.linspace(10., 12., 120)
    stub.closes[new].iloc[270:] = 12.
    stub.closes[high].loc[cal[269]:] = 15.
    stub.closes[weak].loc[cal[269]:] = 9.5
    stub.quote_overrides[paused]['paused'] = True
    stub.date_tables['valuation']['market_cap'] = 1.
    stub.date_tables['valuation']['pb_ratio'] = 2.
    script = load(stub, tmp_path, mode)
    stub.initialize()
    # 归母 ROE 和扣非 ROE 给出相反结论：new 应入池，edge 在 12% 边界应拒绝。
    script.get_factor_values = lambda securities, factors, end_date, count: {
        'roe_ttm': pd.DataFrame([{c: .09 if c == new else .16 for c in securities}],
                                index=[pd.Timestamp(end_date)])}
    profits = dict.fromkeys(codes, 2e6)
    profits[edge] = 1.5e6

    def reports(asof, batch, table, fields, count, annual=False):
        assert fields == ['adjusted_profit'] and count == 5 and not annual
        periods = pd.date_range('2023-03-31', periods=5, freq='QE')
        rows = []
        for code in batch:
            current = profits[code]
            prior = 2e6 if code == low_growth else .8e6
            amounts = [prior, current, current, current, -1. if code == nonpositive else current]
            rows.extend((code, date, value) for date, value in zip(periods, amounts))
        return pd.DataFrame(rows, columns=['code', 'statDate', 'adjusted_profit'])

    script._report_history = reports
    script._normalized_pe = lambda asof, candidates: pd.Series(15., index=candidates.index)
    script.get_trades = lambda: {oid: SimpleNamespace(order_id=oid, time=stub.ctx.current_dt,
                                 amount=o.filled, price=o.price) for oid, o in stub.daily_orders.items()}
    script.get_price = lambda codes, **kw: pd.DataFrame(
        {c: [stub.price(c)] for c in codes}, index=[stub.today])
    stub.run_days(cal[270:271])
    assert script._held(stub.ctx) == {old, new}, stub.logs
    assert stub.orders[0][2] == (old if mode == '12_1' else new)
    profits[new] = 1.5e6
    stub.run_days(cal[271:272])
    assert script._held(stub.ctx) == {old}
    script.on_strategy_end(stub.ctx)
    prefix = 'quality_momentum_adjusted_v1_2_mom_' + mode + '_'
    assert not stub.g.audit_errors and set(stub.exports) == {prefix + k + '.csv' for k in script.AUDIT_COLUMNS}
    audit = pd.read_csv(StringIO(stub.exports[prefix + 'decisions.csv']))
    buys = audit[audit.decision == 'buy_plan'].set_index('code')
    assert set(buys.index) == {old, new} and buys.roe_ttm.gt(12).all() and buys.vol60.lt(35).all()
    assert buys.at[new, 'roe_parent'] == 9. and buys.at[new, 'momentum_pct'] < buys.at[old, 'momentum_pct']
    assert audit.loc[audit.decision.eq('sell_plan'), 'reason'].tolist() == ['roe_low']
    assert set(audit[audit.reason == 'ma20'].code) == {weak}
    assert audit.momentum_mode.eq(mode).all()
    assert buys.at[new, 'mom_6_1_pct'] == pytest.approx((stub.closes[new].iloc[248] / 10. - 1) * 100)
    expected = {'12_1': buys.momentum_pct, '6_1': buys.mom_6_1_pct, '6_0': buys.mom_6_0_pct,
                'slope120_r2': buys.slope120 * buys.r2_120, 'slope120_r': buys.slope120 * buys.r120}
    np.testing.assert_allclose(buys.momentum_input, expected[mode])
    assert pd.read_csv(StringIO(stub.exports[prefix + 'trades.csv'])).side.tolist() == ['buy', 'buy', 'sell']
