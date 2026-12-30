"""含聚宽接口桩的全池实验，全部价格、报告与公司均为构造。"""
import sys
from types import ModuleType

import numpy as np
import pandas as pd
import pytest

from jq_fake import RotationStub
from research.studies.quality_momentum.experiments.lifecycle import analyze_lifecycle as study
from research.studies.quality_momentum.experiments.lifecycle.build_lifecycle import render, BASE


@pytest.fixture
def market(monkeypatch, tmp_path):
    # 纯周一至周五的 1300 天不足 60 个完整月，用每月约 20 日模拟交易日历。
    weekdays = pd.bdate_range(end='2024-10-04', periods=1500)
    dates = weekdays[(weekdays.day > 2) | (weekdays >= '2024-01-01')]
    codes = [f'600{i:03}.XSHG' for i in range(10)]
    series = {c: pd.Series(10., index=dates) for c in codes}
    series[codes[-1]].iloc[-10:] = 15.  # 高波动
    series[codes[-2]].iloc[-10:] = 9.9  # MA20 下行且跌破
    stub = RotationStub(dates, series)
    monkeypatch.setitem(sys.modules, 'jqdata', ModuleType('jqdata'))
    factors = ModuleType('jqfactor')
    monkeypatch.setitem(sys.modules, 'jqfactor', factors)
    stub.install()
    stub.set_date_table(pd.DataFrame(dict(code=codes, market_cap=1., pb_ratio=2., pe_ratio=10.)),
                        table='valuation')
    stub.set_date_table(pd.DataFrame(dict(code=codes, statDate='2024-03-31', pubDate='2024-04-20',
        inc_net_profit_to_shareholders_year_on_year=np.arange(20., 30.))), table='indicator')
    factors.get_factor_values = lambda securities, factors, end_date, count: {
        'roe_ttm': pd.DataFrame(0.16, columns=securities, index=[pd.Timestamp(end_date)])}
    stub._module.get_industry = lambda codes, date: {c: {'sw_l1': {'industry_code': '801010'}} for c in codes}
    stub._module.read_file = lambda name: stub.exports[name].encode()
    stub.block = set()

    def bars(names, end_date, count, fields, fq, **kw):
        assert count == 2 and fq == 'pre' and pd.Timestamp(end_date) == stub.today
        return pd.DataFrame([dict(time=t, code=c, close=10., open=9. if c in stub.block else 10.,
                                  high_limit=11., low_limit=9., paused=0)
                             for t in dates[dates <= stub.today][-2:] for c in names])
    stub._module.get_price = bars
    path = tmp_path / 'study_jq.py'
    path.write_text(render(), encoding='utf-8')
    mod = stub.load_script(path)
    # 财务历史不足时走原版 TTM 回退；此处只测试采集与分析。
    mod._normalized_pe = lambda asof, frame: pd.Series(np.nan, index=frame.index)
    stub.initialize()
    return stub, mod, codes, dates[-7:]


def save(stub, tmp_path):
    stub._script.on_strategy_end(stub.ctx)
    for name, data in stub.exports.items():
        (tmp_path / name).write_text(data, encoding='utf-8')
    return study.load_panel(tmp_path)


def test_v0_rank_and_outer_pool(market, tmp_path):
    stub, mod, codes, days = market
    stub.run_days(days)
    s, calendar = save(stub, tmp_path)
    first = s[s.t == 0].set_index('code')
    assert len(stub.exports) == 2 and not stub.orders and len(first) == 10
    assert first.at[codes[-1], 'vol60'] > 35
    assert pd.isna(first.at[codes[-1], 'score_rank'])
    assert first.at[codes[-2], 'ma20_pass'] == 0
    assert first.at[codes[-2], 'score_rank'] > 0
    assert first.eligible.sum() == 8
    baseline = stub.load_script(BASE)
    stub.today = days[0]
    asof = stub.calendar[stub.calendar.get_loc(days[0])-1]
    _, ranks = baseline._rank_entries(asof, set(codes), first)
    assert set(ranks) == set(first.dropna(subset=['score_rank']).index)
    for code, row in ranks.items():
        assert first.at[code, 'entry_score'] == pytest.approx(row['entry_score'])
    decisions = first.dropna(subset=['score_rank']).reset_index().rename(
        columns={'growth':'parent_yoy','roe':'roe_ttm'})
    decisions = decisions[['code','date','parent_yoy','roe_ttm','entry_score','score_rank',
                           'momentum_pct','pe_used','pb_ratio','vol60','ma20_pass']]
    decisions.to_csv(tmp_path / 'd.csv', index=False)
    trades = pd.DataFrame([dict(code=codes[0], date=days[0], side='buy')])
    trades.to_csv(tmp_path / 't.csv', index=False)
    report = study.generate(tmp_path, tmp_path / 'out', tmp_path / 't.csv', tmp_path / 'd.csv')
    assert '实际买入日' in report.read_text(encoding='utf-8')
    obs = pd.read_csv(report.parent / 'refill_samples.csv')
    assert len(obs) == 10 and obs.left_censored.all() and (obs.status == 'open').all()
    assert pd.read_csv(report.parent / 'month_samples.csv').date.nunique() == 1
    decisions.loc[0, 'score_rank'] = 200
    decisions.to_csv(tmp_path / 'd.csv', index=False)
    assert len(study.audit_rank(s, tmp_path / 'd.csv')) == 1


def test_pending_resume_unknown_reentry_and_multireason(market, tmp_path):
    stub, mod, codes, days = market
    a, b = codes[:2]
    fin = stub.date_tables['indicator']
    stub.run_days(days[:2])
    fin.loc[0, mod.GROWTH_FIELD] = 5.
    fin.loc[1, mod.GROWTH_FIELD] = np.nan
    stub.block.add(a)
    stub.run_days(days[2:3])  # 9 月最后一个交易日，跌停
    mod.on_strategy_end(stub.ctx)
    mod.RESUME = True
    stub.initialize()
    fin.loc[0, mod.GROWTH_FIELD] = np.nan
    stub.block.clear()
    stub.run_days(days[3:4])
    fin.loc[:1, mod.GROWTH_FIELD] = 25.
    fin.loc[:1, ['statDate', 'pubDate']] = ['2024-06-30', str(days[3].date())]
    stub.run_days(days[4:5])
    fin.loc[0, mod.GROWTH_FIELD] = 10.
    stub.date_tables['valuation'].loc[0, 'pb_ratio'] = 5.
    stub.run_days(days[5:])
    s, calendar = save(stub, tmp_path)
    obs = study.describe_paths(s, calendar)
    entries = obs[obs.entry & obs.code.eq(a)]
    assert len(entries) == 2
    assert entries.first_fail.tolist() == [days[2], days[5]]
    assert entries.days.tolist() == [3, 1]
    assert entries.exit_reason.tolist() == ['profit_growth_low', 'profit_growth_low|pb_high']
    assert entries.left_censored.tolist() == [True, False]
    # a 的上一季度最后一份记录缺值，不能补写旧的 20；b 则保留显式缺失。
    assert pd.isna(entries.prior_growth.iloc[1])
    assert pd.isna(s.loc[(s.code == b) & (s.t == 4), 'prior_growth'].item())
    assert s[s.code == b].episode.nunique() == 1
    assert obs[obs.code.eq(b) & obs.entry].updates.item() == 1
    study.generate(tmp_path, tmp_path / 'out')
    path = pd.read_csv(tmp_path / 'out' / 'path_by_time.csv')
    assert path.loc[path.step.eq(1), 'n'].tolist() == [1, 1]


def test_recovery_cancels_exit_and_open_sell_ignores_later_close(market, tmp_path):
    stub, mod, codes, days = market
    fin = stub.date_tables['indicator']
    stub.run_days(days[:1])
    stub.block.add(codes[0])
    fin.loc[0, mod.GROWTH_FIELD] = 1.
    stub.run_days(days[1:2])
    fin.loc[0, mod.GROWTH_FIELD] = 20.
    stub.run_days(days[2:3])
    stub.block.clear()
    stub.date_tables['valuation'].loc[0, 'pb_ratio'] = 5.5
    stub.run_days(days[3:])
    s, calendar = save(stub, tmp_path)
    assert s[s.code == codes[0]].episode.nunique() == 1
    s.loc[s.code.eq(codes[0]), 'close_ratio'] = [1.1, 1., 0.8, 0.5]
    s.loc[s.code.eq(codes[0]), 'open_ratio'] = [1., .9, .9, 1.05]
    entry = study.describe_paths(s, calendar).iloc[0]
    assert entry.first_reason == 'profit_growth_low' and entry.exit_reason == 'pb_high'
    assert entry.reference_return == pytest.approx(1.1 * .8 * 1.05 - 1)
    assert entry.drawdown == pytest.approx(-.2)
    assert entry.mfe == pytest.approx(.1)
    assert np.isnan(entry.r20)
    future = pd.DataFrame(index=pd.bdate_range(days[0], periods=121))
    future['asof'] = future.index - pd.offsets.BDay()
    long = study.describe_paths(s, future).iloc[0]
    assert long.r120 == pytest.approx(entry.reference_return)


def test_truncated_panel_is_rejected(market, tmp_path):
    stub, mod, codes, days = market
    stub.run_days(days)
    save(stub, tmp_path)
    path = next(tmp_path.glob('*Q4.csv'))
    frame = pd.read_csv(path)
    frame.iloc[:-1].to_csv(path, index=False)
    with pytest.raises(ValueError, match='数量'):
        study.load_panel(tmp_path)

    frame[frame.date != str(days[4].date())].to_csv(path, index=False)
    with pytest.raises(ValueError, match='交易日'):
        study.load_panel(tmp_path)


def test_growth_requires_visible_consecutive_history():
    days = pd.date_range('2023-03-31', periods=4, freq='QE')
    snapshots = pd.DataFrame(dict(code='A', t=[3, 5], state='pass',
                                  report_period=days[-1], growth=30.))
    releases = pd.DataFrame(dict(code='A', t=[0, 1, 2, 4],
                                 report_period=[*days[:3], days[2]], growth=[11., 12., 25., 5.]))
    study.attach_growth(snapshots, releases)
    assert snapshots.prior_growth.tolist() == [25., 5.]
    assert snapshots.growth_pass_4q.tolist() == [4, 3]
    study.attach_growth(snapshots, releases.iloc[1:].copy())
    assert snapshots.growth_pass_4q.isna().all()


def test_same_date_selection_and_unfinished_horizon(market, tmp_path):
    stub, mod, codes, dates = market
    stub.run_days(dates)
    s, calendar = save(stub, tmp_path)
    obs = study.describe_paths(s, calendar)
    sample = obs[obs.month].copy()
    # 原榜含未通过 MA20 的股票，比较时按可买者的相对次序分组。
    order = sample.score_rank.where(sample.eligible).rank()
    sample['r60'] = np.where(order <= 2, .1, -.05)
    sample['growth_pass_4q'] = np.where(order <= 4, 4, 2)
    late = sample.assign(date=pd.Timestamp('2024-11-01'), r60=np.nan)
    pairs, summary = study.selection(pd.concat([sample, late], ignore_index=True))
    assert pairs.loc[pairs.field == 'growth_pass_4q', 'top'].tolist() == [4, 4]
    rank = summary[summary.field.eq('score_rank') & summary.metric.eq('r60')].iloc[0]
    assert rank.dates == 1 and rank.spread == pytest.approx(.15)


def test_removed_security_not_marked_as_sold(market, tmp_path):
    stub, mod, codes, days = market
    stub.run_days(days[:1])
    original = mod.get_all_securities
    mod.get_all_securities = lambda *a, **kw: original(*a, **kw).drop(index=codes[0])
    stub.run_days(days[1:])
    s, calendar = save(stub, tmp_path)
    entry = study.describe_paths(s, calendar).iloc[0]
    assert entry.status == 'removed' and pd.isna(entry.reference_return)
    assert entry.first_reason == 'not_in_mainboard_universe'


def test_pe_history_is_a_label_and_v3_decisions_are_audited(market, tmp_path):
    stub, mod, codes, dates = market
    calls = []

    def snapshot(day):
        calls.append(day)
        # 60 个月，前两只历史高位，第三只正好 90%，第四只有 35 个月。
        n = len(calls)
        prices = [8., 8., 12. if n <= 6 else 8., 8. if n <= 35 else np.nan,
                  10., 10., 10., 10., 8., 8.]
        return pd.Series(prices, index=codes)

    mod._positive_pe = snapshot
    stub.run_days(dates[:2])
    assert len(calls) == 60 and max(calls) < dates[0].replace(day=1).date()
    s, calendar = save(stub, tmp_path)
    first = s[s['first']].set_index('code')
    assert len(first) == 10 and s.carry.eq(1).all()
    assert first.at[codes[-1], 'pe_blocked'] == 1 and pd.isna(first.at[codes[-1], 'score_rank'])
    assert first.at[codes[-2], 'pe_blocked'] == 1 and first.at[codes[-2], 'ma20_pass'] == 0
    assert first.at[codes[0], 'eligible'] and not first.at[codes[0], 'eligible_v3']
    assert first.at[codes[2], 'pe_history_pct'] == .9 and first.at[codes[2], 'eligible_v3']
    assert first.at[codes[3], 'pe_band'] == 'unknown' and first.at[codes[3], 'eligible_v3']
    assert first.at[codes[4], 'pe_history_pct'] == .5
    obs = study.describe_paths(s, calendar)
    pairs, _ = study.selection(obs)
    pe = pairs[pairs.field.eq('pe_history_pct')].iloc[0]
    assert (pe.eligible, pe.available, pe.top, pe.rest) == (8, 7, 5, 2)
    ranked = first.dropna(subset=['score_rank']).reset_index()
    cols = ['code','date','growth','roe','entry_score','score_rank','momentum_pct',
            'pe_used','pb_ratio','vol60','ma20_pass','pe_history_pct','pe_months','pe_blocked']
    d = ranked[cols].rename(columns={'growth':'parent_yoy', 'roe':'roe_ttm'})
    d['decision'] = 'skip'
    d['reason'] = 'not_reached'
    d.loc[d.ma20_pass.eq(0), ['pe_history_pct','pe_months','pe_blocked']] = np.nan
    d.loc[d.pe_blocked.eq(1), 'reason'] = 'history_pe'
    # 仅对已检查行验证分位。
    d.to_csv(tmp_path / 'v3.csv', index=False)
    assert study.audit_rank(s, tmp_path / 'v3.csv').empty
    d.loc[d.code.eq(codes[0]), 'pe_history_pct'] = .9
    d.to_csv(tmp_path / 'v3.csv', index=False)
    assert len(study.audit_rank(s, tmp_path / 'v3.csv')) == 1


def test_v3_case_uses_last_planned_buy_and_only_earlier_skips(market, tmp_path):
    stub, mod, codes, dates = market
    # 相同估值、涨幅下，第三和第六名在各自历史高位。
    mod._positive_pe = lambda day: pd.Series(
        [8. if c in (codes[6], codes[3]) else 10. for c in codes], index=codes)
    stub.run_days(dates[:2])
    s, calendar = save(stub, tmp_path)
    d = s[s['first'] & s.score_rank.notna()].sort_values('score_rank')
    d = d[['code','date','growth','roe','entry_score','score_rank','momentum_pct',
           'pe_used','pb_ratio','vol60','ma20_pass','pe_history_pct','pe_months','pe_blocked']]
    d = d.rename(columns={'growth':'parent_yoy','roe':'roe_ttm'}).reset_index(drop=True)
    d['decision'] = 'skip'
    d['reason'] = 'not_reached'
    d.loc[[1, 4], 'decision'] = 'buy_plan'
    d.loc[d.ma20_pass.eq(0), ['pe_history_pct','pe_months','pe_blocked']] = np.nan
    d.loc[d.pe_blocked.eq(1), 'reason'] = 'history_pe'
    d.to_csv(tmp_path / 'decisions.csv', index=False)
    study.generate(tmp_path, tmp_path / 'out', decisions=tmp_path / 'decisions.csv')
    cases = pd.read_csv(tmp_path / 'out' / 'v3_cases.csv')
    assert cases[['score_rank','score_rank_plan']].values.tolist() == [[3, 5]]
    assert pd.isna(cases.delta_r60.item())
