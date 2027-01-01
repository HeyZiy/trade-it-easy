"""质量动量入口的交易日保护。"""

from datetime import date, datetime
import json
from pathlib import Path
import sys

import pytest

import quality_pool as entry
from src.trading_calendar import SHANGHAI


@pytest.mark.parametrize(("trading", "args", "calls"), [
    (False, [], []),
    (False, ["--force"], [True]),
    (True, ["--force"], [False]),
    (True, ["--dry-run"], [True]),
])
def test_main_runs_only_when_allowed(monkeypatch, trading, args, calls):
    from src.account_advice import StrategyCycleResult

    seen = []
    monkeypatch.setattr(entry, "is_trading_day", lambda _: trading)
    monkeypatch.setattr(entry, "setup_logging", lambda **_: None)
    monkeypatch.setattr(
        entry,
        "run_cycle",
        lambda today, *, dry_run, no_notify: (
            seen.append(dry_run),
            StrategyCycleResult(status="success", message="ok", text="ok"),
        )[1],
    )
    monkeypatch.setattr(sys, "argv", ["quality_pool.py", *args])
    assert entry.main() == 0
    assert seen == calls


def test_web_preview_uses_separate_report_without_calls_to_notifier_or_publish(monkeypatch, tmp_path):
    from src import account_advice

    seen = []
    day = date(2026, 12, 31)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(entry, "setup_logging", lambda **_: None)
    monkeypatch.setattr(entry, "preview_day", lambda now: day, raising=False)
    monkeypatch.setattr(entry, "notify", lambda *a: pytest.fail("preview notified"))
    monkeypatch.setattr(account_advice, "publish_quality_cycle", lambda *a, **kw: pytest.fail("preview published"))
    monkeypatch.setattr(account_advice, "preview_quality", lambda day, *, full_pool:
                        (seen.append((day, full_pool)), ("观察结果", True))[1])
    result = tmp_path / "result.json"
    monkeypatch.setattr(sys, "argv", ["quality_pool.py", "--preview", "rank", "--result-file", str(result)])

    assert entry.main() == 0
    receipt = json.loads(result.read_bytes())
    assert receipt["status"] == "dry_run" and seen == [(day, True)]
    assert Path(receipt["report"]).as_posix() == "reports/quality_pool_preview_20261231.md"
    assert "观察结果" in (tmp_path / receipt["report"]).read_text(encoding="utf-8")
    assert not list((tmp_path / "reports").glob("quality_pool_advice_*.md"))


def test_manual_formal_unchanged_reports_recalculation_without_side_effects(monkeypatch, tmp_path):
    from src import account_advice, mx_zixuan

    day = date(2026, 12, 31)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(entry, "notify", lambda *a: pytest.fail("manual rerun notified"))
    monkeypatch.setattr(mx_zixuan, "sync_watchlist", lambda *a: pytest.fail("manual rerun changed watchlist"))

    def publish(when, *, recalculate, publication_guard, **kw):
        assert when == day.isoformat() and recalculate
        publication_guard()
        return account_advice.QualityCycleReport("建议", None, "建议", "建议", True, ("600001",), changed=False)

    monkeypatch.setattr(account_advice, "publish_quality_cycle", publish)
    monkeypatch.setattr(entry, "require_manual_market", lambda *a, **kw: None, raising=False)
    cycle = entry.run_cycle(day, manual=True)
    assert cycle.status == "success"
    assert "已重算" in cycle.message and "未变" in cycle.message


def test_preview_rolls_to_next_trading_day_only_after_close(monkeypatch):
    from src import strategy_jobs, trading_calendar

    fri = date(2026, 12, 25)
    monday = date(2026, 12, 28)
    monkeypatch.setattr(trading_calendar, "get_trading_dates", lambda start, end:
                        [d for d in (fri, monday) if start <= d <= end])
    assert strategy_jobs.preview_day(datetime(2026, 12, 25, 8, 50, tzinfo=SHANGHAI)) == fri
    assert strategy_jobs.preview_day(datetime(2026, 12, 25, 15, 0, tzinfo=SHANGHAI)) == monday
