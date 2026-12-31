"""Shared strategy job runner for dashboard, Feishu and cron.

The actual strategy scripts stay the single implementation.  This module starts
them in a detached supervisor process for on-demand web/Feishu triggers, or in
the foreground for cron triggers, enforces the shared file locks, and records
status under ``data/strategy_jobs.json``.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, time as dtime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

from src.json_store import locked, save

SHANGHAI = timezone(timedelta(hours=8))
LABELS = {"rotation": "跨资产动量", "quality": "质量动量"}
LOCK_NAMES = {"rotation": "etf-rotation.lock", "quality": "quality-pool.lock"}
SCRIPTS = {"rotation": "etf_rotation.py", "quality": "quality_pool.py"}
LOCK_ORDER = ("rotation", "quality")
RESULT_STATUSES = {"success", "failed", "paused", "skipped", "dry_run"}
SCHEDULE_START = dtime(14, 30)
SCHEDULE_END = dtime(14, 50)
_CLAIM_TIMEOUT = 5.0
_MANUAL_TIMEOUT = 8 * 60  # Protect the 14:40 cron slot even when a preview starts just before 14:30.
PREVIEW_MODES = frozenset({"preview", "rank"})


class StrategyBusy(Exception):
    """Another strategy job (manual or cron) owns the shared locks."""


class ScheduleConflict(Exception):
    """Manual launch would collide with the 14:40 cron window."""


def _now_text() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _jobs_dir(root: Path) -> Path:
    return root / "data" / "strategy_jobs"


def _locks_dir(root: Path) -> Path:
    return root / "data" / "locks"


def _state_path(root: Path) -> Path:
    return root / "data" / "strategy_jobs.json"


def _try_lock_file(path: Path):
    """Return an open locked stream, or None when another process holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            stream.seek(0, 2)
            if stream.tell() == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                stream.close()
                return None
        else:
            import fcntl

            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                stream.close()
                return None
        return stream
    except BaseException:
        stream.close()
        raise


def _release_lock(stream) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_UN)
    finally:
        stream.close()


def _acquire_all_locks(root: Path):
    handles = []
    for key in LOCK_ORDER:
        stream = _try_lock_file(_locks_dir(root) / LOCK_NAMES[key])
        if stream is None:
            for held in handles:
                _release_lock(held)
            return None
        handles.append(stream)
    return handles


def _release_all(handles) -> None:
    for stream in handles:
        _release_lock(stream)


def _write_json_atomic(path: Path, payload: dict, *, compact: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    save(path, payload, compact=compact)


def _read_state(root: Path) -> dict:
    path = _state_path(root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        jobs = raw.get("jobs") if isinstance(raw, dict) else None
        return jobs if isinstance(jobs, dict) else {}
    except (FileNotFoundError, OSError, ValueError):
        return {}


def _update_job(root: Path, key: str, record: dict) -> dict:
    state_path = _state_path(root)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with locked(state_path):
        jobs = _read_state(root)
        jobs[key] = record
        _write_json_atomic(state_path, {"jobs": jobs})
    return record


def _job_slot(key: str, mode: str | None) -> str:
    return f"{key}:preview" if mode in PREVIEW_MODES else key


def _saved_job(stored: dict, key: str, mode: str | None = None) -> dict:
    record = stored.get(_job_slot(key, mode))
    return _idle(key) | (record if isinstance(record, dict) else {})


def _idle(key: str) -> dict:
    return {
        "key": key,
        "label": LABELS[key],
        "status": "idle",
        "message": "尚未运行",
        "trigger": None,
        "trigger_id": None,
        "run_id": None,
        "mode": None,
        "started_at": None,
        "finished_at": None,
        "pid": None,
        "exit_code": None,
        "report": None,
    }


def _schedule_conflict(now_fn) -> bool:
    now = now_fn()
    if now.tzinfo is not None:
        now = now.astimezone(SHANGHAI)
    return now.weekday() < 5 and SCHEDULE_START <= now.time() < SCHEDULE_END


def manual_publish_block(now: datetime, *, protect_cron: bool = True) -> str | None:
    if now.tzinfo is not None:
        now = now.astimezone(SHANGHAI)
    if protect_cron and _schedule_conflict(lambda: now):
        return "临近 14:40 定时任务窗口，暂不能手动重算。"
    t = now.time()
    if now.weekday() >= 5 or not (dtime(9, 30) <= t < dtime(11, 30) or dtime(13) <= t < dtime(15)):
        return "正式重算仅在交易日盘中开放；可先用只读预览。"
    return None


def require_manual_market(day: date, *, publishing: bool = False) -> None:
    from src.trading_calendar import get_trading_dates

    now = datetime.now(SHANGHAI)
    if now.date() != day:
        raise ScheduleConflict("交易日期已变化，未更新正式建议。")
    block = manual_publish_block(now, protect_cron=not publishing)
    if block:
        raise ScheduleConflict(block)
    if not publishing and day not in get_trading_dates(day, day):
        raise ScheduleConflict("交易日历未确认今日开市，未更新正式建议。")


def preview_day(now: datetime) -> date:
    from src.trading_calendar import get_trading_dates

    if now.tzinfo is not None:
        now = now.astimezone(SHANGHAI)
    start = now.date() + timedelta(days=now.time() >= dtime(15))
    days = get_trading_dates(start, start + timedelta(days=30))
    if not days:
        raise ValueError("无法确认目标交易日，未运行预览。")
    return days[0]


def _child_env(root: Path) -> dict[str, str]:
    env = os.environ.copy()
    code_root = Path(__file__).resolve().parent.parent
    python_path = env.get("PYTHONPATH", "")
    parts = [str(code_root), str(root)]
    if python_path:
        parts.append(python_path)
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(parts))
    return env


def _trigger_log(root: Path, key: str) -> Path:
    return root / "logs" / f"strategy_trigger_{key}.log"


def _append_trigger_log(root: Path, key: str, text: str) -> None:
    log_path = _trigger_log(root, key)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as stream:
        stream.write(text)
        if not text.endswith("\n"):
            stream.write("\n")


def _record_failure(root: Path, key: str, error: Exception, *, mode: str | None = None) -> None:
    try:
        current = _saved_job(_read_state(root), key, mode)
        current["mode"] = mode
        current.update(
            status="failed",
            message=f"任务启动失败：{error}",
            finished_at=_now_text(),
        )
        _update_job(root, _job_slot(key, mode), current)
    except Exception:
        pass


def _run_locked(
    root: Path,
    key: str,
    trigger: str,
    trigger_id: str | None,
    script: Path,
    *,
    on_started=None,
    mode: str | None = None,
) -> tuple[int, str]:
    """Run one strategy script while the caller holds the shared locks."""
    started_at = _now_text()
    slot = _job_slot(key, mode)
    run_id = uuid4().hex
    record = {
        **_idle(key),
        "status": "running",
        "message": f"{LABELS[key]}正在运行",
        "trigger": trigger,
        "trigger_id": trigger_id or None,
        "run_id": run_id,
        "mode": mode,
        "started_at": started_at,
        "finished_at": None,
        "pid": None,
        "exit_code": None,
        "report": None,
    }
    _update_job(root, slot, record)
    if on_started is not None:
        on_started()

    result_file = _jobs_dir(root) / f"result-{key}-{run_id}.json"
    log_path = _trigger_log(root, key)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, str(script), "--result-file", str(result_file)]
    if mode in PREVIEW_MODES:
        command += ["--preview", mode]
    elif mode == "publish":
        command += ["--manual-recalculate", "--no-notify"]
    elif trigger == "cron" and key == "quality":
        command.append("--recalculate")
    exit_code = 1
    timed_out = False
    result: dict = {}
    with log_path.open("ab") as log:
        child = subprocess.Popen(
            command,
            cwd=str(root),
            env=_child_env(root),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        record["pid"] = child.pid
        _update_job(root, slot, record)
        try:
            exit_code = child.wait(timeout=_MANUAL_TIMEOUT if mode else None)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
    try:
        raw = json.loads(result_file.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            result = raw
    except (FileNotFoundError, OSError, ValueError):
        result = {}
    finally:
        try:
            result_file.unlink(missing_ok=True)
        except OSError:
            pass

    status = result.get("status") if result.get("status") in RESULT_STATUSES else "failed"
    if exit_code != 0:
        status = "failed"
    if timed_out:
        message = "只读预览超时，未写入正式建议。" if mode in PREVIEW_MODES else "重算超时，请核对正式建议状态。"
    elif not result and exit_code == 0:
        message = "进程退出但未返回结果，请检查运行日志。"
    elif exit_code != 0 and result.get("status") != "failed":
        message = f"任务异常退出（退出码 {exit_code}）"
    else:
        message = result.get("message") or (
            "报告已生成" if status == "success" else f"任务退出码 {exit_code}"
        )
    record.update(
        status=status,
        message=message,
        finished_at=_now_text(),
        exit_code=exit_code,
        report=result.get("report") if not timed_out else None,
    )
    _update_job(root, slot, record)
    return exit_code or int(status == "failed"), status


class StrategyJobs:
    def __init__(
        self,
        root: Path | str,
        *,
        scripts: dict[str, str | Path] | None = None,
        now_fn=None,
        guard_schedule: bool = True,
    ) -> None:
        self.root = Path(root).resolve()
        self._scripts = {key: Path(value) for key, value in (scripts or {}).items()}
        self.now_fn = now_fn or (lambda: datetime.now(SHANGHAI))
        self.guard_schedule = guard_schedule

    def _script_for(self, key: str) -> Path:
        override = self._scripts.get(key)
        return override if override is not None else self.root / SCRIPTS[key]

    def statuses(self) -> dict[str, dict]:
        stored = _read_state(self.root)
        return {key: _saved_job(stored, key) for key in LABELS}

    def dashboard_state(self) -> dict:
        stored = _read_state(self.root)
        now = self.now_fn()
        return {
            "jobs": {key: _saved_job(stored, key) for key in LABELS},
            "previews": {key: _saved_job(stored, key, "preview") for key in LABELS},
            "publish_block": manual_publish_block(now) if self.guard_schedule else None,
            "manual_block": "14:40 定时任务保护时段，暂不能手动启动。"
                            if self.guard_schedule and _schedule_conflict(lambda: now) else None,
        }

    def status(self, key: str, mode: str | None = None) -> dict:
        self._validate_key(key)
        return _saved_job(_read_state(self.root), key, mode)

    @contextmanager
    def delivery_guard(self):
        if self.guard_schedule and _schedule_conflict(self.now_fn):
            raise ScheduleConflict("临近定时任务窗口，请稍后处理结果。")
        handles = _acquire_all_locks(self.root)
        if handles is None:
            raise StrategyBusy("已有策略任务正在运行，请等待完成。")
        try:
            yield
        finally:
            _release_all(handles)

    def _validate_key(self, key: str) -> None:
        if key not in LABELS:
            raise ValueError("未知策略任务。")

    def start(
        self,
        key: str,
        *,
        trigger: str = "web",
        trigger_id: str | None = None,
        mode: str | None = None,
    ) -> dict:
        self._validate_key(key)
        if trigger not in {"web", "feishu"}:
            raise ValueError("无效的触发来源。")
        if mode is not None and (mode not in ("preview", "rank", "publish") or (mode == "rank" and key != "quality")):
            raise ValueError("不支持的策略运行方式。")
        if mode == "publish" and self.guard_schedule and (block := manual_publish_block(self.now_fn())):
            raise ScheduleConflict(block)
        slot = _job_slot(key, mode)
        self.root.mkdir(parents=True, exist_ok=True)
        _jobs_dir(self.root).mkdir(parents=True, exist_ok=True)
        if trigger_id:
            current = _read_state(self.root).get(slot)
            if isinstance(current, dict) and current.get("trigger_id") == trigger_id:
                duplicate = dict(_idle(key))
                duplicate.update(current)
                duplicate["duplicate"] = True
                return duplicate
        if self.guard_schedule and _schedule_conflict(self.now_fn):
            raise ScheduleConflict("临近 14:40 定时任务窗口，请稍后再启动。")

        script = self._script_for(key)
        if not script.is_file():
            raise RuntimeError("策略脚本不存在：" + str(script))

        claim = _jobs_dir(self.root) / f"claim-{uuid4().hex}.json"
        command = [
            sys.executable,
            "-m",
            "src.strategy_jobs",
            "_supervise",
            str(self.root),
            key,
            trigger,
            str(claim),
            str(script),
            trigger_id or "",
            mode or "",
        ]
        kwargs = {
            "cwd": str(self.root),
            "env": _child_env(self.root),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        process = subprocess.Popen(command, **kwargs)
        deadline = time.monotonic() + _CLAIM_TIMEOUT
        outcome = None
        while time.monotonic() < deadline:
            try:
                outcome = json.loads(claim.read_text(encoding="utf-8"))
                break
            except (FileNotFoundError, OSError, ValueError):
                if process.poll() is not None:
                    try:
                        outcome = json.loads(claim.read_text(encoding="utf-8"))
                    except (FileNotFoundError, OSError, ValueError):
                        outcome = {"state": "error", "message": "任务启动器异常退出。"}
                    break
                time.sleep(0.02)
        try:
            claim.unlink(missing_ok=True)
        except OSError:
            pass
        if outcome is None:
            raise RuntimeError("启动任务超时，请稍后查看任务状态。")
        if outcome.get("state") == "busy":
            raise StrategyBusy("已有策略任务正在运行，请等待完成。")
        if outcome.get("state") == "duplicate":
            duplicate = self.status(key, mode)
            duplicate["duplicate"] = True
            return duplicate
        if outcome.get("state") != "started":
            raise RuntimeError(outcome.get("message") or "无法启动策略任务。")
        return self.status(key, mode)


def run_cron_job(
    root: Path | str,
    key: str,
    *,
    script: Path | str | None = None,
) -> int:
    """Foreground cron entry: acquire shared locks, run once, update status."""
    root = Path(root).resolve()
    if key not in LABELS:
        raise ValueError("未知策略任务。")
    target = Path(script) if script is not None else root / SCRIPTS[key]
    if not target.is_file():
        error = FileNotFoundError(f"策略脚本不存在：{target}")
        _append_trigger_log(root, key, f"无法启动：{error}")
        _record_failure(root, key, error)
        return 1
    _jobs_dir(root).mkdir(parents=True, exist_ok=True)
    handles = _acquire_all_locks(root)
    if handles is None:
        _append_trigger_log(root, key, f"{_now_text()} 跳过：已有策略任务正在运行")
        return 0
    try:
        try:
            exit_code, _ = _run_locked(root, key, "cron", None, target)
            return exit_code
        except Exception as error:
            _append_trigger_log(root, key, f"{_now_text()} 运行失败：{error}")
            _record_failure(root, key, error)
            return 1
    finally:
        _release_all(handles)


def _write_claim(path: Path, payload: dict) -> None:
    _write_json_atomic(path, payload, compact=True)


def _supervise(root: Path, key: str, trigger: str, claim: Path, script: Path, trigger_id: str,
               mode: str | None = None) -> int:
    handles = _acquire_all_locks(root)
    if handles is None:
        _write_claim(claim, {"state": "busy"})
        return 0
    try:
        if trigger_id:
            current = _read_state(root).get(_job_slot(key, mode))
            if isinstance(current, dict) and current.get("trigger_id") == trigger_id:
                _write_claim(claim, {"state": "duplicate"})
                return 0
        try:
            _run_locked(
                root,
                key,
                trigger,
                trigger_id,
                script,
                on_started=lambda: _write_claim(claim, {"state": "started"}),
                mode=mode,
            )
            return 0
        except Exception as error:  # pragma: no cover - last-resort status write
            _record_failure(root, key, error, mode=mode)
            return 1
    finally:
        _release_all(handles)


def _main(argv: list[str]) -> int:
    if argv and argv[0] == "run":
        if len(argv) < 2:
            return 2
        key = argv[1]
        trigger = "cron"
        if len(argv) == 4 and argv[2] == "--trigger":
            trigger = argv[3]
        elif len(argv) != 2:
            return 2
        if key not in LABELS or trigger != "cron":
            return 2
        return run_cron_job(Path.cwd(), key)
    if len(argv) >= 2 and argv[0] == "_supervise":
        if len(argv) < 6:
            return 2
        root = Path(argv[1]).resolve()
        key, trigger, claim_raw, script_raw = argv[2], argv[3], argv[4], argv[5]
        trigger_id = argv[6] if len(argv) > 6 else ""
        if key not in LABELS:
            return 2
        return _supervise(
            root,
            key,
            trigger,
            Path(claim_raw),
            Path(script_raw),
            trigger_id,
            (argv[7] or None) if len(argv) > 7 else None,
        )
    return 2


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
