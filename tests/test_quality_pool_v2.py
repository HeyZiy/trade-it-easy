"""质量池的故障恢复/未知数据/行业约束；合成数据不代表策略收益。"""
import datetime as dt

import numpy as np
import pandas as pd
import pytest

from src.quality_pool import execution, feeds, screener, signal
from test_quality_pool_state import (
    env, _patch_signal_data,
)


def test_missing_values_defer_holding_without_rebalancing_and_recover_next_day(env):
    _patch_signal_data(env)
    saved = signal.empty_state()
    original = feeds.fetch_fundamentals

    def missing(codes, asof, raw_closes=None, **kwargs):
        frame = original(codes, asof, raw_closes, **kwargs)
        frame.loc['600001', ['pe_used', 'normalized_pe', 'pe_ttm']] = np.nan
        return frame

    env.setattr(feeds, 'fetch_fundamentals', missing)
    signal.run_signal(dt.date(2026, 10, 2), state=saved,
                      held_codes={"600001"}, state_writer=lambda _: None)
    plan = saved['pending_plan']
    assert '600001' in plan['selected'] and '600001' in plan['deferred']
    assert '600001' not in plan['exit_reasons']
    _patch_signal_data(env)
    signal.run_signal(dt.date(2026, 10, 5), state=saved,
                      held_codes={"600001"}, state_writer=lambda _: None)
    assert saved['pending_plan']['deferred'] == [] and '600001' in saved['pending_plan']['kept']


def test_quality_failure_adds_exit_and_allows_fresh_entries(env):
    _patch_signal_data(env)
    saved = signal.empty_state()
    original = feeds.fetch_fundamentals

    def low_roe(codes, asof, raw_closes=None, **kwargs):
        frame = original(codes, asof, raw_closes, **kwargs)
        frame.loc['600001', 'roe_deduct_ttm_pct'] = 5.
        return frame

    env.setattr(feeds, 'fetch_fundamentals', low_roe)
    signal.run_signal(dt.date(2026, 10, 2), state=saved,
                      held_codes={"600001"}, state_writer=lambda _: None)
    assert saved['exit_queue'] == {'600001': 'out_of_pool'}
    assert saved['pending_plan']['selected'] == ['600002']


def test_suspended_quality_holding_is_retained(env):
    _patch_signal_data(env)
    saved = signal.empty_state()
    original = feeds.fetch_screening_status

    def suspended(codes, day):
        frame = original(codes, day)
        frame.loc['600001', 'is_suspended'] = True
        return frame

    env.setattr(feeds, 'fetch_screening_status', suspended)
    signal.run_signal(dt.date(2026, 10, 2), state=saved,
                      held_codes={"600001"}, state_writer=lambda _: None)
    plan = saved['pending_plan']
    assert '600001' in plan['kept'] and plan['exit_reasons'] == {}
def test_old_holding_missing_momentum_does_not_pause_round(env):
    _patch_signal_data(env)
    saved = signal.empty_state()
    original = feeds.fetch_closes

    def missing(codes, asof, rows=253):
        frame = original(codes, asof, rows)
        frame.iloc[0, frame.columns.get_loc('600001')] = np.nan
        return frame

    env.setattr(feeds, 'fetch_closes', missing)
    signal.run_signal(dt.date(2026, 10, 2), state=saved,
                      held_codes={"600001"}, state_writer=lambda _: None)
    plan = saved['pending_plan']
    assert plan is not None and '600001' in plan['kept'] and '600002' in plan['selected']


def test_known_quality_failure_wins_over_missing_valuation():
    code = '600001'
    audit = {code: {}}
    fund = pd.DataFrame({'roe_deduct_ttm_pct': [5.], 'adjusted_profit': [120.], 'adjusted_yoy_pct': [20.],
                         'pe_used': [np.nan], 'pb': [2.]}, index=[code])
    status = pd.DataFrame({'is_st': [False]}, index=[code])
    screener.build_pool({code}, fund, status, audit=audit)
    assert audit[code]['pool_state'] == 'failed' and audit[code]['pool_reason'] == 'roe_low'


def test_future_adjustment_factor_cannot_backfill_earlier_prices():
    index = pd.date_range('2026-09-28', periods=3)
    factors = pd.DataFrame({'600001.SH': [1.]}, index=index[-1:])
    assert feeds._factor_series(factors, '600001', index) is None


def test_unknown_status_flag_remains_unknown(monkeypatch):
    monkeypatch.setattr(feeds, '_raw_status', lambda codes, day: pd.DataFrame(
        {'MARKET_CODE': ['600001.SH'], 'IS_ST_SEC': [np.nan], 'IS_SUSP_SEC': [np.nan]}))
    frame = feeds.fetch_screening_status(['600001'], '2026-10-01')
    assert pd.isna(frame.at['600001', 'is_st']) and pd.isna(frame.at['600001', 'is_suspended'])


def test_industry_membership_respects_cutoff_and_ambiguous_membership(monkeypatch):
    monkeypatch.setattr(feeds, '_raw_industry_base', lambda: pd.DataFrame(
        {'INDEX_CODE': ['A', 'B', 'C'], 'LEVEL_TYPE': [1, 1, 2]}))
    frames = {
        'A': pd.DataFrame({'CON_CODE': ['600001.SH', '600002.SH', '600003.SH'],
                           'INDATE': ['2020-01-01'] * 3,
                           'OUTDATE': ['2026-10-01', None, None]}),
        'B': pd.DataFrame({'CON_CODE': ['600001.SH', '600003.SH'],
                           'INDATE': ['2026-10-01', '2020-01-01'], 'OUTDATE': [None, None]}),
    }
    monkeypatch.setattr(feeds, '_raw_industry_members', lambda c: frames[c])
    assert feeds.fetch_industries(['600001', '600002', '600003'], '2026-09-30') == {
        '600001': 'A', '600002': 'A'}
    assert feeds.fetch_industries(['600001'], '2026-10-01') == {'600001': 'B'}


def test_blocked_exit_still_counts_toward_industry_limit():
    snap = execution.ExecSnapshot('2026-10-02', {'600001': 100, '600002': 100},
        {'600001': 100, '600002': 100}, 100000., 102000.,
        {c: 10. for c in ['600001', '600002', '600003']}, {}, {'600001': True}, {}, {})
    plan = execution.plan_round(['600002', '600003'], {'600001': 'out_of_pool'},
        10000., snap, industries={c: 'A' for c in ['600001', '600002', '600003']})
    assert not any(t.side == 'buy' and t.code == '600003' for t in plan.trades)
    assert any(b.code == '600003' and b.blocked_by == 'industry_cap' for b in plan.blocked)
