"""验证三段高低点的买入门槛、顺延、独立模拟和聚宽决策审计。"""
import sys
from types import ModuleType, SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from research.studies.quality_momentum.experiments.entry import build_declining_ranges as builder
from research.studies.quality_momentum.experiments.entry import study_declining_ranges as study


def blocks(*ranges):
    return np.concatenate([np.linspace(a, b, 20) for a, b in ranges])


def falling():
    # 最近一段反弹，MA20 允许新仓，但三段高低点仍同步下移。
    return blocks((102, 100), (101, 99), (98, 100))


def test_strict_highs_and_lows():
    series = np.stack([
        falling(),
        blocks((102, 100), (101, 99), (98, 101)),    # 高点持平
        blocks((102, 100), (101, 99), (99, 100)),    # 低点持平
        blocks((102, 100), (101, 98), (99, 100)),    # 低点抬升
        blocks((100, 102), (101, 103), (100, 99)),   # 只有最后一次转弱
        falling()[::-1],
    ])
    down, high, low = study.declining_ranges(series)
    assert down.tolist() == [True, False, False, False, False, False]
    np.testing.assert_array_equal(high[0], [102, 101, 100])
    np.testing.assert_array_equal(low[0], [100, 99, 98])
    for bad in [series[:, :-1], np.zeros((1, 60)), np.full((1, 60), np.nan)]:
        with pytest.raises(ValueError):
            study.declining_ranges(bad)


def test_gate_only_masks_existing_order_and_never_reads_order_day():
    dates = pd.bdate_range('2024-01-02', periods=62)
    prices = pd.DataFrame({'000001': np.r_[1., falling(), 999.],
                           '000002': np.r_[1., falling()[::-1], 0.],
                           '000003': np.r_[1., falling()[::-1], 1.]}, index=dates)
    x = pd.DataFrame(dict(code=['000001.XSHE','000002.XSHE','000003.XSHE','000004.XSHE'],
                          asof=[dates[-2]]*3 + [pd.NaT], m252=[-1, 2, 3, np.nan],
                          gated=[1, 2, np.nan, np.nan], raw=[1, 3, 2, np.nan]), index=[7, 4, 6, 2])
    got = study.apply_gate(x, prices)
    assert got.both.dropna().to_dict() == {4: 2}
    assert got.ranges.dropna().to_dict() == {4: 3, 6: 2}
    assert got.positive_check.dropna().to_dict() == {7: 1, 4: 2}
    assert got.loc[7, 'range_down'] and pd.isna(got.loc[2, 'range_down'])
    prices.iloc[-1, :] = 0.
    prices.iloc[0, :] = 1000.
    pd.testing.assert_frame_equal(study.apply_gate(x, prices), got)
    with pytest.raises(ValueError):
        study.apply_gate(x.assign(asof=dates[58]), prices)


def platform(monkeypatch, source):
    monkeypatch.setitem(sys.modules, 'jqdata', ModuleType('jqdata'))
    factors = ModuleType('jqfactor')
    factors.get_factor_values = None
    monkeypatch.setitem(sys.modules, 'jqfactor', factors)
    engine = ModuleType('strategy')
    exec(compile(source, '<platform>', 'exec'), engine.__dict__)
    return engine


@pytest.mark.parametrize('vol_gate', [True, False])
def test_generated_script_skips_without_changing_scores_or_exits(monkeypatch, vol_gate):
    source = builder.render()
    baseline = builder.SOURCE.read_text(encoding='utf-8')
    if not vol_gate:
        source = source.replace('VOLATILITY_GATE_ON = True', 'VOLATILITY_GATE_ON = False')
    gate = platform(monkeypatch, source)
    ref = platform(monkeypatch, baseline)
    ref.VOLATILITY_GATE_ON = vol_gate
    assert gate.OUTPUT_PREFIX == 'quality_momentum_adjusted_v1_2_declining_ranges' + (
        '' if vol_gate else '_novol')
    days = pd.bdate_range('2023-01-02', periods=253)
    prices = pd.DataFrame({'A': np.r_[np.linspace(50, 101, 193), falling()],
                           'B': np.linspace(90, 100, 253),
                           'C': np.r_[np.full(193, 100.), np.tile([90., 110.], 30)],
                           'D': np.linspace(110, 100, 253)}, index=days)
    values = pd.DataFrame(dict(roe=[24, 18, 16, 14], growth=[40, 30, 20, 15],
                               pe_used=[6, 10, 11, 13], pb_ratio=[1, 2, 3, 4]), index=list('ABCD'))
    for engine in (ref, gate):
        engine.history = lambda *args, **kwargs: prices
        engine.get_trade_days = lambda **kwargs: days
        engine._paused_flags = lambda codes: np.zeros(len(codes), dtype=bool)
    asof = days[-1]
    original, scores = ref._rank_entries(asof, set(values.index), values)
    entries, audit = gate._rank_entries(asof, set(values.index), values)
    assert original[0] == 'A' and entries == original[1:]
    assert 'B' in entries and ('C' in entries) != vol_gate
    assert set(scores) == set(audit)
    for code in audit:
        for field, value in scores[code].items():
            assert audit[code][field] == value
    assert audit['A']['ma20_pass'] and audit['A']['range_down']
    assert not audit['D']['ma20_pass'] and audit['D']['range_down']
    day = asof + pd.offsets.BDay()
    gate.g = SimpleNamespace(audit_decisions={}, last_signal_day=day, exit_pending={})

    def decision(code):
        row = gate.g.audit_decisions[day.date(), code]
        return dict(zip(gate.AUDIT_COLUMNS['decisions'], row, strict=True))

    gate._audit_decisions(asof, set(), set(values.index), {}, values, audit)
    assert decision('A')['reason'] == 'declining_ranges'
    assert decision('A')['high3'] == 100 and decision('A')['low1'] == 100
    assert decision('D')['reason'] == 'ma20'
    gate._audit_entry(day, 'B', 'buy_plan')
    assert decision('B')['decision'] == 'buy_plan' and not decision('B')['range_down']
    gate._update_exits({'A'}, {'A'}, {})
    gate._audit_decisions(asof, {'A'}, set(values.index), {}, values, audit)
    assert decision('A')['decision'] == 'hold' and not gate.g.exit_pending


def test_full_refill_skips_occupied_industry_and_keeps_old_position():
    rows = []
    for day in ('2024-03-01', '2024-03-04'):
        for rank, code in enumerate('ABCDEFGH', 1):
            rows.append(dict(date=day, code=code, industry='x' if code in 'ABDEFG' else code,
                             tradable=True, gated=rank,
                             both=np.nan if day.endswith('04') and code in 'AC' else rank))
    fills = pd.DataFrame(dict(rule='both', side='buy', code=list('ABH'),
                              date=['2024-03-01']*2 + ['2024-03-04']))
    changes = study.interventions(pd.DataFrame(rows), fills)
    assert changes.to_dict('records') == [dict(date='2024-03-04', skipped='C', bought='H', count=1)]
