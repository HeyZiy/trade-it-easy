"""投资账户的流水校验与重放，根据已确认流水推导账户事实。"""

from bisect import bisect_right
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import math
import re

from data_provider.codes import FUND_FEE_PREFIXES, canonical_stock_code, is_a_stock_code
from data_provider.security_names import security_name
from src import portfolio_config, trading_accounts
from src.portfolio_config import HOLDING_AREA

REDEMPTION_ORDERS = {"fund_redeem_pending", "fund_redeem_void", "fund_redeem_reschedule"}
FUND_TRADES = {"fund_buy", "fund_redeem", "fund_redeem_confirm", "fund_pending", "fund_confirm", "fund_void", *REDEMPTION_ORDERS}


def current_owners(row):
    """将历史归属映射到当前账户视图，保留原始流水与版本指纹。"""
    updates = {key: HOLDING_AREA for key in ("strategy", "from_strategy") if row.get(key) == "unassigned"}
    if "strategy" not in row and row.get("side") in {"buy", "sell", "dividend", "deposit", "withdraw"}:
        updates["strategy"] = HOLDING_AREA
    return {**row, **updates} if updates else row


def spread_cash_difference(cash_by_strategy, amount):
    """对账差额按各策略现金占比分摊，尾差归最后一项；全部为零时归待定组合。"""
    total = math.fsum(cash_by_strategy.values())
    owners = list(cash_by_strategy)
    if total <= 0:
        return {**dict.fromkeys(owners, 0.0), HOLDING_AREA: amount}
    shares = [round(amount * cash_by_strategy[key] / total, 2) for key in owners]
    shares[-1] = round(amount - math.fsum(shares[:-1]), 2)
    return dict(zip(owners, shares))


def display_event(event):
    event = current_owners(event)
    amounts = event.get("cash_allocations", {})
    if "unassigned" in amounts:
        amounts = dict(amounts)
        amounts[HOLDING_AREA] = round(amounts.get(HOLDING_AREA, 0) + amounts.pop("unassigned"), 2)
        event = {**event, "cash_allocations": amounts}
    if event["side"] in {"fund_pending", "fund_buy"} and "subscription_fee" in event:
        amount = Decimal(str(event["amount"]))
        event = {**event, "subscription_fee_amount": float(amount - net_subscription(amount, event["subscription_fee"]))}
    return event


def positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def money(value):
    if not positive(value):
        raise ValueError("金额或价格须为有限正数")
    return float(value)


def validate_day(value, *, allow_future=False):
    if not isinstance(value, str):
        raise ValueError("请选择有效日期")
    day = date.fromisoformat(value)
    if day.isoformat() != value or (not allow_future and day > date.today()):
        raise ValueError("日期须有效且不能晚于今天")
    return value


def cash_allocation(values, total):
    if not isinstance(values, dict) or set(values) - {*portfolio_config.OWNER_NAMES, "unassigned"}:
        raise ValueError("现金分配无效")
    if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 or round(v, 2) != v for v in values.values()):
        raise ValueError("现金分配须为非负金额，最多两位小数")
    allocated = {key: values.get(key, 0) for key in portfolio_config.OWNER_NAMES}
    remaining = round(total - sum(allocated.values()), 2)
    if remaining < 0:
        raise ValueError("分配金额超过账户现金")
    allocated[HOLDING_AREA] = round(allocated[HOLDING_AREA] + remaining, 2)
    return allocated


def fund_code(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{6}", value):
        raise ValueError("请输入六位场外基金代码")
    return value


def fund_strategy(payload, *, default="core"):
    strategy = payload.get("strategy", default)
    if not isinstance(strategy, str) or strategy not in portfolio_config.FUND_OWNERS:
        raise ValueError("请选择场外基金所属的配置策略")
    return strategy


def _round_cents(value):
    return value.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)


def _subscription_fee(fee, amount):
    fee = portfolio_config.validate_subscription_fee(fee)
    if fee["kind"] == "fixed" and fee["value"] >= amount:
        raise ValueError("申购费用与实际扣款不匹配")
    return fee


def net_subscription(amount, fee):
    net, value = Decimal(str(amount)), Decimal(str(fee["value"]))
    if fee["kind"] == "rate":
        net /= 1 + value / 100
    elif fee["kind"] == "fixed":
        net -= value
    return net.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)


def redemption_proceeds(qty, nav, rate):
    gross = Decimal(str(qty)) * Decimal(str(nav))
    net = _round_cents(gross * (1 - Decimal(str(rate)) / 100))
    return float(net), float(_round_cents(gross) - net)


def holding_kind(code):
    if is_a_stock_code(code):
        return "stock"
    if code.startswith(FUND_FEE_PREFIXES):
        return "etf"
    return "other"


def _trade_fee(rules, code, side, qty, price):
    kind = holding_kind(code)
    rule = rules.get(kind)
    if rule is None:
        return {}
    amount = qty * Decimal(str(price))
    commission = max(Decimal(str(rule["min_commission"])), amount * Decimal(str(rule["commission_per_10000"])) / 10000)
    stamp_rate = rules.get("stock_sell_stamp_duty_per_10000", 0) if kind == "stock" and side == "sell" else 0
    stamp_duty = amount * Decimal(str(stamp_rate)) / 10000
    commission = commission.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    stamp_duty = stamp_duty.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    return {"fee": float(commission + stamp_duty), "commission": float(commission), "stamp_duty": float(stamp_duty)}


def _fund_event(payload, view, day):
    side = payload["side"]
    redemption = None
    receipt_only = False
    if side in {"fund_redeem_void", "fund_redeem_confirm", "fund_redeem_reschedule"} or (side == "fund_redeem" and "pending_id" in payload):
        reference = "voided_pending_id" if side == "fund_redeem_void" else "pending_id"
        pending_id = payload.get(reference)
        redemption = view["fund_redeem_pending"].get(pending_id) if isinstance(pending_id, str) else None
        if not redemption and side in {"fund_redeem", "fund_redeem_reschedule"} and isinstance(pending_id, str):
            redemption = view["fund_redeem_receivables"].get(pending_id)
            receipt_only = bool(redemption)
        if not redemption:
            raise ValueError("待到账赎回不存在或已处理")
        order = {key: redemption[key] for key in ("code", "qty", "strategy", "trading_account") if key in redemption}
        if any(payload.get(key, value) != value for key, value in order.items()):
            raise ValueError("确认、到账或撤销须沿用原赎回信息")
        if side == "fund_redeem_void":
            return {**order, reference: pending_id}
        if side == "fund_redeem_reschedule":
            if not redemption.get("auto_confirm"):
                raise ValueError("该赎回没有自动到账安排")
            expected = payload.get("expected_cash_date")
            if expected is not None:
                expected = validate_day(expected, allow_future=True)
                if expected < max(day, redemption["nav_date"]):
                    raise ValueError("新的预计到账日不能早于赎回净值日或记账日")
            return {"code": order["code"], "strategy": order["strategy"], "trading_account": order["trading_account"],
                    reference: pending_id, "expected_cash_date": expected}
        if side == "fund_redeem_confirm":
            if not redemption.get("auto_confirm") or "redemption_rate" not in redemption or redemption["nav_date"] > day:
                raise ValueError("赎回尚不满足自动确认条件")
            nav = money(payload.get("nav"))
            if nav > 1e8 or round(nav, 8) != nav or payload.get("nav_date") != redemption["nav_date"]:
                raise ValueError("须使用赎回适用日公布的单位净值")
            amount, fee = redemption_proceeds(order["qty"], nav, redemption["redemption_rate"])
            if not positive(amount):
                raise ValueError("计算的赎回净回款不足一分")
            return {**order, reference: pending_id, "nav": nav, "nav_date": redemption["nav_date"],
                    "amount": amount, "fee": fee}
        payload = {**payload, **order}
    if side == "fund_redeem_pending":
        qty = payload.get("qty")
        if not positive(qty) or qty > 1e9 or round(qty, 6) != qty:
            raise ValueError("申请份额须为正数，最多六位小数")
        terms = {}
        rate = payload.get("redemption_rate")
        if rate is not None:
            if type(rate) not in (int, float) or not 0 <= rate < 100:
                raise ValueError("赎回费率须在 0%（含）至 100%（不含）之间")
            terms["redemption_rate"] = rate
        auto_confirm = payload.get("auto_confirm")
        if auto_confirm is not None and type(auto_confirm) is not bool:
            raise ValueError("赎回自动确认设置无效")
        if auto_confirm or payload.get("nav_date") is not None:
            nav_date = validate_day(payload.get("nav_date", day), allow_future=True)
            if nav_date < day:
                raise ValueError("赎回净值日不能早于申请日")
            terms["nav_date"] = nav_date
        if auto_confirm:
            terms["auto_confirm"] = True
        if payload.get("expected_cash_date") is not None:
            expected = validate_day(payload["expected_cash_date"], allow_future=True)
            if not auto_confirm or expected < terms["nav_date"]:
                raise ValueError("预计到账日不能早于赎回净值日，并须启用自动确认")
            terms["expected_cash_date"] = expected
        return {"code": fund_code(payload.get("code")), "qty": qty, "strategy": fund_strategy(payload), **terms}
    if side == "fund_void":
        # 撤销只引用在途申购，不带 code/amount：金额与标的取自原申购流水。
        pending_id = payload.get("voided_pending_id")
        pending = view["fund_pending"].get(pending_id)
        if not pending:
            raise ValueError("待确认申购不存在或已确认")
        if fund_strategy(payload, default=pending["strategy"]) != pending["strategy"]:
            raise ValueError("待确认申购属于其他策略")
        return {"code": pending["code"], "amount": pending["amount"],
                "strategy": pending["strategy"], "voided_pending_id": pending_id}
    pending_id = payload.get("pending_id") if side == "fund_confirm" else None
    subscription = view["fund_pending"].get(pending_id) if side == "fund_confirm" else None
    strategy = fund_strategy(payload, default=subscription["strategy"] if subscription else "core")
    code = fund_code(payload.get("code"))
    amount = payload.get("amount")
    if not positive(amount) or round(amount, 2) != amount:
        raise ValueError("实际金额须为正数，最多两位小数")
    if side in {"fund_buy", "fund_pending"} and amount > view["cash_by_strategy"][strategy]:
        raise ValueError(f"{portfolio_config.OWNER_NAMES[strategy]}现金不足，请先分配现金")
    result = {"code": code, "amount": amount, "strategy": strategy}
    if receipt_only and redemption:
        result.update(pending_id=redemption["id"], receipt_only=True, trading_account=redemption["trading_account"])
        if payload.get("scheduled"):
            expected = redemption.get("expected_cash_date")
            if not expected or expected > day or amount != redemption["amount"]:
                raise ValueError("赎回尚不满足按预计到账日结转条件")
            result["scheduled"] = True
        return result
    if side == "fund_pending":
        nav_date = validate_day(payload.get("nav_date", ""))
        if nav_date > day:
            raise ValueError("买入日不能晚于记账日")
        fee = _subscription_fee(payload.get("subscription_fee"), amount)
        if net_subscription(amount, fee) <= 0:
            raise ValueError("扣除申购费后的金额不足一分")
        return {**result, "nav_date": nav_date, "subscription_fee": fee}
    qty = payload.get("qty")
    if not positive(qty) or qty > 1e9 or round(qty, 6) != qty:
        raise ValueError("确认份额须为正数，最多六位小数")
    if side == "fund_redeem" and qty > view["strategy_fund_positions"].get(strategy, {}).get(code, {}).get("qty", 0):
        raise ValueError("赎回份额超过已确认持仓")
    result["qty"] = qty
    if side in {"fund_buy", "fund_confirm"} and "subscription_fee" in payload:
        result["subscription_fee"] = _subscription_fee(payload["subscription_fee"], amount)
    if side == "fund_confirm" or (side == "fund_buy" and (payload.get("nav") is not None or payload.get("nav_date"))):
        nav, nav_date = money(payload.get("nav")), validate_day(payload.get("nav_date", ""))
        if nav_date > day or nav > 1e8 or round(nav, 8) != nav:
            raise ValueError("单位净值最多八位小数，净值日期不得晚于记账日")
        result.update(nav=nav, nav_date=nav_date)
    if side == "fund_confirm":
        if not subscription or any(result.get(key) != subscription[key]
                              for key in ("strategy", "code", "amount", "nav_date", "subscription_fee")):
            raise ValueError("确认流水须对应同一笔待确认申购")
        result["pending_id"] = pending_id
    if redemption:
        result.update(pending_id=redemption["id"], trading_account=redemption.get("trading_account", trading_accounts.UNKNOWN))
    return result


def _assignment(payload, view, *, allow_book_value=False):
    source, target = payload.get("from_strategy"), payload.get("strategy")
    if source not in portfolio_config.OWNER_NAMES or target not in portfolio_config.OWNER_NAMES or source == target:
        raise ValueError("请选择不同的分配来源和目标")
    qty, kind = payload.get("qty"), payload.get("kind")
    if kind == "pending":
        order = view["fund_pending"].get(payload.get("order_id"))
        if not order or order["strategy"] != source or target not in portfolio_config.FUND_OWNERS:
            raise ValueError("在途申购归属与划转来源不符")
        return {"kind": kind, "order_id": order["id"], "strategy": target, "from_strategy": source,
                "code": order["code"], "amount": order["amount"],
                "trading_account": order.get("trading_account", trading_accounts.UNKNOWN)}
    if kind == "fund":
        if source not in portfolio_config.FUND_OWNERS or target not in portfolio_config.FUND_OWNERS:
            raise ValueError("场外基金只能在长期配置与待定持仓之间划转")
        code = fund_code(payload.get("code"))
        held = view["strategy_fund_positions"].get(source, {}).get(code)
        if not positive(qty) or round(qty, 6) != qty:
            raise ValueError("划转份额须为正数，最多六位小数")
        if not held or qty > held["qty"]:
            raise ValueError("划转份额超过转出组合已确认的持仓")
        price = held["nav"]
        basis = {}
        if price is None and allow_book_value:
            price = held["book_price"]
            basis = {"transfer_basis": "book"}
        if not positive(price):
            raise ValueError("场外基金缺少单位净值，请先更新估值")
        return {"code": code, "kind": "fund", "qty": qty, "from_strategy": source,
                "strategy": target, "transfer_price": price, **basis}
    if kind is not None:
        raise ValueError("持仓类型无效")
    code = canonical_stock_code(payload.get("code", ""))
    held = next((r for r in view["strategy_positions"] if r["code"] == code and r["strategy"] == source), None)
    if not positive(qty) or int(qty) != qty or not held or qty > held["count"]:
        raise ValueError("分配份额无效或超过来源持仓")
    return {"code": code, "name": held["name"], "qty": int(qty), "from_strategy": source,
            "strategy": target, "transfer_price": view["prices"][code]}


def _check_redemption_capacity(event, view):
    """赎回、到账或划转不得占用其他在审赎回已预登记的份额。"""
    owner = event.get("from_strategy", event.get("strategy"))
    account = event.get("trading_account", trading_accounts.UNKNOWN)
    held = next((row["qty"] for row in view["custody_positions"] if
                 (row["kind"], row["strategy"], row["code"], row["account"]) ==
                 ("fund", owner, event["code"], account)), 0)
    reserved = sum(Decimal(str(row["qty"])) for order_id, row in view["fund_redeem_pending"].items()
                   if order_id != event.get("pending_id") and (row["strategy"], row["code"], row["trading_account"]) ==
                   (owner, event["code"], account))
    if reserved and Decimal(str(event["qty"])) + reserved > Decimal(str(held)):
        raise ValueError("已预登记的赎回占用份额，本次操作超过可用份额")


def make_event(payload, request_id, day, view, *, config=None, historical=False, allow_book_value=False):
    """用流水发生前的账户事实校验并生成流水。"""
    side = payload.get("side")
    if side not in {"buy", "sell", "dividend", "deposit", "withdraw", "assign", "cash_assign", "cash_adjust",
                    "cash_transfer", "custody_transfer", *FUND_TRADES}:
        raise ValueError("不支持的记账类型")
    event = {"id": request_id, "date": day, "side": side, "request": payload}
    payload = current_owners(payload)
    if side in FUND_TRADES:
        fund_payload = payload
        fund_subscription_fee = (config or {}).get("fund_subscription_fee")
        if side in {"fund_pending", "fund_buy"} and fund_subscription_fee is not None:
            fund_payload = {**payload, "subscription_fee": fund_subscription_fee}
        event.update(_fund_event(fund_payload, view, day))
    elif side == "custody_transfer":
        kind = payload.get("kind")
        if kind == "cash":
            amount = payload.get("amount")
            if not positive(amount) or round(amount, 2) != amount:
                raise ValueError("划转金额须为正数且最多两位小数")
            event.update(kind=kind, amount=amount)
        elif kind in ("listed", "fund"):
            qty = payload.get("qty")
            if not positive(qty) or round(qty, 6 if kind == "fund" else 0) != qty:
                raise ValueError("划转份额无效")
            event.update(kind=kind, code=fund_code(payload.get("code")), qty=qty, strategy=payload.get("strategy"))
        else:
            raise ValueError("交易账户划转类型无效")
    elif side == "cash_assign":
        event["cash_allocations"] = cash_allocation(payload.get("cash_allocations"), view["cash"])
    elif side == "cash_adjust":
        # 对账差额：实际余额减账面余额，可正可负；只动现金，不视作出入金。
        amount = payload.get("amount")
        if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not math.isfinite(amount) \
                or amount == 0 or round(amount, 2) != amount:
            raise ValueError("对账差额须为非零金额，最多两位小数")
        spread = spread_cash_difference(view["cash_by_strategy"], amount)
        if any(round(view["cash_by_strategy"][key] + share, 2) < 0 for key, share in spread.items()):
            raise ValueError("对账差额超过账面现金")
        if round(view["custody_cash"].get(payload.get("trading_account"), 0) + amount, 2) < 0:
            raise ValueError("对账差额超过所选交易账户现金")
        event.update(amount=amount, cash_allocations=spread)
    elif side == "cash_transfer":
        source, target = payload.get("from_strategy"), payload.get("strategy")
        if source not in view["cash_by_strategy"] or target not in view["cash_by_strategy"] or source == target:
            raise ValueError("请选择不同的现金划转来源和目标")
        amount = round(money(payload.get("amount")), 2)
        if amount <= 0 or amount > view["cash_by_strategy"][source]:
            raise ValueError("划转金额无效或超过来源策略现金")
        event.update(from_strategy=source, strategy=target, amount=amount)
    elif side == "assign":
        event.update(_assignment(payload, view, allow_book_value=allow_book_value))
    elif side in {"buy", "sell"}:
        qty, price = payload.get("qty"), money(payload.get("price"))
        if not positive(qty) or int(qty) != qty or (side == "buy" and qty % 100 and not (historical and payload.get("opening_lot"))):
            raise ValueError("份额须为正整数，买入须为100份的整数倍")
        qty = int(qty)
        code = canonical_stock_code(payload.get("code", ""))
        if len(code) != 6 or not code.isdigit():
            raise ValueError("请输入六位证券代码")
        if "fee" not in payload and config is not None:
            event.update(_trade_fee(config.get("trade_fees", {}), code, side, qty, price))
        fee = payload.get("fee", event.get("fee", 0))
        if type(fee) not in (int, float) or not math.isfinite(fee) or fee < 0:
            raise ValueError("手续费须为有限非负数")
        if side == "sell":
            held = next((r for r in view["strategy_positions"] if r["code"] == code and r["strategy"] == payload["strategy"]), None)
            if not held or qty > held["count"]:
                raise ValueError("卖出份额超过实际持仓")
        strategy = payload["strategy"]
        if strategy not in portfolio_config.OWNER_NAMES:
            raise ValueError("策略标记无效")
        if side == "buy" and round(qty * price + fee, 2) > view["cash_by_strategy"][strategy]:
            raise ValueError("该策略现金不足，请先分配现金")
        if side == "sell" and round(view["cash_by_strategy"][strategy] + qty * price - fee, 2) < 0:
            raise ValueError("该策略现金不足以扣除费用")
        event.update(code=code, qty=qty, price=price, fee=float(fee), strategy=strategy)
    else:
        strategy = payload["strategy"]
        if strategy not in portfolio_config.OWNER_NAMES:
            raise ValueError("策略标记无效")
        amount = round(money(payload.get("amount")), 2)
        if amount <= 0 or (side == "withdraw" and amount > view["cash_by_strategy"][strategy]):
            raise ValueError("金额无效或超过实际现金")
        if side == "withdraw" and amount >= view["equity"]:
            raise ValueError("暂不支持全额清户，请保留正的账户资产")
        event["amount"] = amount
        event["strategy"] = strategy
        if side in {"deposit", "withdraw"}:
            event["valuation_prices"] = dict(view["prices"])
            funds = view["fund_positions"]
            if funds:
                event["fund_valuation_prices"] = {code: row["book_price"] for code, row in funds.items()}
            if any(key != "core" for key in view["strategy_fund_positions"]):
                event["strategy_fund_valuation_prices"] = {
                    key: {code: row["book_price"] for code, row in positions.items()}
                    for key, positions in view["strategy_fund_positions"].items()}
    if side in {"fund_redeem_pending", "fund_redeem_confirm"}:
        custody_event = {**event, "side": "fund_redeem"}
        if side == "fund_redeem_confirm":
            payload = {**payload, "trading_account": event["trading_account"]}
        trading_accounts.prepare(custody_event, payload, view, view.get("trading_accounts"), historical=historical)
        event["trading_account"] = custody_event.get("trading_account", trading_accounts.UNKNOWN)
    elif event.get("kind") != "pending" and side not in REDEMPTION_ORDERS and not event.get("receipt_only"):
        if side == "fund_redeem" and "pending_id" in event:
            payload = {**payload, "trading_account": event["trading_account"]}
        trading_accounts.prepare(event, payload, view, view.get("trading_accounts"), historical=historical)
    if (side in {"fund_redeem_pending", "fund_redeem_confirm", "fund_redeem"} and not event.get("receipt_only")) or (
            side in {"assign", "custody_transfer"} and event.get("kind") == "fund"):
        _check_redemption_capacity(event, view)
    return event


class _Replay:
    """按流水日期推进余额、持仓及记账估值。"""

    def __init__(self, state):
        initial = state["initial"]
        positions = [{**row, "strategy": current_owners(row).get("strategy", HOLDING_AREA)}
                     for row in initial["positions"]]
        self.custody = trading_accounts.Balances({**initial, "positions": positions})
        self.trading_accounts = state.get("_config", {}).get("trading_accounts")
        self.initial_equity = self.units = initial["equity"]
        self.cash = initial["cash"]
        self.cash_by_strategy = cash_allocation(initial.get("cash_allocations", {}), self.cash)
        # 策略份额：期初资产即期初份额（nav=1）；资金流按事件时点净值折算，
        # 使策略收益率剔除入出金与策略间划转的本金影响。
        self.units_by_strategy = dict(self.cash_by_strategy)
        self.held = {}
        self.marks = {}
        self.fund_pending = {}
        self.fund_redeem_pending = {}
        self.fund_redeem_receivables = {}
        self.fund_shares = {}
        self.fund_cost = {}
        self.fund_trade_marks = {}
        self.observed_navs = state.get("_observed_navs", {})
        self.fund_history = {code: sorted(history.items()) for code, history in state.get("fund_navs", {}).items()}
        self.net_capital = dict.fromkeys(portfolio_config.OWNER_NAMES, 0.0)
        for row in positions:
            code = row["code"]
            strategy = row["strategy"]
            held = self.held.setdefault((strategy, code), {**row, "name": security_name(code),
                                                           "count": 0, "avail_count": 0})
            held["count"] += row["count"]
            held["avail_count"] += row["count"]
            self.marks[code] = row["price"]
            self.net_capital[strategy] += row["count"] * row["price"]
            self.units_by_strategy[strategy] += row["count"] * row["price"]
        self.net_flows = 0.0
        self.day = None
        self.day_closes = {}
        self.records = iter(sorted(state["records"], key=lambda row: row["date"]))
        self.record = next(self.records, None)

    def _advance(self, day):
        if day == self.day:
            return
        if self.day is not None:
            self.marks.update(self.day_closes)
            for row in self.held.values():
                row["avail_count"] = row["count"]
        self.day = day
        self.day_closes = {}
        while self.record and self.record["date"] <= day:
            # 当日收盘价可以用于查看和校验，流水推进时沿用交易前已有的价格。
            marks = self.day_closes if self.record["date"] == day else self.marks
            if "closing_prices" in self.record:
                marks.update(self.record["closing_prices"])
            else:
                marks.update({row["code"]: row["close"] for row in self.record["positions"]
                              if positive(row.get("close"))})
            self.record = next(self.records, None)

    def _fund_mark(self, code):
        observed = self.observed_navs.get(self.day, {}).get(code)
        if observed and positive(observed.get("nav")) and observed.get("date") and observed["date"] <= self.day:
            return max((observed["date"], observed["nav"]), self.fund_trade_marks.get(code, ("", None)))
        marks = self.fund_history.get(code, ())
        index = bisect_right(marks, (self.day, math.inf)) - 1
        published = marks[index] if index >= 0 else ("", None)
        confirmed = self.fund_trade_marks.get(code, ("", None))
        return max((confirmed, published), key=lambda mark: mark[0])

    def _fund_positions(self, prices=None, strategy_prices=None):
        rows = {}
        totals = {}
        for (strategy, code), qty in self.fund_shares.items():
            if qty <= 0:
                continue
            nav_date, nav = self._fund_mark(code)
            # 缺净值时，内部资金流暂用成本单价，展示与收盘成绩标为待估值。
            basis = nav if nav is not None else float(self.fund_cost[strategy, code] / qty)
            marks = (strategy_prices or {}).get(strategy, prices or {})
            # 先按基金合计再取整到分，让同一基金的估值与份额分布无关。
            previous = totals.get(code, Decimal(0))
            total = previous + qty * Decimal(str(marks.get(code, basis)))
            totals[code] = total
            value = float(_round_cents(total) - _round_cents(previous))
            rows.setdefault(strategy, {})[code] = {
                "code": code, "qty": float(qty), "nav": nav, "date": nav_date or None,
                "market_value": value, "book_price": basis}
        return rows

    @staticmethod
    def _fund_order_values(orders):
        values = dict.fromkeys(portfolio_config.FUND_OWNERS, 0.0)
        for row in orders.values():
            values[row["strategy"]] += row["amount"]
        return {key: round(value, 2) for key, value in values.items()}

    def _strategy_assets(self, marks, fund_prices=None, strategy_fund_prices=None):
        assets = dict(self.cash_by_strategy)
        for (strategy, code), row in self.held.items():
            if row["count"] > 0:
                assets[strategy] += row["count"] * marks[code]
        funds = self._fund_positions(fund_prices, strategy_fund_prices)
        receivables = self._fund_order_values(self.fund_redeem_receivables)
        for strategy, pending in self._fund_order_values(self.fund_pending).items():
            assets[strategy] += pending + receivables[strategy] + sum(row["market_value"] for row in funds.get(strategy, {}).values())
        return assets

    def _flow_units(self, key, delta, assets):
        """资金流按事件时点净值折算份额；空策略首次入金从 nav=1 起算。"""
        units, asset = self.units_by_strategy[key], assets[key]
        if units > 0 and asset > 0:
            self.units_by_strategy[key] = max(0.0, units + delta * units / asset)
        elif delta > 0:
            self.units_by_strategy[key] = asset + delta

    def _apply_fund_trade(self, event):
        side = event["side"]
        strategy = event.get("strategy", "core")
        if side == "fund_pending":
            self.fund_pending[event["id"]] = {**{k: v for k, v in event.items() if k != "request"},
                                               "strategy": strategy}
            change = -event["amount"]
        elif side == "fund_void":
            # 撤销补偿流水：撤销在途申购，现金原路退回（扣款失败/误记）。
            del self.fund_pending[event["voided_pending_id"]]
            change = event["amount"]
        elif event.get("receipt_only"):
            del self.fund_redeem_receivables[event["pending_id"]]
            change = event["amount"]
        else:
            if side == "fund_redeem" and "pending_id" in event:
                del self.fund_redeem_pending[event["pending_id"]]
            change = self._apply_fund_shares(event, strategy)
        self.cash += change
        self.cash_by_strategy[strategy] += change
        self.net_capital[strategy] -= change

    def _apply_fund_shares(self, event, strategy):
        side = event["side"]
        code = event["code"]
        key = (strategy, code)
        qty, amount = Decimal(str(event["qty"])), Decimal(str(event["amount"]))
        held = self.fund_shares.get(key, Decimal(0))
        cost = self.fund_cost.get(key, Decimal(0))
        if "nav" in event and event["nav_date"] >= self.fund_trade_marks.get(code, ("", None))[0]:
            self.fund_trade_marks[code] = (event["nav_date"], event["nav"])
        if side in {"fund_buy", "fund_confirm"}:
            self.fund_shares[key] = held + qty
            self.fund_cost[key] = cost + amount
            if side == "fund_confirm":
                del self.fund_pending[event["pending_id"]]
                return 0.0
            return -float(amount)
        if qty > held:
            raise ValueError("赎回份额超过已确认持仓")
        self.fund_shares[key] = held - qty
        self.fund_cost[key] = cost * (held - qty) / held
        return float(amount)

    def _apply_fund_assignment(self, event):
        source, target, code = event["from_strategy"], event["strategy"], event["code"]
        source_key, target_key = (source, code), (target, code)
        qty = Decimal(str(event["qty"]))
        held, cost = self.fund_shares[source_key], self.fund_cost[source_key]
        transferred_cost = cost if qty == held else cost * qty / held
        mark = {code: event["transfer_price"]}
        assets = self._strategy_assets(self.marks, mark)
        self.fund_shares[source_key] = held - qty
        self.fund_shares[target_key] = self.fund_shares.get(target_key, Decimal(0)) + qty
        self.fund_cost[source_key] = cost - transferred_cost
        self.fund_cost[target_key] = self.fund_cost.get(target_key, Decimal(0)) + transferred_cost
        # 用持仓市值的变动额交接，避免分币舍入产生策略盈亏。
        transfer_value = round(assets[source] - self._strategy_assets(self.marks, mark)[source], 2)
        self._flow_units(source, -transfer_value, assets)
        self._flow_units(target, transfer_value, assets)
        self.net_capital[source] -= transfer_value
        self.net_capital[target] += transfer_value

    def apply(self, event):
        event = current_owners(event)
        self._advance(event["date"])
        side = event["side"]
        strategy = event.get("strategy", HOLDING_AREA)
        if side == "fund_redeem_pending":
            self.fund_redeem_pending[event["id"]] = {k: v for k, v in event.items() if k != "request"}
            return
        if side == "fund_redeem_void":
            del self.fund_redeem_pending[event["voided_pending_id"]]
            return
        if side == "fund_redeem_reschedule":
            pending_id = event["pending_id"]
            orders = self.fund_redeem_pending if pending_id in self.fund_redeem_pending else self.fund_redeem_receivables
            orders[pending_id]["expected_cash_date"] = event["expected_cash_date"]
            return
        if side == "fund_redeem_confirm":
            order = self.fund_redeem_pending.pop(event["pending_id"])
            self._apply_fund_shares(event, strategy)
            self.fund_redeem_receivables[order["id"]] = {**order, "confirmed_date": event["date"],
                "amount": event["amount"], "fee": event["fee"], "nav": event["nav"]}
            self.custody.apply(event, 0)
            return
        if side in {"cash_transfer", "assign"} and strategy == event["from_strategy"]:
            return
        cash_before = self.cash
        if side == "custody_transfer":
            self.custody.apply(event, 0)
            return
        if side in {"deposit", "withdraw"}:
            self.marks.update(event.get("valuation_prices", {}))
            assets = self._strategy_assets(self.marks, event.get("fund_valuation_prices"),
                                           event.get("strategy_fund_valuation_prices"))
            equity = math.fsum(assets.values())
            delta = event["amount"] * (1 if side == "deposit" else -1)
            self._flow_units(strategy, delta, assets)
            self.units += delta / (equity / self.units) if self.units else delta
            self.cash += delta
            self.cash_by_strategy[strategy] += delta
            self.net_flows += delta
        elif side in FUND_TRADES:
            self._apply_fund_trade(event)
        elif side == "dividend":
            self.cash += event["amount"]
            self.cash_by_strategy[strategy] += event["amount"]
            self.net_capital[strategy] -= event["amount"]
        elif side == "cash_assign":
            assets = self._strategy_assets(self.marks)
            allocations = cash_allocation(event["cash_allocations"], self.cash)
            for key, amount in allocations.items():
                delta = round(amount - self.cash_by_strategy[key], 2)
                if delta:
                    self._flow_units(key, delta, assets)
            self.cash_by_strategy = allocations
        elif side == "cash_adjust":
            # 对账差额按比例归持有现金的策略，策略份额不变，差额计入收益。
            for key, share in event["cash_allocations"].items():
                self.cash_by_strategy[key] = round(self.cash_by_strategy[key] + share, 2)
                self.net_capital[key] -= share
            self.cash += event["amount"]
        elif side == "cash_transfer":
            assets = self._strategy_assets(self.marks)
            self._flow_units(event["from_strategy"], -event["amount"], assets)
            self._flow_units(event["strategy"], event["amount"], assets)
            self.cash_by_strategy[event["from_strategy"]] -= event["amount"]
            self.cash_by_strategy[event["strategy"]] += event["amount"]
        elif side == "assign" and event.get("kind") == "pending":
            order = self.fund_pending[event["order_id"]]
            source = event["from_strategy"]
            if order["strategy"] != source or order["amount"] != event["amount"]:
                raise ValueError("在途申购迁移金额或来源已变化")
            assets = self._strategy_assets(self.marks)
            self._flow_units(source, -order["amount"], assets)
            self._flow_units(strategy, order["amount"], assets)
            self.net_capital[source] -= order["amount"]
            self.net_capital[strategy] += order["amount"]
            order["strategy"] = strategy
            return
        elif side == "assign" and event.get("kind") == "fund":
            self._apply_fund_assignment(event)
        elif side == "assign":
            code, qty = event["code"], event["qty"]
            strategy = event["strategy"]
            transfer_value = qty * event.get("transfer_price", self.marks[code])
            assets = self._strategy_assets(self.marks)
            self._flow_units(event["from_strategy"], -transfer_value, assets)
            self._flow_units(strategy, transfer_value, assets)
            source = self.held[event["from_strategy"], code]
            target = self.held.setdefault((strategy, code), {
                "code": code, "name": source["name"], "count": 0, "avail_count": 0, "strategy": strategy,
            })
            available = min(qty, source["avail_count"])
            source["count"] -= qty
            source["avail_count"] -= available
            target["count"] += qty
            target["avail_count"] += available
            self.net_capital[event["from_strategy"]] -= transfer_value
            self.net_capital[strategy] += transfer_value
        else:
            code, qty, price = event["code"], event["qty"], event["price"]
            name = security_name(code)
            row = self.held.setdefault((strategy, code), {
                "code": code, "name": name, "strategy": strategy, "count": 0, "avail_count": 0,
            })
            row["name"] = name
            self.marks[code] = price
            if side == "buy":
                row["count"] += qty
                amount = round(qty * price + event["fee"], 2)
                self.cash -= amount
                self.cash_by_strategy[strategy] -= amount
                self.net_capital[strategy] += amount
            else:
                row["count"] -= qty
                row["avail_count"] = max(0, row["avail_count"] - qty)
                amount = round(qty * price - event["fee"], 2)
                self.cash += amount
                self.cash_by_strategy[strategy] += amount
                self.net_capital[strategy] -= amount
        self.custody.apply(event, self.cash - cash_before)

    def view(self, day, prices=None):
        self._advance(day)
        marks = {**self.marks, **self.day_closes, **(prices or {})}
        strategy_rows = [
            {"code": code, "name": row["name"], "count": row["count"],
             "strategy": strategy, "avail_count": row["avail_count"], "cost_price": None,
             "close": marks[code], "current_price": marks[code],
             "market_value": round(row["count"] * marks[code], 2)}
            for (strategy, code), row in self.held.items() if row["count"] > 0
        ]
        combined = {}
        for row in strategy_rows:
            total = combined.setdefault(row["code"], {**row, "count": 0, "avail_count": 0, "market_value": 0})
            total.pop("strategy", None)
            total["count"] += row["count"]
            total["avail_count"] += row["avail_count"]
            total["market_value"] = round(total["count"] * total["close"], 2)
        rows = list(combined.values())
        strategy_funds = self._fund_positions()
        pending_values = self._fund_order_values(self.fund_pending)
        strategy_receivables = self._fund_order_values(self.fund_redeem_receivables)
        receivables = round(sum(strategy_receivables.values()), 2)
        strategy_fund_values = {key: round(pending + sum(
            row["market_value"] for row in strategy_funds.get(key, {}).values()), 2)
            for key, pending in pending_values.items()}
        funds = {}
        for positions in strategy_funds.values():
            for code, row in positions.items():
                if code not in funds:
                    funds[code] = dict(row)
                    continue
                total = funds[code]
                qty = round(total["qty"] + row["qty"], 6)
                book_price = row["nav"] if row["nav"] is not None else (
                    (total["qty"] * total["book_price"] + row["qty"] * row["book_price"]) / qty)
                total.update(qty=qty, market_value=round(total["market_value"] + row["market_value"], 2),
                             book_price=book_price)
        pending_value = round(sum(pending_values.values()), 2)
        fund_value = round(sum(strategy_fund_values.values()), 2)
        invested = round(sum(row["market_value"] for row in rows) + fund_value, 2)
        equity = round(self.cash + invested + receivables, 2)
        strategy_pnl = {
            key: round(sum(row["count"] * marks[row["code"]] for row in self.held.values()
                           if row["strategy"] == key) + strategy_fund_values.get(key, 0) + strategy_receivables.get(key, 0) - capital, 2) or 0.0
            for key, capital in self.net_capital.items()
        }
        strategy_assets = dict(self.cash_by_strategy)
        for row in strategy_rows:
            strategy_assets[row["strategy"]] += row["market_value"]
        for key, value in strategy_fund_values.items():
            strategy_assets[key] += value + strategy_receivables[key]
        return {
            **self.custody.view(), "trading_accounts": self.trading_accounts,
            "positions": rows, "strategy_positions": strategy_rows, "fund_positions": funds,
            "strategy_fund_positions": strategy_funds,
            "fund_pending": dict(self.fund_pending), "pending_fund_value": pending_value,
            "fund_redeem_pending": dict(self.fund_redeem_pending),
            "fund_redeem_receivables": dict(self.fund_redeem_receivables),
            "strategy_pending_fund_value": pending_values,
            "cash": round(self.cash, 2),
            "invested": invested, "equity": equity, "units": self.units, "receivables": receivables,
            "strategy_receivables": strategy_receivables,
            "prices": marks, "strategy_pnl": strategy_pnl,
            "strategy_navs": {key: strategy_assets[key] / self.units_by_strategy[key]
                              if self.units_by_strategy[key] > 0 and strategy_assets[key] > 0 else None
                              for key in portfolio_config.OWNER_NAMES},
            "cash_by_strategy": {key: round(value, 2) or 0.0 for key, value in self.cash_by_strategy.items()},
            "pnl": round(equity - self.initial_equity - self.net_flows, 2) or 0.0,
        }


def daily_views(state, days):
    """按日期顺推一次。调用方须在推进下一日前消费当日视图并提交收盘价。"""
    replay = _Replay(state)
    events = iter(state["events"])
    event = next(events, None)
    for day in days:
        while event and event["date"] <= day:
            replay.apply(event)
            event = next(events, None)
        replay._advance(day)
        yield day, replay


def snapshot(state, asof, prices=None):
    """重放流水，按指定日期返回账户事实。"""
    replay = _Replay(state)
    for event in state["events"]:
        if event["date"] <= asof:
            replay.apply(event)
    return replay.view(asof, prices)


def replay_edit(state, index, payload, min_day, max_day):
    """应用更正并验证其余流水，返回可保存的完整流水序列。"""
    old = state["events"][index]
    if old["side"] in FUND_TRADES and payload.get("side") in FUND_TRADES:
        payload = {"strategy": old.get("strategy", "core"), **payload}
    if old["side"] in {"fund_pending", "fund_confirm"} or payload.get("side") in {"fund_pending", "fund_confirm"}:
        if old["side"] != payload.get("side"):
            raise ValueError("不能更改场外申购流水的类型")
    if old["side"] == "fund_confirm":
        if any(payload.get(key) != old[key] for key in ("date", "code", "amount", "nav", "nav_date", "subscription_fee")):
            raise ValueError("已确认申购仅可更正份额")
        payload = {**payload, "pending_id": old["pending_id"]}
    if old.get("receipt_only"):
        if payload.get("pending_id", old["pending_id"]) != old["pending_id"]:
            raise ValueError("更正到账须沿用原赎回登记")
        payload = {**payload, "pending_id": old["pending_id"]}
    if old.get("request", {}).get("dca_manual"):
        payload = {**payload, "dca_manual": old["request"]["dca_manual"]}
    day = validate_day(payload.get("date", ""))
    if not min_day <= day <= max_day:
        raise ValueError("更正日期须在相邻流水日期之间")
    return _replay_correction(state, edit_index=index, replacement=payload)


def validate_history(state):
    """历史补录、移动或迁移后，逐笔校验余额、持仓和后续流水的依赖。"""
    _replay_correction(state, validate_all=True)


def replay_without_subscription(state, removed_ids):
    """验证去掉误录申购后，其他流水仍能按原内容记账。"""
    return _replay_correction(state, removed_ids=removed_ids)


def _replay_correction(state, *, edit_index=None, replacement=None, removed_ids=frozenset(), validate_all=False):
    replay = _Replay(state)
    events = []
    changed = validate_all
    for i, stored in enumerate(state["events"]):
        if stored["id"] in removed_ids:
            changed = True
            continue
        editing = i == edit_index
        if edit_index is None and not changed:
            replay.apply(stored)
            events.append(stored)
            continue
        candidate = replacement if editing else stored
        if (not editing and stored["side"] in {"assign", "cash_transfer"}
                and {stored["strategy"], stored["from_strategy"]} == {HOLDING_AREA, "unassigned"}):
            replay.apply(stored)
            events.append(stored)
            continue
        try:
            event_day = validate_day(candidate["date"])
            if editing and "trading_account" not in candidate and "trading_account" in stored:
                candidate = {**candidate, "trading_account": stored["trading_account"]}
            checked = make_event(candidate, stored["id"], event_day, replay.view(event_day),
                                 allow_book_value=stored.get("transfer_basis") == "book",
                                 historical=not editing or stored.get("trading_account", trading_accounts.UNKNOWN) == trading_accounts.UNKNOWN)
            if editing and "commission" in stored and all(
                checked.get(key) == stored[key] for key in ("side", "code", "qty", "price", "fee")
            ):
                checked.update(commission=stored["commission"], stamp_duty=stored["stamp_duty"])
            # 已确认流水沿用记录的划转估值和资金流价格。
            event = checked if editing else stored
            replay.apply(event)
        except (ValueError, KeyError, ZeroDivisionError) as error:
            action = "更正" if edit_index is not None or validate_all else "删除申购"
            raise ValueError(f"{action}会使第{i + 1}笔流水（{candidate['date']}）无效：{error}") from error
        events.append(event)
    return events
