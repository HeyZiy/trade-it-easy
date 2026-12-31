# -*- coding: utf-8 -*-
"""妙想自选股全量镜像同步（基于东方财富通行证自选股接口）。"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import logging
import os
import time
from typing import Iterable

import requests

logger = logging.getLogger(__name__)

QUERY_URL = "https://mkapi2.dfcfs.com/finskillshub/api/claw/self-select/get"
MANAGE_URL = "https://mkapi2.dfcfs.com/finskillshub/api/claw/self-select/manage"
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 25.0
TOTAL_TIMEOUT = 120.0
BATCH_SIZE = 20
QUOTA_EXCEEDED_CODE = 113


@dataclass(frozen=True, slots=True)
class SyncResult:
    status: str  # "ok" | "skipped" | "partial" | "failed"
    target_count: int = 0
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    failed_add: tuple[str, ...] = ()
    failed_remove: tuple[str, ...] = ()
    error: str | None = None

    def summary(self) -> str:
        if self.status == "skipped":
            return f"已跳过：{self.error or '未执行'}"
        if self.status == "failed" and not (self.added or self.removed):
            return f"同步失败：{self.error or '未知错误'}"
        parts = [
            f"目标 {self.target_count} 只",
            f"新增 {len(self.added)}",
            f"删除 {len(self.removed)}",
        ]
        if self.failed_add or self.failed_remove:
            parts.append(f"失败 新增 {len(self.failed_add)} / 删除 {len(self.failed_remove)}")
        label = "同步完成" if self.status == "ok" else "部分同步" if self.status == "partial" else "同步失败"
        text = f"{label}（{'，'.join(parts)}）"
        if self.error:
            text += f"：{self.error}"
        return text


def _normalize_code(raw: object) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip().split(".")[0].strip()
    return text or None


def _dedupe(codes: Iterable[object]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in codes:
        code = _normalize_code(raw)
        if code and code not in seen:
            seen.add(code)
            result.append(code)
    return result


def _parse_int(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _is_api_ok(payload: object) -> tuple[bool, int | None, str]:
    if not isinstance(payload, dict):
        return False, None, "响应格式不是 JSON 对象"
    status = payload.get("status")
    code = payload.get("code")
    message = str(payload.get("message") or "未知错误").strip()
    code_int = _parse_int(code)
    status_int = _parse_int(status)
    if (status_int is not None and status_int != 0) or (code_int is not None and code_int != 0):
        return False, code_int, message
    if status_int != 0 and code_int != 0:
        return False, code_int, "响应缺少成功状态码"
    return True, code_int, message


def _parse_current_codes(payload: dict) -> list[str]:
    ok, code_int, message = _is_api_ok(payload)
    if not ok:
        prefix = f"code={code_int} " if code_int is not None else ""
        raise RuntimeError(f"查询自选股失败：{prefix}{message}")
    data = payload.get("data")
    all_results = data.get("allResults") if isinstance(data, dict) else None
    result = all_results.get("result") if isinstance(all_results, dict) else None
    if not isinstance(result, dict):
        raise RuntimeError("查询自选股响应缺少 result 字段")
    data_list = result.get("dataList")
    if not isinstance(data_list, list):
        raise RuntimeError("查询自选股响应缺少 dataList 字段")
    for field in ("totalRecordCount", "total"):
        expected = _parse_int(result.get(field))
        if expected is not None and len(data_list) < expected:
            raise RuntimeError(
                f"自选股列表返回不完整（{len(data_list)}/{expected}），已中止镜像同步"
            )
    codes: list[str] = []
    seen: set[str] = set()
    for row in data_list:
        if not isinstance(row, dict):
            raise RuntimeError("自选股列表包含无效记录，已中止镜像同步")
        code = _normalize_code(row.get("SECURITY_CODE"))
        if not code:
            raise RuntimeError("自选股列表包含缺失代码的记录，已中止镜像同步")
        if code not in seen:
            seen.add(code)
            codes.append(code)
    return codes


def _request_timeout(deadline: float | None) -> tuple[float, float]:
    if deadline is None:
        return (CONNECT_TIMEOUT, READ_TIMEOUT)
    remaining = deadline - time.monotonic()
    if remaining <= 0.05:
        raise TimeoutError("妙想自选股同步总时限用尽")
    return (min(CONNECT_TIMEOUT, remaining), min(READ_TIMEOUT, remaining))


def fetch_watchlist(
    apikey: str,
    *,
    session: requests.Session | None = None,
    timeout: tuple[float, float] = (CONNECT_TIMEOUT, READ_TIMEOUT),
) -> list[str]:
    """读取当前东方财富自选股全部代码。"""
    headers = {"Content-Type": "application/json", "apikey": apikey}
    if session is None:
        with requests.Session() as own_session:
            response = own_session.post(QUERY_URL, headers=headers, json={}, timeout=timeout)
    else:
        response = session.post(QUERY_URL, headers=headers, json={}, timeout=timeout)
    response.raise_for_status()
    return _parse_current_codes(response.json())


def manage_watchlist(
    apikey: str,
    query: str,
    *,
    session: requests.Session | None = None,
    timeout: tuple[float, float] = (CONNECT_TIMEOUT, READ_TIMEOUT),
) -> dict:
    """调用妙想自然语言自选股管理接口。"""
    headers = {"Content-Type": "application/json", "apikey": apikey}
    if session is None:
        with requests.Session() as own_session:
            response = own_session.post(MANAGE_URL, headers=headers, json={"query": query}, timeout=timeout)
    else:
        response = session.post(MANAGE_URL, headers=headers, json={"query": query}, timeout=timeout)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("管理接口响应格式不是 JSON 对象")
    return payload


def _resolve_apikey(explicit: str | None) -> str | None:
    raw = explicit if explicit is not None else (os.getenv("MX_APIKEY") or os.getenv("MX_API_KEY") or "")
    return raw.strip() or None


def _build_query(action: str, codes: list[str]) -> str:
    joined = "、".join(codes)
    if action == "add":
        return f"把{joined}添加到我的自选股列表"
    return f"把{joined}从我的自选股列表删除"


def _chunked(items: list[str], size: int) -> list[list[str]]:
    return [items[i:i + size] for i in range(0, len(items), size)]


class WatchlistChanged(RuntimeError):
    """The approved delta no longer matches the remote list or target."""


def _watchlist_delta(current: list[str], target: list[str]) -> dict:
    have, want = set(current), set(target)
    revision = sha256(json.dumps([sorted(have), sorted(want)]).encode('utf-8')).hexdigest()
    return {"add": [c for c in target if c not in have],
            "remove": [c for c in current if c not in want], "revision": revision}


def preview_watchlist(target_codes: Iterable[str], *, apikey: str | None = None,
                      session: requests.Session | None = None) -> dict:
    key = _resolve_apikey(apikey)
    if not key:
        raise ValueError("未配置妙想自选股访问凭证。")
    return _watchlist_delta(fetch_watchlist(key, session=session), _dedupe(target_codes))


def sync_watchlist(
    target_codes: Iterable[str],
    *,
    apikey: str | None = None,
    session: requests.Session | None = None,
    total_timeout: float = TOTAL_TIMEOUT,
    batch_size: int = BATCH_SIZE,
    expected_revision: str | None = None,
) -> SyncResult:
    """将妙想自选股全量镜像同步为 target_codes（批量先增后删，完成后回查校验）。"""
    if batch_size < 1:
        raise ValueError("batch_size 必须 >= 1")
    key = _resolve_apikey(apikey)
    if not key:
        return SyncResult(status="skipped", error="未配置 MX_APIKEY")

    target = _dedupe(target_codes)
    target_set = set(target)
    deadline = time.monotonic() + max(0.0, total_timeout)

    def _run(active_session: requests.Session) -> SyncResult:
        try:
            current = fetch_watchlist(key, session=active_session, timeout=_request_timeout(deadline))
        except (requests.RequestException, ValueError, RuntimeError, TimeoutError) as exc:
            logger.warning("妙想自选股查询失败：%s", exc)
            return SyncResult(status="failed", target_count=len(target), error=str(exc))

        delta = _watchlist_delta(current, target)
        if expected_revision is not None and delta["revision"] != expected_revision:
            raise WatchlistChanged("自选股或目标名单已变化，请重新预览增删。")
        to_add, to_remove = delta["add"], delta["remove"]
        if not to_add and not to_remove:
            return SyncResult(status="ok", target_count=len(target))

        added: list[str] = []
        removed: list[str] = []
        failed_add: list[str] = []
        failed_remove: list[str] = []
        errors: list[str] = []
        any_ok = False
        stopped_early = False

        # 先增后删、按批提交：减少接口调用次数；若中途触发配额或超时，避免先清空自选股。
        ops = [("add", chunk) for chunk in _chunked(to_add, batch_size)]
        first_removal = len(ops)
        ops += [("remove", chunk) for chunk in _chunked(to_remove, batch_size)]
        for idx, (action, chunk) in enumerate(ops):
            if expected_revision is not None and to_add and idx == first_removal:
                try:
                    verified = set(fetch_watchlist(key, session=active_session, timeout=_request_timeout(deadline)))
                except (requests.RequestException, ValueError, RuntimeError, TimeoutError):
                    errors.append("新增标的无法回查，未执行删除")
                    failed_remove = to_remove
                    stopped_early = True
                    break
                added = [code for code in to_add if code in verified]
                failed_add = [code for code in to_add if code not in verified]
                if failed_add:
                    errors.append("新增未全部生效，未执行删除")
                    failed_remove = to_remove
                    stopped_early = True
                    break
            query = _build_query(action, chunk)
            try:
                payload = manage_watchlist(
                    key, query, session=active_session, timeout=_request_timeout(deadline)
                )
                ok, code_int, message = _is_api_ok(payload)
            except TimeoutError as exc:
                errors.append(str(exc))
                stopped_early = True
                for rem_action, rem_chunk in ops[idx:]:
                    (failed_add if rem_action == "add" else failed_remove).extend(rem_chunk)
                break
            except (requests.RequestException, ValueError, RuntimeError) as exc:
                ok, code_int, message = False, None, str(exc)

            if ok:
                any_ok = True
                (added if action == "add" else removed).extend(chunk)
                continue

            (failed_add if action == "add" else failed_remove).extend(chunk)
            label = "、".join(chunk)
            errors.append(f"{label} {message}")
            if code_int == QUOTA_EXCEEDED_CODE:
                stopped_early = True
                for rem_action, rem_chunk in ops[idx + 1:]:
                    (failed_add if rem_action == "add" else failed_remove).extend(rem_chunk)
                errors = [f"今日调用次数已达上限：{message}"]
                break

        # 只要有成功批且未因超时/配额中止，回查一次以确认自然语言批量指令的实际生效结果。
        if any_ok and not stopped_early:
            try:
                after_set = set(
                    fetch_watchlist(key, session=active_session, timeout=_request_timeout(deadline))
                )
            except (requests.RequestException, ValueError, RuntimeError, TimeoutError) as exc:
                errors.append(f"回查校验失败：{exc}")
            else:
                added = [code for code in to_add if code in after_set]
                failed_add = [code for code in to_add if code not in after_set]
                removed = [code for code in to_remove if code not in after_set]
                failed_remove = [code for code in to_remove if code in after_set]
                if not errors:
                    if failed_add or failed_remove:
                        errors.append("回查发现部分标的未生效")
                    elif expected_revision is not None and after_set != target_set:
                        errors.append("回查发现同步结果与目标名单不一致")

        has_success = bool(added or removed)
        has_failure = bool(failed_add or failed_remove)
        if not has_failure and not errors:
            status = "ok"
        elif has_success:
            status = "partial"
        else:
            status = "failed"
        error_text = "；".join(dict.fromkeys(errors))[:300] if errors else None
        return SyncResult(
            status=status,
            target_count=len(target),
            added=tuple(added),
            removed=tuple(removed),
            failed_add=tuple(failed_add),
            failed_remove=tuple(failed_remove),
            error=error_text,
        )

    if session is not None:
        return _run(session)
    with requests.Session() as own_session:
        return _run(own_session)
