# -*- coding: utf-8 -*-
"""质量池的质量判定与选股；数据未知、确认出池、通过三种状态分开。"""
from __future__ import annotations

import math
from typing import Dict, List, Optional, Set, Tuple

import pandas as pd

from src.quality_pool.config import (
    INDUSTRY_CAP, ADJUSTED_YOY_MIN, PB_MAX, PE_MAX, ROE_TTM_MIN, SCORE_CLOSES,
    SCORE_SKIP_RECENT, TOP_N, VOL60_MAX, VOL_ANNUAL_DAYS, VOL_LOOKBACK,
)

RANK_WEIGHTS = {'momentum': 2, 'roe_deduct_ttm_pct': 1, 'adjusted_yoy_pct': 1, 'pe_used': 1, 'pb': 1}


def build_pool(universe: Set[str], fundamentals: pd.DataFrame,
               status: pd.DataFrame, *, audit: Optional[dict] = None) -> List[str]:
    """评估持有资格；波动率和强弱历史仅用于新仓排序。

    audit.pool_state 为 passed / failed / unknown。确认失败优先于未知，
    因此已知ROE不达标时，即使估值缺失仍可正确退出。
    """
    pool = []
    tracked = set(universe) | set(audit or {})
    for code in sorted(tracked):
        failed, missing = [], []
        values = {}
        if code not in universe:
            failed.append('not_in_mainboard_universe')
        for field, low, high, reason in (
                ('roe_deduct_ttm_pct', ROE_TTM_MIN, None, 'roe_low'),
                ('adjusted_yoy_pct', ADJUSTED_YOY_MIN, None, 'adjusted_growth_low'),
                ('adjusted_profit', 0, None, 'adjusted_profit_nonpos'),
                ('pe_used', 0, PE_MAX, 'pe_high'),
                ('pb', 0, PB_MAX, 'pb_high')):
            value = (fundamentals.at[code, field]
                     if code in fundamentals.index and field in fundamentals.columns else None)
            try:
                value = float(value)
            except (TypeError, ValueError):
                value = float('nan')
            values[field] = value
            if field == 'pe_used' and value == math.inf:
                failed.append('pe_high')
            elif not math.isfinite(value):
                missing.append('financial_missing' if high is None else 'valuation_invalid')
            elif value <= low:
                failed.append(reason if high is None else field.split('_')[0] + '_nonpos')
            elif high is not None and value >= high:
                failed.append(reason)
        if (code not in status.index or 'is_st' not in status.columns
                or pd.isna(status.at[code, 'is_st'])):
            missing.append('status_missing')
        elif bool(status.at[code, 'is_st']):
            failed.append('st')
        state = 'failed' if failed else 'unknown' if missing else 'passed'
        if audit is not None:
            # values仅供人工排查，判定消费方只读 pool_state/pool_reason。
            audit.setdefault(code, {}).update(
                values, pool_state=state, pool_reason='|'.join(dict.fromkeys(failed or missing))
                or 'passed')
        if state == 'passed':
            pool.append(code)
    return pool


def _annualized_vol(series: pd.Series) -> Optional[float]:
    window = pd.to_numeric(series.iloc[-VOL_LOOKBACK:], errors='coerce')
    if (len(window) < VOL_LOOKBACK or window.isna().any()
            or not window.map(math.isfinite).all() or (window <= 0).any()):
        return None
    return float(window.pct_change().iloc[1:].std(ddof=1)
                 * math.sqrt(VOL_ANNUAL_DAYS) * 100.0)


def rank_pool(pool: List[str], closes: pd.DataFrame, fundamentals: pd.DataFrame
              ) -> Tuple[List[str], Dict[str, Dict[str, float]]]:
    """通过波动率的候选按动量、盈利与成长、估值三组等权排序。"""
    momentum = {}
    for code in pool:
        if code not in closes.columns:
            continue
        vol = _annualized_vol(closes[code])
        if vol is None or vol >= VOL60_MAX:
            continue
        series = closes[code].iloc[-SCORE_CLOSES:-SCORE_SKIP_RECENT]
        if (len(series) == SCORE_CLOSES - SCORE_SKIP_RECENT
                and series.notna().all() and series.map(math.isfinite).all()
                and (series > 0).all()):
            momentum[code] = float(series.iloc[-1] / series.iloc[0] - 1.0)
    if not momentum:
        return [], {}

    factors = fundamentals.loc[list(momentum), ['roe_deduct_ttm_pct', 'adjusted_yoy_pct', 'pe_used', 'pb']].copy()
    factors[['pe_used', 'pb']] *= -1
    factors['momentum'] = pd.Series(momentum) * 100
    ranks = factors.rank(method='average')
    weights = pd.Series(RANK_WEIGHTS)
    weighted_ranks = ranks.mul(weights, axis=1).sum(axis=1, skipna=False) / weights.sum()
    # 合成名次后换百分位，避免理论同分被浮点运算拆开。
    if len(momentum) == 1:
        scores = dict.fromkeys(momentum, 50.0)
    else:
        scores = ((weighted_ranks - 1) * (100 / (len(momentum) - 1))).to_dict()
    ranked = sorted(momentum, key=lambda code: (-scores[code], -momentum[code], code))
    return ranked, {code: {'momentum': momentum[code], 'entry_score': scores[code]} for code in ranked}


def entry_trend_blocked(candidates: List[str], closes: pd.DataFrame) -> Set[str]:
    """用截至昨收的价格识别 MA20 弱势候选。"""
    recent = closes[candidates].iloc[-21:]
    latest = recent.iloc[-1]
    # 两期均线共享 19 个收盘价，方向取决于移入价和移出价。
    weakening = latest.lt(recent.iloc[1:].mean()) & latest.lt(recent.iloc[0])
    return set(weakening.index[weakening])


def industry_buy_block_reason(key: Optional[str], occupied,
                              industries: Dict[str, str]) -> Optional[str]:
    """行业约束单点：新开仓的行业闸门，选股与执行核对共用。

    key = 候选行业；occupied = 已占名额的代码集合（选股=已选名单，
    执行=台账持仓）。候选缺行业或任一 occupied 缺行业 → 'industry_unknown'
    （不能确认集中度就不放行，fail-closed）；同业已满 INDUSTRY_CAP →
    'industry_cap'；放行返回 None。
    """
    if not key or any(not industries.get(c) for c in occupied):
        return 'industry_unknown'
    if sum(industries[c] == key for c in occupied) >= INDUSTRY_CAP:
        return 'industry_cap'
    return None


def select_candidates(ranked: List[str], held: Set[str], pool: Set[str],
                      industries: Dict[str, str], deferred: Set[str] = frozenset(),
                      *, allow_expansion: bool = False
                      ) -> Tuple[List[str], List[str]]:
    """保留旧仓及有机会补位的完整候选序列，由执行层确定实际入选。"""
    if len(set(ranked)) != len(ranked):
        raise ValueError('Duplicate ranked code')
    rank = {c: i + 1 for i, c in enumerate(ranked)}
    kept = sorted(held & (set(pool) | set(deferred)),
                  key=lambda c: (rank.get(c, len(ranked) + 1), c))
    if not allow_expansion and len(kept) >= TOP_N:
        return list(kept), kept
    candidates = [code for code in ranked if code not in held
                  and industry_buy_block_reason(industries.get(code), kept, industries) is None]
    return kept + candidates, kept
