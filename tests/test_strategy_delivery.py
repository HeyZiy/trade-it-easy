"""Manual result actions operate only on the current formal output."""
from datetime import datetime
from pathlib import Path

import pytest

import dashboard
from src import mx_zixuan, task_io
from src.portfolio_ledger import PortfolioLedger
from src.quality_pool.config import RULESET_VERSION
from src.strategy_jobs import SHANGHAI, ScheduleConflict, StrategyJobs, _update_job

NOW = datetime(2026, 12, 31, 10, 0, tzinfo=SHANGHAI)
RUN = "8" * 32
FILE = "quality_pool_advice_20261231.md"


@pytest.fixture
def app(tmp_path):
    jobs = StrategyJobs(tmp_path, now_fn=lambda: NOW)
    _update_job(tmp_path, "quality", {"status": "success", "mode": "publish", "run_id": RUN,
                                     "report": f"reports/{FILE}"})
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / FILE).write_text("# Current formal result", encoding="utf-8")
    return dashboard.DashboardApp(root=tmp_path, strategies=jobs, now_fn=lambda: NOW)


def test_resend_targets_current_formal_result_only(app, monkeypatch):
    delivered = []
    monkeypatch.setattr(task_io, "notify", lambda text: delivered.append(text) or True)
    assert app.strategy_statuses()["jobs"]["quality"]["can_deliver"] is True
    with pytest.raises(ScheduleConflict, match="正式结果"):
        app.strategy_delivery("quality", "notify", {"run_id": "9" * 32})
    assert delivered == []
    assert app.strategy_delivery("quality", "notify", {"run_id": RUN})["ok"] is True
    assert delivered == ["# Current formal result"]
    app.now_fn = lambda: NOW.replace(day=30)
    assert app.strategy_statuses()["jobs"]["quality"]["can_deliver"] is False


def test_watchlist_uses_only_current_complete_snapshot_and_exact_confirmation(app, monkeypatch):
    from types import SimpleNamespace

    state = {"ruleset": RULESET_VERSION, "watchlist_snapshot": {"date": "2026-12-31", "codes": ["600001"]}}
    signals = SimpleNamespace(quality_state=state, quality_signal={"date": "2026-12-31"})
    ledger_paths = []
    seen = []
    def snapshot(ledger, *args):
        ledger_paths.append(Path(ledger.path))
        return SimpleNamespace(signals=signals)

    monkeypatch.setattr(PortfolioLedger, "snapshot", snapshot)
    monkeypatch.setattr(mx_zixuan, "preview_watchlist", lambda target: {
        "add": list(target), "remove": ["600002"], "revision": "c" * 64,
    }, raising=False)
    monkeypatch.setattr(mx_zixuan, "sync_watchlist", lambda target, *, expected_revision:
                        (seen.append((tuple(target), expected_revision)), mx_zixuan.SyncResult(status="ok"))[1])

    preview = app.strategy_delivery("quality", "watchlist-preview", {"run_id": RUN})
    assert preview["remove"] == ["600002"] and not seen
    assert app.strategy_delivery("quality", "watchlist-sync", {"run_id": RUN, "revision": preview["revision"]})["ok"]
    assert seen == [(("600001",), "c" * 64)] and set(ledger_paths) == {app.ledger_path()}
    state["watchlist_snapshot"]["date"] = "2026-12-30"
    with pytest.raises(ScheduleConflict, match="当日.*名单"):
        app.strategy_delivery("quality", "watchlist-sync", {"run_id": RUN, "revision": "c" * 64})
    assert len(seen) == 1
