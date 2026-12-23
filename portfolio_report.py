"""采集投资账户收盘估值，回补历史记录并生成再平衡建议。"""

import argparse
from datetime import date, datetime, timedelta, timezone
import logging

from src import allocation_report
from src.config import setup_env
from src.cron_entry import hard_exit
from src.logging_config import setup_logging
from src.portfolio_ledger import (
    DEFAULT_PATH,
    FixedClock,
    LedgerNotInitializedError,
    MarkRemindersNotified,
    PortfolioLedger,
    VALUATION_CUTOFF,
    build_production_adapters,
    future_suppressed_codes,
    nth_trading_day_after,
    read_reminders_raw,
    reminders_path_for,
)
from src.trading_calendar import get_trading_dates

logger = logging.getLogger(__name__)
SHANGHAI = timezone(timedelta(hours=8))
BACKFILL_TRADING_DAYS = 5
DCA_RECORDING_TIME = (18, 30)  # 与生产收盘任务的启动时间一致


def closed_date(now):
    """只接受交易日历确认、且已结束的交易日；盘中不得记录当日收盘。"""
    now = now.astimezone(SHANGHAI)
    end = now.date() if (now.hour, now.minute) >= (15, 20) else now.date() - timedelta(days=1)
    days = get_trading_dates(end - timedelta(days=40), end)
    if not days:
        raise ValueError("交易日历不可用，暂停收盘采集")
    return max(days)


def _backfill_dates(target):
    """目标日之前最近 5 个交易日（含目标日，窗口内前后顺序不变）。"""
    days = get_trading_dates(target - timedelta(days=40), target)
    return days[-BACKFILL_TRADING_DAYS:]


def _backfill_notes(healed: list[str], lingering: list[str]) -> list[str]:
    notes = []
    if healed:
        notes.append(f"- 投资账户 已补齐：{'、'.join(healed)}")
    if lingering:
        unresolved = "、".join(lingering)
        notes.append(f"- 投资账户 仍不完整：{unresolved}")
        logger.warning("[回补] 投资账户 仍不完整：%s", unresolved)
    return notes


def _render_summary(valuation) -> str:
    equity = f"{valuation.equity:,.2f}" if valuation.equity is not None else "待估值"
    return (
        f"## 投资账户\n\n总资产 {equity} 元｜现金 {valuation.cash:,.2f} 元｜"
        f"持仓 {len(valuation.positions)} 只\n\n策略只提供建议，实际成交由人工确认记账。"
    )


def run(*, asof=None, dry_run=False, now=None, backfill=False, no_notify=False, ledger: PortfolioLedger | None = None):
    now = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
    today = now.date()
    latest = closed_date(now)
    target = datetime.strptime(asof, "%Y-%m-%d").date() if asof else latest
    if target > latest:
        raise ValueError("目标日期尚未收盘，不保存盘中成绩")
    if target not in get_trading_dates(target, target):
        raise ValueError("目标日期不是已确认交易日")
    active_ledger = ledger or PortfolioLedger(
        DEFAULT_PATH,
        adapters=build_production_adapters(DEFAULT_PATH, clock=FixedClock(now)),
    )
    sections = [f"# 账户收盘采集 — {target}", ""]
    notes = []
    errors = 0
    window = _backfill_dates(target) if backfill else []
    target_record = None
    start_date = ""

    try:
        snap = active_ledger.snapshot()
        start_date = snap.start_date
        if asof is None and not dry_run:
            try:
                funds = active_ledger.reconcile({"funds"}, asof=today, now=now).funds
                if funds["updated"]:
                    logger.info("场外基金净值已更新 %s 只", len(funds["updated"]))
                if funds["failed"]:
                    logger.warning("场外净值未能更新，保留已有净值：%s", "、".join(funds["failed"]))
                if funds.get("redemptions_confirmed") or funds.get("redemptions_credited"):
                    logger.info(
                        "场外赎回：确认 %s 笔，按预计到账日结转 %s 笔",
                        len(funds.get("redemptions_confirmed", ())),
                        len(funds.get("redemptions_credited", ())),
                    )
            except Exception:
                logger.exception("每日场外净值更新失败，保留已有净值")
            if (now.hour, now.minute) >= DCA_RECORDING_TIME:
                try:
                    dca_res = active_ledger.reconcile({"dca"}, asof=today, now=now)
                    if dca_res.dca_recorded:
                        logger.info("定投登记 %s 笔待确认申购", len(dca_res.dca_recorded))
                except Exception:
                    logger.exception("当日定投记账失败，请核对定投计划")

        if window and not dry_run and asof is None and active_ledger.needs_history_rebuild(before=window[0].isoformat()):
            try:
                logger.info("收盘历史回补：%s", active_ledger.rebuild_history(target))
            except Exception:
                logger.exception("历史重算未完成，继续日常收盘采集")

        close_res = active_ledger.reconcile(
            {"close"},
            asof=target,
            backfill_dates=window,
            dry_run=dry_run,
            now=now,
        )
        target_record = close_res.close_record
        if not dry_run:
            try:
                active_ledger.reconcile({"benchmarks"}, asof=target, now=now)
            except Exception:
                logger.exception("基准收益回补失败，保留已有基准")
        notes = _backfill_notes(list(close_res.backfill_healed), list(close_res.backfill_lingering))
        if asof is None and not dry_run:
            try:
                missing = active_ledger.reconcile({"close_prices"}, asof=today, now=now).missing_close_codes
                if missing:
                    logger.warning("[账户估值] 收盘价缺失：%s", "、".join(missing))
            except Exception:
                logger.exception("盘前账户估值补价失败")
        if start_date and target.isoformat() >= start_date:
            sections.append(_render_summary(active_ledger.valuation(today, now=now)))
        if target_record and target_record.get("issues"):
            errors += 1
            logger.warning("[收盘提示] 投资账户 %s：%s", target, "；".join(target_record["issues"]))
            sections.append("## 投资账户估值提示\n\n" + "；".join(target_record["issues"]))
    except (LedgerNotInitializedError, FileNotFoundError):
        sections.append("## 投资账户\n\n尚未初始化，暂不生成成绩。")
        errors += 1
    except Exception:
        logger.exception("投资账户收盘采集失败，保留已有估值")
        sections.append("## 投资账户\n\n本次估值失败，保留已有成绩。")
        errors += 1
    if notes:
        sections += ["## 本次回补（目标日之前）", "", *notes]
    after_close = now.astimezone(SHANGHAI).time() >= VALUATION_CUTOFF
    if not errors and asof is None and target == today and after_close:
        try:
            day_key = target.isoformat()
            rem_res = active_ledger.reconcile({"reminders"}, asof=today, dry_run=dry_run, now=now)
            due_reminders = list(rem_res.due_reminders)
            next_trade_day = nth_trading_day_after(today, 1, active_ledger.adapters.calendar).isoformat()
            reminders_state = read_reminders_raw(reminders_path_for(active_ledger.path))
            suppressed = future_suppressed_codes(reminders_state, through_day=next_trade_day)

            val = None
            actions = None
            deferred = {}
            if target_record and not target_record.get("issues") and target_record.get("nav"):
                val = active_ledger.valuation(
                    target,
                    now=now,
                    fetch_missing_closes=dry_run,
                    close_override=target_record if dry_run else None,
                )
                actions = allocation_report.allocation_actions(val)
                if actions is not None and suppressed:
                    deferred = allocation_report.deferred_sell_actions(val, suppressed)
            else:
                logger.warning("收盘记录待重新估值，跳过再平衡报告")

            custody_view = active_ledger.snapshot(target).raw if due_reminders else None
            reminder_section = allocation_report.render_sell_reminders_section(
                due_reminders,
                actions=actions,
                valuation=val,
                next_trade_day=next_trade_day,
                view=custody_view,
            )
            if actions is not None:
                if dry_run:
                    if actions or reminder_section:
                        sections.append(
                            allocation_report.render_report(
                                day_key,
                                actions,
                                {},
                                deferred=deferred,
                                extra_sections=(reminder_section,) if reminder_section else (),
                            )
                        )
                    else:
                        sections.append("权益组合与固收组合暂无再平衡建议。")
                else:
                    kwargs = {"no_notify": no_notify}
                    if deferred:
                        kwargs["deferred"] = deferred
                    if reminder_section:
                        kwargs["extra_sections"] = (reminder_section,)
                    if not allocation_report.publish(day_key, actions, **kwargs):
                        errors += 1
                    elif not no_notify and due_reminders:
                        active_ledger.apply(
                            MarkRemindersNotified([(r["id"], r["remind_date"]) for r in due_reminders])
                        )
            elif reminder_section:
                report_body = f"# 基金预约卖出提醒（{day_key}）\n\n{reminder_section}"
                if dry_run:
                    sections.append(report_body)
                elif not no_notify:
                    if not allocation_report.notify(report_body):
                        errors += 1
                    else:
                        active_ledger.apply(
                            MarkRemindersNotified([(r["id"], r["remind_date"]) for r in due_reminders])
                        )
        except Exception:
            logger.exception("收盘再平衡或预约卖出提醒生成失败")
            errors += 1
    if dry_run:
        sections.append("试运行：未保存收盘记录。")
    return "\n\n".join(sections), errors


def main():
    parser = argparse.ArgumentParser(description="采集投资账户收盘估值并生成再平衡建议")
    parser.add_argument("--date", help="补采已收盘交易日，YYYY-MM-DD（只采指定日）")
    parser.add_argument("--dry-run", action="store_true", help="仅展示，不保存记录")
    parser.add_argument("--no-notify", action="store_true", help="有再平衡建议时只保存报告，不推送")
    args = parser.parse_args()
    setup_env()
    setup_logging(log_prefix="portfolio_report")
    report, errors = run(asof=args.date, dry_run=args.dry_run, backfill=args.date is None, no_notify=args.no_notify)
    if args.dry_run:
        import io
        import sys

        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
        print("\n" + report)
    return 1 if errors else 0


if __name__ == "__main__":
    hard_exit(main())
