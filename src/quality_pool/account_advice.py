"""质量动量账户版复用策略判定，冻结本轮份额，只根据人工确认的成交更新进度。"""

from dataclasses import asdict, replace
import hashlib
import json

from src.quality_pool import config, execution
from src.quality_pool.signal import SignalPlan
from src.trade_fees import DEFAULT_STOCK_FEE, FeeRule


def is_current(signal, day):
    return signal and signal["date"] == day and not signal.get("issues")


def make_signal(day: str, state: dict, snapshot: execution.ExecSnapshot, *,
                plan: SignalPlan | None) -> dict:
    """将已校验的名单和账户快照转换为份额固定的当日建议。"""
    exits = {c: r for c, r in state.get("exit_queue", {}).items()
             if snapshot.counts.get(c, 0) > 0}
    if plan:
        exits = plan.merge_exit_queue(exits)
    state["exit_queue"] = exits
    if any(c not in snapshot.prices for c in snapshot.counts):
        raise ValueError("质量动量实际持仓价格缺失，暂停建议")
    per_budget = None
    if plan:
        per_budget = config.entry_budget(snapshot.equity)
        invested = sum(qty * snapshot.prices[code] for code, qty in snapshot.counts.items())
        funded = execution.plan_round(
            plan.entries, exits, per_budget, snapshot,
            plan.deferred, plan.industries,
            headroom=snapshot.equity - invested,
            max_holdings=None,
            min_cash=per_budget,
        )
        funded_entries = [trade.code for trade in funded.trades if trade.side == "buy"]
        funded_codes = set(funded_entries)
        entries = funded_entries + [code for code in plan.entries if code not in funded_codes]
        # 实际买得起的候选优先。预算内的剩余目标可在当日分配现金后激活。
        planning = replace(snapshot, cash=max(snapshot.cash, snapshot.equity))
        result = execution.plan_round(
            entries, exits, per_budget, planning,
            plan.deferred, plan.industries,
            headroom=snapshot.equity - invested,
            max_holdings=None,
            min_cash=per_budget,
        )
    else:
        result = execution.plan_exit_retry(exits, snapshot)
    counts = dict(snapshot.counts)
    orders = []
    for trade in result.trades:
        counts[trade.code] = counts.get(trade.code, 0) + (trade.qty if trade.side == "buy" else -trade.qty)
        orders.append({**asdict(trade), "target_count": counts[trade.code], "remaining": trade.qty})
    state["pending_plan"] = None
    signal = {"date": day, "prices": snapshot.prices, "orders": orders,
              "budget": snapshot.equity, "issues": None,
              "blocked": [asdict(b) for b in result.blocked]}
    if per_budget is not None:
        signal["entry_budget"] = round(per_budget, 2)
    signal["id"] = hashlib.sha256(json.dumps(signal, sort_keys=True).encode()).hexdigest()[:24]
    return signal


def advice(signal, strategy, today, *, dismissed,
           fee_rule: FeeRule = DEFAULT_STOCK_FEE):
    if not signal:
        return [], "等待交易日更新"
    if signal["date"] != today.isoformat():
        return [], "建议已过期，等待交易日更新"
    if signal.get("issues"):
        return [], signal["issues"]
    if strategy["budget"] is None or strategy["budget"] <= 0:
        return [], "请先设置质量动量目标比例"
    orders = signal["orders"]
    identity = lambda order: f"quality:{signal['id']}:{order['side']}:{order['code']}"
    if any(identity(order) in dismissed for order in orders):
        return [], "本轮建议已忽略"
    prices = signal["prices"]
    held = {p["code"]: p for p in strategy["positions"]}
    if any(c not in prices for c in held):
        return [], "持仓价格缺失，等待更新"
    invested = sum(p["count"] * prices[c] for c, p in held.items())
    # 同一轮不能因资金转入或目标预算上调而扩大；预算下调立即收紧买入。
    budget = min(signal["budget"], strategy["budget"])
    entry_budget = signal.get("entry_budget")
    result = []
    available = strategy["cash"]
    sale_value = 0
    for order in orders:
        code, side, price = order["code"], order["side"], prices[order["code"]]
        position = held.get(code, {})
        count = position.get("count", 0)
        delta = order["target_count"] - count
        qty = min(order["remaining"], max(0, delta if side == "buy" else -delta))
        if side == "sell":
            qty = min(qty, execution.closeable_qty(count, position.get("avail_count", 0)))
        else:
            headroom = max(0, budget - invested + sale_value)
            spendable = min(available, headroom)
            if entry_budget is not None and count == 0 and spendable < entry_budget - 1e-9:
                continue
            qty = min(qty, execution.affordable_shares(spendable, price, fee_rule)) // 100 * 100
        if qty <= 0:
            continue
        amount = round(qty * price, 2)
        fee = execution.commission(amount, fee_rule)
        if side == "sell":
            if available + amount < fee:
                return [], "策略现金不足以扣除卖出费用"
            available += amount - fee
            sale_value += amount
        else:
            available -= amount + fee
            invested += amount
        result.append({"id": identity(order), "code": code, "name": order["name"],
                       "side": side, "qty": qty, "price": price, "amount": amount,
                       "gap_amount": amount, "price_date": signal["date"], "price_issue": None,
                       "reason": "质量动量补位" if side == "buy" else "确认出池",
                       "cash_note": "需先卖出回款" if side == "buy" and sale_value else None})
    if result:
        return result, "先卖后买" if sale_value and any(r["side"] == "buy" for r in result) else "建议已更新"
    if any(o["side"] == "buy" and o["remaining"] > 0 for o in orders):
        if entry_budget is not None:
            return [], f"可用资金或预算不足单笔开仓目标（{entry_budget:,.0f} 元），请分配现金或调整目标比例；建议仅当日有效"
        return [], "可用资金或预算不足一手，请分配现金或调整目标比例；建议仅当日有效"
    if signal["blocked"]:
        return [], "部分标的受交易状态、行业名额或资金限制，等待下轮更新"
    return [], "今日无剩余交易建议"


def on_event(signal, event):
    """已确认的分批成交消耗本轮数量；之后资金变化不重复已完成买入。"""
    if not signal or event["side"] not in {"buy", "sell"} or signal["date"] != event["date"]:
        return signal
    return {**signal, "orders": [
        {**order, "remaining": max(0, order["remaining"] - event["qty"])}
        if order["code"] == event["code"] and order["side"] == event["side"] else order
        for order in signal.get("orders", [])]}
