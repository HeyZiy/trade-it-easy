"""Sleeve facts, allocation deviations, rebalancing suggestions, and history views."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import hashlib
from math import isclose
from typing import Any

from data_provider.security_names import security_name
from src import portfolio_config
from src.portfolio_ledger._benchmarks import benchmark_name, benchmark_navs
from src.portfolio_ledger._custody import UNKNOWN, reserved_redemption_shares
from src.portfolio_ledger._ports import CatalogAdapter
from src.portfolio_ledger._replay import FUND_TRADES, display_event, replay_snapshot
from src.portfolio_ledger._store import ledger_revision
from src.portfolio_ledger._valuation import valid_records

REBALANCE_SINGLE_THRESHOLD = 0.03
REBALANCE_RELATIVE_THRESHOLD = 0.25
MIN_TRADE_AMOUNT = 400.0


@dataclass(frozen=True)
class AllocationDeviation:
    current_value: float | None
    target_value: float | None
    gap: float | None
    absolute: float | None
    relative: float | None

    @property
    def relative_review(self) -> bool:
        return self.relative is not None and (
            self.relative >= REBALANCE_RELATIVE_THRESHOLD
            or isclose(self.relative, REBALANCE_RELATIVE_THRESHOLD, rel_tol=1e-12)
        )

    @property
    def absolute_review(self) -> bool:
        return self.absolute is not None and self.absolute >= REBALANCE_SINGLE_THRESHOLD

    @property
    def trade_eligible(self) -> bool:
        return (
            (self.absolute_review or self.relative_review)
            and self.gap is not None
            and abs(self.gap) >= MIN_TRADE_AMOUNT
        )


def available_fund_shares(
    view: dict[str, Any],
    owner: str,
    code: str,
    *,
    qty: float | None = None,
    trading_account: str | None = None,
) -> float:
    """Return unreserved off-exchange fund shares after pending Redemption Orders."""
    if qty is None:
        if trading_account and trading_account != UNKNOWN and "custody_positions" in view:
            held = sum(
                pos["qty"]
                for pos in view["custody_positions"]
                if (pos["kind"], pos["strategy"], pos["code"], pos["account"])
                == ("fund", owner, code, trading_account)
            )
            reserve_account: str | None = trading_account
        else:
            held = (
                view.get("strategy_fund_positions", {})
                .get(owner, {})
                .get(code, {})
                .get("qty", 0)
                or 0
            )
            reserve_account = None
    else:
        held = qty
        reserve_account = trading_account if trading_account and trading_account != UNKNOWN else None
    reserved = float(reserved_redemption_shares(view, owner, code, reserve_account))
    return max(0, round(held - reserved, 6))


def allocation_deviation(
    current_value: float | None, weight: float, budget: float | None
) -> AllocationDeviation:
    target_value = round(budget * weight, 2) if budget is not None else None
    if current_value is None or budget is None or budget <= 0:
        return AllocationDeviation(current_value, target_value, None, None, None)
    current_value = round(float(current_value), 2)
    gap = round(current_value - target_value, 2)
    absolute = abs(gap) / budget
    relative = absolute / weight if weight > 0 else None
    return AllocationDeviation(current_value, target_value, gap, absolute, relative)


def _rebalance_orders(
    baseline: list[portfolio_config.AssetAllocation],
    target: dict[str, float],
    positions: list[dict[str, Any]],
    total_assets: float,
    deviations: dict[str, AllocationDeviation],
    prices: dict[str, float] | None = None,
    full: bool = False,
) -> list[dict[str, Any]]:
    """full=True 时忽略 3/25 带宽把所有行打回目标，缺口仍须达到最小交易额。"""
    current = {row.get("code"): row for row in positions}
    price_map = prices or {}
    sells: list[tuple[int, dict[str, Any]]] = []
    buys: list[tuple[int, dict[str, Any]]] = []

    for asset in baseline:
        code = asset.code
        deviation = deviations.get(code)
        if code == "CASH" or deviation is None or deviation.gap is None:
            continue
        if not full and not deviation.trade_eligible:
            continue
        if abs(deviation.gap) < MIN_TRADE_AMOUNT:
            continue
        cur = current.get(code) or {}
        cur_price = cur.get("current_price", 0) or price_map.get(code, 0) or 0
        amount = abs(deviation.gap)
        if deviation.gap < 0:
            qty = max(100, int((amount / cur_price) // 100) * 100) if cur_price > 0 else 0
            side = "buy"
            reason = f"低于目标{deviation.absolute * 100:.1f}个百分点"
            if qty < 100:
                continue
        else:
            cur_count = int(cur.get("count", 0) or 0)
            need = int(amount / cur_price) if cur_price > 0 else 0
            qty = int(min(need, cur_count) // 100) * 100
            side = "sell"
            reason = f"高于目标{deviation.absolute * 100:.1f}个百分点"
            if qty < 100:
                continue
        order = {
            "code": code,
            "name": asset.name,
            "side": side,
            "qty": qty,
            "amount": amount,
            "current_pct": deviation.current_value / total_assets,
            "target_pct": target.get(code, 0.0),
            "reason": reason,
        }
        (buys if side == "buy" else sells).append((asset.volatility_rank, order))

    sells.sort(key=lambda item: item[0], reverse=True)
    buys.sort(key=lambda item: item[0])
    return [*(order for _, order in sells), *(order for _, order in buys)]


def suggestions(
    state: dict[str, Any],
    view: dict[str, Any],
    price_day: str | None,
    deviations: dict[str, Any],
    strategy: dict[str, Any],
    *,
    config: dict[str, Any],
    ledger_rev: str,
) -> list[dict[str, Any]]:
    key = strategy["id"]
    grouped_codes = {row["code"] for row in config[key] if portfolio_config.grouped(row)}
    baseline = [
        asset for asset in portfolio_config.allocations(config, key) if asset.code not in grouped_codes
    ]
    orders = _rebalance_orders(
        baseline,
        strategy["target_weights"],
        strategy["positions"],
        strategy["budget"],
        deviations,
        prices=view["prices"],
        full=bool(strategy.get("cash_review")),
    )
    result = []
    namespace = ledger_rev if key == "core" else f"{ledger_rev}:{key}"
    for order in orders:
        code = order["code"]
        side = order["side"]
        qty = order["qty"]
        deviation = deviations[code]
        price = view["prices"][code]
        identity = hashlib.sha256(
            f"{namespace}:{price_day}:{code}:{side}:{qty}:{price}".encode()
        ).hexdigest()[:24]
        if identity in state["dismissed"]:
            continue
        result.append(
            {
                "id": identity,
                "code": code,
                "name": order["name"],
                "side": side,
                "qty": qty,
                "price": price,
                "amount": round(qty * price, 2),
                "gap_amount": order["amount"],
                "current_pct": order["current_pct"],
                "target_pct": order["target_pct"],
                "current_value": deviation.current_value,
                "target_value": deviation.target_value,
                "price_date": price_day,
                "price_issue": None,
                "reason": order["reason"],
            }
        )
    cash = strategy["cash"]
    sale_proceeds = sum(r["amount"] or 0 for r in result if r["side"] == "sell")
    projected = cash + sale_proceeds
    for item in result:
        item["cash_note"] = None
        if item["side"] != "buy" or item["amount"] is None:
            continue
        amount = item["amount"]
        if amount <= cash:
            cash -= amount
        elif amount <= projected:
            item["cash_note"] = "需先卖出回款"
            cash = 0
        else:
            item["cash_note"] = "现金不足，需补充资金或减少买入"
            cash = 0
        projected -= amount
    return result


def allocation_groups(
    assets: list[dict[str, Any]],
    strategy: dict[str, Any],
    prices: dict[str, float],
    names: dict[str, str],
) -> list[dict[str, Any]]:
    ungrouped_listed = {row["code"]: row for row in strategy["positions"]}
    ungrouped_funds = dict(strategy["fund_positions"])
    for order in strategy["fund_pending"].values():
        code = order["code"]
        row = ungrouped_funds.get(code, {"code": code, "name": names.get(code), "market_value": 0})
        ungrouped_funds[code] = {**row, "pending_amount": round(row.get("pending_amount", 0) + order["amount"], 2)}
    groups = []
    for asset in assets:
        code = asset["code"]
        if code == "CASH":
            groups.append(
                {"id": code, "name": "现金", "weight": asset["weight"], "market_value": strategy["cash"], "products": []}
            )
            continue
        listed_codes = [] if portfolio_config.fund_only(asset) else [code, *asset.get("etf_codes", [])]
        products = []
        for member in listed_codes:
            position = ungrouped_listed.pop(member, None)
            if not position:
                position = {"code": member, "name": security_name(member), "count": 0, "market_value": 0}
            products.append({**position, "kind": "listed"})
        for member in asset.get("fund_codes", []):
            position = ungrouped_funds.pop(member, {"code": member, "market_value": 0})
            products.append({**position, "name": names.get(member) or position.get("name"), "kind": "fund"})
        first_product = products[0]
        values = [
            row["market_value"] + row.get("pending_amount", 0) if row["market_value"] is not None else None
            for row in products
        ]
        groups.append(
            {
                "id": code,
                "name": asset.get("label") or first_product.get("name") or f"场外基金 {first_product['code']}",
                "name_fund_code": first_product["code"]
                if not asset.get("label") and first_product["kind"] == "fund"
                else None,
                "weight": asset["weight"],
                "market_value": None if None in values else round(sum(values), 2),
                "products": products,
                "sell_order": portfolio_config.member_sell_order(asset),
                "reference_price_missing": not portfolio_config.grouped(asset) and code not in prices,
            }
        )
    groups.extend(
        {
            "id": row["code"],
            "name": row["name"],
            "weight": 0,
            "market_value": row["market_value"],
            "products": [{**row, "kind": "listed"}],
            "outside": True,
        }
        for row in ungrouped_listed.values()
    )
    groups.extend(
        {
            "id": f"outside-fund:{code}",
            "name": row.get("name") or f"场外基金 {code}",
            "name_fund_code": code,
            "weight": 0,
            "market_value": (
                row["market_value"] + row.get("pending_amount", 0) if row["market_value"] is not None else None
            ),
            "products": [{**row, "kind": "fund"}],
            "outside": True,
        }
        for code, row in ungrouped_funds.items()
    )
    return groups


def strategy_identity(key: str) -> dict[str, Any]:
    owner = portfolio_config.OWNERS[key]
    return {
        "id": key,
        "name": owner.name,
        "account_id": "etf",
        "kind": owner.kind,
        "holding_only": owner.kind == "holding",
        "accepts_funds": owner.accepts_funds,
    }


def strategy_facts(
    state: dict[str, Any],
    view: dict[str, Any],
    key: str,
    *,
    config: dict[str, Any],
) -> dict[str, Any]:
    """Compute per-Sleeve facts for views, publishing, and event handling."""
    identity = strategy_identity(key)
    positions = [r for r in view["strategy_positions"] if r["strategy"] == key]
    funds = view["strategy_fund_positions"].get(key, {})
    holdings = [*positions, *funds.values()]
    pending = view["strategy_pending_fund_value"].get(key, 0)
    invested = (
        round(sum(r["market_value"] for r in holdings) + pending, 2)
        if all(r["market_value"] is not None for r in holdings)
        else None
    )
    budgets = config.get("budgets", {})
    weight = budgets.get(key)
    budget = round(view["equity"] * weight, 2) if weight is not None and view["equity"] is not None else None
    remaining = max(0, round(budget - invested, 2)) if budget is not None and invested is not None else None
    cash = view["cash_by_strategy"][key]
    receivables = view.get("strategy_receivables", {}).get(key, 0)
    assets = round(invested + cash + receivables, 2) if invested is not None else None
    status = (
        "目标比例待设置"
        if weight is None
        else "待估值"
        if remaining is None
        else "已分配"
        if holdings or pending or receivables or cash > 0
        else "暂无持仓"
    )
    thresholds = None
    allocation = identity["kind"] == "allocation"
    if allocation:
        thresholds = {
            "trade_amount": MIN_TRADE_AMOUNT,
            "single": REBALANCE_SINGLE_THRESHOLD,
            "relative": REBALANCE_RELATIVE_THRESHOLD,
        }
    return {
        **identity,
        "positions": positions,
        "fund_positions": funds,
        "fund_pending": {order_id: order for order_id, order in view["fund_pending"].items() if order["strategy"] == key},
        "pending_fund_value": pending,
        "receivables": receivables,
        "budget_pct": weight,
        "budget": budget,
        "invested": invested,
        "pnl": view["strategy_pnl"][key] if invested is not None else None,
        "target_weights": ({r["code"]: r["weight"] for r in config.get(key, ())} if allocation else None),
        "rebalance_thresholds": thresholds,
        "remaining_budget": remaining,
        "buying_power": min(cash, remaining) if remaining is not None else None,
        "suggestions": [],
        "trades": [
            e
            for e in map(display_event, state["events"])
            if e.get("strategy", "core" if e["side"] in FUND_TRADES else None) == key
            or e.get("from_strategy") == key
            or (e["side"] == "cash_assign" and key in e["cash_allocations"])
            or (e["side"] == "cash_adjust" and key in e.get("cash_allocations", {}))
        ],
        "history": [],
        "performance": None,
        "benchmark_name": benchmark_name(key) if key in portfolio_config.STRATEGY_NAMES else None,
        "residual_pct": max(0, 1 - sum(budgets.values())) if identity["holding_only"] else None,
        "cash": cash,
        "assets": assets,
        "actual_pct": assets / view["equity"] if view["equity"] and assets is not None else None,
        "deviation": round(assets - budget, 2) if budget is not None and assets is not None else None,
        "status": status,
    }


def _outside_sale_value(product: dict[str, Any], view: dict[str, Any], key: str) -> float | None:
    """目标外持仓只计算已确认且尚未申请赎回的市值，不含在途申购。"""
    value = product["market_value"]
    if not value or product["kind"] != "fund":
        return value
    remaining = available_fund_shares(view, key, product["code"], qty=product["qty"])
    if remaining == product["qty"]:
        return value
    return round(remaining * product["nav"], 2)


def _outside_sale_qty(product: dict[str, Any], view: dict[str, Any], key: str) -> float | int | None:
    """目标外持仓可卖份额：场外扣除预登记赎回占用，场内取账面份额。"""
    if product["kind"] != "fund":
        count = product.get("count")
        return int(count) if isinstance(count, (int, float)) and count > 0 and float(count).is_integer() else None
    qty = product.get("qty")
    if qty is None:
        return None
    return available_fund_shares(view, key, product["code"], qty=qty) or None


def allocation_view(
    state: dict[str, Any],
    view: dict[str, Any],
    key: str,
    *,
    config: dict[str, Any],
    ledger_rev: str,
    names: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Compute allocation deviations and rebalancing suggestions for a Sleeve."""
    row = strategy_facts(state, view, key, config=config)
    row.update(allocation_budget=row["budget"], allocation_assets=row["assets"])
    assets = config.get(key, ())
    groups = allocation_groups(assets, row, view["prices"], names or {})
    deviations = {}
    for group in groups:
        deviation = allocation_deviation(group["market_value"], group["weight"], row["budget"])
        deviations[group["id"]] = deviation
        group.update(
            target_value=deviation.target_value,
            gap_amount=deviation.gap,
            absolute_deviation=deviation.absolute,
            relative_deviation=deviation.relative,
            absolute_review=deviation.absolute_review,
            relative_review=deviation.relative_review,
            trade_eligible=deviation.trade_eligible,
        )
        if group.get("outside"):
            value = _outside_sale_value(group["products"][0], view, key)
            group["sale_value"] = value
            group["sale_qty"] = _outside_sale_qty(group["products"][0], view, key)
            group["trade_eligible"] = value is not None and value >= MIN_TRADE_AMOUNT
    row["allocation_groups"] = groups
    # 现金是残差、不能单独交易；现金破带时改走全量再平衡，让其余行把现金带回目标。
    cash_deviation = deviations.get("CASH")
    row["cash_review"] = bool(
        cash_deviation is not None and (cash_deviation.absolute_review or cash_deviation.relative_review)
    )
    if assets and row["status"] == "已分配" and row["budget"] > 0:
        row["suggestions"] = suggestions(
            state, view, view["valuation"]["date"], deviations, row, config=config, ledger_rev=ledger_rev
        )
    return row


def strategy_history(state: dict[str, Any], key: str, today: str) -> list[dict[str, Any]]:
    """Build daily Sleeve NAV & benchmark history up to today."""
    records, valid = valid_records(state, today)
    valid_dates = {r["date"] for r in valid}
    benchmarks = None
    history = []
    for r in records:
        current = r["date"] in valid_dates and r.get("strategy_revision") == ledger_revision(
            state, asof=r["date"], include_transfers=True
        )
        nav = (r.get("strategy_navs") or {}).get(key) if current else None
        if benchmarks is None and nav is not None:
            benchmarks = benchmark_navs(state, key, r["date"])
        history.append(
            {
                "date": r["date"],
                "nav": nav,
                "benchmark_nav": (benchmarks or {}).get(r["date"]) if nav is not None else None,
            }
        )
    return history


def strategy_views(
    state: dict[str, Any],
    view: dict[str, Any],
    *,
    config: dict[str, Any],
    ledger_rev: str,
    today: date,
    names: dict[str, str] | None = None,
    catalog: CatalogAdapter | Any | None = None,
) -> list[dict[str, Any]]:
    """Assemble Sleeve facts, history, and active advice across all Owners."""
    active_catalog = catalog or CatalogAdapter()
    signal_view = (
        replay_snapshot(state, today.isoformat(), config=config, catalog=active_catalog)
        if any(state.get(f"{key}_signal") for key in ("rotation", "quality"))
        else view
    )
    result = []
    for key in portfolio_config.OWNER_NAMES:
        row = (
            allocation_view(state, view, key, config=config, ledger_rev=ledger_rev, names=names)
            if key in portfolio_config.ALLOCATION_NAMES
            else strategy_facts(state, view, key, config=config)
        )
        if row["holding_only"]:
            row["status"] = row["name"]
            result.append(row)
            continue
        row["history"] = strategy_history(state, key, today.isoformat())
        if key == "rotation":
            from src.etf.rotation_advice import advice, cross_section_rows
            from src.trade_fees import rule_or_default

            signal = state.get("rotation_signal")
            row["suggestions"], row["advice_status"] = advice(
                signal,
                strategy_facts(state, signal_view, key, config=config),
                today,
                account_revision=ledger_rev,
                dismissed=state["dismissed"],
                fee_rule=rule_or_default(config, "etf"),
            )
            row["signal_date"] = (signal or {}).get("date")
            row["cross_section"] = cross_section_rows(signal, today)
        if key == "quality":
            from src.quality_pool.account_advice import advice
            from src.trade_fees import rule_or_default

            row["suggestions"], row["advice_status"] = advice(
                state.get("quality_signal"),
                strategy_facts(state, signal_view, key, config=config),
                today,
                dismissed=state["dismissed"],
                fee_rule=rule_or_default(config, "stock"),
            )
            row["signal_date"] = state.get("quality_signal", {}).get("date")
        result.append(row)
    return result
