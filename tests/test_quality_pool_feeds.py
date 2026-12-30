# -*- coding: utf-8 -*-
"""质量池取数装配测试 — 财务可见性/口径换算/前复权（feeds.py）。"""

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from src.quality_pool import eastmoney_profits, feeds

ASOF = "2026-09-30"


def test_industries_use_provider_and_preserve_asof_membership(monkeypatch, tmp_path):
    from pathlib import Path
    from data_provider.fetchers.amazingdata.client import client

    paths, queried = [], []
    frames = {
        'A': pd.DataFrame({'CON_CODE': ['600001.SH', '600002.SH', '600003.SH'],
                           'INDATE': ['2020-01-01'] * 3,
                           'OUTDATE': ['2026-10-01', None, None]}),
        'B': pd.DataFrame({'CON_CODE': ['600001.SH', '600003.SH'],
                           'INDATE': ['2026-10-01', '2020-01-01'],
                           'OUTDATE': [None, None]}),
    }

    def write_cache(local_path):
        cache = Path(local_path)
        paths.append(cache)
        (cache / 'sdk.h5').write_bytes(b'cache')

    class SDK:
        def get_industry_base_info(self, local_path, is_local):
            assert is_local is False
            write_cache(local_path)
            return pd.DataFrame({'INDEX_CODE': ['A', 'B', 'C'], 'LEVEL_TYPE': [1, 1, 2]})

        def get_industry_constituent(self, indices, local_path, is_local):
            assert is_local is False
            assert len(indices) == 1
            index = indices[0]
            queried.append(index)
            write_cache(local_path)
            # Real SDK constituent responses may be dictionaries of frames.
            return {index: frames[index]}

    monkeypatch.setenv('AMAZING_DATA_DIR', str(tmp_path))
    monkeypatch.setattr(client, 'get_info_data', lambda: SDK())
    assert feeds.fetch_industries(['600001', '600002', '600003'], ASOF) == {
        '600001': 'A', '600002': 'A'}
    assert queried == ['A', 'B']
    assert len(set(paths)) == 3 and all(not path.exists() for path in paths)
    assert list(tmp_path.iterdir()) == []


def _income_rows(rows) -> pd.DataFrame:
    """rows: (reporting_period, ann_date, actual_ann, stmt_type, net_profit)。"""
    frame = pd.DataFrame(rows, columns=[
        "REPORTING_PERIOD", "ANN_DATE", "ACTUAL_ANN_DATE",
        "STATEMENT_TYPE", "NET_PRO_EXCL_MIN_INT_INC"])
    frame['NET_PRO_INCL_MIN_INT_INC'] = frame['NET_PRO_EXCL_MIN_INT_INC']
    return frame


def _balance_rows(rows) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=[
        "REPORTING_PERIOD", "ANN_DATE", "ACTUAL_ANN_DATE",
        "STATEMENT_TYPE", "TOT_SHARE_EQUITY_EXCL_MIN_INT"])


def _structure_rows(rows) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["CHANGE_DATE", "TOT_SHARE"])


QUARTERS = [
    # 最近五个单季度（累计披露已差分），单位：元
    ("20250630", "2025-08-20", None, 2, 80.0),    # 去年同季（2026Q2 的同比基数）
    ("20250930", "2025-10-28", None, 2, 90.0),
    ("20251231", "2026-03-28", None, 2, 110.0),
    ("20260331", "2026-04-25", None, 2, 120.0),
    ("20260630", "2026-08-20", None, 2, 130.0),
]


def _patch_frames(monkeypatch, income=None, balance=None, structure=None,
                  kline=None, factors=None):
    monkeypatch.setattr(feeds, '_calendar_dates', lambda begin, end: pd.bdate_range(begin, end))
    if income is not None:
        monkeypatch.setattr(feeds, "_raw_income", lambda codes, b, e: {"600001": income})
    if balance is not None:
        monkeypatch.setattr(feeds, "_raw_balance_sheets",
                            lambda codes, b, e: {"600001": balance})
    if structure is not None:
        monkeypatch.setattr(feeds, "_raw_equity_structure",
                            lambda codes, b, e: {"600001": structure})
    if kline is not None:
        monkeypatch.setattr(feeds, "_raw_kline", lambda codes, b, e: kline)
    if factors is not None:
        monkeypatch.setattr(feeds, "_raw_adj_factors", lambda codes, b, e: factors)


def _balance():
    return _balance_rows([
        ("20260630", "2026-08-20", None, 1, 20_000.0),
        ("20260331", "2026-04-25", None, 1, 19_000.0),
    ])


def _structure():
    return _structure_rows([("2020-01-01", 10_000.0)])   # 万股


def test_fundamentals_core_ratios(monkeypatch):
    _patch_frames(monkeypatch, income=_income_rows(QUARTERS),
                  balance=_balance(), structure=_structure())
    frame = feeds.fetch_fundamentals(
        ["600001"], ASOF, raw_closes={"600001": 20.0})
    row = frame.loc["600001"]
    assert row["roe_ttm_pct"] == pytest.approx(450.0 / 20_000.0 * 100)
    assert row["np_yoy_pct"] == pytest.approx(130.0 / 80.0 * 100 - 100)
    assert pd.isna(row.adjusted_profit) and pd.isna(row.adjusted_yoy_pct)
    # TTM = 110+120+130+90 = 450；总市值 = 10_000万股×1e4×20元 = 2e9
    assert row["pe_ttm"] == pytest.approx(2e9 / 450.0)
    assert row["pe_used"] == row["pe_ttm"] and pd.isna(row["normalized_pe"])
    assert row["pb"] == pytest.approx(2e9 / 20_000.0)


@pytest.mark.parametrize(('margin', 'expected_pe'), [(0.10, 2e9 / 45e6), (0.0, np.inf), (None, None)])
def test_normalized_pe_uses_visible_annual_median_and_consecutive_quarterly_revenue(
        monkeypatch, margin, expected_pe):
    quarters = _income_rows(QUARTERS).assign(TOT_OPERA_REV=[80e6, 90e6, 110e6, 120e6, 130e6])
    annual = _income_rows([
        ('20221231', '2023-04-20', None, 1, -300e6),
        ('20231231', '2024-04-20', None, 1, -90e6),
        ('20241231', '2025-04-20', None, 1, 400e6 * margin) if margin is not None
        else ('20241231', '2026-10-01', None, 1, 200e6),
        ('20251231', '2026-04-20', None, 1, 150e6),
        ('20251231', '2026-10-02', None, 1, 350e6),
        ('20260630', '2026-08-20', None, 1, 300e6),
    ]).assign(TOT_OPERA_REV=[300e6, 300e6, 400e6, 500e6, 500e6, 200e6])
    _patch_frames(monkeypatch, income=pd.concat([quarters, annual], ignore_index=True),
                  balance=_balance(), structure=_structure())

    row = feeds.fetch_fundamentals(['600001'], ASOF, raw_closes={'600001': 20.0}).loc['600001']

    if expected_pe is None:
        assert pd.isna(row['normalized_pe']) and row['pe_used'] == row['pe_ttm']
    else:
        assert row['normalized_pe'] == pytest.approx(expected_pe)
        assert row['pe_used'] == row['normalized_pe']


def test_unpublished_quarter_invisible(monkeypatch):
    """披露日晚于截止日的报告期不可见（财报未披露 → 同比算不出来 → 剔除）。"""
    rows = list(QUARTERS[:-1]) + [("20260630", "2026-10-01", None, 2, 130.0)]
    _patch_frames(monkeypatch, income=_income_rows(rows),
                  balance=_balance(), structure=_structure())
    frame = feeds.fetch_fundamentals(["600001"], ASOF, raw_closes={"600001": 20.0})
    assert frame.isna().any(axis=1).all()   # 2026Q2 未披露 → 最新单季为 2026Q1，去年同季缺失 → 不可比


def test_correction_keeps_latest_disclosure(monkeypatch):
    """同一报告期多次披露（更正）取最晚披露行。"""
    rows = list(QUARTERS) + [("20260630", "2026-08-25", None, 2, 140.0)]
    _patch_frames(monkeypatch, income=_income_rows(rows),
                  balance=_balance(), structure=_structure())
    frame = feeds.fetch_fundamentals(["600001"], ASOF, raw_closes={"600001": 20.0})
    assert frame.loc["600001"]["roe_ttm_pct"] == pytest.approx(
        460.0 / 20_000.0 * 100)


def test_cumulative_statement_type_ignored(monkeypatch):
    """STATEMENT_TYPE=1（累计口径）的利润行不进单季序列。"""
    rows = list(QUARTERS) + [("20260630", "2026-08-20", None, 1, 999.0)]
    _patch_frames(monkeypatch, income=_income_rows(rows),
                  balance=_balance(), structure=_structure())
    frame = feeds.fetch_fundamentals(["600001"], ASOF, raw_closes={"600001": 20.0})
    assert frame.loc["600001"]["roe_ttm_pct"] == pytest.approx(
        450.0 / 20_000.0 * 100)


def test_growth_prefers_visible_restated_prior_quarter(monkeypatch):
    """去年同季优先使用截至 asof 已披露的同合并范围重述单季(STATEMENT_TYPE=3)。"""
    # 模拟 002128（电投能源）：2026Q3 披露时将 2025Q3 从 13.31 亿重述为 18.03 亿
    rows = [
        ("20250930", "2025-10-24", "2025-10-24", 2, 13.31371e8),
        ("20250930", "2026-10-23", "2026-10-23", 3, 18.03487e8),
        ("20251231", "2026-04-15", "2026-04-15", 2, 13.01148e8),
        ("20260331", "2026-04-15", "2026-04-15", 2, 20.01108e8),
        ("20260630", "2026-08-26", "2026-08-26", 2, 32.91575e8),
        ("20260930", "2026-10-23", "2026-10-23", 2, 23.91902e8),
    ]
    _patch_frames(monkeypatch, income=_income_rows(rows),
                  balance=_balance(), structure=_structure())

    # 截止 2026-12-08：2026Q3 重述基数可见，同比按重述口径计算，TTM 仍为最近四季
    after = feeds.fetch_fundamentals(["600001"], "2026-12-08", raw_closes={"600001": 20.0}).loc["600001"]
    assert after["np_yoy_pct"] == pytest.approx((23.91902e8 - 18.03487e8) / 18.03487e8 * 100.0)
    expected_ttm = 13.01148e8 + 20.01108e8 + 32.91575e8 + 23.91902e8
    assert after["roe_ttm_pct"] == pytest.approx(expected_ttm / 20_000.0 * 100.0)

    # 截止 2026-10-22（2026Q3 披露前）：未见 2025Q3 重述行，2025Q3 只落回原单季口径（此处最新季为 2026Q2）
    rows_with_q2_base = [
        ("20250630", "2025-08-28", "2025-08-28", 2, 12.27522e8),
        ("20250630", "2026-10-25", "2026-10-25", 3, 19.89909e8),
    ] + rows
    _patch_frames(monkeypatch, income=_income_rows(rows_with_q2_base),
                  balance=_balance(), structure=_structure())
    before = feeds.fetch_fundamentals(["600001"], "2026-10-22", raw_closes={"600001": 20.0}).loc["600001"]
    assert before["np_yoy_pct"] == pytest.approx((32.91575e8 - 12.27522e8) / 12.27522e8 * 100.0)


def test_growth_restated_same_day_tie_and_conflict_handling(monkeypatch):
    """同日既有原单季(2)又有重述单季(3)时优先取重述(3)；重述自身冲突时置未知不回落原口径。"""
    tied_rows = list(QUARTERS) + [("20250630", "2025-08-20", None, 3, 100.0)]
    _patch_frames(monkeypatch, income=_income_rows(tied_rows),
                  balance=_balance(), structure=_structure())
    row = feeds.fetch_fundamentals(["600001"], ASOF, raw_closes={"600001": 20.0}).loc["600001"]
    assert row["np_yoy_pct"] == pytest.approx((130.0 - 100.0) / 100.0 * 100.0)

    conflicted_restatement = list(QUARTERS) + [
        ("20250630", "2026-08-20", None, 3, 100.0),
        ("20250630", "2026-08-20", None, 3, 105.0),
    ]
    _patch_frames(monkeypatch, income=_income_rows(conflicted_restatement),
                  balance=_balance(), structure=_structure())
    bad = feeds.fetch_fundamentals(["600001"], ASOF, raw_closes={"600001": 20.0}).loc["600001"]
    assert pd.isna(bad["np_yoy_pct"])


def test_negative_prior_year_growth_uses_absolute_base(monkeypatch):
    rows = [("20250630", "2025-08-20", None, 2, -90.0)] + list(QUARTERS[1:])
    _patch_frames(monkeypatch, income=_income_rows(rows),
                  balance=_balance(), structure=_structure())
    frame = feeds.fetch_fundamentals(["600001"], ASOF, raw_closes={"600001": 20.0})
    assert frame.loc['600001', 'np_yoy_pct'] == pytest.approx((130. + 90.) / 90. * 100.)


def test_growth_uses_parent_profit_independently_of_consolidated_profit(monkeypatch):
    income = _income_rows(QUARTERS)
    income.loc[0, 'NET_PRO_INCL_MIN_INT_INC'] = 200.
    income.loc[4, 'NET_PRO_INCL_MIN_INT_INC'] = 300.
    _patch_frames(monkeypatch, income=income, balance=_balance(), structure=_structure())
    row = feeds.fetch_fundamentals(['600001'], ASOF, raw_closes={'600001': 20.}).loc['600001']
    assert row['np_yoy_pct'] == pytest.approx(62.5)
    assert row['roe_ttm_pct'] == pytest.approx(450. / 20_000. * 100.)


@pytest.mark.parametrize('case', ['field_missing', 'latest_missing', 'zero_base'])
def test_growth_missing_data_does_not_fall_back_to_consolidated_or_older_quarter(monkeypatch, case):
    income = _income_rows(QUARTERS)
    if case == 'field_missing':
        income = income.drop(columns='NET_PRO_EXCL_MIN_INT_INC')
    elif case == 'latest_missing':
        income.loc[4, 'NET_PRO_EXCL_MIN_INT_INC'] = np.nan
    else:
        income.loc[0, 'NET_PRO_EXCL_MIN_INT_INC'] = 0.
    _patch_frames(monkeypatch, income=income, balance=_balance(), structure=_structure())
    row = feeds.fetch_fundamentals(['600001'], ASOF, raw_closes={'600001': 20.}).loc['600001']
    assert pd.isna(row['np_yoy_pct'])
    assert pd.notna(row['roe_ttm_pct']) == (case == 'zero_base')


def test_missing_latest_parent_profit_does_not_use_older_ttm(monkeypatch):
    income = _income_rows(QUARTERS)
    income.loc[4, 'NET_PRO_EXCL_MIN_INT_INC'] = np.nan
    _patch_frames(monkeypatch, income=income, balance=_balance(), structure=_structure())
    row = feeds.fetch_fundamentals(['600001'], ASOF, raw_closes={'600001': 20.}).loc['600001']
    assert pd.isna(row['roe_ttm_pct']) and pd.isna(row['pe_ttm'])
    assert pd.isna(row['np_yoy_pct'])


def test_negative_ttm_yields_negative_pe_passing_upper_bound(monkeypatch):
    rows = list(QUARTERS[:1]) + [
        ("20250930", "2025-10-28", None, 2, 90.0),
        ("20251231", "2026-03-28", None, 2, -400.0),
        ("20260331", "2026-04-25", None, 2, 120.0),
        ("20260630", "2026-08-20", None, 2, 130.0)]
    _patch_frames(monkeypatch, income=_income_rows(rows),
                  balance=_balance(), structure=_structure())
    frame = feeds.fetch_fundamentals(["600001"], ASOF, raw_closes={"600001": 20.0})
    # TTM = 90-400+120+130 = -60 → PE 为负（无下界，可通过）
    assert frame.loc["600001"]["pe_ttm"] < 0


def test_missing_balance_sheet_excluded(monkeypatch):
    _patch_frames(monkeypatch, income=_income_rows(QUARTERS),
                  balance=_balance_rows([]), structure=_structure())
    frame = feeds.fetch_fundamentals(["600001"], ASOF, raw_closes={"600001": 20.0})
    assert frame.isna().any(axis=1).all()


def test_missing_ttm_quarter_cannot_make_incomplete_pe(monkeypatch):
    rows = [r for r in QUARTERS if r[0] != "20250930"]
    _patch_frames(monkeypatch, income=_income_rows(rows),
                  balance=_balance(), structure=_structure())
    frame = feeds.fetch_fundamentals(["600001"], ASOF, raw_closes={"600001": 20.0})
    assert frame.isna().any(axis=1).all()


def test_fundamentals_batches_release_raw_frames_and_preserve_old_shares(monkeypatch):
    import weakref
    codes = [f"{600001 + i}" for i in range(70)]
    refs = []
    calls = []

    def income(batch, begin, end):
        # 上一批函数已返回；全市场累积原表的写法会使此断言失败。
        assert all(ref() is None for ref in refs)
        assert begin == "2022-12-31" and end == ASOF
        calls.append(batch)
        frames = {c: _income_rows(QUARTERS) for c in batch}
        refs.extend(weakref.ref(df) for df in frames.values())
        return frames

    def structure(batch, begin, end):
        assert begin == "1990-01-01" and end == ASOF
        return {c: _structure() for c in batch}  # 2020 年股本仍有效

    monkeypatch.setattr(feeds, "_raw_income", income)
    monkeypatch.setattr(feeds, "_raw_balance_sheets",
                        lambda batch, b, e: {c: _balance() for c in batch})
    monkeypatch.setattr(feeds, "_raw_equity_structure", structure)
    frame = feeds.fetch_fundamentals(codes, ASOF, raw_closes={c: 20.0 for c in codes})
    assert list(frame.index) == codes
    assert [len(batch) for batch in calls] == [32, 32, 6]
    assert all(ref() is None for ref in refs)
    assert frame.loc["600001", "pb"] == pytest.approx(2e9 / 20_000.0)


def _income_with_adjusted_cumulative(prior, current, *, current_parent=130.):
    ordinary_quarters = _income_rows(QUARTERS)
    ordinary_quarters.loc[4, 'NET_PRO_EXCL_MIN_INT_INC'] = current_parent
    cumulative = _income_rows([
        ('20250331', '2025-04-25', None, 1, 60.),
        ('20250630', '2025-08-20', None, 1, 140.),
        ('20260331', '2026-04-25', None, 1, 120.),
        ('20260630', '2026-08-20', None, 1, 120. + current_parent),
    ]).assign(NET_PRO_AFTER_DED_NR_GL=[100., 100. + prior, 140., 140. + current])
    return pd.concat([ordinary_quarters, cumulative], ignore_index=True)


@pytest.mark.parametrize(('prior', 'current', 'growth'), [
    (-80., 120., 250.), (0., -10., np.nan), (np.nan, 120., np.nan),
    (80., np.nan, np.nan), (np.inf, 120., np.nan), (80., 0., -100.),
])
def test_adjusted_metrics_keep_current_independent_of_base(monkeypatch, prior, current, growth):
    income = _income_with_adjusted_cumulative(prior, current)
    _patch_frames(monkeypatch, income=income, balance=_balance(), structure=_structure())
    row = feeds.fetch_fundamentals(['600001'], ASOF, {'600001': 20.}).loc['600001']
    assert row.adjusted_profit == pytest.approx(current, nan_ok=True)
    assert row.adjusted_yoy_pct == pytest.approx(growth, nan_ok=True)
    assert row.np_yoy_pct == pytest.approx(62.5)


def test_adjusted_metrics_use_visible_cumulative_quarters_and_reject_conflicts(monkeypatch):
    correction = _income_rows([
        ('20260630', '2026-08-20', '2026-10-01', 1, 250.),
    ]).assign(NET_PRO_AFTER_DED_NR_GL=[215.])
    income = pd.concat([_income_with_adjusted_cumulative(50., 60.), correction], ignore_index=True)
    _patch_frames(monkeypatch, income=income, balance=_balance(), structure=_structure())
    row = feeds.fetch_fundamentals(['600001'], ASOF, {'600001': 20.}).loc['600001']
    assert row.adjusted_profit == 60. and row.adjusted_yoy_pct == pytest.approx(20.)
    income.loc[income.index[-1], 'ACTUAL_ANN_DATE'] = '2026-08-20'
    row = feeds.fetch_fundamentals(['600001'], ASOF, {'600001': 20.}).loc['600001']
    assert pd.isna(row.adjusted_profit) and pd.isna(row.adjusted_yoy_pct)
    assert row.np_yoy_pct == pytest.approx(62.5)


def test_amazingdata_fallback_derives_quarter_and_yoy_from_cumulative_deducted_profit(monkeypatch):
    income = _income_with_adjusted_cumulative(-80., 120.)
    _patch_frames(monkeypatch, income=income, balance=_balance(), structure=_structure())

    row = feeds.fetch_fundamentals(['600001'], ASOF, {'600001': 20.}).loc['600001']

    assert row.adjusted_profit == pytest.approx(120.)
    assert row.adjusted_yoy_pct == pytest.approx(250.)
    assert row.np_yoy_pct == pytest.approx(62.5)


def test_new_report_without_comparable_base_cannot_reuse_old_growth(monkeypatch):
    report = _income_rows([('20260930', '2026-10-22', None, 1, 300.)]).assign(NET_PRO_AFTER_DED_NR_GL=[290.])
    income = pd.concat([_income_with_adjusted_cumulative(10., 60.), report], ignore_index=True)
    income['REPORTING_PERIOD'] = income['REPORTING_PERIOD'].astype(int)
    _patch_frames(monkeypatch, income=income, balance=_balance(), structure=_structure())
    def snapshot(day):
        return feeds.fetch_fundamentals(['600001'], day, {'600001': 20.}).loc['600001']

    assert snapshot('2026-10-21').adjusted_yoy_pct == pytest.approx(500.)
    row = snapshot('2026-10-22')
    assert row.adjusted_profit == pytest.approx(90.)
    assert pd.isna(row.adjusted_yoy_pct)


def test_ad_cannot_reuse_prior_deducted_profit_after_visible_single_quarter_restatement(monkeypatch):
    restated = _income_rows([('20250630', '2026-09-30', None, 3, 96.)])
    income = pd.concat([_income_with_adjusted_cumulative(80., 120.), restated], ignore_index=True)
    _patch_frames(monkeypatch, income=income, balance=_balance(), structure=_structure())

    before = feeds.fetch_fundamentals(['600001'], '2026-09-29', {'600001': 20.}).loc['600001']
    after = feeds.fetch_fundamentals(['600001'], ASOF, {'600001': 20.}).loc['600001']

    assert before.adjusted_yoy_pct == pytest.approx(50.)
    assert after.adjusted_profit == pytest.approx(120.)
    assert pd.isna(after.adjusted_yoy_pct)
    assert after.np_yoy_pct == pytest.approx((130. - 96.) / 96. * 100.)


@pytest.mark.parametrize(('statement_type', 'actual_ann', 'revised_parent'), [
    (4, '2026-08-20', 125.),  # 可见的累计重述，扣非缺失
    (1, '2026-08-25', 120.),  # 上一季更正晚于本期累计报表，不能混减
])
def test_ad_cannot_subtract_known_incompatible_cumulative_amount(monkeypatch, statement_type, actual_ann, revised_parent):
    restated = _income_rows([('20260331', '2026-04-25', actual_ann, statement_type, revised_parent)])
    restated['NET_PRO_AFTER_DED_NR_GL'] = np.nan if statement_type == 4 else 160.
    income = pd.concat([_income_with_adjusted_cumulative(80., 120.), restated], ignore_index=True)
    _patch_frames(monkeypatch, income=income, balance=_balance(), structure=_structure())

    row = feeds.fetch_fundamentals(['600001'], ASOF, {'600001': 20.}).loc['600001']

    assert pd.isna(row.adjusted_profit) and pd.isna(row.adjusted_yoy_pct)


@pytest.mark.parametrize(('reports', 'expected_amount', 'expected_growth'), [
    ([('20241231', '2025-04-01', 900.), ('20250331', '2025-04-25', 50.),
      ('20251231', '2026-04-01', 180.), ('20260331', '2026-04-25', 75.)], 75., 50.),
    ([('20240930', '2024-10-25', 80.), ('20241231', '2025-04-01', 120.),
      ('20250930', '2025-10-25', 180.), ('20251231', '2026-04-01', 240.)], 60., 50.),
    ([('20240930', '2024-10-25', 80.), ('20241231', '2025-04-01', 120.),
      ('20250630', '2025-08-20', 140.), ('20251231', '2026-04-01', 240.)], np.nan, np.nan),
])
def test_ad_q1_q4_and_missing_preceding_quarter(monkeypatch, reports, expected_amount, expected_growth):
    income = _income_rows([(p, d, None, 1, amount) for p, d, amount in reports])
    income['NET_PRO_AFTER_DED_NR_GL'] = [amount for _, _, amount in reports]
    _patch_frames(monkeypatch, income=income, balance=_balance(), structure=_structure())

    row = feeds.fetch_fundamentals(['600001'], ASOF, {'600001': 20.}).loc['600001']

    assert row.adjusted_profit == pytest.approx(expected_amount, nan_ok=True)
    assert row.adjusted_yoy_pct == pytest.approx(expected_growth, nan_ok=True)


def _stub_eastmoney_quarter(monkeypatch, **fields):
    record = eastmoney_profits.Quarter(**{
        'period': date(2026, 6, 30), 'published': date(2026, 8, 20),
        'updated': date(2026, 8, 20), 'metrics': (110., 9.), **fields,
    })
    calls = []

    def fetch(codes, asof, **kwargs):
        calls.append((list(codes), asof))
        return {'600001': record} if '600001' in codes else {}

    monkeypatch.setattr(eastmoney_profits, 'fetch', fetch)
    return calls


def test_visible_eastmoney_pair_wins_over_ad(monkeypatch):
    _patch_frames(monkeypatch, income=_income_with_adjusted_cumulative(80., 120.),
                  balance=_balance(), structure=_structure())
    calls = _stub_eastmoney_quarter(monkeypatch)
    row = feeds.fetch_fundamentals(['600001'], ASOF, {'600001': 20.}).loc['600001']

    # 东财 9% 不过资格门槛，不能用 AD 的 50% 替代，也不能用来重新计算东财同比。
    assert (row.adjusted_profit, row.adjusted_yoy_pct) == pytest.approx((110., 9.))
    assert feeds.fetch_fundamentals(['600001'], ASOF, {'600001': 20.}, min_profit_yoy=10.).empty
    assert calls == [(['600001'], pd.Timestamp(ASOF).date())] * 2


@pytest.mark.parametrize('stub', ['empty', 'raises', 'unpaired_same_version'])
def test_unavailable_or_unpaired_eastmoney_falls_back_to_ad(monkeypatch, stub):
    _patch_frames(monkeypatch, income=_income_with_adjusted_cumulative(80., 120.),
                  balance=_balance(), structure=_structure())
    if stub == 'empty':
        pass  # 自动 fixture 已让东财查询返回空
    elif stub == 'raises':
        def boom(codes, asof, **kwargs):
            raise RuntimeError('东财不可用')
        monkeypatch.setattr(eastmoney_profits, 'fetch', boom)
    else:
        _stub_eastmoney_quarter(monkeypatch, metrics=None)

    row = feeds.fetch_fundamentals(['600001'], ASOF, {'600001': 20.}).loc['600001']

    assert (row.adjusted_profit, row.adjusted_yoy_pct) == pytest.approx((120., 50.))


def test_known_newer_eastmoney_disclosure_cannot_fall_back_to_ad_old_report(monkeypatch):
    signal_asof = '2026-10-23'
    _patch_frames(monkeypatch, income=_income_with_adjusted_cumulative(80., 120.),
                  balance=_balance(), structure=_structure())
    _stub_eastmoney_quarter(monkeypatch, period=date(2026, 9, 30), published=date(2026, 10, 22),
                            updated=date(2026, 10, 22), metrics=None)

    row = feeds.fetch_fundamentals(['600001'], signal_asof, {'600001': 20.}).loc['600001']

    assert pd.isna(row.adjusted_profit) and pd.isna(row.adjusted_yoy_pct)


def test_newer_valid_eastmoney_pair_wins_over_ad_previous_quarter(monkeypatch):
    signal_asof = '2026-10-23'
    _patch_frames(monkeypatch, income=_income_with_adjusted_cumulative(80., 120.),
                  balance=_balance(), structure=_structure())
    _stub_eastmoney_quarter(monkeypatch, period=date(2026, 9, 30), published=date(2026, 10, 22),
                            updated=date(2026, 10, 22), metrics=(100., 20.))

    row = feeds.fetch_fundamentals(['600001'], signal_asof, {'600001': 20.}).loc['600001']

    assert (row.adjusted_profit, row.adjusted_yoy_pct) == pytest.approx((100., 20.))


def test_single_eastmoney_fetch_covers_all_codes_before_ad_batches(monkeypatch):
    codes = ['600001', '600002', '600003', '600004', '600005']
    calls = []
    monkeypatch.setattr(feeds, 'FUNDAMENTAL_BATCH_SIZE', 2)
    monkeypatch.setattr(feeds, '_raw_income', lambda batch, b, e: {})
    monkeypatch.setattr(feeds, '_raw_balance_sheets', lambda batch, b, e: {})
    monkeypatch.setattr(feeds, '_raw_equity_structure', lambda batch, b, e: {})
    monkeypatch.setattr(feeds, 'raw_closes_at', lambda batch, day: {code: 20.0 for code in batch})
    monkeypatch.setattr(eastmoney_profits, 'fetch',
                        lambda batch, day, **kwargs: calls.append((list(batch), day)) or {})

    feeds.fetch_fundamentals(codes, ASOF)

    assert calls == [(codes, pd.Timestamp(ASOF).date())]


def test_candidate_fundamentals_only_fetch_valuations_for_growth_survivors(monkeypatch):
    codes = ["600001", "600002", "600003", "600004", "600005", "600006"]
    survivors = ["600001", "600004", "600006"]
    income = {code: _income_with_adjusted_cumulative(80., 130.) for code in codes}
    # 归母增速不达标仍可入选。扣非亏损收窄 50% 仍不可买。
    income['600001'] = _income_with_adjusted_cumulative(80., 130., current_parent=70.)
    income['600002'] = _income_with_adjusted_cumulative(-100., -50.)
    income['600003'] = _income_with_adjusted_cumulative(80., 88.)
    income['600005'] = _income_with_adjusted_cumulative(80., np.nan)
    calls = []

    def fetch(kind, batch, values):
        calls.append((kind, batch))
        return {code: values[code] for code in batch}

    monkeypatch.setattr(feeds, 'FUNDAMENTAL_BATCH_SIZE', 2)
    monkeypatch.setattr(feeds, '_raw_income', lambda batch, b, e: fetch('income', batch, income))
    monkeypatch.setattr(feeds, '_raw_balance_sheets', lambda batch, b, e:
                        fetch('balance', batch, dict.fromkeys(codes, _balance())))
    monkeypatch.setattr(feeds, '_raw_equity_structure', lambda batch, b, e:
                        fetch('shares', batch, dict.fromkeys(codes, _structure())))
    monkeypatch.setattr(feeds, 'raw_closes_at', lambda batch, day:
                        fetch('close', batch, dict.fromkeys(codes, 20.0)))
    full = feeds.fetch_fundamentals(codes, ASOF)
    calls.clear()

    staged = feeds.fetch_fundamentals(codes, ASOF, min_profit_yoy=10.0)

    pd.testing.assert_frame_equal(staged, full.loc[survivors])
    assert calls == [('income', codes[:2]), ('income', codes[2:4]), ('income', codes[4:]),
                     ('close', survivors), ('balance', survivors[:2]), ('shares', survivors[:2]),
                     ('balance', survivors[2:]), ('shares', survivors[2:])]

    calls.clear()
    assert feeds.fetch_fundamentals(['600003'], ASOF, min_profit_yoy=10.0).empty
    with pytest.raises(RuntimeError, match='候选扣非同比全部未知'):
        feeds.fetch_fundamentals(['600005'], ASOF, min_profit_yoy=10.0)
    assert calls == [('income', ['600003']), ('income', ['600005'])]


# ── 前复权收盘 ──

def _kline_fixture(dates, closes):
    return {"600001": pd.DataFrame({
        "code": "600001.SH", "kline_time": dates,
        "close": closes, "volume": 1000, "amount": 10000.0})}


def test_closes_adjusted_and_windowed(monkeypatch):
    n = 140
    dates = pd.date_range(end=ASOF, periods=n, freq="B")
    raw = [30.] * 60 + [15.] * 79 + [10.]
    factors = pd.DataFrame({"600001.SH": 1.0}, index=dates)
    factors.iloc[60, 0] = 2.
    factors.iloc[-1, 0] = 1.5
    factors.loc[dates[-1] + pd.Timedelta(days=1)] = 3.
    _patch_frames(monkeypatch,
                  kline=_kline_fixture(dates, raw), factors=factors)
    closes = feeds.fetch_closes(["600001"], ASOF, rows=121)
    assert closes.index.equals(dates[-121:])
    np.testing.assert_allclose(closes["600001"], 10.)


def test_ex_date_does_not_create_next_day_loss(monkeypatch):
    # 美的集团 2016-05-06 除权，下一交易日收盘价不变。
    dates = pd.to_datetime(["2016-05-05", "2016-05-06", "2016-05-09"])
    kline = pd.DataFrame({"kline_time": dates, "close": [32.99, 20.35, 20.35]})
    multiplier = 1.5568665143525258
    factors = pd.DataFrame({"000333.SZ": [1., multiplier, 1.]}, index=dates)
    _patch_frames(monkeypatch, kline={"000333": kline}, factors=factors)
    result = feeds.fetch_closes(["000333"], "2016-05-09", rows=3)
    np.testing.assert_allclose(result["000333"], [32.99 / multiplier, 20.35, 20.35])


def test_factor_on_missing_bar_applies_without_filling_close(monkeypatch):
    dates = pd.bdate_range(end=ASOF, periods=4)
    factors = pd.DataFrame({"600001": [1., 2., 1., 1.]}, index=dates)
    _patch_frames(monkeypatch, kline=_kline_fixture(dates.delete(1), [20., 10., 11.]),
                  factors=factors)
    result = feeds.fetch_closes(["600001"], ASOF, rows=4)
    np.testing.assert_allclose(result["600001"], [10., np.nan, 10., 11.])


@pytest.mark.parametrize("bad", [np.nan, 0., -1., np.inf])
def test_invalid_factor_after_event_drops_code(monkeypatch, bad):
    dates = pd.bdate_range(end=ASOF, periods=4)
    factors = pd.DataFrame({"600001": [1., 2., bad, 1.]}, index=dates)
    _patch_frames(monkeypatch, kline=_kline_fixture(dates, [20., 10., 10., 10.]),
                  factors=factors)
    assert feeds.fetch_closes(["600001"], ASOF, rows=4).empty


@pytest.mark.parametrize("second_ref", [16.50, 15.0, np.nan, None])
def test_repeated_factor_needs_preclose_confirmation(monkeypatch, second_ref):
    # 华荣股份 7 月 3 日和 6 日返回相同乘数，实际只有 3 日除权。
    dates = pd.to_datetime(["2026-07-02", "2026-07-03", "2026-07-06"])
    mult = 1.0597826007713225
    factors = pd.DataFrame({"603855.SH": [1., mult, mult], "600001.SH": 1.}, index=dates)
    kline = _kline_fixture(dates, [8., 9., 10.])
    kline["603855"] = pd.DataFrame({"kline_time": dates, "close": [17.55, 16.50, 17.63]})
    _patch_frames(monkeypatch, kline=kline, factors=factors)
    calls = []

    def status(codes, day):
        calls.append((codes, day))
        ref = 16.56 if day == "2026-07-03" else second_ref
        if ref is None:
            raise RuntimeError("前收不可用")
        return pd.DataFrame({"MARKET_CODE": ["603855.SH"], "PRECLOSE": pd.array([ref], dtype="Float64")})

    monkeypatch.setattr(feeds, "_raw_status", status)
    result = feeds.fetch_closes(list(kline), "2026-07-06", rows=3)
    np.testing.assert_allclose(result["600001"], [8., 9., 10.])
    assert calls == [(["603855"], "2026-07-03"), (["603855"], "2026-07-06")]
    if second_ref == 16.50:
        np.testing.assert_allclose(result["603855"], [17.55 / mult, 16.50, 17.63])
    else:
        assert "603855" not in result


def test_equal_multipliers_with_two_confirmed_adjustments(monkeypatch):
    # 构造两次真实调整，不能只按乘数相同去重。
    dates = pd.bdate_range(end=ASOF, periods=4)
    factors = pd.DataFrame({"600001": [1., 2., 2., 1.]}, index=dates)
    _patch_frames(monkeypatch, kline=_kline_fixture(dates, [40., 20., 10., 11.]),
                  factors=factors)
    refs = {dates[1].date().isoformat(): 20., dates[2].date().isoformat(): 10.}
    monkeypatch.setattr(feeds, "_raw_status", lambda codes, day: pd.DataFrame(
        {"MARKET_CODE": codes, "PRECLOSE": [refs[day]]}))
    result = feeds.fetch_closes(["600001"], ASOF, rows=4)
    np.testing.assert_allclose(result["600001"], [10., 10., 10., 11.])


def test_closes_missing_factor_drops_code(monkeypatch):
    dates = pd.date_range(end=ASOF, periods=130, freq="B")
    _patch_frames(monkeypatch, kline=_kline_fixture(dates, [10.0] * 130),
                  factors=pd.DataFrame())
    closes = feeds.fetch_closes(["600001"], ASOF)
    assert closes.empty


# ── 状态与解禁 ──

def test_status_normalization(monkeypatch):
    raw = pd.DataFrame({
        "MARKET_CODE": ["600001.SS", "600002.SS"],
        "TRADE_DATE": [ASOF, ASOF],
        "IS_ST_SEC": ["1", "0"],
        "IS_SUSP_SEC": ["0", "1"],
        "PRECLOSE": [10.0, np.nan],
        "HIGH_LIMITED": [11.0, np.nan],
        "LOW_LIMITED": [9.0, np.nan],
    })
    monkeypatch.setattr(feeds, "_raw_status", lambda codes, date: raw)
    status = feeds.fetch_screening_status(["600001", "600002"], ASOF)
    assert bool(status.at["600001", "is_st"]) is True
    assert bool(status.at["600002", "is_suspended"]) is True


def test_day_limits_missing_official_values_do_not_invent_ten_percent(monkeypatch):
    monkeypatch.setattr(feeds, "fetch_execution_status", lambda codes, date: pd.DataFrame())
    limits = feeds.day_limits(["600001"], "2026-10-01", {"600001": 10.0})
    assert limits == {}


# ── 扣非 ROE_TTM（V1.2） ──

def _cumulative_deducted(rows):
    """rows: (period, ann_date, stmt_type, parent_cumulative, deducted_cumulative)。"""
    return _income_rows([(p, a, None, st, par) for p, a, st, par, _ in rows]).assign(
        NET_PRO_AFTER_DED_NR_GL=[ded for _, _, _, _, ded in rows])


def test_deducted_roe_uses_four_continuous_deducted_quarters(monkeypatch):
    cumulative = _cumulative_deducted([
        ('20250331', '2025-04-25', 1, 70., 0.),
        ('20250630', '2025-08-20', 1, 150., 80.),
        ('20250930', '2025-10-28', 1, 240., 160.),
        ('20251231', '2026-03-28', 1, 350., 240.),
        ('20260331', '2026-04-25', 1, 120., 120.),
        ('20260630', '2026-08-20', 1, 250., 160.),
    ])
    income = pd.concat([_income_rows(QUARTERS), cumulative], ignore_index=True)
    _patch_frames(monkeypatch, income=income, balance=_balance(), structure=_structure())
    row = feeds.fetch_fundamentals(['600001'], ASOF, {'600001': 20.}).loc['600001']
    # 最近四季单季扣非 = 80, 80, 120, 40 → 320；归母 TTM = 450
    assert row['roe_deduct_ttm_pct'] == pytest.approx(320. / 20_000. * 100.)
    assert row['roe_ttm_pct'] == pytest.approx(450. / 20_000. * 100.)
    assert row['pe_ttm'] == pytest.approx(2e9 / 450.)
    assert row['adjusted_profit'] == pytest.approx(40.)
    assert row['adjusted_yoy_pct'] == pytest.approx(-50.)


def test_deducted_roe_missing_quarter_or_unpublished_report_is_unknown(monkeypatch):
    rows = [
        ('20250331', '2025-04-25', 1, 70., 0.),
        ('20250630', '2025-08-20', 1, 150., 80.),
        ('20251231', '2026-03-28', 1, 350., 240.),
        ('20260331', '2026-04-25', 1, 120., 120.),
        ('20260630', '2026-08-20', 1, 250., 160.),
    ]
    _patch_frames(monkeypatch,
                  income=pd.concat([_income_rows(QUARTERS), _cumulative_deducted(rows)],
                                   ignore_index=True),
                  balance=_balance(), structure=_structure())
    row = feeds.fetch_fundamentals(['600001'], ASOF, {'600001': 20.}).loc['600001']
    assert pd.isna(row['roe_deduct_ttm_pct'])
    assert row['roe_ttm_pct'] == pytest.approx(450. / 20_000. * 100.)
