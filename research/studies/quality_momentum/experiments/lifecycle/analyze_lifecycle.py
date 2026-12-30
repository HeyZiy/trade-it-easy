"""还原质量池的连续持有回合，按选股日冻结特征。只使用本地 CSV。"""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2] / 'results' / 'lifecycle'
INITIAL = ['date', 'code', 'episode', 'left_censored', 'age', 'published', 'report_period',
           'report_age', 'growth', 'prior_growth', 'growth_change', 'growth_pass_4q',
           'roe', 'market_cap', 'industry', 'pe_ratio', 'normalized_pe', 'pe_used', 'pb_ratio',
           'momentum_pct', 'vol60', 'ma20_gap', 'ma20_slope', 'ma20_pass', 'score_rank',
           'entry_score', 'paused', 'buyable', 'eligible',
           'pe_months', 'pe_history_pct', 'pe_blocked', 'pe_band', 'eligible_v3']


def load_panel(folder):
    files = sorted(folder.glob('qm_pool_v0_*.csv'))
    if not files:
        raise ValueError(f'{folder} 缺少 qm_pool_v0_*.csv')
    frames = []
    history_fields = {'pe_months', 'pe_history_pct', 'pe_blocked'}
    for path in files:
        data = pd.read_csv(path, dtype={'code': str, 'industry': str}, low_memory=False)
        if data.empty or not data.kind.isin(['day', 'report', 'stock']).all():
            raise ValueError(f'{path} 空文件或未知记录')
        if history_fields.intersection(data) and not history_fields.issubset(data):
            raise ValueError(f'{path} 五年 PE 记录列不完整')
        if frames and ('pe_months' in data) != ('pe_months' in frames[0]):
            raise ValueError('不能混用含和不含五年 PE 的季度文件')
        frames.append(data)
    raw = pd.concat(frames, ignore_index=True)
    del frames
    raw['date'] = pd.to_datetime(raw.date)
    days = raw[raw.kind == 'day'].set_index('date').sort_index()
    dates = days.index
    if (days.empty or dates.has_duplicates or dates.hasnans
            or not (pd.to_datetime(days.series_start) == dates[0]).all()
            or not pd.to_datetime(days['asof']).iloc[1:].eq(dates[:-1]).all()
            or not pd.Timestamp(days['asof'].iloc[0]) < dates[0]):
        raise ValueError('交易日重复、缺失或错误地拼接了独立回测')
    idx = days.index.get_indexer(raw.date)
    if (idx < 0).any():
        raise ValueError('缺少日汇总')
    raw['t'] = idx
    for col in ['report_period', 'published']:
        raw[col] = pd.to_datetime(raw[col])
        if (raw[col] > pd.to_datetime(days['asof']).values[idx]).any():
            raise ValueError('发现未来财报')
    for kind in ['report', 'stock']:
        subset = raw[raw.kind == kind]
        counts = subset.groupby('date').size().reindex(dates, fill_value=0)
        if (not counts.eq(days[kind + 's']).all() or subset.code.isna().any()
                or subset.duplicated(['date', 'code']).any()):
            raise ValueError(f'{kind} 明细重复或数量不符')
    s = raw.loc[raw.kind == 'stock'].drop(columns=['kind','asof','series_start','stocks','reports','universe'])
    reports = raw.loc[raw.kind == 'report', ['t', 'code', 'report_period', 'growth']].copy()
    if s.empty:
        raise ValueError('全期质量池为空')
    del raw, subset
    return prepare(s, reports, len(days)), days


def attach_growth(s, reports):
    # 每个季度只使用观察日之前已经看见的版本。年报和一季报同日发布可能跳过一个季度。
    reports['q'] = reports.report_period.dt.year * 4 + reports.report_period.dt.quarter
    targets = s.loc[s.state == 'pass', ['code', 't', 'report_period']].sort_values('t')
    targets['q'] = targets.report_period.dt.year * 4 + targets.report_period.dt.quarter
    if targets.q.isna().any() or reports.q.isna().any():
        raise ValueError('合格股或财报缺少报告期')
    reports['q'] = reports.q.astype(int)
    targets['q'] = targets.q.astype(int)
    reports = reports.sort_values('t')
    history = [s.growth]
    for lag in range(1, 4):
        prior = pd.merge_asof(targets.assign(q=targets.q - lag), reports, on='t', by=['code', 'q'])
        history.append(pd.Series(prior.growth.values, index=targets.index).reindex(s.index))
    s['prior_growth'] = history[1]
    s['growth_change'] = s.growth - history[1]
    four = pd.concat(history, axis=1)
    s['growth_pass_4q'] = four.gt(10).sum(axis=1).where(four.notna().all(axis=1))


def prepare(s, reports, length):
    s = s.sort_values(['code', 't']).reset_index(drop=True)
    if not s.state.isin(['pass', 'unknown', 'fail']).all() or not s.carry.isin([0, 1]).all():
        raise ValueError('无效的资格状态')
    same = s.code.eq(s.code.shift())
    start = ~(same & s.carry.shift().eq(1))
    end = s.carry.eq(0)
    removed = s.reason.eq('not_in_mainboard_universe')
    if ((start & s.state.ne('pass')).any()
            or not end.eq(s.state.eq('fail') & (s.sellable.eq(1) | removed)).all()
            or (s.carry.eq(1) & s.t.lt(length-1) &
                (~same.shift(-1, fill_value=False) | s.t.shift(-1).ne(s.t+1))).any()):
        raise ValueError('个股存在失联、断档或错误退出')
    s['first'] = start
    s['episode'] = (s.code + '_' + s.date.dt.strftime('%Y%m%d')).where(start).ffill()
    s['left_censored'] = s.t.eq(0).where(start).ffill().astype(bool)
    s['age'] = s.t - s.t.where(start).ffill().astype(int)
    s['report_age'] = (s.date - s.published).dt.days
    s['eligible'] = (s.state.eq('pass') & s.score_rank.notna() & s.ma20_pass.eq(1)
                     & s.buyable.eq(1) & s.open_ratio.gt(0))
    if 'pe_months' in s:
        passed = s.state.eq('pass')
        known = s.pe_history_pct.notna()
        expected = passed & s.pe_months.ge(36) & s.pe_ratio.gt(0)
        if (not s.loc[passed, 'pe_months'].between(0, 60).all() or not known.eq(expected).all()
                or not s.loc[known, 'pe_history_pct'].between(0, 1).all()
                or not s.loc[passed, 'pe_blocked'].eq(s.loc[passed, 'pe_history_pct'].gt(.9)).all()):
            raise ValueError('五年 PE 的有效月数、TTM PE、分位或跳过标记不一致')
        s['pe_band'] = np.select([~known, s.pe_blocked.eq(1)], ['unknown', 'above90'], default='at_most90')
        s['eligible_v3'] = s.eligible & s.pe_blocked.eq(0)
    else:
        # 旧面板未采集，不能将所有股票误作分位有效且未超限。
        s[['pe_months', 'pe_history_pct', 'pe_blocked', 'eligible_v3']] = np.nan
        s['pe_band'] = 'uncollected'
    attach_growth(s, reports)
    return s


def describe_paths(s, days, trades=None, v3_dates=None):
    # t 日开盘建仓，卖出日只观察至开盘。每段用相邻复权收盘比相乘。
    dates = days.index
    samples = {'entry': s['first'].values,
               'month': (dates.month != pd.to_datetime(days['asof']).dt.month.values)[s.t.values]}
    if v3_dates is not None:
        samples['v3'] = s.date.isin(v3_dates).values
    if trades is not None:
        buys = trades.loc[trades.side.eq('buy'), ['date', 'code']].drop_duplicates()
        buys['date'] = pd.to_datetime(buys.date)
        buys = buys[buys.date.isin(dates)]
        # 实际撮合为 09:31，开盘涨停随后打开时仍可能成交。
        ranked = s.loc[s.score_rank.notna() & s.ma20_pass.eq(1), ['date', 'code']]
        matched = buys.merge(ranked, on=['date', 'code'])
        if buys.empty or len(matched) != len(buys):
            raise ValueError('未匹配到 V0 补位成交，检查版本、日期及是否漏采')
        samples['refill'] = s.date.isin(buys.date).values
    start_mask = np.logical_or.reduce(list(samples.values())) & s.state.eq('pass').values
    initial = s.loc[start_mask, INITIAL].copy()
    for label, mask in samples.items():
        initial[label] = mask[start_mask]
    begin = np.flatnonzero(s['first'])
    ends = np.r_[begin[1:], len(s)] - 1
    positions = np.flatnonzero(start_mask)
    last = ends[np.searchsorted(begin, positions, side='right') - 1]
    opens = s.open_ratio.to_numpy(float)
    closes = s.close_ratio.to_numpy(float)
    failed = s.state.eq('fail').values
    sold = s.carry.eq(0).values & s.sellable.eq(1).values
    periods = s.report_period.values
    result = []
    for i, j in zip(positions, last):
        tradable = sold[j]
        finish = j if tradable else j+1
        # 停牌、涨停等仍有参考价格时保留理论收益，并另报可买子集。
        ratios = np.r_[closes[i:finish], opens[j] if tradable else []]
        if np.isfinite(opens[i]) and opens[i] > 0:
            path = np.r_[1., np.cumprod(ratios) / opens[i]]
        else:
            path = np.full(len(ratios)+1, np.nan)
        valid = np.isfinite(path).all() and (path > 0).all()
        peak = path.max() if valid else np.nan
        outcome = path[-1] - 1 if valid else np.nan
        failures = np.flatnonzero(failed[i:j+1])
        trigger = i + failures[0] if len(failures) else None
        updates = np.flatnonzero(periods[i:j+1] > periods[i])
        next_report = i + updates[0] if len(updates) else None
        row = dict(end_date=s.date.iat[j], days=j-i,
                   status='sold' if tradable else ('removed' if not s.carry.iat[j] else 'open'),
                   first_fail=s.date.iat[trigger] if trigger is not None else pd.NaT,
                   first_reason=s.reason.iat[trigger] if trigger is not None else None,
                   exit_reason=s.reason.iat[j] if tradable else None,
                   exit_growth=s.growth.iat[j] if tradable else np.nan,
                   first_update_fail=failed[next_report] if next_report is not None and
                   s.state.iat[next_report] != 'unknown' else np.nan,
                   updates=len(np.unique(periods[i:j+1][updates])),
                   reference_return=outcome if tradable else np.nan,
                   mark_return=outcome if s.carry.iat[j] else np.nan,
                   mfe=peak-1, mae=path.min()-1 if valid else np.nan,
                   peak_step=path.argmax() if valid else np.nan,
                   drawdown=(path / np.maximum.accumulate(path)).min()-1 if valid else np.nan,
                   giveback=peak-path[-1] if valid else np.nan)
        # 固定观察期用现金接续，避免只统计提前结束的股票。临近样本终点整批截断。
        for h in (20, 60, 120):
            k = min(h, len(path)-1)
            row[f'r{h}'] = (path[k]-1 if s.t.iat[i]+h <= len(dates)
                             and (tradable or j-i >= h-1) else np.nan)
        result.append(row)
    return pd.concat([initial, pd.DataFrame(result, index=initial.index)], axis=1)


def distribution(x):
    ret = x.reference_return.dropna()
    return dict(n=len(x), episodes=x.episode.nunique(), sold=x.status.eq('sold').sum(),
                open=x.status.eq('open').sum(), removed=x.status.eq('removed').sum(),
                priced=len(ret), buyable=x.buyable.eq(1).sum(), mean=ret.mean(),
                p10=ret.quantile(.1), median=ret.median(), p90=ret.quantile(.9),
                win=ret.gt(0).mean(), loss20=ret.le(-.2).mean(), gain50=ret.ge(.5).mean(),
                double=ret.ge(1).mean(), median_days=x.loc[x.status.eq('sold'), 'days'].median(),
                update_known=x.first_update_fail.count(),
                update_fail=pd.to_numeric(x.first_update_fail).mean(),
                median_mfe=x.loc[ret.index, 'mfe'].median(),
                median_mae=x.loc[ret.index, 'mae'].median(),
                avg_giveback=x.loc[ret.index, 'giveback'].mean())


def entry_groups(entries):
    base = entries[~entries.left_censored]
    rows = [dict(field='pool', group=name, **distribution(frame)) for name, frame in
            [('initial_stock', entries[entries.left_censored]), ('new', base),
             ('new_buyable', base[base.buyable.eq(1)]), ('new_eligible', base[base.eligible])]]
    for field in ['exit_reason', 'growth_pass_4q', 'ma20_pass', 'pe_band']:
        for key, frame in base.groupby(field, dropna=False):
            rows.append(dict(field=field, group=key, **distribution(frame)))
    for field in ['growth', 'roe', 'pe_used', 'pb_ratio', 'momentum_pct', 'vol60', 'growth_change']:
        # 全样本三分位仅作描述，选股检验另外按当日排名。
        groups = pd.cut(base[field].rank(pct=True), [0, 1/3, 2/3, 1], labels=['low','mid','high'])
        for key, frame in base.groupby(groups, observed=True, dropna=False):
            rows.append(dict(field=field, group=key, **distribution(frame)))
    return pd.DataFrame(rows)


# 顺序代表预先指定的方向。分组按因子原值，低 PE、PB 优先。
FACTORS = ['score_rank', 'momentum_pct', 'growth', 'roe', 'pe_used', 'pb_ratio',
           'growth_pass_4q', 'growth_change', 'vol60', 'age', 'report_age']


def selection(observations):
    pairs = []
    for date, group in observations.groupby('date'):
        eligible = group[group.eligible]
        # #9 固定阈值，未知按规则放行，但不混入“分位已知且不高”对照组。
        fields = FACTORS + (['pe_history_pct'] if eligible.pe_history_pct.notna().any() else [])
        for field in fields:
            frame = eligible[eligible[field].notna()]
            if field == 'age':
                frame = frame[~frame.left_censored]
            if field == 'pe_history_pct':
                top = frame.pe_history_pct.le(.90)
            elif len(frame) < 5:
                continue
            elif field == 'growth_pass_4q':
                top = frame[field].eq(4)
            else:
                rank = frame[field].rank(method='average', ascending=field in ('score_rank','pe_used','pb_ratio'))
                top = rank <= np.ceil(len(frame) / 5)
            if not top.any() or top.all():
                continue
            metrics = dict(date=date, field=field, pool=len(group), eligible=len(eligible),
                           available=len(frame), top=int(top.sum()), rest=int((~top).sum()))
            for label, part in [('top', frame[top]), ('rest', frame[~top])]:
                detail = distribution(part)
                for key in ['priced', 'open', 'mean', 'median', 'loss20', 'gain50', 'median_days']:
                    metrics[label+'_'+key] = detail[key]
                for h in ['r20', 'r60', 'r120']:
                    metrics[label+'_'+h] = part[h].mean()
                    metrics[label+'_'+h+'_n'] = part[h].count()
            pairs.append(metrics)
    paired = pd.DataFrame(pairs)
    if paired.empty:
        return paired, pd.DataFrame()
    summary = []
    for field, frame in paired.groupby('field', sort=False):
        for metric in ['r60', 'r20', 'r120', 'mean', 'median', 'loss20', 'gain50', 'median_days']:
            a, b = frame['top_'+metric], frame['rest_'+metric]
            valid = a.notna() & b.notna()
            gap = (a-b)[valid]
            annual = gap.groupby(frame.date.dt.year).mean()
            summary.append(dict(field=field, metric=metric, dates=len(gap),
                                top=a[valid].mean(), rest=b[valid].mean(),
                                spread=gap.mean(), median_spread=gap.median(),
                                years=len(annual), positive_years=annual.gt(0).sum()))
    return paired, pd.DataFrame(summary)


def audit_rank(s, decisions):
    d = pd.read_csv(decisions, parse_dates=['date'])
    d = d[d.date.isin(s.date) & d.score_rank.notna()]
    if d.empty:
        raise ValueError('对照文件没有共同排名日')
    actual = s[s.date.isin(d.date) & s.score_rank.notna()]
    merged = actual.merge(d, on=['date', 'code'], how='outer', suffixes=('', '_v0'),
                          validate='one_to_one', indicator=True)
    merged['match'] = merged['_merge'].eq('both')
    for name in ['score_rank', 'entry_score', 'momentum_pct', 'pe_used', 'pb_ratio',
                 'vol60', 'ma20_pass', 'growth', 'roe']:
        other = {'growth':'parent_yoy', 'roe':'roe_ttm'}.get(name, name)
        key = other if name != other else name+'_v0'
        merged['match'] &= np.isclose(merged[name].astype(float), merged[key].astype(float),
                                      rtol=1e-8, atol=1e-8, equal_nan=True)
    if 'pe_months' in d:
        # V3 只为非旧仓、通过趋势闸门的候选写入标签，比较时按实际检查范围对齐。
        checked = merged.pe_months_v0.notna()
        for name in ['pe_months', 'pe_history_pct', 'pe_blocked']:
            merged['match'] &= ~checked | np.isclose(
                merged[name].astype(float), merged[name+'_v0'].astype(float), equal_nan=True,
                rtol=1e-8, atol=1e-8)
    return merged[~merged.match]


def v3_cases(decisions, observations):
    """比较高分位跳过与同日排名最靠后的买单。未模拟原本能否成交。"""
    fields = ['date', 'code', 'score_rank']
    plans = decisions.loc[decisions.decision.eq('buy_plan'), fields]
    marginal = plans.sort_values('score_rank').drop_duplicates('date', keep='last')
    skips = decisions.loc[decisions.reason.eq('history_pe'), fields]
    cases = skips.merge(marginal, on='date', suffixes=('', '_plan'))
    cases = cases[cases.score_rank < cases.score_rank_plan]
    keep = ['episode', 'pe_history_pct', 'eligible', 'status', 'days', 'exit_reason',
            'reference_return', 'r20', 'r60', 'r120']
    paths = observations[['date', 'code'] + keep]
    cases = cases.merge(paths, on=['date', 'code'], how='left', validate='many_to_one')
    cases = cases.merge(paths.rename(columns={'code':'code_plan'}), on=['date', 'code_plan'],
                        how='left', suffixes=('', '_plan'), validate='many_to_one')
    if cases[['episode', 'episode_plan']].isna().any().any():
        raise ValueError('V3 买单或跳过标的没有对应全池路径')
    for metric in ('r20', 'r60', 'r120', 'reference_return'):
        cases['delta_'+metric] = cases[metric+'_plan'] - cases[metric]
    return cases.sort_values(['date', 'score_rank'])


def paths_by_time(s, entries):
    # 只用起点已知的回合。前向用未退出者收盘，反向用卖出前各日收盘至退出开盘。
    new = s.loc[~s.left_censored & s.carry.eq(1), ['episode', 'age', 'path_return']]
    detail = new.join(entries.set_index('episode')[['days', 'reference_return']], on='episode')
    detail['to_exit'] = detail.days - detail.age
    detail['remaining'] = (1 + detail.reference_return) / (1 + detail.path_return) - 1
    rows = []
    for step in (1, 5, 10, 20, 40, 60, 120, 250):
        forward = detail.loc[detail.age.eq(step-1), 'path_return'].dropna()
        backward = detail.loc[detail.to_exit.eq(step), 'remaining'].dropna()
        for direction, returns in [('from_entry', forward), ('to_exit', backward)]:
            rows.append(dict(direction=direction, step=step, n=len(returns), mean=returns.mean(),
                             p10=returns.quantile(.1), median=returns.median(), p90=returns.quantile(.9)))
    return pd.DataFrame(rows)


def pct(value):
    return '—' if pd.isna(value) else f'{value:+.2%}'


def generate(folder, out, trades=None, decisions=None):
    s, days = load_panel(folder)
    out.mkdir(exist_ok=True, parents=True)
    v3 = None
    if decisions:
        bad = audit_rank(s, decisions)
        bad.to_csv(out / 'rank_mismatch.csv', index=False)
        if len(bad):
            raise ValueError(f'{len(bad)} 行与对照决策不一致，检查 rank_mismatch.csv')
        checked = pd.read_csv(decisions, parse_dates=['date'])
        if 'pe_months' in checked:
            v3 = checked[checked.date.isin(days.index) & checked.pe_months.notna()]
    obs = describe_paths(s, days, pd.read_csv(trades) if trades else None,
                         None if v3 is None else v3.date)
    entries = obs[obs.entry]
    stats = entry_groups(entries)
    entries.to_csv(out / 'episodes.csv', index=False)
    stats.to_csv(out / 'entry_groups.csv', index=False)
    s['path_return'] = (s.close_ratio.where(s.carry.eq(1), s.open_ratio)
                        .groupby(s.episode).cumprod(skipna=False)
                        / s.open_ratio.where(s['first']).groupby(s.episode).transform('first') - 1)
    s[['episode','date','code','age','state','reason','report_period','growth','roe',
       'pe_used','pb_ratio','pe_months','pe_history_pct','pe_blocked',
       'open_ratio','close_ratio','path_return']].to_csv(
           out / 'paths.csv', index=False, float_format='%.10g')
    paths = paths_by_time(s, entries)
    paths.to_csv(out / 'path_by_time.csv', index=False)
    days = days[['asof','universe','stocks','reports']].join(
        s.assign(passed=s.state.eq('pass'), missing_close=s.close_ratio.isna(),
                 pe_known=s.pe_history_pct.notna(), pe_high=s.pe_blocked.eq(1),
                 pe_skipped=s.eligible & s.pe_blocked.eq(1),
                 unknown=s.state.eq('unknown'), ranked=s.score_rank.notna(),
                 fallback=s.state.eq('pass') & s.normalized_pe.isna())
        .groupby('date')[['passed','ranked','eligible','unknown','missing_close','fallback',
                          'pe_known','pe_high','pe_skipped']].sum()
    ).fillna(0)
    days.to_csv(out / 'coverage.csv')
    report = ['# 质量池生命周期', '',
              f'{days.index.min():%Y-%m-%d} 至 {days.index.max():%Y-%m-%d}，共 {len(days)} 个交易日，'
              f'平均每日 {days.passed.mean():.1f} 只合格。期初存量 {int(entries.left_censored.sum())} 段单列。',
              f'资格未知 {int(days.unknown.sum())} 股日，收盘价缺失 {int(days.missing_close.sum())} 股日。'
              '收益为复权开盘参考收益，未扣费。全池包含入场受阻的参考路径。', '',
              '## 新入池回合与退出', '',
              '|分组|总数|已卖|未完|移除|收益有效|均值|P10|中位|P90|亏损≥20%|盈利≥50%|',
              '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    for r in stats.itertuples():
        if (r.field == 'pool' and r.group != 'initial_stock') or (r.field == 'exit_reason' and pd.notna(r.group)):
            name = str(r.group).replace('|', '＋')
            report.append(f'|{name}|{r.n}|{r.sold}|{r.open}|{r.removed}|{r.priced}|{pct(r.mean)}|'
                          f'{pct(r.p10)}|{pct(r.median)}|{pct(r.p90)}|{pct(r.loss20)}|{pct(r.gain50)}|')
    report.extend(['', '## 价格路径', '',
                   '入池第 N 日只统计仍在持仓的收盘收益。退出前 N 日从当日收盘算到卖出开盘。'
                   '两组均排除期初存量，样本随持有期变化。', '',
                   '|观察方向|交易日|有效回合|均值|P10|中位|P90|',
                   '|---|---:|---:|---:|---:|---:|---:|'])
    for r in paths.itertuples():
        label = '入池后' if r.direction == 'from_entry' else '退出前'
        report.append(f'|{label}|{r.step}|{r.n}|{pct(r.mean)}|{pct(r.p10)}|{pct(r.median)}|{pct(r.p90)}|')
    if s.pe_months.notna().any():
        report.extend(['', '## #9 个股五年 TTM PE 分位', '',
                       f'合格 {int(days.passed.sum())} 股日，分位有效 {int(days.pe_known.sum())} 股日，'
                       f'超过 90% 的有 {int(days.pe_high.sum())} 股日，'
                       f'其中通过 V0 可买检查的有 {int(days.pe_skipped.sum())} 股日。'
                       '未知按 V3 放行，分位检验只对比已知的两组，不改变持仓退出。'])
        for r in stats[stats.field.eq('pe_band')].itertuples():
            report.append(f'- 新入池 {r.group} 共 {r.n} 段，已卖且可计价 {r.priced} 段，'
                          f'中位收益 {pct(r.median)}，亏损至少 20% 占 {pct(r.loss20)}，盈利至少 50% 占 {pct(r.gain50)}。')
    else:
        report.append('\n旧面板没有五年 PE 分位，跳过 #9。')
    if v3 is not None:
        cases = v3_cases(v3, obs[obs.v3])
        cases.to_csv(out / 'v3_cases.csv', index=False)
        report.append(f'\nV3 记录中 {int(v3.reason.eq("history_pe").sum())} 条高分位跳过，'
                      f'{len(cases)} 条排在同日最后一笔计划买单之前，涉及 {cases.code.nunique()} 只股票。'
                      '详见 v3_cases.csv，行业及成交约束可能使其原本就无法补位。')
    for label, title in [('month','月初'), ('refill','实际买入日'), ('v3','V3 检查日')]:
        if label not in obs:
            continue
        view = obs[obs[label]]
        if label == 'v3':
            view = view.merge(v3[['date','code']], on=['date','code'], validate='one_to_one')
        paired, summary = selection(view)
        view.to_csv(out / f'{label}_samples.csv', index=False)
        paired.to_csv(out / f'{label}_pairs.csv', index=False)
        summary.to_csv(out / f'{label}_selection.csv', index=False)
        report.extend(['', '## '+title+'选股', '',
                       f'共 {len(view)} 次观察，覆盖 {view.episode.nunique()} 段。'
                       '仅在 V0 可买子集中比较。每个截面等权，提前退出后持现金。'
                       '前组通常为优先方向约 20%，growth_pass_4q 比较连续四季达标与其余。'
                       'pe_history_pct 前组为分位 ≤90%，其余为 >90%。差值为前组减其余。', '',
                       '|指标|有效日期|60 日前组|其余|差值|差值为正的年份|',
                       '|---|---:|---:|---:|---:|---:|'])
        if not summary.empty:
            for r in summary[summary.metric == 'r60'].itertuples():
                report.append(f'|{r.field}|{r.dates}|{pct(r.top)}|{pct(r.rest)}|{pct(r.spread)}|'
                              f'{r.positive_years}/{r.years}|')
        if summary.empty or not summary.dates.any():
            report.append('\n尚无足够的配对观察。')
    report += ['', '详见 entry_groups.csv 的初始分组与各 selection.csv 的卖出收益、两端尾部和占用时间。'
               '同一回合可贡献多个截面，固定窗口可能重叠。各指标的覆盖日期可能不同。']
    (out / 'report.md').write_text('\n'.join(report)+'\n', encoding='utf-8')
    return out / 'report.md'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, default=ROOT / 'raw')
    parser.add_argument('--output', type=Path, default=ROOT)
    parser.add_argument('--trades', type=Path, help='同版 V0 trades.csv，用实际买入日补充观察')
    parser.add_argument('--decisions', type=Path, help='V0 或 V3 decisions.csv，核对重叠日榜单与已记录的分位')
    args = parser.parse_args()
    print(generate(args.input, args.output, args.trades, args.decisions))
