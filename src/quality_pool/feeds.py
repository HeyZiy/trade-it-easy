# -*- coding: utf-8 -*-
"""质量池 — 取数 seam（ AmazingData 批量实现 + 规范化装配）。

策略核（screener/execution）只消费本模块产出的规范化 DataFrame/字典；
本模块装配数据，按调用方提供的条件缩小取数范围。AmazingData 依赖走函数内懒导入，
测试经 monkeypatch 替换 *_raw 层注入假数据。

口径（与定稿回测的质量、成长、估值和波动条件对齐）：
- 前复权收盘 = 原始 close × 当日累计乘数 / 截止日累计乘数；
- 财务可见性：报告期 ≤ 截止日 且 披露日 ≤ 截止日；同报告期多行取最晚披露；
- ROE 门槛与排名用扣非口径：ROE_TTM(%) = 四个连续已披露单季度扣非归母净利之和 /
  最新期末归母权益 ×100（`roe_deduct_ttm_pct`）；`roe_ttm_pct` 保留归母 TTM 供对照；
- 单季扣非金额与同比优先用东财按需返回的截至 T−1 配对；东财不可用或未配齐时
  用同年度相邻 AD 累计值还原单季（Q1 直接取累计）。去年同季不可比、缺失或为 0 时同比未知；
- 常态 PE = 总市值 / (TTM 营业总收入 × 最近三份连续年报的归母净利率中位数)；
  常态利润不可计算时沿用 PE(TTM)；
  PB = 总市值 / 期末归母权益；总市值 = 总股本 × 截止日原始收盘。

失败口径（三种合法语义，按用途分，勿互相硬套）：
- 轮级暂停：持仓资格的数据不完整 = 整轮错误——fetch_* 返回空表由调用方
  （signal）在轮次 try 内 raise，报告记"本轮暂停"；
- 降级暂停买入：新仓排序的数据异常只暂停新买入，退出与留存照常——signal
  层捕获后报告记"补位数据异常"，不炸整轮；
- 执行级按码阻断：执行状态缺行 = 该码 fail-closed——fetch_execution_status
  对缺行/过期/失败返回空表，装配层翻译为 unavailable，不炸整轮。

边界：数据契约解码（风险警示标志、沪深交易阶段码、快照新鲜窗）是装配的
一部分，留在本模块；策略可调阈值（真正的判定数字）才在 config。
"""

from __future__ import annotations

import logging
import math
from collections import Counter
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd

from src.quality_pool import eastmoney_profits
from src.quality_pool.config import (
    FINANCIAL_STATEMENT_TYPE_CONSOL, FINANCIAL_STATEMENT_TYPE_CONSOL_ADJUSTED,
    FINANCIAL_STATEMENT_TYPE_SINGLE,
    FINANCIAL_STATEMENT_TYPE_SINGLE_ADJUSTED, SCORE_CLOSES,
)

logger = logging.getLogger(__name__)

# 253根交易日，额外预留节假日余量
CLOSES_WINDOW_DAYS = 430
FUNDAMENTAL_BATCH_SIZE = 32
# 权益回看八个季度，年报利润率的窗口由 ANNUAL_MARGIN_YEARS 决定。
FINANCIAL_LOOKBACK_QUARTERS = 8
ANNUAL_MARGIN_YEARS = 3
REVENUE_FIELD = 'TOT_OPERA_REV'
PARENT_PROFIT_FIELD = 'NET_PRO_EXCL_MIN_INT_INC'
ADJUSTED_PROFIT_FIELD = 'NET_PRO_AFTER_DED_NR_GL'
# 股本按变动日期查询，需要包含多年未变动的最后一条记录。
EQUITY_HISTORY_BEGIN = "1990-01-01"


# ── 原始取数（测试 monkeypatch 点：替换为本模块内的同名函数） ──

def _raw_code_list(signal_date: str) -> List[str]:
    from data_provider.fetchers.amazingdata.basics import fetch_code_list
    return fetch_code_list("EXTRA_STOCK_A_SH_SZ", asof=signal_date)


def _raw_status(codes: List[str], date: str) -> pd.DataFrame:
    from data_provider.fetchers.amazingdata.fundamentals import fetch_status
    return fetch_status(codes, date)


def _raw_income(codes: List[str], begin: str, end: str) -> Dict[str, pd.DataFrame]:
    from data_provider.fetchers.amazingdata.fundamentals import fetch_income
    return fetch_income(codes, begin, end)


def _raw_balance_sheets(codes: List[str], begin: str, end: str) -> Dict[str, pd.DataFrame]:
    from data_provider.fetchers.amazingdata.fundamentals import fetch_balance_sheets
    return fetch_balance_sheets(codes, begin, end)


def _raw_equity_structure(codes: List[str], begin: str, end: str) -> Dict[str, pd.DataFrame]:
    from data_provider.fetchers.amazingdata.fundamentals import fetch_equity_structure
    return fetch_equity_structure(codes, begin, end)


def _raw_adj_factors(codes: List[str], begin: str, end: str) -> pd.DataFrame:
    from data_provider.fetchers.amazingdata.market import fetch_adj_factors
    return fetch_adj_factors(codes, begin, end)


def _raw_kline(codes: List[str], begin: str, end: str) -> Dict[str, pd.DataFrame]:
    from data_provider.fetchers.amazingdata.market import fetch_kline
    return fetch_kline(codes, begin, end)


# ── 装配 ──

def fetch_universe(signal_date: str) -> Set[str]:
    """信号日主板在市 A 股：60/00 开头（白名单同时排除科创/创业/北交所/B股）。

    全集来自 BaseData.get_hist_code_list 的 signal_date 快照；调用方传 T-1
    截止日而非信号日当天——当日代码表服务端盘前未必已发布。
    """
    universe: Set[str] = set()
    for raw in _raw_code_list(signal_date):
        code = str(raw).split(".")[0].strip()
        if code[:2] in ("60", "00"):
            universe.add(code)
    if not universe:
        raise RuntimeError("股票代码全集为空，无法构建股票池")
    return universe


def _raw_industry_base():
    from data_provider.fetchers.amazingdata.industries import fetch_industry_base
    return fetch_industry_base()


def _raw_industry_members(index_code):
    from data_provider.fetchers.amazingdata.industries import fetch_industry_members
    return fetch_industry_members(index_code)


def _industry_frame(raw):
    if isinstance(raw, pd.DataFrame):
        return raw
    if isinstance(raw, dict):
        frames = [v for v in raw.values() if isinstance(v, pd.DataFrame) and not v.empty]
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    raise RuntimeError('行业接口返回类型无效')


def fetch_industries(codes: List[str], asof: str) -> Dict[str, str]:
    """申万一级行业按纳入/剔除日期取截止日成员；缺失或归属冲突不默认独立行业。"""
    base = _industry_frame(_raw_industry_base())
    if not {'INDEX_CODE', 'LEVEL_TYPE'} <= set(base.columns):
        raise RuntimeError('申万行业基础表缺失')
    level1 = base[pd.to_numeric(base['LEVEL_TYPE'], errors='coerce') == 1]
    indices = sorted(set(level1['INDEX_CODE'].dropna().astype(str)))
    if not indices:
        raise RuntimeError('申万一级行业列表为空')
    requested, assignments = set(codes), {}
    cutoff = pd.Timestamp(asof).normalize()
    for index_code in indices:
        frame = _industry_frame(_raw_industry_members(index_code))
        if frame.empty:
            continue
        if not {'CON_CODE', 'INDATE', 'OUTDATE'} <= set(frame.columns):
            raise RuntimeError('行业成分表缺少成员日期')
        entered = pd.to_datetime(frame['INDATE'].astype(str), errors='coerce')
        exited = pd.to_datetime(frame['OUTDATE'].astype(str), errors='coerce')
        # 未退出允许空值；非法非空剔除日不能当作永久有效。
        blank_exit = frame['OUTDATE'].isna() | frame['OUTDATE'].astype(str).str.strip().eq('')
        active = (entered <= cutoff) & (blank_exit | (exited > cutoff))
        for raw_code in frame.loc[active, 'CON_CODE']:
            code = str(raw_code).split('.')[0]
            if code in requested:
                assignments.setdefault(code, set()).add(index_code)
    return {c: next(iter(keys)) for c, keys in assignments.items() if len(keys) == 1}


def fetch_closes(codes: List[str], asof: str,
                 rows: int = SCORE_CLOSES) -> pd.DataFrame:
    """截止 asof 的前复权收盘矩阵（dates × codes，恰好 rows 行）。

    上市不足 rows 或窗口内停牌造成的缺失保留 NaN（筛选/计分各自处理）。
    """
    from data_provider.fetchers.amazingdata.market import stock_qfq_closes

    end = pd.Timestamp(asof)
    begin = end - pd.Timedelta(days=CLOSES_WINDOW_DAYS)
    dates = pd.DatetimeIndex(_calendar_dates(begin.date(), end.date()))
    window = dates[-rows:]
    if window.empty:
        return pd.DataFrame()
    kline = _raw_kline(codes, begin.strftime("%Y-%m-%d"), asof)
    factors = _raw_adj_factors(codes, begin.strftime("%Y-%m-%d"), asof)

    series_by_code: Dict[str, pd.Series] = {}
    multipliers = {}
    for code, df in kline.items():
        if df is None or df.empty or "close" not in df.columns:
            continue
        s = pd.Series(
            pd.to_numeric(df["close"], errors="coerce").values,
            index=pd.to_datetime(df["kline_time"]).dt.normalize(),
        )
        s = s[~s.index.duplicated(keep="last")].sort_index()
        factor = _factor_series(factors, code, window)
        if factor is None:
            logger.warning(f"[quality_pool] {code} 复权因子缺失或无效，收盘不参与计分")
            continue
        series_by_code[code] = s
        multipliers[code] = factor
    if not series_by_code:
        return pd.DataFrame()

    closes = pd.DataFrame(series_by_code, index=dates)
    return stock_qfq_closes(closes, pd.DataFrame(multipliers), fetch_status=_raw_status)


def _calendar_dates(begin, end):
    from src.trading_calendar import get_trading_dates
    return get_trading_dates(begin, end)


def _factor_series(factors: pd.DataFrame, code: str,
                   index: pd.DatetimeIndex) -> Optional[pd.Series]:
    """按交易日历核对单次乘数。缺失时不能沿用上一日的除权事件。"""
    if factors is None or factors.empty:
        return None
    for col in (code, f"{code[:6]}.SH" if code.startswith("6") else f"{code[:6]}.SZ"):
        if col in factors.columns:
            f = pd.to_numeric(factors[col], errors="coerce")
            f.index = pd.to_datetime(f.index).normalize()
            f = f[~f.index.duplicated(keep="last")].sort_index()
            aligned = f.reindex(index)
            if aligned.isna().any() or (aligned <= 0).any() or not aligned.map(math.isfinite).all():
                return None
            return aligned
    return None


def fetch_screening_status(codes: List[str], date: str) -> pd.DataFrame:
    """T−1 预筛状态快照 → index=code：is_st / is_suspended（ST/停牌过滤口径）。

    当日执行口径（交易阶段与涨跌停价）走 fetch_execution_status，勿混用。
    """
    raw = _raw_status(codes, date)
    if raw is None or raw.empty:
        return pd.DataFrame(columns=["is_st", "is_suspended"])
    def _numcol(name: str) -> pd.Series:
        if name in raw.columns:
            return pd.to_numeric(raw[name], errors="coerce")
        return pd.Series(np.nan, index=raw.index)

    df = pd.DataFrame({
        "is_st": _numcol("IS_ST_SEC").map({0: False, 1: True}).astype("boolean"),
        "is_suspended": _numcol("IS_SUSP_SEC").map({0: False, 1: True}).astype("boolean"),
    })
    df.index = raw["MARKET_CODE"].astype(str).str.split(".").str[0]
    if df.index.has_duplicates:
        raise RuntimeError('状态表同一股票出现重复记录')
    return df


def _execution_now() -> pd.Timestamp:
    return pd.Timestamp.now(tz='Asia/Shanghai').tz_localize(None)


def fetch_signal_status(codes: List[str], asof: str, today: str) -> pd.DataFrame:
    """当天信号取证券信息中的 ST 状态，不依赖停牌股票的实时行情。"""
    if _execution_now().date().isoformat() != today:
        return fetch_screening_status(codes, asof)
    return _code_info_status(codes).to_frame('is_st')


def _raw_code_info():
    from data_provider.fetchers.amazingdata.market import fetch_stock_code_info
    return fetch_stock_code_info()


def _code_info_status(codes: List[str], info=None) -> pd.Series:
    """当天证券信息的风险警示标志 → index=code 的 is_st 布尔序列。

    info 可传已取回的证券信息表（执行路径与行情快照同包返回，共享单次拉取）；
    缺省时自行拉取。
    """
    if info is None:
        info = _raw_code_info()
    if info is None or info.empty or 'security_status' not in info:
        raise RuntimeError('当天证券风险警示信息不可用')
    flags = info['security_status'].copy()
    flags.index = flags.index.astype(str).str.split('.').str[0]
    if flags.index.has_duplicates:
        raise RuntimeError('当天证券信息同一股票出现重复记录')
    return flags.loc[flags.index.intersection(codes)].map(_risk_warning).astype('boolean')


def _raw_execution_data(codes, begin, end):
    from data_provider.fetchers.amazingdata.market import fetch_execution_data
    return fetch_execution_data(codes, begin, end)


def _risk_warning(value):
    """产品状态标志 4 为风险警示，空表示无标志；未知编码不猜成正常。"""
    import re
    if isinstance(value, (list, tuple, set, np.ndarray)):
        values = list(value)
    elif value is None or pd.isna(value):
        return pd.NA
    else:
        values = re.split(r'[,;\s]+', str(value).strip())
    flags = set()
    for flag in values:
        if str(flag) == '':
            continue
        try:
            number = float(flag)
        except (TypeError, ValueError):
            return pd.NA
        if not math.isfinite(number) or not number.is_integer() or not 0 <= number <= 13:
            return pd.NA
        flags.add(int(number))
    return 4 in flags


def _snapshot_suspended(code: str, phase):
    """沪深编码不同；仅确认连续交易且接受交易时放行。"""
    from data_provider.codes import market_suffix
    if not isinstance(phase, str):
        return pd.NA
    market = market_suffix(code)
    if market == 'SH':
        if phase.startswith('P'):
            return True
        if len(phase) >= 4 and phase[0] == 'T' and phase[1:4] == '111':
            return False
    elif market == 'SZ':
        if phase.startswith('H') or (len(phase) >= 2 and phase[1] == '1'):
            return True
        if phase.startswith('T0'):
            return False
    return pd.NA


def fetch_execution_status(codes: List[str], exec_date: str) -> pd.DataFrame:
    """当天风险警示 + 最近120秒的官方交易阶段和涨跌停价。

    只支持当天执行；缺行、过期或失败由装配层按 unavailable 阻断。
    """
    columns = ['is_st', 'is_suspended', 'high_limit', 'low_limit']
    now = _execution_now()
    if not codes or now.date().isoformat() != exec_date or now.hour < 9:
        return pd.DataFrame(columns=columns)
    begin = now - pd.Timedelta(seconds=120)
    try:
        info, snapshots = _raw_execution_data(codes, begin, now)
    except Exception:
        logger.exception('[quality_pool] 当天执行状态不可用，阻止成交')
        return pd.DataFrame(columns=columns)
    # 请求本身可能耗时；新鲜度按返回后的时刻检查。
    now = _execution_now()
    if now.date().isoformat() != exec_date:
        return pd.DataFrame(columns=columns)
    begin = now - pd.Timedelta(seconds=120)
    try:
        flags = _code_info_status(codes, info)
    except RuntimeError as error:
        if '重复记录' in str(error):
            raise
        return pd.DataFrame(columns=columns)
    # 证券信息原始索引带市场后缀；归一化映射供记名与告警回查原始行。
    raw_by_code = {str(raw).split('.')[0]: raw for raw in info.index}
    if 'symbol' in info:
        from data_provider.security_names import remember
        remember({code: info.at[raw_by_code[code], 'symbol']
                  for code in codes if code in raw_by_code})
    rows = {}
    for code in codes:
        raw = snapshots.get(code)
        if code not in flags.index or raw is None or raw.empty:
            continue
        stamps = pd.to_datetime(raw['trade_time'] if 'trade_time' in raw
                                else raw.index, errors='coerce')
        stamps = pd.DatetimeIndex(stamps)
        if stamps.tz is not None:
            stamps = stamps.tz_convert('Asia/Shanghai').tz_localize(None)
        valid = np.flatnonzero(~stamps.isna())
        if not len(valid):
            continue
        # 先取最新记录；不让早先的正常状态掩盖最新的未知状态。
        pos = valid[stamps[valid].argmax()]
        if not begin <= stamps[pos] <= now:
            continue
        row = raw.iloc[pos]
        rows[code] = {
            'is_st': flags.at[code],
            'is_suspended': _snapshot_suspended(code, row.get('trading_phase_code')),
            'high_limit': pd.to_numeric(row.get('high_limited'), errors='coerce'),
            'low_limit': pd.to_numeric(row.get('low_limited'), errors='coerce'),
        }
        if pd.isna(flags.at[code]):
            logger.warning('[quality_pool] %s 当天风险警示编码未知：%r',
                           code, info.at[raw_by_code[code], 'security_status'])
    frame = pd.DataFrame.from_dict(rows, orient='index', columns=columns)
    for col in ('is_st', 'is_suspended'):
        frame[col] = frame[col].astype('boolean')
    return frame


@dataclass(frozen=True)
class _Profits:
    parent_ttm: Optional[float]
    parent_yoy: float
    normalized: Optional[float]
    adjusted_profit: float
    adjusted_yoy: float
    adjusted_source: str
    adjusted_ttm: Optional[float]


def fetch_fundamentals(codes: List[str], asof: str,
                       raw_closes: Optional[Dict[str, float]] = None, *,
                       min_profit_yoy: Optional[float] = None) -> pd.DataFrame:
    """按披露截止日计算财务和估值，可先按单季扣非金额和同比筛选新仓候选。

    未传入昨收时，只查询进入估值阶段的股票。
    """
    asof_ts = pd.Timestamp(asof)
    begin = (asof_ts.to_period("Q") - FINANCIAL_LOOKBACK_QUARTERS).start_time.date().isoformat()
    # 一季度未披露上一年年报时，最近三份年报仍需含四年前的年末。
    income_begin = f'{asof_ts.year - ANNUAL_MARGIN_YEARS - 1}-12-31'
    eastmoney: dict[str, eastmoney_profits.Quarter] = {}
    if codes:
        try:
            eastmoney = eastmoney_profits.fetch(codes, asof_ts.date())
        except Exception as exc:  # 东财故障只降级，不阻断 AD 取数
            logger.warning('[quality_pool] 东财单季扣非不可用，全部走 AD：%s', exc)
    profits: Dict[str, _Profits] = {}
    for start in range(0, len(codes), FUNDAMENTAL_BATCH_SIZE):
        batch = codes[start:start + FUNDAMENTAL_BATCH_SIZE]
        logger.info("[quality_pool] 利润表 %s/%s", start + len(batch), len(codes))
        profits.update(_profit_batch(batch, income_begin, asof, asof_ts, eastmoney))
    if profits:
        sources = Counter(profit.adjusted_source for profit in profits.values())
        logger.info('[quality_pool] 扣非同比来源：东财 %s，AD %s，未知 %s',
                    sources['eastmoney'], sources['ad'], sources['unknown'])

    if min_profit_yoy is not None:
        known = {code: profit for code, profit in profits.items() if math.isfinite(profit.adjusted_yoy)}
        if codes and not known:
            raise RuntimeError("候选扣非同比全部未知")
        profits = {code: profit for code, profit in known.items()
                   if profit.adjusted_profit > 0 and profit.adjusted_yoy > min_profit_yoy}
        logger.info("[quality_pool] 扣非金额及同比通过 %s/%s，继续查询估值", len(profits), len(codes))

    survivors = list(profits)
    if not survivors:
        return pd.DataFrame()
    if raw_closes is None:
        raw_closes = raw_closes_at(survivors, asof)

    rows: Dict[str, dict] = {}
    for start in range(0, len(survivors), FUNDAMENTAL_BATCH_SIZE):
        batch = survivors[start:start + FUNDAMENTAL_BATCH_SIZE]
        logger.info("[quality_pool] 估值所需权益和股本 %s/%s", start + len(batch), len(survivors))
        rows.update(_valuation_batch(batch, begin, asof, asof_ts, profits, raw_closes))
    frame = pd.DataFrame.from_dict(rows, orient="index")
    fields = ['roe_ttm_pct', 'roe_deduct_ttm_pct', 'np_yoy_pct', 'adjusted_profit',
              'adjusted_yoy_pct', 'pe_ttm', 'pb']
    frame[fields] = frame[fields].replace([np.inf, -np.inf], np.nan)
    frame['pe_used'] = frame['normalized_pe'].fillna(frame['pe_ttm'])
    return frame


def _profit_batch(codes: List[str], begin: str, asof: str,
                  asof_ts: pd.Timestamp,
                  eastmoney: dict[str, eastmoney_profits.Quarter]) -> Dict[str, _Profits]:
    income = _raw_income(codes, begin, asof)
    profits = {}
    for code in codes:
        raw = income.get(code)
        quarters = _visible(raw, FINANCIAL_STATEMENT_TYPE_SINGLE, asof_ts,
                            value_fields=(PARENT_PROFIT_FIELD, REVENUE_FIELD))
        restated = _visible(raw, FINANCIAL_STATEMENT_TYPE_SINGLE_ADJUSTED, asof_ts,
                            value_fields=(PARENT_PROFIT_FIELD,))
        reports = _visible(raw, FINANCIAL_STATEMENT_TYPE_CONSOL, asof_ts,
                           value_fields=(PARENT_PROFIT_FIELD, REVENUE_FIELD, ADJUSTED_PROFIT_FIELD))
        parent = _income_series(quarters, PARENT_PROFIT_FIELD)
        revenue = _ttm_total(_income_series(quarters, REVENUE_FIELD))
        normal_profit = _normalized_profit(reports, revenue)
        restated_totals = _visible(raw, FINANCIAL_STATEMENT_TYPE_CONSOL_ADJUSTED, asof_ts,
                                   value_fields=(PARENT_PROFIT_FIELD, ADJUSTED_PROFIT_FIELD))
        em = eastmoney.get(code)
        cached = _eastmoney_metrics(em, reports, quarters) if em is not None else None
        if cached is None:
            current, growth = _adjusted_metrics(reports, quarters, restated, restated_totals)
            source = 'ad' if math.isfinite(growth) else 'unknown'
        else:
            current, growth = cached
            source = 'eastmoney' if math.isfinite(growth) else 'unknown'
        profits[code] = _Profits(_ttm_total(parent), _profit_yoy(quarters, restated),
                                 normal_profit, current, growth, source,
                                 _adjusted_ttm(reports, quarters, restated, restated_totals))
    return profits


def _valuation_batch(codes: List[str], begin: str, asof: str, asof_ts: pd.Timestamp,
                     profits: Dict[str, _Profits],
                     raw_closes: Dict[str, float]) -> Dict[str, dict]:
    balances = _raw_balance_sheets(codes, begin, asof)
    structures = _raw_equity_structure(codes, EQUITY_HISTORY_BEGIN, asof)

    rows: Dict[str, dict] = {}
    for code in codes:
        profit = profits[code]
        np_ttm, normal_profit = profit.parent_ttm, profit.normalized
        equity = _latest_visible_equity(balances.get(code), asof_ts)
        shares = _latest_total_shares(structures.get(code), asof_ts)
        close_raw = raw_closes.get(code)
        total_mv = (shares * 1e4 * close_raw
                    if shares is not None and math.isfinite(shares) and shares > 0 and close_raw is not None
                    and math.isfinite(close_raw) and close_raw > 0 else None)
        normalized_pe = np.nan
        if total_mv is not None and normal_profit is not None:
            # 零常态利润已知，应触发 PE 上限，不能回落到 TTM PE。
            normalized_pe = total_mv / normal_profit if normal_profit != 0 else np.inf
        row = {
            "roe_ttm_pct": (np_ttm / equity * 100.0
                            if np_ttm is not None and equity not in (None, 0) else np.nan),
            "roe_deduct_ttm_pct": (profit.adjusted_ttm / equity * 100.0
                                   if profit.adjusted_ttm is not None and equity not in (None, 0)
                                   else np.nan),
            "np_yoy_pct": profit.parent_yoy,
            "adjusted_profit": profit.adjusted_profit,
            "adjusted_yoy_pct": profit.adjusted_yoy,
            "pe_ttm": (total_mv / np_ttm
                       if total_mv is not None and np_ttm not in (None, 0) else np.nan),
            "normalized_pe": normalized_pe,
            "pb": total_mv / equity if total_mv is not None and equity not in (None, 0) else np.nan,
        }
        rows[code] = row
    return rows


def _parse_period(value) -> pd.Timestamp:
    """报告期解析：日期串（20260331/2026-03-31）或 '2026Q1' 风格，非法返回 NaT。"""
    text = str(value).strip().lower()
    try:
        if len(text) == 8 and text.isdigit():
            return pd.Timestamp(text)
        if len(text) == 6 and text[:4].isdigit() and text[4] == "q" and text[5] in "1234":
            return pd.Period(text.upper(), freq="Q").end_time.normalize()
        ts = pd.Timestamp(value)
        return ts.normalize()
    except (TypeError, ValueError, OverflowError):
        return pd.NaT


def _visible(frame: Optional[pd.DataFrame], statement_type: int, asof: pd.Timestamp, *,
             value_fields: tuple[str, ...] = ()) -> Optional[pd.DataFrame]:
    """三张报表公共规整：指定报表类型 + 报告期/披露日均 ≤ 截止日 + 同期取最晚披露。"""
    if frame is None or frame.empty:
        return None
    need = {"REPORTING_PERIOD", "ANN_DATE", "STATEMENT_TYPE"}
    if not need <= set(frame.columns):
        return None
    df = frame.copy()
    df = df[pd.to_numeric(df["STATEMENT_TYPE"], errors="coerce") == statement_type]
    df["period"] = pd.to_datetime(df["REPORTING_PERIOD"].map(_parse_period))
    ann = _to_dates(df["ACTUAL_ANN_DATE"] if "ACTUAL_ANN_DATE" in df.columns else None)
    ann = ann.reindex(df.index).fillna(_to_dates(df["ANN_DATE"]).reindex(df.index))
    df["ann"] = ann
    df = df.dropna(subset=["period", "ann"])
    df = df[df['period'].dt.is_quarter_end & df['ann'].between(df['period'], asof)]
    if df.empty:
        return None
    tied = df.loc[df.duplicated(['period', 'ann'], keep=False)]
    if not tied.empty:
        for field in value_fields:
            if field in tied:
                values = pd.to_numeric(tied[field], errors='coerce')
                conflict = values.groupby([tied['period'], tied['ann']]).transform('nunique', dropna=False).gt(1)
                df.loc[tied.index[conflict], field] = np.nan
    return df.sort_values("ann").drop_duplicates("period", keep="last").sort_values("period")


def _to_dates(column) -> pd.Series:
    if column is None:
        return pd.Series(pd.NaT, index=range(0))
    return pd.to_datetime(column.astype('string'), format='mixed', errors='coerce').dt.normalize()


def _income_series(df: Optional[pd.DataFrame], field: str) -> Optional[pd.Series]:
    if df is None or field not in df.columns:
        return None
    np_series = pd.to_numeric(df[field], errors="coerce")
    np_series.index = df["period"]
    return np_series


def _report_at(frame: Optional[pd.DataFrame], period: pd.Timestamp) -> Optional[pd.Series]:
    if frame is None:
        return None
    rows = frame.loc[frame['period'].eq(period)]
    return None if rows.empty else rows.iloc[0]


def _eastmoney_metrics(row: eastmoney_profits.Quarter, reports: Optional[pd.DataFrame],
                       quarters: Optional[pd.DataFrame]) -> tuple[float, float] | None:
    """返回 None 才可降级：已知有更新的报告或版本时不能使用较旧的 AD 数据。"""
    ad_latest = max(((frame.period.iat[-1].date(), frame.ann.iat[-1].date())
                     for frame in (reports, quarters) if frame is not None), default=None)
    if ad_latest is not None and row.period < ad_latest[0]:
        return None
    if (row.metrics is not None and (ad_latest is None or row.period > ad_latest[0]
            or (row.updated is not None and row.updated >= ad_latest[1]))):
        return row.metrics
    if ad_latest is None or (row.period, row.updated or row.published) > ad_latest:
        return np.nan, np.nan
    return None


def _report_amount(row: pd.Series, field: str) -> float:
    return float(pd.to_numeric(row.get(field), errors='coerce'))


def _conflicting_restatement(original: Optional[pd.Series], revised: Optional[pd.Series]) -> bool:
    if revised is None:
        return False
    if original is None:
        return True
    if revised['ann'] < original['ann']:
        return False
    # 归母只用于识别明确的口径变化，不能充当扣非。重述如带扣非也必须对得上。
    for field in (PARENT_PROFIT_FIELD, ADJUSTED_PROFIT_FIELD):
        restated_amount = _report_amount(revised, field)
        if field == ADJUSTED_PROFIT_FIELD and not math.isfinite(restated_amount):
            continue
        if not math.isclose(_report_amount(original, field), restated_amount, rel_tol=0, abs_tol=0.02):
            return True
    return False


def _cumulative_quarter_profit(period: pd.Timestamp, reports: pd.DataFrame,
                               quarters: Optional[pd.DataFrame], restated: Optional[pd.DataFrame],
                               restated_totals: Optional[pd.DataFrame]) -> float:
    report = _report_at(reports, period)
    single = _report_at(quarters, period)
    if (report is None or (single is not None and single['ann'] > report['ann'])
            or _conflicting_restatement(single, _report_at(restated, period))
            or _conflicting_restatement(report, _report_at(restated_totals, period))):
        return np.nan
    amount = _report_amount(report, ADJUSTED_PROFIT_FIELD)
    if not math.isfinite(amount):
        return np.nan
    if period.month == 3:
        return amount
    previous_period = period - pd.offsets.QuarterEnd()
    previous = _report_at(reports, previous_period)
    if (previous is None or previous['ann'] > report['ann']
            or _conflicting_restatement(previous, _report_at(restated_totals, previous_period))):
        return np.nan
    earlier_amount = _report_amount(previous, ADJUSTED_PROFIT_FIELD)
    return amount - earlier_amount if math.isfinite(earlier_amount) else np.nan


def _adjusted_metrics(reports: Optional[pd.DataFrame], quarters: Optional[pd.DataFrame],
                      restated: Optional[pd.DataFrame],
                      restated_totals: Optional[pd.DataFrame]) -> tuple[float, float]:
    if reports is None or ADJUSTED_PROFIT_FIELD not in reports:
        return np.nan, np.nan
    period = reports.period.iloc[-1]
    if quarters is not None and period < quarters.period.iloc[-1]:
        return np.nan, np.nan
    current = _cumulative_quarter_profit(period, reports, quarters, restated, restated_totals)
    if not math.isfinite(current):
        return np.nan, np.nan
    prior = _cumulative_quarter_profit(period - pd.DateOffset(years=1), reports,
                                       quarters, restated, restated_totals)
    if not math.isfinite(prior) or prior == 0:
        return current, np.nan
    growth = (current - prior) / abs(prior) * 100.0
    return current, growth if math.isfinite(growth) else np.nan


def _adjusted_ttm(reports: Optional[pd.DataFrame], quarters: Optional[pd.DataFrame],
                  restated: Optional[pd.DataFrame],
                  restated_totals: Optional[pd.DataFrame]) -> Optional[float]:
    """最近四个连续已披露单季扣非归母之和；任一期不可还原则返回 None。"""
    if reports is None or ADJUSTED_PROFIT_FIELD not in reports:
        return None
    if quarters is not None and reports.period.iloc[-1] < quarters.period.iloc[-1]:
        return None
    periods = pd.DatetimeIndex(reports.period.iloc[-4:])
    if len(periods) != 4 or not (np.diff(periods.to_period("Q").asi8) == 1).all():
        return None
    amounts = [_cumulative_quarter_profit(period, reports, quarters, restated, restated_totals)
               for period in periods]
    if any(not math.isfinite(amount) for amount in amounts):
        return None
    return float(sum(amounts))


def _prior_quarter_profit(quarters: Optional[pd.DataFrame],
                          adjusted: Optional[pd.DataFrame],
                          target: pd.Timestamp) -> Optional[float]:
    """去年同季归母净利：同报告期取截至截止日最晚披露，同日冲突时单季调整(3)优先。"""
    candidates = []
    for priority, frame in ((1, adjusted), (0, quarters)):
        if frame is None or PARENT_PROFIT_FIELD not in frame.columns:
            continue
        matched = frame.loc[frame["period"] == target]
        if matched.empty:
            continue
        row = matched.iloc[-1]
        value = pd.to_numeric(row[PARENT_PROFIT_FIELD], errors="coerce")
        candidates.append((pd.Timestamp(row["ann"]), priority, None if pd.isna(value) else float(value)))
    if not candidates:
        return None
    _, _, chosen = max(candidates, key=lambda item: (item[0], item[1]))
    return chosen


def _profit_yoy(quarters: Optional[pd.DataFrame],
                adjusted: Optional[pd.DataFrame] = None) -> float:
    if quarters is None or quarters.empty or PARENT_PROFIT_FIELD not in quarters.columns:
        return np.nan
    latest_row = quarters.iloc[-1]
    latest = pd.to_numeric(latest_row[PARENT_PROFIT_FIELD], errors="coerce")
    if pd.isna(latest) or not math.isfinite(float(latest)):
        return np.nan
    target = pd.Timestamp(latest_row["period"]) - pd.DateOffset(years=1)
    prior = _prior_quarter_profit(quarters, adjusted, target)
    if prior is None or prior == 0 or not math.isfinite(prior):
        return np.nan
    return float((float(latest) - prior) / abs(prior) * 100.0)


def _ttm_total(quarters: Optional[pd.Series]) -> Optional[float]:
    if quarters is None:
        return None
    last4 = quarters.iloc[-4:]
    # 必须四个连续报告季，窗口或服务端缺季不能冒充完整 TTM。
    if len(last4) != 4 or last4.isna().any() or not last4.map(math.isfinite).all():
        return None
    quarters = pd.DatetimeIndex(last4.index).to_period("Q").asi8
    if not (np.diff(quarters) == 1).all():
        return None
    return float(last4.sum())


def _normalized_profit(reports: Optional[pd.DataFrame],
                       ttm_revenue: Optional[float]) -> Optional[float]:
    if ttm_revenue is None or ttm_revenue <= 0:
        return None
    if reports is None or not {PARENT_PROFIT_FIELD, REVENUE_FIELD} <= set(reports.columns):
        return None
    annual = reports.loc[reports['period'].dt.month.eq(12)].tail(ANNUAL_MARGIN_YEARS)
    if len(annual) != ANNUAL_MARGIN_YEARS or annual['period'].dt.year.diff().iloc[1:].ne(1).any():
        return None
    revenue = pd.to_numeric(annual[REVENUE_FIELD], errors='coerce')
    profit = pd.to_numeric(annual[PARENT_PROFIT_FIELD], errors='coerce')
    margins = profit / revenue.where(revenue.gt(0) & np.isfinite(revenue))
    return float(ttm_revenue * margins.median()) if np.isfinite(margins).all() else None


def _latest_visible_equity(balance: Optional[pd.DataFrame],
                           asof: pd.Timestamp) -> Optional[float]:
    df = _visible(balance, FINANCIAL_STATEMENT_TYPE_CONSOL, asof)
    if df is None or "TOT_SHARE_EQUITY_EXCL_MIN_INT" not in df.columns:
        return None
    value = pd.to_numeric(df["TOT_SHARE_EQUITY_EXCL_MIN_INT"], errors="coerce").iloc[-1]
    return None if pd.isna(value) else float(value)


def _latest_total_shares(structure: Optional[pd.DataFrame],
                         asof: pd.Timestamp) -> Optional[float]:
    if structure is None or structure.empty or "TOT_SHARE" not in structure.columns:
        return None
    df = structure.copy()
    change = pd.to_datetime(df.get("CHANGE_DATE"), errors="coerce")
    df = df[change <= asof]
    if df.empty:
        return None
    df = df.assign(_change=change[change <= asof]).sort_values("_change")
    value = pd.to_numeric(df["TOT_SHARE"], errors="coerce").iloc[-1]
    return None if pd.isna(value) else float(value)


def fetch_realtime_prices(codes: List[str]) -> Dict[str, float]:
    """获取执行时现价，缺价由执行层判断。"""
    from data_provider import realtime_prices

    return realtime_prices(codes)


def raw_closes_at(codes: List[str], asof: str) -> Dict[str, float]:
    """截止 asof 的原始（未复权）收盘，供总市值计算。"""
    kline = _raw_kline(codes, (pd.Timestamp(asof) - pd.Timedelta(days=20))
                       .strftime("%Y-%m-%d"), asof)
    out: Dict[str, float] = {}
    for code, df in kline.items():
        if df is None or df.empty or "close" not in df.columns:
            continue
        if "kline_time" not in df.columns:
            continue
        dates = pd.to_datetime(df["kline_time"], errors="coerce").dt.normalize()
        rows = df.loc[dates == pd.Timestamp(asof).normalize()]
        if not rows.empty:
            value = float(pd.to_numeric(rows["close"], errors="coerce").iloc[-1])
            if math.isfinite(value) and value > 0:
                out[code] = value
    return out


def day_limits(codes: List[str], exec_date: str,
               prev_close: Optional[Dict[str, float]] = None,
               status: Optional[pd.DataFrame] = None) -> Dict[str, Tuple[float, float]]:
    """执行日涨跌停价只接受当天官方有效值；缺失不推造10%限制。

    status 可传已拉取的状态表（装配层与停牌/ST 共享单次调用）；缺省时自行拉取。
    """
    limits: Dict[str, Tuple[float, float]] = {}
    if status is None:
        status = fetch_execution_status(codes, exec_date)
    for code in codes:
        if code in status.index and {'high_limit', 'low_limit'} <= set(status.columns):
            high = status.at[code, "high_limit"]
            low = status.at[code, "low_limit"]
            if (pd.notna(high) and pd.notna(low) and math.isfinite(high)
                    and math.isfinite(low) and high > low > 0):
                limits[code] = (float(high), float(low))
                continue
    return limits
