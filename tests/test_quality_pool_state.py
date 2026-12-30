"""质量动量在独立测试数据上的持仓资格、重试和状态检查。"""

from copy import deepcopy
from datetime import date

import pandas as pd
import pytest

from src.quality_pool import config, feeds, signal


@pytest.fixture
def env(monkeypatch):
    from datetime import timedelta
    import src.trading_calendar as tc
    import quality_pool as entry

    cal = [date(2026, 9, 1) + timedelta(days=i) for i in range(150)]
    cal = [d for d in cal if d.weekday() < 5]
    monkeypatch.setattr(entry, "is_trading_day", lambda day=None: day in cal)
    monkeypatch.setattr(tc, "get_trading_dates",
                        lambda start, end: [d for d in cal if start <= d <= end])
    monkeypatch.setattr(tc, "latest_trading_day_on_or_before",
                        lambda d, **kw: max((x for x in cal if x <= d), default=None))
    monkeypatch.setattr(entry, "save_report", lambda *args, **kwargs: "report.md")
    monkeypatch.setattr(entry, "notify", lambda report: True)
    return monkeypatch


def _patch_signal_data(monkeypatch, universe={"600001", "600002"},
                       closes=None, fail=False):
    import src.quality_pool.feeds as feeds
    if fail:
        def boom(*a, **kw):
            raise RuntimeError("data down")
        monkeypatch.setattr(feeds, "fetch_universe", boom)
        return
    monkeypatch.setattr(feeds, "fetch_universe", lambda d: universe)
    monkeypatch.setattr(feeds, "fetch_closes", lambda codes, asof, rows=253:
                        pd.DataFrame({c: 10.0 for c in codes},
                                     index=pd.bdate_range(end=asof, periods=rows)))
    monkeypatch.setattr(feeds, "raw_closes_at", lambda codes, asof: {c: 10.0 for c in codes})
    monkeypatch.setattr(feeds, "fetch_fundamentals",
                        lambda codes, asof, raw_closes=None, *, min_profit_yoy=None: pd.DataFrame.from_dict(
                            {c: dict(roe_ttm_pct=16.0, roe_deduct_ttm_pct=16.0,
                                     adjusted_profit=120.0, adjusted_yoy_pct=20.0,
                                     pe_ttm=15.0, normalized_pe=14.0, pe_used=14.0, pb=2.0)
                             for c in codes},
                            orient="index"))
    monkeypatch.setattr(feeds, "fetch_screening_status",
                        lambda codes, date: pd.DataFrame(
                            {"is_st": False, "is_suspended": False},
                            index=pd.Index(list(codes), name="code")))
    monkeypatch.setattr(feeds, "fetch_industries", lambda codes, asof: {c: c for c in codes})


def _patch_execute_data(monkeypatch, prices, names=None,
                        suspended=(), st=()):
    """execute 侧 feeds 假数据：真实 assembly.build_snapshot 被测，不在 qp 上打洞。"""
    import src.quality_pool.feeds as feeds
    codes = sorted(prices)
    names = names or {c: f"股{c}" for c in codes}
    status = pd.DataFrame(
        {"is_st": [c in st for c in codes],
         "is_suspended": [c in suspended for c in codes],
         "high_limit": [prices.get(c, 10.0) * 1.1 for c in codes],
         "low_limit": [prices.get(c, 10.0) * 0.9 for c in codes]},
        index=pd.Index(codes, name="code"))
    monkeypatch.setattr(feeds, "fetch_realtime_prices", lambda cs: {c: prices[c] for c in cs if c in prices})
    monkeypatch.setattr("src.quality_pool.signal.names_for", lambda cs: {c: names.get(c, f"股{c}") for c in cs})
    monkeypatch.setattr(feeds, "raw_closes_at",
                        lambda cs, asof: {c: prices.get(c, 10.0) for c in cs})
    monkeypatch.setattr(feeds, "fetch_execution_status",
                        lambda cs, d: status.loc[[c for c in cs if c in status.index]])


def test_failed_signal_can_retry_from_saved_checkpoint(env):
    checkpoints = []
    current = signal.empty_state()

    def persist(value):
        checkpoints.append(deepcopy(value))

    def fail(day):
        raise RuntimeError("data down")

    env.setattr(feeds, "fetch_universe", fail)
    assert "数据异常" in signal.run_signal(date(2026, 10, 2), state=current,
                                           held_codes=set(), state_writer=persist)
    assert checkpoints[-1]["signal_retry"] and checkpoints[-1]["pending_plan"] is None
    _patch_signal_data(env)
    signal.run_signal(date(2026, 10, 2), state=current,
                      held_codes=set(), state_writer=persist)
    assert not checkpoints[-1]["signal_retry"]
    assert checkpoints[-1]["pending_plan"]["selected"] == ["600001", "600002"]


def test_full_portfolio_reviews_only_holdings_and_skips_entry_data(env):
    held = {str(600001 + i) for i in range(config.TOP_N)}
    _patch_signal_data(env, universe=held | {"600099"})
    original = feeds.fetch_fundamentals
    current = signal.empty_state()

    def holdings_only(codes, asof, raw_closes=None):
        assert set(codes) == held
        return original(codes, asof, raw_closes)

    env.setattr(feeds, "fetch_fundamentals", holdings_only)
    env.setattr(feeds, "fetch_closes", lambda *a, **kw: pytest.fail("满仓不拉排名行情"))
    report = signal.run_signal(date(2026, 10, 2), state=current,
                               held_codes=held, state_writer=lambda _: None)
    assert "未重算全池排名" in report and signal.POOL_HEADING not in report
    assert set(current["pending_plan"]["kept"]) == held
    assert current["exit_queue"] == {}


def test_signal_skips_scan_when_open_room_below_entry_budget(env):
    held = {str(600001 + i) for i in range(config.TOP_N)}
    _patch_signal_data(env, universe=held | {"600099"})
    current = signal.empty_state()
    env.setattr(feeds, "fetch_closes", lambda *a, **kw: pytest.fail("空间不足不拉排名行情"))
    report = signal.run_signal(
        date(2026, 10, 2), state=current, held_codes=held, state_writer=lambda _: None,
        total_budget=120_000.0, position_values=dict.fromkeys(held, 19_000.0),
    )
    assert "可开仓空间不足单笔开仓目标" in report and signal.POOL_HEADING not in report


def test_signal_scans_beyond_six_when_open_room_meets_entry_budget(env):
    held = {str(600001 + i) for i in range(config.TOP_N)}
    extra = "600099"
    _patch_signal_data(env, universe=held | {extra})
    current = signal.empty_state()
    report = signal.run_signal(
        date(2026, 10, 2), state=current, held_codes=held, state_writer=lambda _: None,
        total_budget=145_000.0, position_values=dict.fromkeys(held, 20_000.0),
    )
    assert signal.POOL_HEADING in report
    assert extra in current["pending_plan"]["selected"]


def test_full_pool_report_preserves_ranked_candidates_and_lists_unranked(env):
    codes = [str(600001 + i) for i in range(9)]
    _patch_signal_data(env, universe=set(codes))
    closes = feeds.fetch_closes
    env.setattr(feeds, "fetch_closes", lambda *a, **kw: closes(*a, **kw).drop(columns=codes[-1]))
    industry_requests = []

    def industries(requested, asof):
        industry_requests.append(requested)
        return dict.fromkeys(requested, "银行")

    env.setattr(feeds, "fetch_industries", industries)
    env.setattr(signal, "names_for", lambda _: {codes[0]: "样例股票"})
    current = signal.empty_state()
    report = signal.run_signal(date(2026, 10, 2), state=current,
                               held_codes=set(), state_writer=lambda _: None)
    table = report.split(signal.POOL_HEADING)[1]
    assert "通过质量筛选 9 只，参与五因子排名 8 只" in table
    assert "| 1 | 样例股票（600001） | 50.00 | +0.00% | 补位第 1 顺位 | 16.0% | 120.00 | +20.00% | 14.00 | 15.00 | 2.00 |" in table
    assert "| 7 | 600007 | 50.00 | +0.00% | 补位第 7 顺位 |" in table and "| — | 600009 |" in table
    assert industry_requests == [codes[:-1]]
    assert current["pending_plan"]["selected"] == codes[:-1]


def test_ma20_checks_every_ranked_candidate_and_preserves_old_position(env):
    codes = [str(600001 + i) for i in range(8)]
    _patch_signal_data(env, universe=set(codes))
    original = feeds.fetch_closes

    def closes_with_decline(*args, **kwargs):
        closes = original(*args, **kwargs)
        closes.loc[closes.index[-1], [*codes[:2], codes[6]]] = 9.0
        return closes

    env.setattr(feeds, 'fetch_closes', closes_with_decline)
    env.setattr(feeds, 'fetch_industries', lambda requested, asof: {c: c for c in requested})
    current = signal.empty_state()
    report = signal.run_signal(date(2026, 10, 2), state=current,
                               held_codes={codes[0]}, state_writer=lambda _: None)
    assert current['pending_plan']['selected'] == [codes[0], *codes[2:6], codes[7]]
    assert current['exit_queue'] == {}
    assert f'MA20 弱势暂缓新开仓：{codes[1]}' in report


def test_signal_prefilters_candidate_st_and_missing_status(env):
    _patch_signal_data(env, universe={"600001", "600002", "600003", "600004", "600005"})
    env.setattr(feeds, 'fetch_signal_status', lambda *args: pd.DataFrame(
        {'is_st': pd.array([True, True, False, pd.NA], dtype='boolean'), 'is_suspended': False},
        index=['600001', '600002', '600003', '600004']))
    original = feeds.fetch_fundamentals
    calls = []

    def fetch(codes, asof, raw_closes=None, *, min_profit_yoy=None):
        calls.append((codes, min_profit_yoy))
        return original(codes, asof, raw_closes, min_profit_yoy=min_profit_yoy)

    env.setattr(feeds, 'fetch_fundamentals', fetch)
    current = signal.empty_state()
    signal.run_signal(date(2026, 10, 2), state=current,
                      held_codes={'600001'}, state_writer=lambda _: None)

    assert calls == [(['600001'], None), (['600003'], config.ADJUSTED_YOY_MIN)]
    assert current['exit_queue'] == {'600001': 'out_of_pool'}
    assert current['pending_plan']['selected'] == ['600003']


def test_v11_holding_exits_unknowns_and_recovered_eligibility(env):
    held = {'600001', '600002', '600003', '600004', '600005'}
    _patch_signal_data(env, universe=held | {'600006', '600007'})
    original = feeds.fetch_fundamentals

    def financials(codes, *args, **kwargs):
        frame = original(codes, *args, **kwargs)
        frame['np_yoy_pct'] = 50.
        for code, profit, growth in [
            ('600001', -10., 50.), ('600002', 0., None), ('600003', 110., 10.),
            ('600004', 100., None), ('600005', 120., 20.),
            ('600006', None, None), ('600007', 130., 30.),
        ]:
            if code in codes:
                frame.loc[code, ['adjusted_profit', 'adjusted_yoy_pct']] = [profit, growth]
        if '600005' in codes:
            frame.at['600005', 'np_yoy_pct'] = -10.
        return frame

    env.setattr(feeds, 'fetch_fundamentals', financials)
    env.setattr(signal, 'names_for', lambda _: {})
    state = signal.empty_state()
    state['exit_queue'] = {'600005': 'out_of_pool'}
    report = signal.run_signal(date(2026, 10, 2), state=state, held_codes=held, state_writer=lambda _: None)
    assert set(state['exit_queue']) == {'600001', '600002', '600003'}
    assert state['pending_plan']['deferred'] == ['600004']
    assert set(state['pending_plan']['kept']) == {'600004', '600005'}
    assert set(state['pending_plan']['selected']) == {'600004', '600005', '600007'}
    assert '单季扣非归母非正' in report and '单季扣非同比未达标' in report
    assert '| 600004 | 暂缓判断 | — | 100.00 | — |' in report


def test_restore_keeps_exit_queue_and_ignores_legacy_state_version():
    raw = {"version": 6, "exit_queue": {"600001": "out_of_pool"}, "last_signal_date": "2026-10-02"}
    assert signal.restore_state(raw) == signal.empty_state() | {
        "exit_queue": raw["exit_queue"], "last_signal_date": raw["last_signal_date"]}


@pytest.mark.parametrize("current_asof", [False, True])
def test_same_day_reuses_only_valid_plan(env, current_asof):
    day = date(2026, 10, 2)
    current = signal.empty_state()
    _patch_signal_data(env)
    signal.run_signal(day, state=current, held_codes=set(), state_writer=lambda _: None)
    assert current['pending_plan']['selected'] == ['600001', '600002']
    if not current_asof:
        current['pending_plan']['asof'] = '2026-09-29'
    _patch_signal_data(env, universe={'600003'})

    signal.run_signal(day, state=current, held_codes=set(), state_writer=lambda _: None)

    expected = ['600001', '600002'] if current_asof else ['600003']
    assert current['pending_plan']['selected'] == expected
