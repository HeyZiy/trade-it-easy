"""批量导入成交与资金流水、预览和更正。"""
import math
from pathlib import Path
from uuid import uuid4

from src import portfolio_config
from src.portfolio_ledger import _valuation as account_valuation
from src.portfolio_ledger._custody import UNKNOWN
from src.portfolio_ledger._replay import (cash_allocation, current_owners, money, positive, replay_snapshot,
                                         validate_day, validate_history)
from src.portfolio_ledger._store import first_date, nav_anchor, ledger_revision, locked_bundle, read_ledger_raw, write_ledger_raw
from src.trading_calendar import shanghai_today

EDITABLE = {"buy", "sell", "deposit", "withdraw"}


def import_events(day, positions, cash, allocations):
    """将已交收的持仓和现金展开。所有入金先于买入，现金按策略单独记账。"""
    flows, buys = [], []
    for item in positions:
        owner = current_owners(item).get("strategy", portfolio_config.HOLDING_AREA)
        key = uuid4().hex
        amount = round(item["price"] * item["count"], 2)
        if amount <= 0:
            raise ValueError("持仓金额不足一分")
        flows.append({"id": uuid4().hex, "date": day, "side": "deposit", "strategy": owner,
                      "amount": amount, "linked_buy": key})
        buys.append({"id": key, "date": day, "side": "buy", "strategy": owner, "settled": True,
                     "code": item["code"], "qty": item["count"], "price": item["price"], "fee": 0.0})
    for owner, amount in cash_allocation(allocations, cash).items():
        if amount:
            flows.append({"id": uuid4().hex, "date": day, "side": "deposit",
                          "strategy": owner, "amount": amount})
    return [{**e, "request": dict(e)} for e in flows + buys]


def refresh_base(state, *, config, catalog):
    """仅缓存从流水派生出的收益基点，不将其用作回放输入。"""
    day = nav_anchor(state)
    if not day:
        state["records"] = []
        return
    old = [r for r in state["records"] if r["date"] > day and r["source"] != "净值基点"]
    source = {**state, "records": []}
    mark = replay_snapshot(source, day, config=config, catalog=catalog)
    nav = mark["equity"] / mark["units"] if mark["units"] else 1.0
    mark.update(date=day, nav=nav, source="净值基点", issues=[], revision=ledger_revision(state, asof=day),
                strategy_revision=ledger_revision(state, asof=day, include_transfers=True))
    state["records"] = [mark, *old]


def preview(ledger):
    state = read_ledger_raw(ledger.path)
    events = state["events"]
    links = {e["linked_buy"]: e for e in events if e.get("linked_buy")}
    fields = ("id", "date", "side", "code", "qty", "price", "fee", "strategy", "amount", "trading_account")
    rows = []
    for event in events:
        if event["side"] not in EDITABLE or event.get("linked_buy"):
            continue
        event = current_owners(event)
        row = {k: event[k] for k in fields if k in event}
        if row.get("code"):
            row["name"] = ledger.adapters.catalog.security_name(row["code"])
        if event["id"] in links:
            row["funding_date"] = links[event["id"]]["date"]
            row["funding_amount"] = links[event["id"]]["amount"]
        rows.append(row)
    return {"rows": rows, "revision": ledger_revision(state, ledger.adapters.config_reader.read())}


def _update(row, change, today):
    day = validate_day(change.get("date"), today=today)
    if day < "1990-12-19":
        raise ValueError("日期早于交易日历支持范围")
    if day != row.get("date"):
        if row.pop("settled", None) and row["qty"] % 100:
            row["odd_lot"] = True
    row.update(date=day)
    if row["side"] in ("buy", "sell"):
        qty, fee = change.get("qty"), change.get("fee", 0)
        if not positive(qty) or int(qty) != qty:
            raise ValueError("份额须为正整数")
        if type(fee) not in (float, int) or not math.isfinite(fee) or fee < 0:
            raise ValueError("手续费须为非负金额")
        price = money(change.get("price"))
        if round(qty * price + fee, 2) <= 0:
            raise ValueError("成交金额过小")
        row.update(price=price, qty=int(qty), fee=fee)
        row.pop("commission", None)
        row.pop("stamp_duty", None)
    else:
        amount = money(change.get("amount"))
        if round(amount, 2) != amount:
            raise ValueError("金额最多两位小数")
        row["amount"] = amount
        # 移动过的资金流水不能继续使用原日期的价格。
        for key in ("valuation_prices", "fund_valuation_prices", "strategy_fund_valuation_prices"):
            row.pop(key, None)


def _apply(state, changes, *, today, config, catalog):
    events = state["events"]
    by_id = {e["id"]: e for e in events}
    links = {e["linked_buy"]: e for e in events if e.get("linked_buy")}
    incoming = set()
    for change in changes:
        if not isinstance(change, dict):
            raise ValueError("历史流水格式无效")
        key = change.get("id")
        if key is None:
            side, owner = change.get("side"), change.get("strategy")
            if side not in EDITABLE or owner not in portfolio_config.OWNER_NAMES:
                raise ValueError("请选择流水类型和归属")
            row = {"id": uuid4().hex, "side": side, "strategy": owner, "request": change}
            if side in ("buy", "sell"):
                code = change.get("code", "")
                if not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit():
                    raise ValueError("请输入六位证券代码")
                row["code"] = code
            account = change.get("trading_account", UNKNOWN)
            row["trading_account"] = account
            events.append(row)
        else:
            row = by_id.pop(key, None)
            if not row or row["side"] not in EDITABLE or row.get("linked_buy"):
                raise ValueError("流水不存在、重复或不可单独修改")
        if row["side"] == "deposit" and (key is None or change.get("date") != row["date"]):
            incoming.add(row["id"])
        _update(row, change, today)
        if key in links:
            funding = links[key]
            funding["date"] = validate_day(change.get("funding_date", row["date"]), today=today)
            incoming.add(funding["id"])
            if not "1990-12-19" <= funding["date"] <= row["date"]:
                raise ValueError("关联入金不能晚于买入，请核对日期")
            funding["amount"] = round(row["price"] * row["qty"] + row["fee"], 2)
            if change.get("unlink"):
                del funding["linked_buy"]
    # 保留原有同日顺序。新增入金在当日最先入账，新增交易在当日最后入账。
    incoming.update(e["id"] for e in events if e.get("linked_buy"))
    events.sort(key=lambda e: (e["date"], e["id"] not in incoming))
    if not events or events[0]["side"] != "deposit":
        raise ValueError("请先补录首笔入金，入金日期不能晚于交易")
    state["events"] = events
    validate_history(state, today=today, config=config, catalog=catalog)
    refresh_base(state, config=config, catalog=catalog)


def backup(path):
    path = Path(path)
    folder = path.parent / "account_backups"
    folder.mkdir(exist_ok=True)
    target = folder / f"{path.stem}-{shanghai_today()}-{uuid4().hex}.json"
    with target.open("xb") as stream:
        stream.write(path.read_bytes())
    return target.name


def _check(state, payload, config_snap):
    changes = payload.get("changes")
    if not isinstance(changes, list) or not changes:
        raise ValueError("没有要保存的修改")
    if payload.get("revision") != ledger_revision(state, config_snap):
        raise ValueError("账户已更新，请重新打开历史流水")
    return changes


def review(ledger, payload):
    """只在内存中重放，与保存共用校验。前后使用同一天的本地行情。"""
    state = read_ledger_raw(ledger.path)
    config_snap = ledger.adapters.config_reader.read()
    changes = _check(state, payload, config_snap)
    today = ledger.adapters.clock.today()
    prices = state.get("valuation_closes", {}).get("date")
    dates = [r["date"] for r in state["records"] if r["source"] == "收盘行情"]
    price_day = max((d for d in [prices, *dates] if d and d <= today.isoformat()), default=None)

    def totals():
        view = account_valuation.valuation_view(state, today, price_day, config=config_snap.config, catalog=ledger.adapters.catalog)
        return {"cash": view["cash"], "pnl": view["pnl"], "equity": view["equity"],
                "start": first_date(state)}

    before = totals()
    _apply(state, changes, today=today, config=config_snap.config, catalog=ledger.adapters.catalog)
    funding = {e["linked_buy"]: e["amount"] for e in state["events"] if e.get("linked_buy")}
    return {"before": before, "after": totals(), "price_day": price_day, "funding": funding}


def correct(ledger, payload):
    path = ledger.path
    with locked_bundle(path):
        today = ledger.adapters.clock.today()
        config_snap = ledger.adapters.config_reader.read()
        state = read_ledger_raw(path)
        changes = _check(state, payload, config_snap)
        _apply(state, changes, today=today, config=config_snap.config, catalog=ledger.adapters.catalog)
        state.update(ledger.adapters.signal_lifecycle.invalidate_after_edit(state, today.isoformat()))
        name = backup(path)
        state["history_pending"] = True
        state.setdefault("history_edits", []).append({"backup": name, "changes": changes})
        write_ledger_raw(path, state)
    return {"backup": name}
