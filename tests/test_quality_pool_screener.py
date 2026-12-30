# -*- coding: utf-8 -*-
"""质量池筛选核测试 — 持有资格逐条映射。"""

import numpy as np
import pandas as pd
import pytest

from src.quality_pool import screener
from src.quality_pool.config import SCORE_CLOSES, SCORE_SKIP_RECENT


# ── 造数工具 ──

def _closes(spec: dict, rows: int = SCORE_CLOSES, end: str = "2026-09-30") -> pd.DataFrame:
    """spec: code → 收盘序列（不足 rows 前面补该股自己的起始价）。

    日期索引为倒数 rows 个交易日（仅作行数容器，判定不看真实日历）。
    """
    idx = pd.date_range(end=end, periods=rows, freq="B")
    cols = {}
    for code, tail in spec.items():
        series = list(tail)
        pad = series[0] if series else 10.0
        full = [pad] * (rows - len(series)) + series
        cols[code] = pd.Series(full, index=idx, dtype=float)
    return pd.DataFrame(cols)


def _fundamentals(spec: dict) -> pd.DataFrame:
    return pd.DataFrame.from_dict(spec, orient="index")


def _status(spec: dict) -> pd.DataFrame:
    """spec: code → dict(is_st, is_suspended)；缺省行为正常在市（状态层 fail-closed，
    测试造数须覆盖全部 universe 代码）。"""
    return pd.DataFrame(
        {col: {code: bool(v.get(col, False)) for code, v in spec.items()}
         for col in ("is_st", "is_suspended")})


PASS_FUND = dict(roe_ttm_pct=16.0, roe_deduct_ttm_pct=16.0, adjusted_profit=120.0,
                 adjusted_yoy_pct=20.0, pe_used=15.0, pb=2.0)


# ── 一、股票池 ──

def test_qualifying_stock_passes():
    universe = {"600001"}
    pool = screener.build_pool(
        universe, _fundamentals({"600001": PASS_FUND}),
        _status({"600001": {}}))
    assert pool == ["600001"]


def test_roe_threshold_strictly_greater():
    fund = dict(PASS_FUND, roe_deduct_ttm_pct=12.0)   # 规则要求 > 12%
    audit = {}
    pool = screener.build_pool({"600001"}, _fundamentals({"600001": fund}),
                               _status({"600001": {}}),
                               audit=audit)
    assert pool == []
    assert audit["600001"]["pool_reason"] == "roe_low"


def test_growth_threshold_and_combined_reason():
    audit = {}
    fund = dict(PASS_FUND, roe_deduct_ttm_pct=2.0, adjusted_yoy_pct=10.0)
    screener.build_pool({"600001"}, _fundamentals({"600001": fund}),
                        _status({}), audit=audit)
    assert audit["600001"]["pool_reason"] == "roe_low|adjusted_growth_low"


def test_financial_missing_reason():
    audit = {}
    pool = screener.build_pool({"600001"}, _fundamentals({}),
                               _status({"600001": {}}),
                               audit=audit)
    assert pool == []
    assert audit["600001"]["pool_state"] == 'unknown'
    assert 'financial_missing' in audit["600001"]["pool_reason"]


def test_status_filters_st_and_suspended():
    fund = _fundamentals({"600001": PASS_FUND, "600002": PASS_FUND,
                          "600003": PASS_FUND})
    st = _status({"600001": {},
                  "600002": dict(is_st=True, is_suspended=False),
                  "600003": dict(is_st=False, is_suspended=True)})
    audit = {}
    pool = screener.build_pool({"600001", "600002", "600003"}, fund, st,
                               audit=audit)
    assert pool == ["600001", "600003"]
    assert audit["600002"]["pool_reason"] == "st"
    assert audit["600003"]["pool_state"] == "passed"


def test_status_missing_fail_closed():
    pool = screener.build_pool({"600001"}, _fundamentals({"600001": PASS_FUND}),
                               _status({}))
    assert pool == []


def test_qualification_uses_selected_pe_instead_of_ttm():
    fund = _fundamentals({
        "600001": dict(PASS_FUND, pe_used=-8.0, pe_ttm=15.0),
        "600002": dict(PASS_FUND, pe_used=30.0, pe_ttm=15.0),
        "600003": dict(PASS_FUND, pb=5.0),
        "600004": dict(PASS_FUND, pe_used=np.nan),
        "600005": dict(PASS_FUND, pe_used=np.inf, pe_ttm=15.0),
        "600006": dict(PASS_FUND, pe_used=15.0, pe_ttm=36.0),
    })
    audit = {}
    pool = screener.build_pool(set(fund.index), fund,
                               _status({c: {} for c in fund.index}),
                               audit=audit)
    assert pool == ['600006']
    assert audit["600001"]["pool_reason"] == "pe_nonpos"
    assert audit["600002"]["pool_reason"] == "pe_high"
    assert audit["600003"]["pool_reason"] == "pb_high"
    assert audit["600004"]["pool_reason"] == "valuation_invalid"
    assert audit["600005"]["pool_reason"] == "pe_high"


def test_vol60_missing_history_blocks_only_entry():
    code = "600001"
    closes = _closes({code: [10.0]})
    fundamentals = _fundamentals({code: PASS_FUND})
    pool = screener.build_pool({code}, fundamentals, _status({code: {}}))
    assert screener.rank_pool(pool, closes, fundamentals) == (
        [code], {code: {'momentum': 0.0, 'entry_score': 50.0}})
    closes.iloc[-1, 0] = np.nan
    assert pool == [code]
    assert screener.rank_pool(pool, closes, fundamentals)[0] == []


def test_vol60_high_blocks_only_entry():
    code = "600001"
    closes = _closes({code: [10, 11] * 31})
    fundamentals = _fundamentals({code: PASS_FUND})
    pool = screener.build_pool({code}, fundamentals, _status({code: {}}))
    assert pool == [code]
    assert screener.rank_pool(pool, closes, fundamentals)[0] == []


def test_filter_chain_order_first_failure_recorded():
    """同时挂多关时 pool_reason 记录过滤链上的首个未通过环节。"""
    audit = {}
    fund = dict(PASS_FUND, roe_deduct_ttm_pct=1.0, pe_used=99.0)
    screener.build_pool({"600001"}, _fundamentals({"600001": fund}),
                        _status({"600001": dict(is_st=True, is_suspended=False)}), audit=audit)
    assert 'roe_low' in audit["600001"]["pool_reason"]


# ── 二、怎么选 ──

def _window_closes(base: float, final_ratio: float, rows: int = SCORE_CLOSES) -> list:
    """253 根收盘，计分窗口首尾比为 final_ratio。"""
    window = [base * (1 + (final_ratio - 1) * i / (SCORE_CLOSES - SCORE_SKIP_RECENT - 1))
              for i in range(SCORE_CLOSES - SCORE_SKIP_RECENT)]
    spike = [window[-1] * (1 + 0.012 * i) for i in range(1, SCORE_SKIP_RECENT + 1)]
    return window + spike


def test_only_adjusted_yoy_contributes_one_sixth_to_growth_score():
    fund = _fundamentals({
        '600001': dict(PASS_FUND, adjusted_profit=1000., np_yoy_pct=90.),
        '600002': dict(PASS_FUND, adjusted_profit=10., adjusted_yoy_pct=25., np_yoy_pct=-20.),
    })
    closes = _closes({code: [10.] for code in fund.index})
    ranked, scores = screener.rank_pool(list(fund.index), closes, fund)
    assert ranked == ['600002', '600001']
    assert scores['600002']['entry_score'] - scores['600001']['entry_score'] == pytest.approx(100 / 6)


def test_rank_score_skips_recent_21_days():
    # A 窗口内 +100%，B 窗口内 +10%；B 最近 21 日上涨约 25%——分数仍 A > B
    closes = _closes({
        "600001": _window_closes(10.0, 2.0),
        "600002": _window_closes(10.0, 1.1),
    })
    fundamentals = _fundamentals(dict.fromkeys(closes, PASS_FUND))
    ranked, scores = screener.rank_pool(["600001", "600002"], closes, fundamentals)
    assert ranked == ["600001", "600002"]
    assert scores["600001"] == pytest.approx({'momentum': 1.0, 'entry_score': 200 / 3})
    assert scores["600002"] == pytest.approx({'momentum': 0.1, 'entry_score': 100 / 3})


def test_rank_tie_breaks_by_code():
    closes = _closes({"600002": _window_closes(10.0, 1.5),
                      "600001": _window_closes(5.0, 1.5)})
    ranked, _ = screener.rank_pool(["600002", "600001"], closes,
                                 _fundamentals(dict.fromkeys(closes, PASS_FUND)))
    assert ranked == ["600001", "600002"]


def test_rank_missing_history_unranked():
    short = _closes({"600001": [10.0]}, rows=100)   # 不足 121 根
    ranked, scores = screener.rank_pool(["600001"], short, _fundamentals({'600001': PASS_FUND}))
    assert ranked == [] and scores == {}


def test_rank_nan_in_window_unranked():
    series = _window_closes(10.0, 1.5)
    closes = _closes({"600001": series})
    closes.iloc[10, 0] = np.nan   # 窗口内停牌缺价
    ranked, _ = screener.rank_pool(["600001"], closes, _fundamentals({'600001': PASS_FUND}))
    assert ranked == []


def test_select_keeps_quality_holdings_without_rank_exit():
    ranked = [f'{600000 + i}' for i in range(50)]
    held = {ranked[25], ranked[35]}
    selected, kept = screener.select_candidates(ranked, held, set(ranked), {c: c for c in ranked})
    assert kept == [ranked[25], ranked[35]]
    assert selected == kept + [code for code in ranked if code not in held]


def test_select_keeps_pool_holding_missing_rank():
    ranked = ['600001', '600002']
    selected, kept = screener.select_candidates(ranked, {'600009'}, set(ranked + ['600009']),
                                               {c: c for c in ranked + ['600009']})
    assert kept == ['600009'] and selected == kept + ranked


def test_select_candidates_skips_held_industry_at_cap_and_keeps_lower_ranks():
    ranked = [f'{600000 + i}' for i in range(8)]
    selected, _ = screener.select_candidates(ranked, set(ranked[:2]), set(ranked),
                                            {c: ('A' if i < 6 else 'B') for i, c in enumerate(ranked)})
    assert selected == ranked[:2] + ranked[6:]


def test_select_unknown_industry_does_not_bypass_cap():
    selected, _ = screener.select_candidates(['600001'], set(), {'600001'}, {})
    assert selected == []
    selected, kept = screener.select_candidates(['600001'], {'600009'}, {'600001', '600009'},
                                                {'600001': 'A'})
    assert selected == kept == ['600009']


def test_select_rejects_duplicate_ranked():
    with pytest.raises(ValueError):
        screener.select_candidates(['600001', '600001'], set(), {'600001'}, {'600001': 'A'})
