"""收盘后的长期配置再平衡建议。"""

from collections import defaultdict
import hashlib
import json
from pathlib import Path

from data_provider import fund_names
from src import json_store, portfolio_config
from src.account_advice import MIN_TRADE_AMOUNT, allocation_view
from src.portfolio_ledger import PortfolioValuation
from src.portfolio_ledger._custody import UNKNOWN, reserved_redemption_shares
from src.task_io import notify, save_report


def _booking_command(key, side, code, qty):
    shortcut = portfolio_config.OWNER_SHORTCUTS.get(key)
    if not shortcut or not isinstance(qty, (int, float)) or qty <= 0 or not float(qty).is_integer():
        return ""
    command = "sell" if side == "sell" else "buy"
    return f"\n记账指令：{command} {shortcut} {code} {int(qty)} 〔成交价〕"


def _fund_command(key, side, code, value):
    shortcut = portfolio_config.OWNER_SHORTCUTS.get(key)
    if not shortcut or not isinstance(value, (int, float)) or value <= 0:
        return ""
    command = "sell" if side == "sell" else "buy"
    text = f"{value:.2f}" if side == "buy" else f"{round(value, 6):g}"
    return f"\n记账指令：{command} {shortcut} {code} {text}"


def _fund_sell_command(key, product, amount, view):
    nav, qty = product.get("nav"), product.get("qty")
    if not nav or nav <= 0 or not qty:
        return ""
    reserved = float(reserved_redemption_shares(view, key, product["code"], None))
    available = max(0, round(qty - reserved, 6))
    shares = min(available, round(abs(amount) / nav, 2))
    return _fund_command(key, "sell", product["code"], shares)


def _member_ref(product):
    return f"{product['kind']}:{product['code']}"


def _group_sell_plan(key, group, amount, view):
    """Split a group sell amount across members in configured order, then report shortfall."""
    products = {_member_ref(product): product for product in group["products"]}
    order = group.get("sell_order") or list(products)
    remaining = round(float(amount), 2)
    plan = []
    for ref in order:
        if remaining < 0.01:
            break
        product = products.get(ref)
        if not product:
            continue
        if product["kind"] == "fund":
            nav, qty = product.get("nav"), product.get("qty")
            if not nav or nav <= 0 or not qty:
                continue
            reserved = float(reserved_redemption_shares(view, key, product["code"], None))
            available = max(0, round(qty - reserved, 6))
            shares = min(available, round(remaining / nav, 2))
            if shares <= 0:
                continue
            value = round(shares * nav, 2)
        else:
            count = product.get("count") or 0
            price = product.get("current_price") or (view.get("prices") or {}).get(product["code"])
            if not count or not price or price <= 0:
                continue
            shares = int(min(count, remaining / price) // 100) * 100
            if shares <= 0:
                continue
            value = round(shares * price, 2)
        plan.append({"product": product, "qty": shares, "amount": value})
        remaining = round(remaining - value, 2)
    return plan, max(0.0, remaining)


def allocation_actions(valuation: PortfolioValuation):
    if valuation.equity is None:
        return None
    config = valuation._config_snap.config
    state = valuation._state
    view = valuation.payload
    names = {code: name for code, name in (valuation.fund_names or {}).items() if name}
    actions = {}
    for key, name in portfolio_config.ALLOCATION_NAMES.items():
        strategy = allocation_view(
            state,
            view,
            key,
            config=config,
            ledger_rev=valuation.revision,
            names=names,
        )
        if strategy["status"] != "已分配":
            continue
        grouped = {row["code"] for row in config.get(key, ()) if portfolio_config.grouped(row)}
        orders = {order["code"]: order for order in strategy["suggestions"]}
        for group in strategy["allocation_groups"]:
            code = group["id"]
            if group.get("outside"):
                if group["trade_eligible"]:
                    product = group["products"][0]
                    label = group["name"]
                    if product["kind"] == "fund":
                        label = product.get("name") or names.get(product["code"]) or "场外基金"
                    command = ""
                    qty = group.get("sale_qty")
                    if qty:
                        command = (
                            _fund_command(key, "sell", product["code"], qty)
                            if product["kind"] == "fund"
                            else _booking_command(key, "sell", product["code"], qty)
                        )
                    actions[f"{key}:{code}:卖出"] = (
                        name, f"清仓 {label}（{product['code']}）约 {group['sale_value']:,.2f} 元｜目标外持仓{command}"
                    )
                continue
            order = orders.get(code)
            command = ""
            if order:
                direction = "卖出" if order["side"] == "sell" else "买入"
                note = f"，{order['cash_note']}" if order["cash_note"] else ""
                detail = f"{group['name']}（{code}）{order['qty']:,} 份，约 {order['amount']:,.2f} 元{note}"
                command = _booking_command(key, order["side"], code, order["qty"])
            elif code in grouped and (
                group["trade_eligible"]
                or (strategy.get("cash_review") and group["gap_amount"] is not None
                    and abs(group["gap_amount"]) >= MIN_TRADE_AMOUNT)
            ):
                direction = "卖出" if group["gap_amount"] > 0 else "买入"
                members = group["products"]
                codes = "、".join(row["code"] for row in members)
                label = group["name"]
                if group["name_fund_code"] and not members[0].get("name"):
                    fund_code = group["name_fund_code"]
                    label = fund_names.lookup({fund_code}).get(fund_code, "场外基金")
                detail = f"{label}（{codes}）约 {abs(group['gap_amount']):,.2f} 元"
                extra_lines = []
                if len(members) > 1:
                    if direction == "卖出":
                        plan, shortfall = _group_sell_plan(key, group, group["gap_amount"], view)
                        if plan:
                            detail += "，按组内卖出顺序"
                            for index, item in enumerate(plan):
                                product = item["product"]
                                member_name = product.get("name") or names.get(product["code"]) or ""
                                member_text = f"{member_name}（{product['code']}）" if member_name else product["code"]
                                if product["kind"] == "fund":
                                    qty_text = f"{item['qty']:g} 份"
                                    member_command = _fund_command(key, "sell", product["code"], item["qty"])
                                else:
                                    qty_text = f"{int(item['qty']):,} 份"
                                    member_command = _booking_command(key, "sell", product["code"], item["qty"])
                                lead = "先卖" if index == 0 else "再卖"
                                extra_lines.append(
                                    f"{lead} {member_text} {qty_text}，约 {item['amount']:,.2f} 元"
                                )
                                if member_command:
                                    extra_lines.append(member_command.lstrip("\n"))
                            if shortfall >= MIN_TRADE_AMOUNT:
                                extra_lines.append(f"可卖份额不足，尚差约 {shortfall:,.2f} 元")
                        else:
                            detail += "，暂无可卖份额"
                    else:
                        detail += "，需确认交易品种"
                elif members[0]["kind"] == "fund":
                    product = members[0]
                    command = (
                        _fund_command(key, "buy", product["code"], abs(group["gap_amount"]))
                        if direction == "买入"
                        else _fund_sell_command(key, product, group["gap_amount"], view)
                    )
                if extra_lines:
                    command = "".join(f"\n{line}" for line in extra_lines)
            else:
                continue
            triggers = []
            if group["absolute_review"]:
                triggers.append(f"绝对偏离 {group['absolute_deviation'] * 100:.2f} 个百分点")
            if group["relative_review"]:
                triggers.append(f"相对偏离 {group['relative_deviation']:.2%}")
            if not triggers and strategy.get("cash_review"):
                triggers.append("现金破带，全量再平衡")
            actions[f"{key}:{code}:{direction}"] = (name, f"{direction} {detail}｜{'、'.join(triggers)}{command}")
    return actions


def deferred_sell_actions(valuation: PortfolioValuation, suppressed: dict[str, dict]) -> dict[str, dict]:
    """Identify core/allocation sell actions covered by a future pending sell reminder."""
    if not suppressed or valuation.equity is None:
        return {}
    config = valuation._config_snap.config
    state = valuation._state
    view = valuation.payload
    names = {code: name for code, name in (valuation.fund_names or {}).items() if name}
    deferred: dict[str, dict] = {}
    for key in portfolio_config.ALLOCATION_NAMES:
        strategy = allocation_view(
            state,
            view,
            key,
            config=config,
            ledger_rev=valuation.revision,
            names=names,
        )
        if strategy["status"] != "已分配":
            continue
        for group in strategy["allocation_groups"]:
            if not group["trade_eligible"] or not (group.get("outside") or group["gap_amount"] > 0):
                continue
            codes = [row["code"] for row in group["products"] if row.get("kind") == "fund"]
            if group["id"].startswith(portfolio_config.FUND_PREFIX):
                codes.append(group["id"].removeprefix(portfolio_config.FUND_PREFIX))
            matched = next((suppressed[c] for c in codes if c in suppressed and suppressed[c].get("strategy") == key), None)
            if matched is not None:
                deferred[f"{key}:{group['id']}:卖出"] = matched
    return deferred


def render_sell_reminders_section(reminders, *, actions=None, valuation=None, next_trade_day=None, view=None):
    """Render due sell reminders with rebalance cross-check notes."""
    if not reminders:
        return ""
    names = {code: name for code, name in ((valuation.fund_names if valuation else None) or {}).items() if name}
    missing = {r["code"] for r in reminders if r["code"] not in names}
    if missing:
        names.update(fund_names.lookup(missing))
    accounts = ((valuation._config_snap.config if valuation else None) or {}).get("trading_accounts", {}).get("accounts", {})

    rebalance_sell_codes = set()
    core_codes = set()
    if valuation is not None:
        for row in valuation._config_snap.config.get("core", ()):
            if row["code"].startswith(portfolio_config.FUND_PREFIX):
                core_codes.add(row["code"].removeprefix(portfolio_config.FUND_PREFIX))
            core_codes.update(row.get("fund_codes", ()))
    if actions:
        for action_key in actions:
            parts = action_key.split(":")
            if parts[0] == "core" and parts[-1] == "卖出":
                if len(parts) >= 4 and parts[1] in {"FUND", "outside-fund"}:
                    rebalance_sell_codes.add(parts[2])
                elif valuation is not None:
                    group_id = parts[1]
                    for row in valuation._config_snap.config.get("core", ()):
                        if row["code"] == group_id:
                            rebalance_sell_codes.update(row.get("fund_codes", ()))

    lines = []
    for row in reminders:
        code = row["code"]
        label = names.get(code) or "场外基金"
        owner_name = portfolio_config.OWNER_NAMES.get(row.get("strategy", "core"), "长期配置")
        acc = row.get("trading_account", UNKNOWN)
        acc_name = accounts.get(acc, {}).get("name") if acc != UNKNOWN else None
        where = " · ".join(part for part in (owner_name, acc_name) if part)
        when = f"明日（{row['remind_date']}）15:00 前可操作" if next_trade_day and row["remind_date"] == next_trade_day else f"已到可卖日（{row['remind_date']}）"
        scope = {"lot": "该批次份额", "all": "全部可卖份额", "custom": f"{row.get('planned_qty')} 份"}.get(
            row.get("planned_scope", "all"), "计划份额"
        )
        if row.get("planned_qty") and row.get("planned_scope") == "lot":
            scope = f"批次约 {row['planned_qty']} 份"
        parts = [f"{label}（{code}，{where}）", when, f"买入 {row['buy_date']} 满 {row['target_days']} 天", scope]
        if row.get("target_fee_rate") is not None:
            parts.append(f"目标费率 {row['target_fee_rate']}%")
        if actions is not None and row.get("strategy") == "core":
            if code in rebalance_sell_codes:
                parts.append("当前仍触发再平衡卖出")
            elif code in core_codes:
                parts.append("当前已不触发再平衡卖出（可按需取消或继续卖出）")
        if row.get("note"):
            parts.append(f"备注：{row['note']}")
        lines.append("- " + "｜".join(parts))
        strategy = row.get("strategy", "core")
        qty = row.get("planned_qty")
        source_view = view if view is not None else (valuation.payload if valuation is not None else None)
        if qty is None and row.get("planned_scope", "all") == "all" and source_view is not None:
            if acc != UNKNOWN and "custody_positions" in source_view:
                held = sum(
                    pos["qty"]
                    for pos in source_view["custody_positions"]
                    if (pos["kind"], pos["strategy"], pos["code"], pos["account"]) == ("fund", strategy, code, acc)
                )
                reserved = float(reserved_redemption_shares(source_view, strategy, code, acc))
            else:
                held = (
                    source_view.get("strategy_fund_positions", {})
                    .get(strategy, {})
                    .get(code, {})
                    .get("qty", 0) or 0
                )
                reserved = float(reserved_redemption_shares(source_view, strategy, code, None))
            qty = max(0, round(held - reserved, 6)) or None
        cmd = _fund_command(strategy, "sell", code, qty).lstrip("\n") if qty else ""
        if cmd:
            lines.append(cmd)
    return "## 基金预约卖出提醒\n\n" + "\n".join(lines)


def render_report(day, actions, first_seen, *, deferred=None, extra_sections=()):
    deferred = deferred or {}
    groups = defaultdict(list)
    deferred_lines = []
    for key, (name, action) in actions.items():
        if key in deferred:
            rem = deferred[key]
            deferred_lines.append(
                f"- 暂缓 {action}｜已预约 {rem['remind_date']} 满 {rem['target_days']} 天后卖出"
            )
            continue
        pending = "**仍待处理**｜" if first_seen.get(key, day) < day else ""
        groups[name].append(f"- {pending}{action}")
    sections = []
    if groups:
        sections.append(f"# 收盘再平衡建议（{day}）")
        for name, lines in groups.items():
            sections.extend((f"## {name}", "\n".join(lines)))
    if deferred_lines:
        sections.extend(("## 已预约延后（未到期）", "\n".join(deferred_lines)))
    for extra in extra_sections:
        if extra:
            sections.append(extra)
    return "\n\n".join(sections)


def publish(day, actions, *, no_notify=False, reports_dir="reports", deferred=None, extra_sections=()):
    """记录持续触发的方向，允许预约卖出降噪，并允许重试未送达的当日报告。"""
    deferred = deferred or {}
    path = Path(reports_dir) / "allocation_rebalance_pending.json"
    with json_store.locked(path):
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            previous = {}
        if previous.get("date", "") > day:
            return True
        active_keys = [key for key in actions if key not in deferred]
        first_seen = {key: previous.get("first_seen", {}).get(key, day) for key in active_keys}
        notified = previous.get("notified") if previous.get("date") == day else None
        current = {"date": day, "first_seen": first_seen, "notified": notified}
        has_extra = any(bool(s) for s in extra_sections)
        if not actions and not has_extra:
            json_store.save(path, current)
            return True
        rebalance_report = render_report(day, actions, first_seen, deferred=deferred) if actions else ""
        full_report = render_report(day, actions, first_seen, deferred=deferred, extra_sections=extra_sections)
        if actions:
            save_report(full_report, "allocation_rebalance", reports_dir, report_date=day)
        if not active_keys and not has_extra:
            json_store.save(path, current)
            return True
        rebalance_digest = hashlib.sha256(rebalance_report.encode()).hexdigest()[:24] if active_keys else None
        needs_rebalance = bool(active_keys) and rebalance_digest != notified
        needs_extra = has_extra
        if not needs_rebalance and not needs_extra:
            json_store.save(path, current)
            return True
        message = full_report if needs_rebalance else "\n\n".join(s for s in extra_sections if s)
        failed = not no_notify and not notify(message)
        if not no_notify and not failed and needs_rebalance:
            current["notified"] = rebalance_digest
        json_store.save(path, current)
        return not failed
