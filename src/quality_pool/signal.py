# -*- coding: utf-8 -*-
"""每天检查持有资格，有空位时排名补位。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from typing import Dict, Iterable, Optional, Protocol

import pandas as pd

import src.trading_calendar as trading_calendar
from data_provider.security_names import names_for
from src.quality_pool import config, execution, feeds, screener
from src.trade_fees import DEFAULT_STOCK_FEE, FeeRule

logger = logging.getLogger(__name__)


class QualityFeed(Protocol):
    """Market data and security reference port for the Quality Pool cycle."""

    def fetch_universe(self, signal_date: str) -> set[str]: ...
    def fetch_signal_status(self, codes: list[str], asof: str, today: str) -> pd.DataFrame: ...
    def fetch_execution_status(self, codes: list[str], exec_date: str) -> pd.DataFrame: ...
    def fetch_closes(self, codes: list[str], asof: str, *, rows: int = config.SCORE_CLOSES) -> pd.DataFrame: ...
    def raw_closes_at(self, codes: list[str], asof: str) -> dict[str, float]: ...
    def fetch_fundamentals(
        self,
        codes: list[str],
        asof: str,
        raw_closes: dict[str, float] | None = None,
        *,
        min_profit_yoy: float | None = None,
    ) -> pd.DataFrame: ...
    def fetch_industries(self, codes: list[str], asof: str) -> dict[str, str]: ...
    def fetch_realtime_prices(self, codes: list[str]) -> dict[str, float]: ...
    def day_limits(
        self,
        codes: list[str],
        exec_date: str,
        *,
        status: pd.DataFrame | None = None,
    ) -> dict[str, tuple[float, float]]: ...
    def names_for(self, codes: Iterable[str]) -> dict[str, str]: ...


class DefaultQualityFeed:
    """Production adapter delegating to src.quality_pool.feeds and cached security names."""

    def fetch_universe(self, signal_date: str) -> set[str]:
        return feeds.fetch_universe(signal_date)

    def fetch_signal_status(self, codes: list[str], asof: str, today: str) -> pd.DataFrame:
        return feeds.fetch_signal_status(codes, asof, today)

    def fetch_execution_status(self, codes: list[str], exec_date: str) -> pd.DataFrame:
        return feeds.fetch_execution_status(codes, exec_date)

    def fetch_closes(self, codes: list[str], asof: str, *, rows: int = config.SCORE_CLOSES) -> pd.DataFrame:
        return feeds.fetch_closes(codes, asof, rows=rows)

    def raw_closes_at(self, codes: list[str], asof: str) -> dict[str, float]:
        return feeds.raw_closes_at(codes, asof)

    def fetch_fundamentals(
        self,
        codes: list[str],
        asof: str,
        raw_closes: dict[str, float] | None = None,
        *,
        min_profit_yoy: float | None = None,
    ) -> pd.DataFrame:
        if min_profit_yoy is None:
            return feeds.fetch_fundamentals(codes, asof, raw_closes=raw_closes)
        return feeds.fetch_fundamentals(codes, asof, raw_closes=raw_closes, min_profit_yoy=min_profit_yoy)

    def fetch_industries(self, codes: list[str], asof: str) -> dict[str, str]:
        return feeds.fetch_industries(codes, asof)

    def fetch_realtime_prices(self, codes: list[str]) -> dict[str, float]:
        return feeds.fetch_realtime_prices(codes)

    def day_limits(
        self,
        codes: list[str],
        exec_date: str,
        *,
        status: pd.DataFrame | None = None,
    ) -> dict[str, tuple[float, float]]:
        return feeds.day_limits(codes, exec_date, status=status)

    def names_for(self, codes: Iterable[str]) -> dict[str, str]:
        return names_for(codes)


def empty_state() -> dict:
    """Initialize blank persisted Quality Pool cycle state."""
    return restore_state({})


class PreviewQualityFeed(DefaultQualityFeed):
    def fetch_signal_status(self, codes: list[str], asof: str, today: str) -> pd.DataFrame:
        return feeds.fetch_screening_status(codes, asof)


class ManualQualityFeed(DefaultQualityFeed):
    def fetch_realtime_prices(self, codes: list[str]) -> dict[str, float]:
        from data_provider.fetchers.amazingdata.market import get_latest_prices

        return get_latest_prices(codes)


def restore_state(raw: dict) -> dict:
    """保留退出队列，只读回当前规则生成的名单、筛选报告和自选股快照。"""
    same_ruleset = raw.get("ruleset") == config.RULESET_VERSION
    restored = {
        "pending_plan": raw.get("pending_plan") if same_ruleset else None,
        "exit_queue": dict(raw.get("exit_queue") or {}),
        "signal_retry": raw.get("signal_retry", False),
        "last_signal_date": raw.get("last_signal_date"),
    }
    if same_ruleset:
        restored["ruleset"] = config.RULESET_VERSION
        for key in ("screening_report", "watchlist_snapshot"):
            if isinstance(raw.get(key), dict):
                restored[key] = dict(raw[key])
    return restored


def build_snapshot(
    exec_date: str,
    selected: list[str],
    *,
    account_facts: dict,
    feed: QualityFeed | None = None,
    fee_rule: FeeRule = DEFAULT_STOCK_FEE,
) -> execution.ExecSnapshot:
    """Assemble execution-time holdings, budget, prices, trading status, and price limits."""
    active_feed = feed or DefaultQualityFeed()
    positions = account_facts["positions"]
    counts = {p["code"]: p["count"] for p in positions}
    avail = {p["code"]: p["avail_count"] for p in positions}
    cash, equity = account_facts["cash"], account_facts["budget"]
    codes = sorted(counts.keys() | set(selected))
    prices = active_feed.fetch_realtime_prices(codes)
    status = active_feed.fetch_execution_status(codes, exec_date)
    limits = active_feed.day_limits(codes, exec_date, status=status)

    suspended: dict = {}
    st: dict = {}
    unavailable = set()
    for code in codes:
        if (
            code in status.index
            and all(col in status.columns and pd.notna(status.at[code, col]) for col in ("is_st", "is_suspended"))
        ):
            suspended[code] = bool(status.at[code, "is_suspended"])
            st[code] = bool(status.at[code, "is_st"])
        else:
            unavailable.add(code)
            suspended[code] = True
            st[code] = True
            logger.warning(f"[quality_pool] 状态表缺 {code}，按停牌/ST 处置")
        if code not in limits:
            unavailable.add(code)

    return execution.ExecSnapshot(
        trade_date=exec_date,
        counts=counts,
        avail=avail,
        cash=cash,
        equity=equity,
        prices=prices,
        names=active_feed.names_for(codes),
        suspended=suspended,
        st=st,
        limits=limits,
        unavailable=unavailable,
        fee_rule=fee_rule,
    )


@dataclass
class SignalPlan:
    """一轮持仓处置与按排名待检查的补位候选。

    报告专用的 decisions 明细不进名单——生成侧渲染完即弃，执行侧不消费。
    """

    signal_day: str
    execute_day: str
    asof: str
    selected: list[str]
    deferred: list[str]
    industries: Dict[str, str]
    kept: list[str]
    exit_reasons: Dict[str, str]
    entry_complete: bool = True

    @property
    def entries(self) -> list[str]:
        kept = set(self.kept)
        return [code for code in self.selected if code not in kept]

    def merge_exit_queue(self, queue: dict) -> dict:
        """叠加本轮退出意图，撤销已恢复持有资格的退出。"""
        exits = dict(queue)
        exits.update(self.exit_reasons)
        return {c: r for c, r in exits.items() if c not in self.selected}

    def to_dict(self) -> dict:
        data = {"signal_day": self.signal_day, "execute_day": self.execute_day,
                "asof": self.asof, "selected": self.selected,
                "deferred": self.deferred, "industries": self.industries,
                "kept": self.kept, "exit_reasons": self.exit_reasons}
        if not self.entry_complete:
            data["entry_complete"] = False
        return data

    @classmethod
    def from_stored(cls, raw: Optional[dict], exec_date: str) -> "SignalPlan | None":
        """只读回执行日相符且数据截至上一交易日的名单。"""
        if raw is None:
            return None
        prev = trading_calendar.previous_trading_day(date.fromisoformat(exec_date))
        if raw.get('execute_day') != exec_date or raw.get('asof') != prev.isoformat():
            logger.warning("STALE_SIGNAL：计划执行日或数据截止日不匹配，丢弃")
            return None
        return cls(signal_day=raw["signal_day"], execute_day=raw["execute_day"],
                   asof=raw["asof"], selected=list(raw.get("selected", [])),
                   deferred=list(raw.get("deferred", [])),
                   industries=dict(raw.get("industries", {})),
                   kept=list(raw.get("kept", [])),
                   exit_reasons=dict(raw.get("exit_reasons", {})),
                   entry_complete=bool(raw.get("entry_complete", True)))


def _fundamentals(codes: set[str], asof: str, *, feed: QualityFeed) -> pd.DataFrame:
    if not codes:
        return pd.DataFrame()
    ordered = sorted(codes)
    raw_close = feed.raw_closes_at(ordered, asof)
    return feed.fetch_fundamentals(ordered, asof, raw_closes=raw_close)


def run_signal(
    today: date,
    dry_run: bool = False,
    *,
    state: dict,
    held_codes: set[str],
    state_writer,
    observe_full_pool: bool = False,
    holdings_only: bool = False,
    feed: QualityFeed | None = None,
    total_budget: float | None = None,
    position_values: dict[str, float | None] | None = None,
) -> str:
    """同日有效名单可复用，失败或过期的名单重新生成。"""
    active_feed = feed or DefaultQualityFeed()
    day = today.isoformat()
    if (
        state.get("ruleset") == config.RULESET_VERSION
        and state.get("last_signal_date") == day
        and not state.get("signal_retry")
        and SignalPlan.from_stored(state.get("pending_plan"), day) is not None
    ):
        return "- 今日名单已生成，不重复本轮。"

    asof = trading_calendar.previous_trading_day(today).isoformat()
    lines = [f"- 财务/估值/波动/强弱截至 T−1：{asof}",
             f"- 扣非 V{config.RULESET_VERSION} 要求 TTM 扣非归母 ROE 超过 {config.ROE_TTM_MIN:g}%、单季扣非归母净利润为正，"
             f"且同比增长超过 {config.ADJUSTED_YOY_MIN:g}%。"]
    state["ruleset"] = config.RULESET_VERSION
    state["signal_retry"] = True
    state["pending_plan"] = None
    if not dry_run:
        state_writer(state)
    try:
        held = set(held_codes)
        universe = active_feed.fetch_universe(asof)
        checked = held if holdings_only else universe | held
        status = active_feed.fetch_signal_status(sorted(checked), asof, day)
        if not universe or (checked and status.empty):
            raise RuntimeError("状态快照为空")
        audit = {c: {} for c in held}
        incumbents = held & universe
        holdings = _fundamentals(incumbents, asof, feed=active_feed)
        passed = set(screener.build_pool(incumbents, holdings, status, audit=audit))
    except Exception:
        logger.exception("持仓资格检查失败")
        return "\n".join(lines + ["- 数据异常，暂停生成新名单。"])

    unknown = {c for c in held if audit[c]["pool_state"] == "unknown"}
    exits = {c: config.EXIT_OUT_OF_POOL for c in held if audit[c]["pool_state"] == "failed"}
    exits.update({c: reason for c, reason in state["exit_queue"].items() if c in unknown})
    # 无有效补位时：目标名单 = 留存名单（entry 分支会分别重建两者）。
    kept = sorted(held - exits.keys())
    selected = list(kept)
    ranked, scores, industries = [], {}, {}
    eligible = None
    entry_error = None
    if total_budget is not None and position_values is not None:
        kept_values = [position_values.get(c) for c in kept]
        if any(v is None for v in kept_values):
            has_vacancy = True
        else:
            open_room = total_budget - sum(kept_values)
            has_vacancy = open_room >= config.entry_budget(total_budget) - 1e-9
        allow_expansion = has_vacancy
    else:
        has_vacancy = len(kept) < config.TOP_N
        allow_expansion = False
    allow_entry = has_vacancy and not (holdings_only or observe_full_pool)
    if allow_entry or observe_full_pool:
        try:
            is_st = status.get("is_st", pd.Series(dtype="boolean"))
            non_st = is_st.index[is_st.eq(False).fillna(False)]
            candidates = (universe - held).intersection(non_st)
            new_fundamentals = active_feed.fetch_fundamentals(
                sorted(candidates), asof, min_profit_yoy=config.ADJUSTED_YOY_MIN
            )
            quality_pool = passed | set(screener.build_pool(candidates, new_fundamentals, status))
            fundamentals = pd.concat([holdings, new_fundamentals])
            rankable = []
            if quality_pool:
                ranking_status = (
                    status
                    if "is_suspended" in status
                    else active_feed.fetch_execution_status(sorted(quality_pool), day)
                )
                active = ranking_status.index[ranking_status["is_suspended"].eq(False).fillna(False)]
                rankable = sorted(quality_pool.intersection(active))
            if rankable:
                closes = active_feed.fetch_closes(rankable, asof, rows=config.SCORE_CLOSES)
                if (
                    closes.empty
                    or len(closes) != config.SCORE_CLOSES
                    or pd.Timestamp(closes.index[-1]).normalize() != pd.Timestamp(asof)
                ):
                    raise RuntimeError("收盘矩阵未完整更新至上一交易日")
                ranked, scores = screener.rank_pool(rankable, closes, fundamentals)
            eligible = quality_pool
            if ranked:
                blocked = screener.entry_trend_blocked(ranked, closes) - held
                if blocked:
                    lines.append(f"- MA20 弱势暂缓新开仓：{'、'.join(sorted(blocked))}")
                if allow_entry:
                    candidates = [code for code in ranked if code not in blocked]
                    industry_codes = set(candidates) | held
                    if industry_codes:
                        industries = active_feed.fetch_industries(sorted(industry_codes), asof)
                    selected, kept = screener.select_candidates(
                        candidates, held, passed, industries, unknown - exits.keys(),
                        allow_expansion=allow_expansion,
                    )
        except Exception as exc:
            logger.exception("新仓排序失败")
            entry_error = exc

    plan = SignalPlan(signal_day=day, execute_day=day, asof=asof, selected=selected,
                      deferred=sorted(unknown), industries=industries, kept=kept, exit_reasons=exits,
                      entry_complete=allow_entry and entry_error is None)
    state['pending_plan'] = plan.to_dict()
    state.update(last_signal_date=day, signal_retry=False, exit_queue=exits)
    if dry_run and observe_full_pool:
        state['preview_ranked'] = entry_error is None
    if not dry_run:
        state_writer(state)

    rank = {c: i + 1 for i, c in enumerate(ranked)}
    held_metrics = holdings.to_dict('index')
    decisions = []
    for code in sorted(held):
        if code in exits:
            action = 'exit'
        elif code in unknown:
            action = 'defer'
        else:
            action = 'keep'
        values = held_metrics.get(code, {})
        decisions.append(dict(code=code, action=action, rank=rank.get(code),
                              adjusted_profit=values.get('adjusted_profit'),
                              adjusted_yoy_pct=values.get('adjusted_yoy_pct'),
                              pe_used=values.get('pe_used'), normalized_pe=values.get('normalized_pe'),
                              pe_ttm=values.get('pe_ttm'), exit_reason=exits.get(code, ''),
                              pool_reason=audit.get(code, {}).get('pool_reason', '')))
    lines.append(f"- 检查 {len(held)} 只 | 留存 {len(kept)} | 补位候选 {len(plan.entries)} | "
                 f"计划退出 {len(exits)} | 暂缓判断 {len(unknown)}")
    if entry_error is not None:
        lines.append(f"- ⚠️ 补位数据异常，暂停新买入：{entry_error}")
    names = active_feed.names_for(held | set(selected) | (eligible or set()))
    lines += render_decision_table(decisions, names)
    if eligible is not None:
        metrics = fundamentals.loc[fundamentals.index.isin(eligible)].to_dict("index")
        lines += render_pool_table(eligible, ranked, scores, names, held, selected, metrics,
                                   observation_only=observe_full_pool)
    elif entry_error is None:
        if holdings_only:
            lines.append("- 仅复核现有持仓，未扫描候选。")
        elif total_budget is not None and position_values is not None:
            lines.append("- 可开仓空间不足单笔开仓目标，本轮仅检查持有资格，未重算全池排名。")
        else:
            lines.append("- 持仓名额已满，本轮仅检查持有资格，未重算全池排名。")
    return "\n".join(lines)


def _stock_label(code, names):
    name = " ".join(names.get(code, "").split()).replace("|", "&#124;")
    return f"{name}（{code}）" if name and name != code else code


def _pe_text(value):
    if pd.isna(value):
        return '—'
    return '∞' if value == float('inf') else f'{value:.2f}'


def _used_pe_text(values):
    text = _pe_text(values['pe_used'])
    return text + '（TTM）' if text != '—' and pd.isna(values['normalized_pe']) else text


def _adjusted_cells(values):
    profit, growth = values.get('adjusted_profit'), values.get('adjusted_yoy_pct')
    amount = '—' if pd.isna(profit) else f'{profit:,.2f}'
    yoy = '—' if pd.isna(growth) else f'{growth:+.2f}%'
    return f'{amount} | {yoy}'


def render_decision_table(decisions: list[dict], names: dict[str, str]) -> list[str]:
    """按排名列出本轮持仓处置。"""
    ordered = sorted(decisions,
                     key=lambda d: (d["rank"] is None, d["rank"] or 0, d["code"]))
    if not ordered:
        return []
    actions = {"keep": "留存", "exit": "拟退出", "defer": "暂缓判断"}
    reasons = {
        "not_in_mainboard_universe": "不在主板范围", "roe_low": "ROE 未达标",
        "adjusted_growth_low": "单季扣非同比未达标", "adjusted_profit_nonpos": "单季扣非归母非正",
        "pe_high": "采用 PE 达到上限",
        "pb_high": "PB 达到上限", "pe_nonpos": "PE 非正", "pb_nonpos": "PB 非正",
        "financial_missing": "财务数据缺失", "valuation_invalid": "估值数据缺失",
        "status_missing": "证券状态缺失", "st": "ST", "passed": "质量筛选通过",
        "out_of_pool": "退出质量池",
    }
    lines = ["", "### 本轮持仓", "", "| 标的 | 决定 | 综合排名 | 单季扣非归母（元） | 扣非同比 | 采用 PE | TTM PE | 依据 |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |"]
    for d in ordered:
        basis = d["pool_reason"] or d["exit_reason"]
        note = "、".join(reasons.get(k, k) for k in basis.split("|")) if basis else "—"
        lines.append(f"| {_stock_label(d['code'], names)} | {actions[d['action']]} | {d['rank'] or '—'} | "
                     f"{_adjusted_cells(d)} | {_used_pe_text(d)} | {_pe_text(d['pe_ttm'])} | {note} |")
    return lines


POOL_HEADING = "### 质量池全表"


def render_pool_table(eligible, ranked, scores, names, held, selected, metrics, *, observation_only=False):
    unranked = sorted(eligible.difference(ranked))
    heading = '### 全池排名（仅观察）' if observation_only else POOL_HEADING
    lines = ["", heading, "",
             f"通过质量筛选 {len(eligible)} 只，参与五因子排名 {len(ranked)} 只。"
             f"现金不低于单笔开仓目标 B(V) 时沿全榜补位（单笔目标 max(min(max(V/{config.TOP_N}, "
             f"{config.MIN_ENTRY_BUDGET:g}), {config.MAX_ENTRY_BUDGET:g}), V/{config.SCALE_HOLDINGS})）。",
             "采用 PE 优先取常态 PE，缺少连续财务历史时取 TTM PE。"
             "综合排名只用于决定顺位；实际补位按「顺位」从小到大。"]
    if unranked:
        lines.append(f"另有 {len(unranked)} 只因停牌状态、波动率或价格历史未参与排名。")
    if eligible:
        lines += ["", "| 排名 | 标的 | 综合分 | 动量收益 | 本轮状态 | 扣非 ROE（TTM） | 单季扣非归母（元） | 扣非同比 | 采用 PE | TTM PE | PB |",
                  "| ---: | --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    # 顺位 = selected 的次序（保持排名与行业过滤后的候选顺序），已剔除 MA20 弱势与行业名额已满的候选。
    queue = {code: i for i, code in enumerate((c for c in selected if c not in held), 1)}
    for i, code in enumerate([*ranked, *unranked], 1):
        position = str(i) if i <= len(ranked) else "—"
        score = f"{scores[code]['entry_score']:.2f}" if code in scores else "—"
        momentum = f"{scores[code]['momentum']:+.2%}" if code in scores else "—"
        if code in held:
            status = "留存"
        elif code in queue:
            status = f"补位第 {queue[code]} 顺位"
        elif code not in scores:
            status = "未参与排名"
        elif observation_only:
            status = "观察候选"
        else:
            status = "暂缓补位"
        values = metrics[code]
        lines.append(f"| {position} | {_stock_label(code, names)} | {score} | {momentum} | {status} | "
                     f"{float(values['roe_deduct_ttm_pct']):.1f}% | {_adjusted_cells(values)} | "
                     f"{_used_pe_text(values)} | {_pe_text(values['pe_ttm'])} | {float(values['pb']):.2f} |")
    return lines
