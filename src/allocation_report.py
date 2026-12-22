"""收盘后的长期配置再平衡建议。"""

from collections import defaultdict
import hashlib
import json
from pathlib import Path

from data_provider import fund_names
from src import json_store, portfolio_config
from src.account_advice import MIN_TRADE_AMOUNT, allocation_view
from src.portfolio_ledger import PortfolioValuation
from src.portfolio_ledger._custody import UNKNOWN
from src.task_io import notify, save_report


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
                    actions[f"{key}:{code}:卖出"] = (
                        name, f"清仓 {label}（{product['code']}）约 {group['sale_value']:,.2f} 元｜目标外持仓"
                    )
                continue
            order = orders.get(code)
            if order:
                direction = "卖出" if order["side"] == "sell" else "买入"
                note = f"，{order['cash_note']}" if order["cash_note"] else ""
                detail = f"{group['name']}（{code}）{order['qty']:,} 份，约 {order['amount']:,.2f} 元{note}"
            elif code in grouped and (
                group["trade_eligible"]
                or (strategy.get("cash_review") and group["gap_amount"] is not None
                    and abs(group["gap_amount"]) >= MIN_TRADE_AMOUNT)
            ):
                direction = "卖出" if group["gap_amount"] > 0 else "买入"
                products = "、".join(row["code"] for row in group["products"])
                label = group["name"]
                if group["name_fund_code"] and not group["products"][0].get("name"):
                    fund_code = group["name_fund_code"]
                    label = fund_names.lookup({fund_code}).get(fund_code, "场外基金")
                detail = f"{label}（{products}）约 {abs(group['gap_amount']):,.2f} 元"
                if len(group["products"]) > 1:
                    detail += "，需确认交易品种"
            else:
                continue
            triggers = []
            if group["absolute_review"]:
                triggers.append(f"绝对偏离 {group['absolute_deviation'] * 100:.2f} 个百分点")
            if group["relative_review"]:
                triggers.append(f"相对偏离 {group['relative_deviation']:.2%}")
            if not triggers and strategy.get("cash_review"):
                triggers.append("现金破带，全量再平衡")
            actions[f"{key}:{code}:{direction}"] = (name, f"{direction} {detail}｜{'、'.join(triggers)}")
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


def render_sell_reminders_section(reminders, *, actions=None, valuation=None, next_trade_day=None):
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
