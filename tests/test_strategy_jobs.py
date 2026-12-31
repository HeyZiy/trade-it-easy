import base64
from datetime import datetime
from io import BytesIO
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest

from src.strategy_jobs import (
    ScheduleConflict,
    StrategyBusy,
    StrategyJobs,
    _try_lock_file,
    _release_lock,
    run_cron_job,
)
from src.trading_calendar import SHANGHAI

FAKE_SCRIPT = """\
import argparse, json, os, time
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument("--result-file")
p.add_argument("--preview")
p.add_argument("--manual-recalculate", action="store_true")
p.add_argument("--recalculate", action="store_true")
p.add_argument("--no-notify", action="store_true")
args = p.parse_args()
delay = float(os.environ.get("FAKE_STRATEGY_DELAY", "0"))
if delay:
    time.sleep(delay)
if os.environ.get("FAKE_STRATEGY_TOUCH"):
    Path(os.environ["FAKE_STRATEGY_TOUCH"]).write_text("ran", encoding="utf-8")
if args.result_file:
    Path(args.result_file).write_text(json.dumps({
        "status": "dry_run" if args.preview else os.environ.get("FAKE_STRATEGY_STATUS", "success"),
        "message": args.preview or ("重算不推送" if args.manual_recalculate and args.no_notify else
                    os.environ.get("FAKE_STRATEGY_MESSAGE", "合成报告已生成")),
        "report": "reports/fake.md",
    }, ensure_ascii=False), encoding="utf-8")
raise SystemExit(int(os.environ.get("FAKE_STRATEGY_EXIT", "0")))
"""


def wait_for(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out waiting for condition")


def wait_done(jobs, key, timeout=10):
    def finished():
        row = jobs.status(key)
        return row if row["status"] != "running" else None

    return wait_for(finished, timeout)


@pytest.fixture
def fake_jobs(tmp_path, monkeypatch):
    script = tmp_path / "fake_strategy.py"
    script.write_text(FAKE_SCRIPT, encoding="utf-8")
    monkeypatch.delenv("FAKE_STRATEGY_DELAY", raising=False)
    monkeypatch.delenv("FAKE_STRATEGY_STATUS", raising=False)
    monkeypatch.delenv("FAKE_STRATEGY_MESSAGE", raising=False)
    monkeypatch.delenv("FAKE_STRATEGY_EXIT", raising=False)
    monkeypatch.delenv("FAKE_STRATEGY_TOUCH", raising=False)
    return StrategyJobs(
        tmp_path,
        scripts={"rotation": script, "quality": script},
        guard_schedule=False,
    )


def test_start_runs_detached_supervisor_and_records_result(fake_jobs, tmp_path):
    monkeypatch_touch = tmp_path / "ran.txt"
    import os

    os.environ["FAKE_STRATEGY_TOUCH"] = str(monkeypatch_touch)
    try:
        started = fake_jobs.start("quality", trigger="web")
        assert started["status"] == "running"
        assert started["trigger"] == "web"
        assert started["label"] == "质量动量"
        done = wait_done(fake_jobs, "quality")
    finally:
        os.environ.pop("FAKE_STRATEGY_TOUCH", None)
    assert done["status"] == "success"
    assert done["message"] == "合成报告已生成"
    assert done["report"] == "reports/fake.md"
    assert done["exit_code"] == 0
    assert done["finished_at"]
    assert monkeypatch_touch.read_text(encoding="utf-8") == "ran"
    # 锁已释放，可以再次启动。
    assert fake_jobs.start("rotation", trigger="feishu")["status"] == "running"
    wait_for(lambda: fake_jobs.status("rotation")["status"] != "running")


def test_result_statuses_and_nonzero_exit_are_respected(fake_jobs):
    import os

    os.environ["FAKE_STRATEGY_STATUS"] = "skipped"
    os.environ["FAKE_STRATEGY_MESSAGE"] = "今天不是 A 股交易日，跳过执行"
    try:
        fake_jobs.start("rotation")
        done = wait_done(fake_jobs, "rotation")
        assert done["status"] == "skipped"
        assert done["message"] == "今天不是 A 股交易日，跳过执行"

        os.environ["FAKE_STRATEGY_STATUS"] = "success"
        os.environ["FAKE_STRATEGY_EXIT"] = "2"
        os.environ["FAKE_STRATEGY_MESSAGE"] = "child crashed"
        fake_jobs.start("quality")
        failed = wait_done(fake_jobs, "quality")
        assert failed["status"] == "failed"
        assert failed["exit_code"] == 2
    finally:
        for key in ("FAKE_STRATEGY_STATUS", "FAKE_STRATEGY_MESSAGE", "FAKE_STRATEGY_EXIT"):
            os.environ.pop(key, None)


def test_start_rejects_when_another_task_holds_shared_locks(fake_jobs):
    import os

    os.environ["FAKE_STRATEGY_DELAY"] = "1.0"
    try:
        fake_jobs.start("quality")
        with pytest.raises(StrategyBusy):
            fake_jobs.start("rotation")
        with pytest.raises(StrategyBusy):
            fake_jobs.start("quality")
        wait_for(lambda: fake_jobs.status("quality")["status"] != "running", timeout=15)
    finally:
        os.environ.pop("FAKE_STRATEGY_DELAY", None)


def test_locked_cron_file_blocks_manual_start(tmp_path, monkeypatch):
    script = tmp_path / "fake_strategy.py"
    script.write_text(FAKE_SCRIPT, encoding="utf-8")
    jobs = StrategyJobs(
        tmp_path, scripts={"rotation": script, "quality": script}, guard_schedule=False)
    lock = _try_lock_file(tmp_path / "data" / "locks" / "etf-rotation.lock")
    try:
        with pytest.raises(StrategyBusy):
            jobs.start("quality")
    finally:
        _release_lock(lock)


def test_duplicate_feishu_message_does_not_restart_job(fake_jobs):
    import os

    os.environ["FAKE_STRATEGY_DELAY"] = "0.4"
    try:
        job = fake_jobs.start("quality", trigger="feishu", trigger_id="feishu-job-1")
        duplicate = fake_jobs.start("quality", trigger="feishu", trigger_id="feishu-job-1")
        assert duplicate["duplicate"] is True
        assert duplicate["trigger_id"] == "feishu-job-1"
        done = wait_done(fake_jobs, "quality")
        again = fake_jobs.start("quality", trigger="feishu", trigger_id="feishu-job-1")
        assert again["duplicate"] is True
        assert again["started_at"] == done["started_at"]
    finally:
        os.environ.pop("FAKE_STRATEGY_DELAY", None)


def test_supervisor_rechecks_duplicate_trigger_id_after_acquiring_locks(fake_jobs, tmp_path, monkeypatch):
    import src.strategy_jobs as jobs_module

    first = fake_jobs.start("quality", trigger="feishu", trigger_id="feishu-dup")
    assert first["status"] == "running"
    done = wait_done(fake_jobs, "quality")
    touch = tmp_path / "duplicate-ran.txt"
    monkeypatch.setenv("FAKE_STRATEGY_TOUCH", str(touch))
    claim = tmp_path / "claim.json"
    exit_code = jobs_module._supervise(
        fake_jobs.root, "quality", "feishu", claim,
        tmp_path / "fake_strategy.py", "feishu-dup",
    )
    assert exit_code == 0
    assert json.loads(claim.read_text(encoding="utf-8"))["state"] == "duplicate"
    assert not touch.exists()
    assert fake_jobs.status("quality")["started_at"] == done["started_at"]


def test_schedule_window_rejects_manual_start(tmp_path):
    script = tmp_path / "fake_strategy.py"
    script.write_text(FAKE_SCRIPT, encoding="utf-8")
    jobs = StrategyJobs(
        tmp_path,
        scripts={"quality": script},
        now_fn=lambda: datetime(2026, 12, 16, 14, 40, tzinfo=SHANGHAI),
    )
    with pytest.raises(ScheduleConflict):
        jobs.start("quality")
    weekend = StrategyJobs(
        tmp_path,
        scripts={"quality": script},
        now_fn=lambda: datetime(2026, 12, 19, 14, 40, tzinfo=SHANGHAI),
    )
    assert weekend.status("quality")["status"] == "idle"


def test_unknown_key_rejected(fake_jobs):
    with pytest.raises(ValueError):
        fake_jobs.start("core")
    with pytest.raises(ValueError):
        fake_jobs.status("core")


def test_cron_job_runs_foreground_and_updates_shared_state(tmp_path, monkeypatch):
    script = tmp_path / "fake_strategy.py"
    script.write_text(FAKE_SCRIPT, encoding="utf-8")
    for key in ("FAKE_STRATEGY_DELAY", "FAKE_STRATEGY_STATUS",
                "FAKE_STRATEGY_MESSAGE", "FAKE_STRATEGY_EXIT"):
        monkeypatch.delenv(key, raising=False)
    assert run_cron_job(tmp_path, "quality", script=script) == 0
    row = StrategyJobs(tmp_path).status("quality")
    assert row["status"] == "success"
    assert row["trigger"] == "cron"
    assert row["trigger_id"] is None
    assert row["exit_code"] == 0
    assert row["finished_at"]
    assert row["message"] == "合成报告已生成"


def test_cron_job_nonzero_exit_overrides_success_result(tmp_path, monkeypatch):
    script = tmp_path / "fake_strategy.py"
    script.write_text(FAKE_SCRIPT, encoding="utf-8")
    monkeypatch.setenv("FAKE_STRATEGY_EXIT", "3")
    monkeypatch.setenv("FAKE_STRATEGY_STATUS", "success")
    monkeypatch.setenv("FAKE_STRATEGY_MESSAGE", "saved before crash")
    assert run_cron_job(tmp_path, "rotation", script=script) == 3
    row = StrategyJobs(tmp_path).status("rotation")
    assert row["status"] == "failed"
    assert row["exit_code"] == 3
    assert "退出码 3" in row["message"]


def test_cron_job_skips_without_running_when_locks_busy(tmp_path, monkeypatch):
    script = tmp_path / "fake_strategy.py"
    script.write_text(FAKE_SCRIPT, encoding="utf-8")
    touch = tmp_path / "cron-ran.txt"
    monkeypatch.setenv("FAKE_STRATEGY_TOUCH", str(touch))
    lock = _try_lock_file(tmp_path / "data" / "locks" / "quality-pool.lock")
    try:
        assert run_cron_job(tmp_path, "quality", script=script) == 0
    finally:
        _release_lock(lock)
    assert not touch.exists()
    assert StrategyJobs(tmp_path).status("quality")["status"] == "idle"
    log = (tmp_path / "logs" / "strategy_trigger_quality.log").read_text(encoding="utf-8")
    assert "跳过" in log


def test_module_cli_routes_only_cron_trigger(tmp_path, monkeypatch):
    import src.strategy_jobs as jobs_module

    calls = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        jobs_module, "run_cron_job",
        lambda root, key: calls.append((root, key)) or 0,
    )
    assert jobs_module._main(["run", "quality", "--trigger", "cron"]) == 0
    assert calls == [(Path(tmp_path).resolve(), "quality")]
    assert jobs_module._main(["run", "quality"]) == 0
    assert calls[-1] == (Path(tmp_path).resolve(), "quality")
    assert jobs_module._main(["run", "quality", "--trigger", "web"]) == 2
    assert jobs_module._main(["run", "core"]) == 2


def test_http_helpers_in_dashboard_worker(monkeypatch, tmp_path):
    import dashboard

    def http(path, *, payload=None, auth=True, write_header=True, method=None):
        verb = method or ("GET" if payload is None else "POST")
        headers = [f"{verb} {path} HTTP/1.0"]
        if auth:
            headers.append("Authorization: Basic " + base64.b64encode(b"trader:job-test").decode())
        body = b""
        if payload is not None:
            body = json.dumps({}).encode() if payload == "empty-object" else json.dumps(payload).encode()
            headers += ["Content-Type: application/json", f"Content-Length: {len(body)}"]
            if write_header:
                headers.append("X-Trade-Request: dashboard")
        incoming = "\r\n".join(headers).encode() + b"\r\n\r\n" + body
        outgoing = bytearray()
        sock = SimpleNamespace(makefile=lambda *_: BytesIO(incoming), sendall=outgoing.extend)
        dashboard.Handler(sock, ("127.0.0.1", 12345), None)
        raw_headers, raw_body = bytes(outgoing).split(b"\r\n\r\n", 1)
        status = int(raw_headers.split()[1])
        return status, json.loads(raw_body) if b"application/json" in raw_headers else raw_body

    script = tmp_path / "fake_strategy.py"
    script.write_text(FAKE_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(dashboard, "ROOT", tmp_path)
    monkeypatch.setattr(
        dashboard, "StrategyJobs",
        lambda root, **kwargs: StrategyJobs(
            root, scripts={"rotation": script, "quality": script}, guard_schedule=False),
    )
    monkeypatch.setenv("TRADE_DASHBOARD_USER", "trader")
    monkeypatch.setenv("TRADE_DASHBOARD_PASSWORD", "job-test")
    monkeypatch.delenv("TRADE_DASHBOARD_TAILSCALE_LOGIN", raising=False)
    monkeypatch.setattr(dashboard, "AUTH_DELAY", 0)

    assert http("/api/strategies/jobs", auth=False)[0] == 401
    status, result = http("/api/strategies/jobs")
    assert status == 200
    assert set(result["jobs"]) == {"rotation", "quality"}
    assert result["jobs"]["quality"]["status"] == "idle"
    assert http("/api/strategies/quality/run", payload={}, write_header=False)[0] == 403
    assert http("/api/strategies/core/run", payload={})[0] == 400
    assert http("/api/strategies/quality/run", payload={})[0] == 400
    assert http("/api/strategies/quality/run", payload={"mode": ["publish"]})[0] == 400
    assert http("/api/strategies/rotation/run", payload={"mode": "rank"})[0] == 400
    status, started = http("/api/strategies/quality/run", payload={"mode": "publish"})
    assert status == 202 and started["ok"] is True
    def finished():
        row = http("/api/strategies/jobs")[1]["jobs"]["quality"]
        return row if row["status"] != "running" else None

    done = wait_for(finished)
    assert done["status"] == "success" and done["message"] == "重算不推送"

    assert http("/api/strategies/quality/run", payload={"mode": "rank"})[0] == 202
    def preview_finished():
        row = http("/api/strategies/jobs")[1].get("previews", {}).get("quality", {})
        return row if row.get("status") == "dry_run" else None

    assert wait_for(preview_finished)["message"] == "rank"
    assert http("/api/strategies/jobs")[1]["jobs"]["quality"] == done


def test_manual_publish_rejects_premarket_without_launching_child(tmp_path):
    script = tmp_path / "fake_strategy.py"
    script.write_text(FAKE_SCRIPT, encoding="utf-8")
    jobs = StrategyJobs(tmp_path, scripts={"quality": script},
                        now_fn=lambda: datetime(2026, 12, 31, 8, 50, tzinfo=SHANGHAI))
    with pytest.raises(ScheduleConflict, match="盘中"):
        jobs.start("quality", mode="publish")
    assert jobs.status("quality")["status"] == "idle"


def test_feishu_commands_start_and_report_status(tmp_path):
    from feishu_book import handle_message

    path = tmp_path / "data" / "etf_account.json"
    path.parent.mkdir(parents=True)
    calls = []

    class FakeJobs:
        def __init__(self):
            self.jobs = {
                "quality": {"key": "quality", "label": "质量动量", "status": "success",
                            "message": "报告已生成", "finished_at": "2026-12-16T14:45:00+08:00"},
                "rotation": {"key": "rotation", "label": "跨资产动量", "status": "idle",
                             "message": "尚未运行"},
            }

        def start(self, key, *, trigger="web", trigger_id=None):
            calls.append((key, trigger, trigger_id))
            return {"key": key, "label": "质量动量" if key == "quality" else "跨资产动量",
                    "status": "running", "trigger": trigger, "trigger_id": trigger_id}

        def statuses(self):
            return self.jobs

    def message(text, *, message_id="om_job", open_id="ou_owner"):
        sent = round(datetime(2025, 1, 7, 0, 30, tzinfo=SHANGHAI).timestamp() * 1000)
        return SimpleNamespace(
            sender=SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id=open_id), tenant_key="tenant"),
            message=SimpleNamespace(
                message_id=message_id, create_time=sent, chat_type="p2p",
                message_type="text", content=json.dumps({"text": text}),
            ),
        )

    jobs = FakeJobs()
    options = dict(path=path, allowed_open_id="ou_owner", jobs=jobs)
    assert "已启动质量动量" in handle_message(message("run q"), **options)
    assert "已启动跨资产动量" in handle_message(message("启动 跨资产动量", message_id="om_job2"), **options)
    assert calls[0][0] == "quality" and calls[1][0] == "rotation"
    assert all(trigger == "feishu" and trigger_id for _, trigger, trigger_id in calls)
    assert handle_message(message("run q", open_id="ou_other"), **options) is None
    assert handle_message(message("run"), **options).startswith("请发送 run q")
    status_text = handle_message(message("status"), **options)
    assert "质量动量：成功" in status_text and "跨资产动量：未启动" in status_text
    help_text = handle_message(message("help"), **options)
    assert "run q" in help_text and "status" in help_text


def test_feishu_start_reports_busy_and_schedule_conflict(tmp_path):
    from feishu_book import handle_message

    class BlockedJobs:
        def __init__(self, error):
            self.error = error

        def start(self, key, **_kwargs):
            raise self.error

        def statuses(self):
            return {}

    event = SimpleNamespace(
        sender=SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id="ou_owner"), tenant_key="t"),
        message=SimpleNamespace(
            message_id="om_busy", create_time=0, chat_type="p2p", message_type="text",
            content=json.dumps({"text": "run q"}),
        ),
    )
    for error, expected in (
        (StrategyBusy("已有策略任务正在运行，请等待完成。"), "未启动"),
        (ScheduleConflict("临近 14:40 定时任务窗口，请稍后再启动。"), "未启动"),
    ):
        reply = handle_message(
            event, path=tmp_path / "etf_account.json", allowed_open_id="ou_owner",
            jobs=BlockedJobs(error),
        )
        assert reply.startswith(expected)


def test_quality_entry_skip_writes_result_file(tmp_path, monkeypatch):
    import quality_pool as entry

    result_file = tmp_path / "result.json"
    monkeypatch.setattr(sys, "argv", ["quality_pool.py", "--result-file", str(result_file)])
    monkeypatch.setattr(entry, "is_trading_day", lambda _: False)
    monkeypatch.setattr(entry, "setup_logging", lambda **_: None)
    monkeypatch.setattr(entry, "run", lambda *a, **k: pytest.fail("should skip"))
    assert entry.main() == 0
    payload = json.loads(result_file.read_text(encoding="utf-8"))
    assert payload["status"] == "skipped"
    assert "交易日" in payload["message"]
