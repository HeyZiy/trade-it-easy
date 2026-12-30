"""质量动量账户版按持仓生成交易建议和日报。"""

import argparse
import logging
from datetime import date

from src.config import setup_env
from src.cron_entry import (
    add_result_file_flag,
    add_standard_flags,
    hard_exit,
    resolve_run_gate,
    write_result_file,
)
from src.logging_config import setup_logging
from src.trading_calendar import is_trading_day

setup_env()

from src.quality_pool.config import REPORT_PREFIX
from src.task_io import notify, save_report

logger = logging.getLogger(__name__)
FAILED_MESSAGE = "账户建议更新失败，请检查日志。"
_last_run_result = {}


def run(today: date, dry_run: bool = False, *, no_notify: bool = False, feed=None) -> str:
    from src.account_advice import QualityCycleReport, publish_quality_cycle

    failed = False
    try:
        outcome = publish_quality_cycle(today.isoformat(), dry_run=dry_run, feed=feed)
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
    elif "名单更新中，暂停建议" in outcome.full_text or "本轮暂停" in outcome.full_text:
        status, message = "paused", "数据不完整，本轮暂停建议"
    else:
        status, message = "success", "报告已生成"
    if status == "success" and not dry_run and outcome.watchlist_codes is not None:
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
    _last_run_result.clear()
    _last_run_result.update(status=status, message=message, report=path)
    if not no_notify and (dry_run or outcome.has_actionable_orders):
        notify(f"{title}\n\n{notify_text}")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="质量动量账户建议与报告")
    add_standard_flags(parser)
    add_result_file_flag(parser)
    args = parser.parse_args()
    setup_logging(log_prefix="quality_pool", debug=args.debug)

    today = date.today()
    skip, dry_run = resolve_run_gate(
        force=args.force,
        dry_run=args.dry_run,
        trading_day=is_trading_day(today),
    )
    result = {"status": "success", "message": "报告已生成", "report": None}
    if skip:
        result = {"status": "skipped", "message": "今天不是 A 股交易日，跳过执行", "report": None}
    else:
        _last_run_result.clear()
        try:
            run(today, dry_run=dry_run, no_notify=args.no_notify)
            result = dict(_last_run_result) or result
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
