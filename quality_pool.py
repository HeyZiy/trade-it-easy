"""质量动量账户版按持仓生成交易建议和日报。"""

import argparse
import logging
from datetime import date, datetime

from src.config import setup_env
from src.cron_entry import (
    add_result_file_flag,
    add_standard_flags,
    hard_exit,
    resolve_run_gate,
    write_result_file,
)
from src.logging_config import setup_logging
from src.strategy_jobs import ScheduleConflict, preview_day, require_manual_market
from src.trading_calendar import SHANGHAI, is_trading_day

setup_env()

from src.quality_pool.config import REPORT_PREFIX, RULESET_VERSION
from src.task_io import notify, save_report

logger = logging.getLogger(__name__)
FAILED_MESSAGE = "账户建议更新失败，请检查日志。"


def run_cycle(today: date, dry_run: bool = False, *, no_notify: bool = False, feed=None,
              recalculate: bool = False, manual: bool = False):
    from src.account_advice import QualityCycleReport, StrategyCycleResult, publish_quality_cycle

    failed = False
    try:
        if manual and feed is None:
            from src.quality_pool.signal import ManualQualityFeed

            feed = ManualQualityFeed()
        outcome = publish_quality_cycle(
            today.isoformat(), dry_run=dry_run, feed=feed, recalculate=recalculate or manual,
            publication_guard=(lambda: require_manual_market(today, publishing=True)) if manual else None,
        )
    except Exception:
        logger.exception("质量动量账户建议发布失败")
        failed = True
        msg = FAILED_MESSAGE
        outcome = QualityCycleReport(
            advice_text=msg,
            screening_text=None,
            notify_text=msg,
            full_text=msg,
            has_actionable_orders=False,
        )
    label = "（试运行）" if dry_run else ""
    prefix = REPORT_PREFIX + ("_dry_run" if dry_run else "")
    title = f"# 质量动量{label}（{today.isoformat()}）"
    full_text = outcome.full_text
    notify_text = outcome.notify_text
    if failed:
        status, message = "failed", FAILED_MESSAGE
    elif outcome.issue:
        status, message = "paused", outcome.issue
    else:
        status = "success"
        if outcome.reused:
            message = "复用今日同版本结果，未重新筛选"
        elif outcome.changed is False:
            message = f"V{RULESET_VERSION} 已重算，调仓建议未变"
        else:
            message = f"V{RULESET_VERSION} 已重算，正式建议已更新" if not dry_run else "只读试运行完成"
    if manual and status != "success":
        return StrategyCycleResult(status=status, message=message, text=full_text, report=None)
    if status == "success" and not (dry_run or manual) and outcome.watchlist_codes is not None:
        from src.mx_zixuan import sync_watchlist

        sync_result = sync_watchlist(outcome.watchlist_codes)
        sync_summary = sync_result.summary()
        if sync_result.status in {"ok", "skipped"}:
            logger.info("妙想自选股：%s", sync_summary)
        else:
            logger.warning("妙想自选股：%s", sync_summary)
            message = f"{message}；自选股{sync_summary}"
        sync_section = f"## 自选股同步\n\n{sync_summary}"
        full_text = f"{full_text}\n\n{sync_section}"
        if sync_result.status != "skipped":
            notify_text = f"{notify_text}\n\n{sync_section}"
    report = f"{title}\n\n{full_text}"
    path = save_report(report, prefix, report_date=today.isoformat())
    logger.info("报告已保存: %s", path)
    if not (no_notify or manual) and (dry_run or outcome.has_actionable_orders):
        notify(f"{title}\n\n{notify_text}")
    return StrategyCycleResult(status=status, message=message, text=report, report=path)


def run(today: date, dry_run: bool = False, *, no_notify: bool = False, feed=None,
        recalculate: bool = False, manual: bool = False) -> str:
    return run_cycle(today, dry_run=dry_run, no_notify=no_notify, feed=feed,
                     recalculate=recalculate, manual=manual).text


def run_preview(mode: str, now: datetime) -> dict:
    from src.account_advice import preview_quality

    day = preview_day(now)
    full_pool = mode == "rank"
    label = "全池排名" if full_pool else "持仓资格"
    text, complete = preview_quality(day, full_pool=full_pool)
    report = (f"# 质量动量 V{RULESET_VERSION} · {label}预览（{day}）\n\n"
              "只读观察：使用已完成交易日数据，不发布账户建议。\n\n" + text)
    path = save_report(report, "quality_pool_preview", report_date=day)
    message = f"V{RULESET_VERSION} {label}预览{'已完成' if complete else '未完成，见预览报告'} · 目标交易日 {day}"
    return {"status": "dry_run" if complete else "paused", "report": path, "message": message}


def main() -> int:
    parser = argparse.ArgumentParser(description="质量动量账户建议与报告")
    add_standard_flags(parser)
    add_result_file_flag(parser)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--preview", choices=("preview", "rank"), help="只读检查持仓或扫描全池")
    modes.add_argument("--manual-recalculate", action="store_true", help=argparse.SUPPRESS)
    modes.add_argument("--recalculate", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.manual_recalculate and (args.force or args.dry_run):
        parser.error("手动正式重算不可跳过交易日检查或同时试运行。")
    setup_logging(log_prefix="quality_pool", debug=args.debug)

    now = datetime.now(SHANGHAI)
    today = now.date()
    if args.preview:
        try:
            result = run_preview(args.preview, now)
        except Exception:
            logger.exception("质量动量预览失败")
            result = {"status": "failed", "message": "只读预览失败，请检查取数日志。", "report": None}
        write_result_file(args.result_file, **result)
        return int(result["status"] == "failed")
    if args.manual_recalculate:
        try:
            require_manual_market(today)
        except ScheduleConflict as exc:
            write_result_file(args.result_file, status="skipped", message=str(exc))
            return 0
    skip, dry_run = resolve_run_gate(
        force=args.force,
        dry_run=args.dry_run,
        trading_day=is_trading_day(today),
    )
    result = {"status": "success", "message": "报告已生成", "report": None}
    if skip:
        result = {"status": "skipped", "message": "今天不是 A 股交易日，跳过执行", "report": None}
    else:
        try:
            options = {"manual": True} if args.manual_recalculate else {"recalculate": True} if args.recalculate else {}
            cycle = run_cycle(today, dry_run=dry_run, no_notify=args.no_notify, **options)
            result = {"status": cycle.status, "message": cycle.message, "report": cycle.report}
            if dry_run:
                result.update(status="dry_run", message="只读试运行完成")
        except Exception as error:
            logger.exception("质量动量运行失败")
            result = {"status": "failed", "message": str(error), "report": None}
    write_result_file(
        args.result_file,
        status=result["status"],
        message=result["message"],
        report=result["report"],
    )
    return 1 if result["status"] == "failed" else 0


if __name__ == "__main__":
    hard_exit(main())
