# -*- coding: utf-8 -*-
"""跨资产动量：判定核纯函数 + 入口台账闭环。

规则单点（src/etf/rotation.py）：
- 20 根已完成日线收盘 + 当日现价，对数价格做等权回归，斜率为正才入围；
- 按斜率排名持有前二，目标成员不变不交易；无合格候选则持有现金；
- 数据故障 fail-closed（不清仓、不记账）。

测试风格：纯函数优先、造数注入；
入口集成用 tmp_path 独立台账，monkeypatch 截面取数，禁止真实网络。
"""
import math
from datetime import date

import pandas as pd
import pytest

from src.etf import rotation as rot
from src.etf.rotation import (
    ACCOUNT, RotationRow,
    affordable_shares, build_rows, is_eligible, trend_slope,
    plan_rotation, top_targets,
)
from src.trade_fees import DEFAULT_ETF_FEE, FeeRule, rule_from_config

# ══════════════ 造数助手 ══════════════

DECISION = date(2026, 9, 22)          # 2026-09-22 周二（决策日）
PREV = date(2026, 9, 21)              # 上一交易日（周一）
END = PREV.isoformat()
GEO_STEP = 1.001


def _geo(n: int = 20, step: float = GEO_STEP, base: float = 10.0) -> list:
    """严格几何级数收盘（对数价格共线）。"""
    return [base * step ** k for k in range(n)]


def _dt_bars(closes, end: str = END) -> pd.DataFrame:
    """日线 DataFrame：DatetimeIndex 升序（_prepare_bars 的输入形状）。"""
    idx = pd.bdate_range(end=end, periods=len(closes))
    return pd.DataFrame({"close": list(closes)}, index=idx)


def _pool(*codes) -> tuple:
    """单类别测试池（顺序即报告顺序，排名由评分决定）。"""
    return tuple((code, f"ETF{code}", "国内权益") for code in codes)


def _row(code: str, score: float, price: float = 10.0, name: str = None) -> RotationRow:
    """手工截面行（plan_rotation 的输入形状）。"""
    row = RotationRow(code=code, name=name or f"ETF{code}", group="国内权益",
                      close=price, price=price, score=score)
    row.eligible = is_eligible(score)
    return row


def _ranked_rows(*rows) -> list:
    """按 build_rows 的排序口径排好 rank（合格在前按 score 降序）。"""
    eligible = [r for r in rows if r.eligible]
    eligible.sort(key=lambda r: (-r.score, r.code))
    for i, row in enumerate(eligible, 1):
        row.rank = i
    return eligible + [r for r in rows if not r.eligible]


def _position(code: str, count: int = 1000, price: float = 10.0,
              account: str = ACCOUNT, name: str = None) -> dict:
    """策略持仓 dict（plan_rotation 的输入形状）。"""
    return {"code": code, "name": name or f"ETF{code}", "count": count,
            "current_price": price, "cost_price": price,
            "market_value": count * price, "account": account}


# ══════════════ 趋势斜率与准入 ══════════════

class TestMomentumScore:
    def test_equal_weight_slope_uses_last_twenty_closes_despite_sharp_drop(self):
        closes = _geo(20, step=1.02)
        last = closes[-1] * 0.90
        score = trend_slope([math.nan, *closes], last)
        expected = math.log(1.02) + 10 * math.log(0.90 / 1.02) / 770
        assert score == pytest.approx(expected)

    @pytest.mark.parametrize("step", [1.002, 1.0, 0.999])
    def test_geometric_series_returns_log_slope(self, step):
        closes = _geo(20, step)
        assert trend_slope(closes, closes[-1] * step) == pytest.approx(math.log(step))

    def test_insufficient_bars_returns_nan(self):
        assert math.isnan(trend_slope(_geo(19), 10.0))
        assert math.isnan(trend_slope([], 10.0))
        assert math.isfinite(trend_slope(_geo(20), 10.0 * GEO_STEP ** 20))

    @pytest.mark.parametrize("price", [math.nan, 0.0, -1.0, math.inf, -math.inf])
    def test_invalid_historical_or_current_price_returns_nan(self, price):
        closes = _geo(20)
        assert math.isnan(trend_slope(closes[:-1] + [price], closes[-1]))
        assert math.isnan(trend_slope(closes, price))


class TestIsEligible:
    @pytest.mark.parametrize("score", [0.0, -0.0001, math.nan, math.inf, -math.inf])
    def test_nonpositive_or_nonfinite_rejected(self, score):
        assert is_eligible(score) is False

    @pytest.mark.parametrize("score", [0.0001, 5.0, 5.0001])
    def test_finite_positive_eligible(self, score):
        assert is_eligible(score) is True


# ══════════════ affordable_shares：整手 + 佣金预检 ══════════════

class TestAffordableShares:
    def test_commission_drags_one_lot_below_full_cash(self):
        # 10 万 @10 元：10000 股成本 10 万，万二佣金 20 元 > 5 元下限 →
        # 必须让出一手：9900 股 = 99000 + 19.8 元 ≤ 此金
        assert affordable_shares(100_000.0, 10.0) == 9_900
        # @1 元：整手股数受万二佣金侵蚀（不会把 10 万全部打满）
        assert affordable_shares(100_000.0, 1.0) == 99_900

    def test_min_commission_floor_on_small_purchase(self):
        # 一手 1000 元：佣金按最低 5 元计，1005 元刚好够，1004 元不够
        assert affordable_shares(1_005.0, 10.0) == 100
        assert affordable_shares(1_004.0, 10.0) == 0
        assert affordable_shares(1_010.0, 10.0) == 100

    def test_insufficient_for_one_lot_returns_zero(self):
        assert affordable_shares(999.0, 10.0) == 0
        assert affordable_shares(500.0, 10.0) == 0
        assert affordable_shares(0.0, 10.0) == 0

    @pytest.mark.parametrize("cash,price", [
        (0.0, 10.0), (-100.0, 10.0), (1_000.0, 0.0), (1_000.0, -1.0),
        (math.nan, 10.0), (1_000.0, math.nan),
        (math.inf, 10.0), (1_000.0, math.inf),
    ])
    def test_invalid_inputs_return_zero(self, cash, price):
        assert affordable_shares(cash, price) == 0

    def test_fee_rule_from_config_uses_account_etf_fees(self):
        rule = rule_from_config({
            "trade_fees": {"etf": {"commission_per_10000": 0.5, "min_commission": 0.2}}
        }, "etf")
        assert rule.fee(10_000.0) == 0.5
        assert rule.fee(1_000.0) == 0.2
        assert affordable_shares(1_000.2, 1.0, rule) == 1_000
        assert affordable_shares(1_000.2, 1.0) == 900

    def test_fee_rule_from_missing_config_keeps_default_assumption(self):
        assert rule_from_config({}, "etf") is None
        assert DEFAULT_ETF_FEE == FeeRule(2.0, 5.0)
        assert DEFAULT_ETF_FEE.fee(1_000.0) == 5.0

    @pytest.mark.parametrize("cash,price", [
        (1_000_000.0, 4.0), (100_000.0, 10.0), (100_000.0, 1.0),
        (5_000.0, 3.33), (1_005.0, 10.0),
    ])
    def test_result_is_max_affordable_whole_lot_after_commission(self, cash, price):
        qty = affordable_shares(cash, price)
        assert qty % 100 == 0
        cost = qty * price
        fee = DEFAULT_ETF_FEE.fee(cost)
        assert cost + fee <= cash + 1e-9
        next_cost = (qty + 100) * price
        assert next_cost + DEFAULT_ETF_FEE.fee(next_cost) > cash + 1e-9


# ══════════════ build_rows：截面 + 回退 + 跳过计数 ══════════════

class TestBuildRows:
    def test_decision_day_bar_stays_out_of_history_window(self):
        """决策日 bar 不进 20 根历史窗口；进窗口会给出完全不同的分数。"""
        closes = _geo(20)
        bars = {"510001": _dt_bars(closes)}
        bars["510001"].loc[pd.Timestamp(DECISION)] = 1000.0   # 决策日盘中 bar
        price = closes[-1] * GEO_STEP                          # 第 21 点

        rows, diag = build_rows(bars, {"510001": price},
                                decision_date=DECISION,
                                prev_trading_day=PREV,
                                pool=_pool("510001"))

        assert len(rows) == 1
        row = rows[0]
        assert row.close == pytest.approx(closes[-1])          # 最后一根历史日线
        assert row.price == pytest.approx(price)
        # 21 点全等比；若把决策日 1000 收盘算进历史，此断言必失败
        assert row.score == pytest.approx(math.log(GEO_STEP), rel=1e-9)
        assert row.eligible is True and row.rank == 1
        assert diag == {
            "decision_date": DECISION.isoformat(),
            "prev_trading_day": PREV.isoformat(),
            "pool": 1, "n": 1, "eligible": 1, "realtime_missing": 0,
            "skipped": {"no_bars": 0, "short": 0, "stale": 0,
                        "bad_close": 0, "duplicate": 0},
        }

    def test_missing_price_falls_back_to_decision_bar_close(self):
        closes = _geo(20)
        bars = {"510001": _dt_bars(closes)}
        bars["510001"].loc[pd.Timestamp(DECISION)] = 12.5

        rows, diag = build_rows(bars, {}, decision_date=DECISION,
                                prev_trading_day=PREV, pool=_pool("510001"))
        assert rows[0].price == pytest.approx(12.5)            # 当日 bar 收盘
        assert rows[0].close == pytest.approx(closes[-1])
        assert diag["realtime_missing"] == 1

    def test_missing_price_falls_back_to_latest_close(self):
        closes = _geo(20)
        rows, diag = build_rows({"510001": _dt_bars(closes)}, {},
                                decision_date=DECISION,
                                prev_trading_day=PREV,
                                pool=_pool("510001"))
        assert rows[0].price == pytest.approx(closes[-1])      # 最近已完成收盘
        assert rows[0].price == pytest.approx(rows[0].close)
        assert diag["realtime_missing"] == 1

    def test_valid_price_not_counted_as_missing(self):
        closes = _geo(20)
        price = closes[-1] * GEO_STEP
        rows, diag = build_rows({"510001": _dt_bars(closes)},
                                {"510001": price},
                                decision_date=DECISION,
                                prev_trading_day=PREV,
                                pool=_pool("510001"))
        assert rows[0].price == pytest.approx(price)
        assert diag["realtime_missing"] == 0

    def test_last_bar_not_previous_trading_day_is_stale(self):
        """日历可用（给了 prev_trading_day）时，最后一根必须正好是上一交易日。"""
        bars = {"510001": _dt_bars(_geo(20), end="2026-09-18")}   # 缺 09-21
        rows, diag = build_rows(bars, {"510001": 10.0},
                                decision_date=DECISION,
                                prev_trading_day=PREV,
                                pool=_pool("510001"))
        assert rows == []
        assert diag["skipped"]["stale"] == 1

    def test_no_prev_trading_day_uses_short_and_natural_day_stale(self):
        """日历不可用（prev=None）：不足 20 根记 short，距今 >10 自然日记 stale。"""
        bars = {
            "510001": _dt_bars(_geo(19)),                     # 19 根 → short
            "510002": _dt_bars(_geo(20), end="2026-08-20"),   # 33 天前 → stale
        }
        rows, diag = build_rows(bars, {}, decision_date=DECISION,
                                prev_trading_day=None,
                                pool=_pool("510001", "510002"))
        assert rows == []
        assert diag["skipped"]["short"] == 1
        assert diag["skipped"]["stale"] == 1

    def test_every_skip_reason_counted(self):
        bad_close = _dt_bars(_geo(20))
        bad_close.iloc[-1, 0] = 0.0
        duplicate = pd.concat([_dt_bars(_geo(20)), _dt_bars(_geo(20)).tail(1)])
        healthy = _dt_bars(_geo(20))
        bars = {
            "510001": _dt_bars(_geo(20), end="2026-09-18"),   # stale
            "510002": _dt_bars(_geo(19)),                     # short
            "510003": bad_close,                              # bad_close
            "510005": duplicate,                              # duplicate
            "510006": healthy,                                # 健康
            # 510004 缺日线 → no_bars
        }
        pool = _pool("510001", "510002", "510003", "510004", "510005", "510006")
        prices = {"510006": _geo(20)[-1] * GEO_STEP}
        rows, diag = build_rows(bars, prices, decision_date=DECISION,
                                prev_trading_day=PREV, pool=pool)

        assert [r.code for r in rows] == ["510006"]
        assert diag["pool"] == 6 and diag["n"] == 1 and diag["eligible"] == 1
        assert diag["skipped"] == {"no_bars": 1, "short": 1, "stale": 1,
                                   "bad_close": 1, "duplicate": 1}

    def test_eligible_ranked_by_score_desc_ineligible_rank_zero(self):
        step = GEO_STEP
        drifts = {"510001": 1.003, "510002": 1.001, "510003": 1.0005}
        bars, prices = {}, {}
        for code, drift in drifts.items():
            closes = _geo(20, drift)
            bars[code] = _dt_bars(closes)
            prices[code] = closes[-1] * drift             # 21 点继续等比

        # 横盘为零，阴跌为负，均不合格。
        bars["510004"] = _dt_bars(_geo(20, 1.0))
        prices["510004"] = 10.0
        down = _geo(20, 0.998)
        bars["510005"] = _dt_bars(down)
        prices["510005"] = down[-1] * 0.998

        rows, diag = build_rows(bars, prices, decision_date=DECISION,
                                prev_trading_day=PREV,
                                pool=_pool(*bars))
        assert diag["eligible"] == 3 and diag["n"] == 5

        ranked = [r for r in rows if r.eligible]
        assert [r.code for r in ranked] == ["510001", "510002", "510003"]
        assert [r.rank for r in ranked] == [1, 2, 3]
        assert ranked[0].score > ranked[1].score > ranked[2].score > 0
        assert top_targets(rows) == ranked[:2]

        assert rows[3].code == "510004"
        assert rows[3].score == 0.0
        assert rows[4].score < 0
        for row in rows[3:]:
            assert row.eligible is False and row.rank == 0


# ══════════════ plan_rotation：单只全仓换仓 ══════════════

class TestPlanRotation:
    def test_two_candidates_split_available_budget_and_exclude_third(self):
        rows = _ranked_rows(_row("510300", 1, 2), _row("513100", .8, 2), _row("501018", .7, 2))
        plan = plan_rotation(rows, [], {}, 4000, budget=2000)
        assert plan["targets"] == ["510300", "513100"]
        assert [(order.code, order.shares) for order in plan["buys"]] == [
            ("510300", 400), ("513100", 400)]
        assert sum(order.amount + 5 for order in plan["buys"]) <= 2000

    def test_rank_swap_and_weight_drift_do_not_trade(self):
        rows = _ranked_rows(_row("513100", 3, 5), _row("510300", 1, 2))
        held = [_position("510300", count=200), _position("513100", count=1000)]
        plan = plan_rotation(rows, held, {"510300": 2, "513100": 5}, 1200)
        assert plan["orders"] == []

    def test_member_change_exits_and_trims_before_buying(self):
        rows = _ranked_rows(_row("510300", 1.2, 2), _row("513100", 1, 2))
        held = [_position("510300", 1500), _position("159915", 150),
                _position("513100", account="core")]
        plan = plan_rotation(rows, held, {"159915": 2, "510300": 2}, 700)
        assert [(order.action, order.code, order.shares) for order in plan["orders"]] == [
            ("sell", "510300", 600), ("sell", "159915", 150), ("buy", "513100", 900)]
        assert plan["sells"][1].reason == "已移出池子，兜底卖出"

    def test_only_one_eligible_allocates_all_available_cash(self):
        rows = _ranked_rows(_row("510300", 1, 2), _row("513100", 0, 2))
        buy, = plan_rotation(rows, [], {}, 2000)["orders"]
        assert (buy.code, buy.action, buy.shares) == ("510300", "buy", 900)

    def test_no_candidates_liquidates_all_including_odd_lots(self):
        rows = _ranked_rows(_row("510300", float("nan")))
        held = [_position("510300", 1050), _position("513100", 50)]
        plan = plan_rotation(rows, held, {}, 0)
        assert not plan["targets"] and not plan["buys"]
        assert [(order.code, order.shares) for order in plan["sells"]] == [
            ("510300", 1050), ("513100", 50)]

    def test_holding_without_price_blocks_the_plan(self):
        rows = _ranked_rows(_row("510300", 1))
        plan = plan_rotation(rows, [_position("513100", price=0)], {}, 10000)
        assert not plan["orders"]
        assert "缺现价" in plan["issue"]


class TestConfigurablePool:
    def test_pool_from_config_requires_explicit_pool(self):
        with pytest.raises(ValueError, match="rotation.pool"):
            rot.pool_from_config({})
        config = {"rotation": {"pool": [{"code": "510300", "group": "国内权益"},
                                        {"code": "518880", "group": "商品"}]}}
        pool = rot.pool_from_config(config)
        assert [(code, group) for code, _, group in pool] == [
            ("510300", "国内权益"), ("518880", "商品")]

    def test_snapshot_uses_config_pool_and_prices_out_of_pool_holding(self, monkeypatch):
        """池外持仓不打分但一并取现价（兜底卖出用）；池内持仓不重复取价。"""
        from data_provider.etf import EASTMONEY, EtfBars

        bars = {"510300": EtfBars(_dt_bars(_geo()), EASTMONEY)}
        fetched = {}
        monkeypatch.setattr(rot, "latest_trading_day_on_or_before", lambda *a, **k: PREV)
        monkeypatch.setattr(rot, "fetch_bars",
                            lambda codes, **k: fetched.update(bars=list(codes)) or bars)
        monkeypatch.setattr(rot, "fetch_prices",
                            lambda codes: fetched.update(prices=list(codes))
                            or {code: 10.0 for code in codes})
        rows, prices, diag = rot.rotation_snapshot(
            DECISION, pool=_pool("510300"), held_codes=["513100", "510300"])
        assert fetched["bars"] == ["510300"]
        assert fetched["prices"] == ["510300", "513100"]
        assert [row.code for row in rows] == ["510300"]
        assert prices["513100"] == 10.0
        assert diag["pool"] == 1


class TestDiagnosticsAndWarnings:
    def test_r2_recent_return_and_risk_warnings(self):
        smooth = _geo(20, step=1.005)
        smooth_last = smooth[-1] * 1.005
        assert rot.trend_r_squared(smooth, smooth_last) == pytest.approx(1.0)
        assert rot.recent_return(smooth, smooth_last) == pytest.approx(1.005 ** 5 - 1.0)
        assert rot.risk_warnings(RotationRow("510300", "平稳", "国内权益", smooth[-1], smooth_last,
                                             0.005, True, 1, 1.0, 0.025)) == ()

        # 末段 5 天阴跌：总斜率仍正，但近 5 日已跌破 -2%
        pullback = [10.0 * (1.008 ** i) for i in range(16)] + [
            10.0 * (1.008 ** 15) * (0.992 ** k) for k in range(1, 5)
        ]
        pullback_last = 10.0 * (1.008 ** 15) * (0.992 ** 5)
        bars = {"510300": _dt_bars(pullback)}
        rows, _ = build_rows(bars, {"510300": pullback_last},
                             decision_date=DECISION, prev_trading_day=PREV, pool=_pool("510300"))
        assert rows[0].eligible is True
        assert rows[0].ret5 <= -0.02
        assert rot.risk_warnings(rows[0]) == ("近端转弱",)

        # 不合格标的不额外挂风险警告
        ineligible = RotationRow("510300", "弱势", "国内权益", 10.0, 9.0, -0.002, False, 0, 0.10, -0.05)
        assert rot.risk_warnings(ineligible) == ()

        # 低 R² 脉冲标注
        spiky = RotationRow("159915", "脉冲", "国内权益", 10.0, 11.0, 0.002, True, 2, 0.18, 0.05)
        assert rot.risk_warnings(spiky) == ("走法杂乱(低R²)",)

    def test_report_cross_section_table_renders_three_numeric_columns_and_annotations(self):
        import etf_rotation as entry

        rows = [
            RotationRow("518880", "黄金ETF", "商品", 5.0, 5.1, 0.0042, True, 1, 0.91, 0.018),
            RotationRow("513100", "纳指ETF", "海外权益", 1.5, 1.48, 0.0036, True, 2, 0.78, -0.024),
            RotationRow("510300", "沪深300", "国内权益", 4.0, 3.9, -0.0011, False, 0, 0.34, -0.012),
        ]
        table = "\n".join(entry._cross_section_table(rows))
        assert "| 标的 | 类别 | 20日斜率 | R² | 近5日 | 状态与提示 |" in table
        assert "| 黄金ETF(518880) | 商品 | +0.0042 | 0.91 | +1.8% | ✅ 第1名 |" in table
        assert "| 纳指ETF(513100) | 海外权益 | +0.0036 | 0.78 | -2.4% | ✅ 第2名 · ⚠️ 近端转弱 |" in table
        assert "| 沪深300(510300) | 国内权益 | -0.0011 | 0.34 | -1.2% | 不合格 |" in table


# ══════════════ 入口集成：独立台账闭环（monkeypatch 取数，禁网络） ══════════════

DECISION_STR = DECISION.isoformat()
