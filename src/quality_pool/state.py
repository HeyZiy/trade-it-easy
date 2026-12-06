# -*- coding: utf-8 -*-
"""每日名单、失败恢复标记与未完成退出队列的持久化。"""

from __future__ import annotations


def empty_state() -> dict:
    return restore({})


def restore(raw: dict) -> dict:
    return {
        "pending_plan": raw.get("pending_plan"),
        "exit_queue": dict(raw.get("exit_queue") or {}),
        "signal_retry": raw.get("signal_retry", False),
        "last_signal_date": raw.get("last_signal_date"),
    }
