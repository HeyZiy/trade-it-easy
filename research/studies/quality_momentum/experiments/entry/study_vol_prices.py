"""V0 质量池历史行情与 T−1 波动率。项目根目录运行

python -m research.studies.quality_momentum.experiments.entry.study_vol_prices --download

省略 --download 可从已有原始 CSV 离线重建。--check-snapshot 另核对 12 月榜单。
"""
from __future__ import annotations

import argparse
from pathlib import Path
import time

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2] / 'results'
OUT = ROOT / 'vol_prices'
RAW = OUT / 'raw'
# 2016 年首个截面需要 253 个历史收盘，多取一个月作预热。
START, END = '2014-12-01', '2026-12-25'
BATCH = 80


def universe():
    episodes = pd.read_csv(ROOT / 'lifecycle/episodes.csv', usecols=['code'])
    return sorted(episodes.code.str.split('.').str[0].unique())


def save(frame, path):
    tmp = path.with_suffix('.part')
    frame.to_csv(tmp, index_label='date', date_format='%Y-%m-%d')
    tmp.replace(path)


def download(codes):
    from data_provider.fetchers.amazingdata.basics import get_calendar
    from data_provider.fetchers.amazingdata.market import fetch_kline, fetch_adj_factors

    RAW.mkdir(parents=True, exist_ok=True)
    dates = pd.DatetimeIndex(get_calendar())
    dates = dates[(dates >= START) & (dates <= END)]
    if not dates.is_unique or not dates.is_monotonic_increasing or dates[-1] != pd.Timestamp(END):
        raise ValueError('交易日历不完整')
    save(pd.DataFrame(index=dates), OUT / 'calendar.csv')
    pending = [c for c in codes if not (RAW / f'{c}.csv').exists()]
    print(f'{len(codes)} codes, {len(pending)} pending, {len(dates)} trading days', flush=True)
    for i in range(0, len(pending), BATCH):
        batch = pending[i:i+BATCH]
        for attempt in range(3):
            try:
                quotes = fetch_kline(batch, START, END)
                factors = fetch_adj_factors(batch, START, END)
                break
            except Exception as exc:
                print(f'{i} attempt {attempt+1}: {exc}', flush=True)
                if attempt == 2:
                    raise
                time.sleep(3)
        factors.columns = factors.columns.str[:6]
        factors = factors.reindex(dates)
        for c in batch:
            if c not in quotes or c not in factors:
                print('missing', c, c in quotes, c in factors, flush=True)
                continue
            bars = quotes[c]
            t = pd.to_datetime(bars.kline_time).dt.normalize()
            if t.duplicated().any() or t.isna().any():
                raise ValueError(f'{c}: 无效日线时间')
            close = pd.Series(bars.close.to_numpy(dtype=float), index=t).reindex(dates)
            data = pd.DataFrame({'close': close, 'factor': factors[c]})
            if close.notna().any() and data.factor.notna().any():
                save(data, RAW / f'{c}.csv')
        print(f'{i+len(batch)}/{len(pending)} {batch[0]}..{batch[-1]}', flush=True)


def candidates():
    cols = ['date', 'code', 'kind', 'state', 'paused', 'momentum_pct', 'vol60', 'asof']
    frames = []
    for path in sorted((ROOT / 'lifecycle/raw').glob('qm_pool_v0_*.csv')):
        data = pd.read_csv(path, usecols=cols, low_memory=False)
        days = data.loc[data.kind.eq('day')].set_index('date')['asof']
        keep = (data.kind.eq('stock') & data.state.eq('pass') & data.paused.eq(0)
                & data.momentum_pct.notna() & data.vol60.notna())
        x = data.loc[keep, ['date', 'code', 'vol60']].copy()
        x['asof'] = x.date.map(days)
        frames.append(x)
    panel = pd.concat(frames, ignore_index=True)
    if panel.duplicated(['date', 'code']).any() or panel['asof'].isna().any():
        raise ValueError('V0 排名截面日期或代码异常')
    return panel.rename(columns={'vol60': 'jq_vol60'})


def read_quotes(code, dates):
    def read(c):
        df = pd.read_csv(RAW / f'{c}.csv', index_col='date')
        if not df.index.equals(dates):
            raise ValueError(f'{c}: 交易日期不一致')
        return df

    data = read(code)
    if code == '001872':
        # 2018-120 公告，上市主体延续，12 月 26 日起由深赤湾 A 变更为招商港口。
        old = read('000022')
        before = dates < '2018-12-26'
        data.loc[before] = old.loc[before]
    close, factor = data.close, data.factor
    if not close.notna().any() or not np.isfinite(close.dropna()).all() or (close <= 0).any():
        raise ValueError(f'{code}: 收盘价无效')
    if not np.isfinite(factor).all() or (factor <= 0).any():
        raise ValueError(f'{code}: 复权因子缺失或无效')
    return data


def matrices(codes):
    dates = pd.read_csv(OUT / 'calendar.csv')['date']
    dates = pd.Index(dates)
    frames = [read_quotes(c, dates) for c in codes]
    return (pd.DataFrame({c: df.close for c, df in zip(codes, frames)}),
            pd.DataFrame({c: df.factor for c, df in zip(codes, frames)}))


def annual_vol(price):
    return price.pct_change(fill_method=None).rolling(60).std(ddof=1) * np.sqrt(250) * 100


def adjusted_prices(close, factor, *, online=False):
    """连续相同的非 1 乘数可能是重复记录，只有前收参考价确认后才跳过第二次。"""
    repeated = factor.ne(1) & factor.eq(factor.shift())
    i, j = np.nonzero(repeated.to_numpy())
    if len(i):
        path = OUT / 'factor_check.csv'
        if online and not path.exists():
            from data_provider.fetchers.amazingdata.fundamentals import fetch_status
            rows = []
            for day in np.unique(np.r_[i-1, i]):
                date = factor.index[day]
                codes = factor.columns[j[(i == day) | (i == day+1)]]
                info = fetch_status(list(codes), date)
                for row in info.itertuples():
                    rows.append((date, row.MARKET_CODE[:6], row.PRECLOSE))
            pd.DataFrame(rows, columns=['date', 'code', 'preclose']).to_csv(path, index=False)
        refs = pd.read_csv(path, dtype={'code': str}).set_index(['date', 'code']).preclose
        for t, k in zip(i, j):
            code = factor.columns[k]
            ref = refs.at[(factor.index[t], code)]
            prev_ref = refs.at[(factor.index[t-1], code)]
            if not (np.isclose(ref, close.iat[t-1, k]) and
                    np.isclose(prev_ref * factor.iat[t-1, k], close.iat[t-2, k], atol=0.005)):
                raise ValueError(f'{code} {factor.index[t]} 重复因子需要复核')
    return close * factor.mask(repeated, 1).cumprod()


def build(*, online=False):
    codes = universe()
    close, factor = matrices(codes)
    # AD 单次乘数必须逐日累乘。原始矩阵保留无成交日缺口，不推算上市前和退市后价格。
    hfq = adjusted_prices(close, factor, online=online)
    observed = close.notna()
    prices = hfq.ffill(limit_area='inside')
    x = candidates()
    dates = prices.index
    i = dates.get_indexer(x['asof'])
    j = prices.columns.get_indexer(x.code.str[:6])
    if (i < 60).any() or (i >= len(dates) - 1).any() or (j < 0).any() or not (dates[i + 1] == x.date).all():
        raise ValueError('V0 的 T-1 日期、代码与 AD 不匹配')

    def at_asof(frame):
        return frame.to_numpy()[i, j]

    x['missing_closes61'] = 61 - at_asof(observed.rolling(61).sum()).astype(int)
    x['ad_vol60'] = at_asof(annual_vol(prices))
    ret = prices.pct_change(fill_method=None)
    x['down60'] = at_asof(np.sqrt(ret.clip(upper=0).pow(2).rolling(60).mean() * 250) * 100)
    x['return60'] = at_asof(prices.pct_change(60, fill_method=None) * 100)
    x['error_pp'] = x.ad_vol60 - x.jq_vol60
    x['gate_diff'] = (x.ad_vol60 < 35).ne(x.jq_vol60 < 35).astype('boolean').mask(x.ad_vol60.isna())
    one_day = at_asof(annual_vol((close * factor).ffill(limit_area='inside')))
    print('仅乘当日因子与聚宽的准入分歧', np.count_nonzero(
        np.isfinite(one_day) & ((one_day < 35) != (x.jq_vol60 < 35))))
    print('可评分股日、覆盖、准入分歧', len(x), x.down60.count(), x.gate_diff.sum())
    print('绝对误差（百分点）', x.error_pp.abs().quantile([0.5, 0.9, 0.99, 1]).to_dict())
    print('缺少窗口', x.loc[x.down60.isna(), 'code'].value_counts().to_dict())
    coverage = pd.DataFrame({
        'first_close': observed.idxmax(),
        'last_close': observed.iloc[::-1].idxmax(),
        'close_count': observed.sum(),
        'internal_gaps': (prices.notna() & ~observed).sum(),
        'adjustments': factor.ne(1).sum(),
    })
    coverage.to_csv(OUT / 'coverage.csv', index_label='code')
    save(hfq, OUT / 'hfq_close.csv')
    x.to_csv(OUT / 'v0_volatility.csv', index=False, float_format='%.10g')
    x.loc[x.gate_diff.fillna(True) | x.error_pp.abs().gt(0.5)].to_csv(
        OUT / 'v0_review.csv', index=False)
    if x.down60.isna().any():
        raise ValueError('存在未覆盖的 V0 截面，请检查 v0_review.csv')


def snapshot():
    return pd.read_csv(OUT / 'vol_cases_v12_20261225.csv', dtype={'code': str}).set_index('code')


def check_snapshot():
    """对照此前导出的 110 只股票，冻结当时财务与范围，不改动原始研究结果。"""
    from src.quality_pool import screener

    frame = snapshot()
    close, factor = matrices(frame.index)
    old = (close * factor).tail(253)
    original = pd.read_csv(OUT / 'vol_cases_v12_paths_20261225.csv', index_col='date')
    if not old.index.equals(original.index) or not np.allclose(
            old / old.iloc[0] * 100, original[frame.index], equal_nan=False):
        raise ValueError('未复原此前行情，无法归因于复权方式')
    new = adjusted_prices(close, factor).tail(253)
    frame['corrected_vol60'] = annual_vol(new).iloc[-1]
    frame['corrected_down60'] = np.sqrt(
        new.pct_change(fill_method=None).tail(60).clip(upper=0).pow(2).mean() * 250) * 100
    frame['corrected_momentum'] = (new.iloc[-22] / new.iloc[0] - 1) * 100
    codes = list(frame.index)
    for prices, label in [(old, 'replayed_rank'), (new, 'corrected_rank')]:
        ranked, _ = screener.rank_pool(codes, prices, frame)
        frame[label] = pd.Series(range(1, len(ranked)+1), index=ranked, dtype='Int64')
    if not frame.replayed_rank.equals(frame.normal_rank.astype('Int64')):
        raise ValueError('未复原原始排名')
    frame['corrected_pass'] = frame.corrected_rank.notna()
    frame['corrected_ma20'] = ~frame.index.isin(screener.entry_trend_blocked(codes, new))
    for n in (20, 60, 120):
        frame[f'corrected_r{n}'] = (new.iloc[-1] / new.iloc[-1-n] - 1) * 100
    fields = ['name', 'replayed_rank', 'corrected_rank', 'vol60', 'corrected_vol60', 'corrected_down60', 'momentum_pct',
              'corrected_momentum', 'ma20_pass', 'corrected_ma20', 'corrected_pass',
              'corrected_r20', 'corrected_r60', 'corrected_r120']
    frame[fields].to_csv(OUT / 'snapshot_check_20261225.csv', encoding='utf-8-sig')
    print('原 110 只中，波动率准入改变', frame.loc[frame.corrected_pass == frame.removed, 'name'].tolist())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--download', action='store_true', help='补齐缺失的原始日线及因子')
    parser.add_argument('--check-snapshot', action='store_true', help='额外核对 2026-12-25 榜单')
    args = parser.parse_args()
    if args.download:
        needed = set(universe()) | {'000022'}
        if args.check_snapshot:
            needed.update(snapshot().index)
        download(sorted(needed))
    build(online=args.download)
    if args.check_snapshot:
        check_snapshot()
