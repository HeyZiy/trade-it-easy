"""场内交易费用的唯一计算口径：账户配置费率、单笔费用、整手资金预检。

台账按 `trade_fees.<kind>` 自动扣费；各策略建议层使用同一规则预检资金，
避免策略内写死费率与真实账户配置漂移。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
import math


@dataclass(frozen=True)
class FeeRule:
    """佣金规则：万分数费率 + 每笔最低佣金。"""

    commission_per_10000: float
    min_commission: float

    def commission(self, amount: Decimal) -> Decimal:
        commission = max(
            Decimal(str(self.min_commission)),
            amount * Decimal(str(self.commission_per_10000)) / 10000,
        )
        return commission.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def fee(self, amount: float) -> float:
        return float(self.commission(Decimal(str(amount))))


# 未配置 trade_fees 时的历史预估口径（仅用于建议预检，不用于台账扣费）。
DEFAULT_ETF_FEE = FeeRule(2.0, 5.0)
DEFAULT_STOCK_FEE = FeeRule(2.5, 5.0)
DEFAULT_FEES = {"etf": DEFAULT_ETF_FEE, "stock": DEFAULT_STOCK_FEE}


def rule_from_trade_fees(trade_fees: dict | None, kind: str) -> FeeRule | None:
    rule = (trade_fees or {}).get(kind)
    if not rule:
        return None
    return FeeRule(float(rule["commission_per_10000"]), float(rule["min_commission"]))


def rule_from_config(config, kind: str) -> FeeRule | None:
    return rule_from_trade_fees(((config or {}).get("trade_fees") or {}), kind)


def rule_or_default(config, kind: str) -> FeeRule:
    return rule_from_config(config, kind) or DEFAULT_FEES[kind]


def order_fee(amount: float, rule: FeeRule | None) -> float:
    if rule is None or not math.isfinite(amount) or amount <= 0:
        return 0.0
    return rule.fee(amount)


def affordable_shares(cash: float, price: float, rule: FeeRule | None = None, *,
                      slippage_spread: float = 0.0) -> int:
    """资金可行性预检：扣除估算价差与费用后能买的最大整手股数。"""
    if not (math.isfinite(cash) and math.isfinite(price)
            and math.isfinite(slippage_spread)):
        return 0
    if cash <= 0 or price <= 0 or slippage_spread < 0:
        return 0
    estimated = price * (1 + slippage_spread / 2)
    if not (math.isfinite(estimated) and estimated > 0):
        return 0

    def cost(qty: int) -> float:
        amount = qty * estimated
        return amount + order_fee(amount, rule)

    qty = int(cash // estimated // 100) * 100
    while qty > 0 and cost(qty) > cash + 1e-9:
        qty -= 100
    return max(0, qty)
