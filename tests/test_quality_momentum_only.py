"""动量对照在合成数据上验证价格截止日、横截面、打分与聚宽单文件的一致性。"""
import sys
from types import ModuleType

import numpy as np
import pandas as pd
import pytest

from research.studies.quality_momentum.experiments.entry import build_momentum_only as builder
from research.studies.quality_momentum.experiments.entry import study_momentum_only as study
from research.studies.quality_momentum.experiments.entry import study_volatility_penalty as penalty


def candidates():
    return pd.DataFrame(dict(
        date='2022-01-04', code=['000003', '000002', '000001'],
        vol=[70., 35., 20.], sigma231=[35., 20., 0.],
        m252=[100., 30., 0.], m126=[-40., 20., 0.], m63=[-10., 10., 0.],
        roe=[30., 20., 13.], growth=[70., 20., 15.],
        pe_used=[6., 10., 15.], pb_ratio=[1., 2., 3.],
    ))


def test_cutoff_and_skip_last_month():
    dates = pd.bdate_range('2023-01-02', periods=254)
    prices = pd.DataFrame({'000001': np.arange(1., 255.)}, index=dates)
    x = pd.DataFrame({'asof': [dates[-2]], 'code': ['000001.XSHE']}, index=[12])
    original = study.features(prices, x)
    for n in (252, 126, 63):
        assert original.at[12, f'm{n}'] == pytest.approx(100 * (232 / (253-n) - 1))
    prices.iloc[-1, 0] *= 2
    pd.testing.assert_frame_equal(original, study.features(prices, x))
    prices.iloc[-2, 0] *= 2
    recent = study.features(prices, x)
    cols = ['m252', 'm126', 'm63', 'sigma231']
    pd.testing.assert_frame_equal(recent[cols], original[cols])
    assert recent.at[12, 'vol'] > original.at[12, 'vol']
    with pytest.raises(ValueError):
        study.features(prices, x.assign(asof=dates[251]))


def test_only_gated_filters_and_discounts_are_not_reranked():
    x = candidates()
    r = study.rank_scores(x)
    assert r.gated.isna().tolist() == [True, True, False]
    assert r.at[2, 'gated_score'] == 50.
    assert r.at[2, 'input_risk'] == 0.
    assert r.raw_momentum.tolist() == [100., 50., 0.]
    assert r.budget_momentum.tolist() == [25., 50., 0.]
    assert r.scaled_momentum.tolist() == [0., 25., 0.]
    assert r.zero_momentum.tolist() == [0., 0., 0.]
    assert r.at[0, 'zero'] == 1  # 四个财务因子均排第一，动量归零后仍可入选
    assert r.at[0, 'zero_score'] == pytest.approx(200/3)
    for rule in study.RULES[1:]:
        assert sorted(r[rule]) == [1, 2, 3]
        np.testing.assert_allclose(r[rule+'_score'] - r.raw_score,
                                   (r[rule+'_momentum'] - r.raw_momentum) / 3, atol=1e-12)


def test_cross_sections_ties_and_missing_observations():
    first = candidates()
    second = first.iloc[[0, 0]].copy().assign(date='2022-01-05', code=['000005', '000004'])
    data = pd.concat([first, second], ignore_index=True).iloc[[1, 4, 0, 3, 2]]
    result = study.rank_scores(data)
    pd.testing.assert_frame_equal(result.loc[first.index], study.rank_scores(first))
    for rule in study.RULES[1:]:
        assert result.loc[[3, 4], rule].tolist() == [2, 1]
    assert result.at[3, 'input_joint'] == result.at[4, 'input_joint'] == 0
    with pytest.raises(ValueError):
        study.rank_scores(pd.concat([first, first], ignore_index=True))
    with pytest.raises(ValueError):
        study.rank_scores(first.assign(m63=np.nan))


def test_penalties_apply_to_final_scores_without_floor_or_filter():
    x = candidates().assign(raw=[1, 2, 3], raw_score=[80., 65., 55.])
    result = penalty.rerank(x)
    assert result.excess_score.tolist() == [45., 65., 55.]
    assert result.excess.tolist() == [3, 1, 2]
    assert result.half_score.tolist() == [62.5, 65., 55.]
    assert result.double_score.tolist() == [10., 65., 55.]
    assert result.variance_score.tolist() == [20., 65., 55.]
    assert result.linear_score.tolist() == [10., 30., 35.]
    np.testing.assert_allclose(result.rankvol_score, [80-100/3, 65-50/3, 55])
    for rule in penalty.TRIALS:
        assert sorted(result[rule]) == [1, 2, 3]
    assert penalty.rerank(x.assign(vol=[85., 35., 20.])).at[0, 'double_score'] == -20.


def test_penalty_ties_and_missing_ranks_stay_within_original_pool():
    x = candidates().assign(vol=[50., 34., 29.], raw=[1, 2, 3], raw_score=[80., 65., 65.])
    other = x.iloc[:2].copy().assign(date='2022-01-05', raw=[1., np.nan])
    data = pd.concat([x, other], ignore_index=True).iloc[[2, 4, 0, 3, 1]]
    ranks = penalty.rerank(data)
    assert ranks.loc[[0, 1, 2], 'excess'].tolist() == [1, 2, 3]
    assert ranks.loc[3, 'rankvol_score'] == pytest.approx(80 - 50/3)
    assert ranks.loc[4, list(penalty.TRIALS)].isna().all()


def test_counterfactual_follows_industry_limit_through_last_candidate():
    # 两只同业旧仓均保留。第三只低波股无法买入，只有同行业以外的候补能替换新仓。
    rows = []
    for day in ['2016-03-16', '2016-03-17']:
        for code, industry, vol, rank in [('A', 'x', 20., 1), ('B', 'x', 21., 2),
                                          ('C', 'x', 22., 3), ('D', 'y', 39., 4),
                                          ('E', 'z', 27., 5)]:
            rows.append(dict(date=day, code=code, industry=industry, vol=vol, tradable=True,
                             post=rank if vol < 35 else np.nan, **dict.fromkeys(penalty.EXCESS, rank)))
    data = pd.DataFrame(rows)
    orders = pd.DataFrame(dict(rule='double', side='buy', code=['A', 'B', 'D'],
                               date=['2016-03-16', '2016-03-16', '2016-03-17']))
    assert penalty.own_choices(data, orders).old_code.tolist() == ['E']
    data.loc[data.code.eq('E'), 'tradable'] = False
    result = penalty.own_choices(data, orders)
    assert result.new_code.tolist() == ['D']
    assert result.old_code.tolist() == ['CASH']


@pytest.mark.parametrize('mode', study.RULES[1:])
def test_joinquant_script_rankings(monkeypatch, mode):
    """离线运行生成的聚宽排名函数，核对高波保留、停牌、财务权重和 MA20 顺序。"""
    monkeypatch.setitem(sys.modules, 'jqdata', ModuleType('jqdata'))
    factors = ModuleType('jqfactor')
    factors.get_factor_values = None
    monkeypatch.setitem(sys.modules, 'jqfactor', factors)
    platform = ModuleType('strategy')
    exec(compile(builder.render(mode), '<momentum_only>', 'exec'), platform.__dict__)
    assert not platform.VOLATILITY_GATE_ON and platform.TREND_GATE_ON
    assert platform.OUTPUT_PREFIX == 'quality_momentum_adjusted_v1_2_nogate_' + mode
    x = candidates()
    days = pd.bdate_range('2021-01-04', periods=253)
    rng = np.random.default_rng(73)
    daily = rng.normal(0.001, [0.045, 0.018, 0.008, 0.013], (253, 4))
    prices = pd.DataFrame(10 * (1+daily).cumprod(axis=0), index=days,
                          columns=x.code.tolist()+['000004'])
    prices.iloc[-1, 1] = 0.5 * prices.iloc[-21:, 1].min()
    platform.history = lambda *args, **kwargs: prices
    platform.get_trade_days = lambda **kwargs: days
    platform._paused_flags = lambda codes: np.array([code == '000004' for code in codes])
    fields = x[['code'] + study.FUND].assign(date='2022-01-04', asof=days[-1])
    f = study.features(prices, fields)
    assert f.vol.min() < 35 < f.vol.max()
    local = study.rank_scores(fields.join(f))
    entries, scores = platform._rank_entries(days[-1], set(prices.columns), x.set_index('code'))
    assert set(scores) == set(x.code)
    assert '000002' not in entries
    for i, code in enumerate(x.code):
        assert scores[code]['entry_score'] == pytest.approx(local.at[i, mode+'_score'])
        assert scores[code]['momentum_score'] == pytest.approx(local.at[i, mode+'_momentum'])
        assert scores[code]['score_rank'] == local.at[i, mode]
        assert scores[code]['momentum_pct'] == pytest.approx(f.at[i, 'm252'])
    assert entries == [x.code.at[i] for i in local.sort_values(mode).index
                       if scores[x.code.at[i]]['ma20_pass']]
