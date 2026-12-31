# -*- coding: utf-8 -*-
"""验证妙想自选股镜像同步及质量动量账户版结束后的触发边界。"""

from datetime import date
from types import SimpleNamespace

import pytest
import requests

from src import account_advice, mx_zixuan
from src.portfolio_ledger import FixedClock, PortfolioLedger, build_production_adapters
from src.portfolio_ledger._store import read_ledger_raw
from src.quality_pool import feeds
from test_quality_pool_state import _patch_execute_data, _patch_signal_data, env

DAY = date(2026, 10, 2)
_REAL_SYNC = mx_zixuan.sync_watchlist


class _Response:
    def __init__(self, payload, *, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _FakeSession:
    def __init__(self, get_response, manage_handler=None, *, after_response=None):
        self.get_response = get_response
        self.after_response = after_response
        self.get_count = 0
        self.manage_handler = manage_handler or (lambda query: _Response({"status": 0, "code": 0, "message": "OK"}))
        self.calls = []

    def post(self, url, *, headers, json, timeout):
        assert headers["apikey"] == "test-key"
        self.calls.append((url, json))
        if url == mx_zixuan.QUERY_URL:
            self.get_count += 1
            resp = self.get_response if self.get_count == 1 or self.after_response is None else self.after_response
            if isinstance(resp, Exception):
                raise resp
            return resp
        assert url == mx_zixuan.MANAGE_URL
        return self.manage_handler(json["query"])


def _query_payload(codes, *, total=None, total_record_count=None, status=0, code=0, message="OK"):
    rows = [{"SECURITY_CODE": c} for c in codes]
    result = {"dataList": rows}
    if total is not None:
        result["total"] = total
    if total_record_count is not None:
        result["totalRecordCount"] = total_record_count
    return {
        "status": status,
        "code": code,
        "message": message,
        "data": {"allResults": {"result": result}},
    }


def test_sync_skips_without_apikey(monkeypatch):
    monkeypatch.delenv("MX_APIKEY", raising=False)
    monkeypatch.delenv("MX_API_KEY", raising=False)
    result = _REAL_SYNC(["600001"])
    assert result.status == "skipped"
    assert "MX_APIKEY" in result.summary()


def test_sync_mirrors_adds_before_removes_and_keeps_overlap():
    session = _FakeSession(
        _Response(_query_payload(["600001", "600002", "600003"], total=3, total_record_count=3)),
        after_response=_Response(_query_payload(["600004", "600002", "600005"], total=3, total_record_count=3)),
    )
    result = _REAL_SYNC(["600004.SH", "600002", "600005", "600002"], apikey="test-key", session=session)
    assert result.status == "ok"
    assert result.target_count == 3
    assert result.added == ("600004", "600005")
    assert result.removed == ("600001", "600003")
    manage_queries = [body["query"] for url, body in session.calls if url == mx_zixuan.MANAGE_URL]
    assert manage_queries == [
        "把600004、600005添加到我的自选股列表",
        "把600001、600003从我的自选股列表删除",
    ]
    assert session.get_count == 2


def test_manual_sync_checks_exact_preview_against_latest_remote_list():
    original = _FakeSession(_Response(_query_payload(["600001", "600002"], total=2)))
    plan = mx_zixuan.preview_watchlist(["600002", "600003"], apikey="test-key", session=original)
    assert plan["add"] == ["600003"] and plan["remove"] == ["600001"]
    assert [url for url, _ in original.calls] == [mx_zixuan.QUERY_URL]

    changed = _FakeSession(_Response(_query_payload(["600001", "600002", "600004"], total=3)))
    with pytest.raises(mx_zixuan.WatchlistChanged, match="重新预览"):
        _REAL_SYNC(["600002", "600003"], apikey="test-key", session=changed, expected_revision=plan["revision"])
    assert [url for url, _ in changed.calls] == [mx_zixuan.QUERY_URL]


def test_manual_sync_never_deletes_when_additions_are_not_verified():
    original = _Response(_query_payload(["600001", "600002"], total=2))
    session = _FakeSession(original, after_response=original)
    plan = mx_zixuan.preview_watchlist(["600002", "600003"], apikey="test-key", session=session)

    result = _REAL_SYNC(["600002", "600003"], apikey="test-key", session=session, expected_revision=plan["revision"])

    assert result.status == "failed" and result.failed_add == ("600003",) and not result.removed
    assert [body["query"] for url, body in session.calls if url == mx_zixuan.MANAGE_URL] == [
        "把600003添加到我的自选股列表",
    ]
    assert session.get_count == 3


def test_sync_chunks_large_diffs_by_batch_size():
    session = _FakeSession(
        _Response(_query_payload(["600001", "600002", "600003"], total=3, total_record_count=3)),
        after_response=_Response(_query_payload(["600004", "600005", "600006", "600007", "600008"], total=5, total_record_count=5)),
    )
    result = _REAL_SYNC(
        ["600004", "600005", "600006", "600007", "600008"],
        apikey="test-key",
        session=session,
        batch_size=2,
    )
    assert result.status == "ok"
    manage_queries = [body["query"] for url, body in session.calls if url == mx_zixuan.MANAGE_URL]
    assert manage_queries == [
        "把600004、600005添加到我的自选股列表",
        "把600006、600007添加到我的自选股列表",
        "把600008添加到我的自选股列表",
        "把600001、600002从我的自选股列表删除",
        "把600003从我的自选股列表删除",
    ]


def test_sync_verify_catches_silent_partial_drop():
    session = _FakeSession(
        _Response(_query_payload(["600001", "600002"], total=2, total_record_count=2)),
        # manage 返回成功，但回查发现 600005 未加上、600001 未删掉。
        after_response=_Response(_query_payload(["600001", "600004"], total=2, total_record_count=2)),
    )
    result = _REAL_SYNC(["600004", "600005"], apikey="test-key", session=session)
    assert result.status == "partial"
    assert result.added == ("600004",)
    assert result.failed_add == ("600005",)
    assert result.removed == ("600002",)
    assert result.failed_remove == ("600001",)
    assert "回查发现部分标的未生效" in (result.error or "")


def test_sync_verify_failure_marks_partial():
    session = _FakeSession(
        _Response(_query_payload(["600001"], total=1, total_record_count=1)),
        after_response=requests.ConnectionError("verify down"),
    )
    result = _REAL_SYNC(["600002"], apikey="test-key", session=session)
    assert result.status == "partial"
    assert "回查校验失败" in (result.error or "")


def test_sync_noop_when_already_matching():
    session = _FakeSession(_Response(_query_payload(["600001", "000001"], total=2, total_record_count=2)))
    result = _REAL_SYNC(["000001", "600001"], apikey="test-key", session=session)
    assert result.status == "ok"
    assert result.added == () and result.removed == ()
    assert [url for url, _ in session.calls] == [mx_zixuan.QUERY_URL]


def test_sync_empty_target_removes_all():
    session = _FakeSession(
        _Response(_query_payload(["600001", "000001"], total=2, total_record_count=2)),
        after_response=_Response(_query_payload([], total=0, total_record_count=0)),
    )
    result = _REAL_SYNC([], apikey="test-key", session=session)
    assert result.status == "ok"
    assert result.removed == ("600001", "000001")


@pytest.mark.parametrize(
    "bad_response",
    [
        _Response(_query_payload(["600001"], total=2, total_record_count=2)),
        _Response(_query_payload(["600001"], total=1, total_record_count=2)),
        _Response(
            {
                "status": 0,
                "code": 0,
                "data": {"allResults": {"result": {"dataList": [{"SECURITY_CODE": ""}]}}},
            }
        ),
        _Response(_query_payload([], status=1, code=401, message="API密钥不存在")),
        requests.ConnectionError("network down"),
        _Response(ValueError("bad json")),
    ],
)
def test_sync_aborts_without_mutations_when_query_is_incomplete_or_fails(bad_response):
    session = _FakeSession(bad_response)
    result = _REAL_SYNC(["600002"], apikey="test-key", session=session)
    assert result.status == "failed"
    assert not any(url == mx_zixuan.MANAGE_URL for url, _ in session.calls)


def test_sync_stops_immediately_on_quota_exceeded():
    def handle(query):
        if "600005" in query:
            return _Response({"status": 1, "code": 113, "message": "今日调用次数已达上限"})
        return _Response({"status": 0, "code": 0, "message": "OK"})

    session = _FakeSession(_Response(_query_payload(["600001", "600002"])), manage_handler=handle)
    result = _REAL_SYNC(["600004", "600005", "600006"], apikey="test-key", session=session, batch_size=1)
    assert result.status == "partial"
    assert result.added == ("600004",)
    assert result.failed_add == ("600005", "600006")
    assert result.failed_remove == ("600001", "600002")
    assert "今日调用次数已达上限" in (result.error or "")
    manage_queries = [body["query"] for url, body in session.calls if url == mx_zixuan.MANAGE_URL]
    assert len(manage_queries) == 2
    assert session.get_count == 1


def test_sync_reports_partial_failure():
    def handle(query):
        if "600001" in query:
            return _Response({"status": 1, "code": 500, "message": "服务繁忙"})
        return _Response({"status": 0, "code": 0, "message": "OK"})

    session = _FakeSession(
        _Response(_query_payload(["600001"])),
        manage_handler=handle,
        after_response=_Response(_query_payload(["600001", "600002"], total=2, total_record_count=2)),
    )
    result = _REAL_SYNC(["600002"], apikey="test-key", session=session)
    assert result.status == "partial"
    assert result.added == ("600002",)
    assert result.failed_remove == ("600001",)


class _CloseFeed:
    def __init__(self, prices):
        self._prices = prices

    def close_prices(self, codes, asof):
        return self._prices


@pytest.fixture
def account(env, tmp_path):
    env.setattr("src.portfolio_ledger._ports.ShanghaiClock.today", lambda self: DAY)
    path = tmp_path / "data" / "etf_account.json"
    adapters = build_production_adapters(path, clock=FixedClock(DAY), close_prices=_CloseFeed({"510300": 1}))
    ledger = PortfolioLedger.initialize(
        path,
        asof="2026-09-30",
        cash=119000,
        positions=[dict(code="510300", count=1000, price=1, strategy="core")],
        budgets={"core": 0.83, "rotation": 0.07, "quality": 0.1},
        cash_allocations={"core": 100000, "rotation": 7000, "quality": 12000},
        adapters=adapters,
    )
    ledger.reconcile({"close"}, asof="2026-10-01")
    _patch_signal_data(env, universe={"600001", "600002"})
    _patch_execute_data(env, {"600001": 10, "600002": 20})
    return path


def test_quality_entry_syncs_only_on_non_dry_run_success_and_reuses_snapshot(account, env):
    import quality_pool as entry

    env.setattr("src.portfolio_ledger._store.DEFAULT_PATH", account)
    env.setattr("src.portfolio_ledger._ledger.DEFAULT_PATH", account)
    env.setattr("src.portfolio_ledger.DEFAULT_PATH", account)
    env.chdir(account.parent.parent)
    synced = []
    notices = []
    env.setattr(entry, "notify", notices.append)
    env.setattr(
        "src.mx_zixuan.sync_watchlist",
        lambda codes, **kwargs: (synced.append(tuple(codes)), mx_zixuan.SyncResult(status="ok", target_count=len(codes), added=tuple(codes)))[1],
    )

    entry.run(DAY, dry_run=True)
    assert synced == []

    report = entry.run(DAY)
    assert synced == [("600001", "600002")]
    assert read_ledger_raw(account)["quality_state"]["watchlist_snapshot"] == {
        "date": DAY.isoformat(),
        "codes": ["600001", "600002"],
    }
    assert "## 自选股同步" in report
    assert "## 自选股同步" in notices[-1]

    # 同日重跑继续使用当日 watchlist_snapshot（幂等差异同步，支持首次同步失败后重试）。
    entry.run(DAY)
    assert synced == [("600001", "600002"), ("600001", "600002")]
    assert "复用" in entry._last_run_result["message"]


def test_quality_entry_keeps_success_status_when_mx_sync_fails(account, env):
    import quality_pool as entry

    env.setattr("src.portfolio_ledger._store.DEFAULT_PATH", account)
    env.setattr("src.portfolio_ledger._ledger.DEFAULT_PATH", account)
    env.setattr("src.portfolio_ledger.DEFAULT_PATH", account)
    env.chdir(account.parent.parent)
    env.setattr(entry, "notify", lambda text: True)
    env.setattr(
        "src.mx_zixuan.sync_watchlist",
        lambda codes, **kwargs: mx_zixuan.SyncResult(status="failed", target_count=len(codes), error="超时"),
    )

    report = entry.run(DAY)
    assert entry._last_run_result["status"] == "success"
    assert "自选股同步失败：超时" in entry._last_run_result["message"]
    assert "同步失败：超时" in report


def test_entry_error_suppresses_watchlist_codes_and_sync(account, env):
    import quality_pool as entry

    env.setattr("src.portfolio_ledger._store.DEFAULT_PATH", account)
    env.setattr("src.portfolio_ledger._ledger.DEFAULT_PATH", account)
    env.setattr("src.portfolio_ledger.DEFAULT_PATH", account)
    env.chdir(account.parent.parent)
    env.setattr(feeds, "fetch_closes", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("收盘矩阵中断")))
    synced = []
    env.setattr(
        "src.mx_zixuan.sync_watchlist",
        lambda codes, **kwargs: (synced.append(tuple(codes)), mx_zixuan.SyncResult(status="ok"))[1],
    )

    outcome = account_advice.publish_quality_cycle(DAY.isoformat(), path=account)
    assert outcome.watchlist_codes is None
    assert "watchlist_snapshot" not in read_ledger_raw(account)["quality_state"]
    assert synced == []


def test_full_position_day_skips_watchlist_sync(env, tmp_path):
    import quality_pool as entry

    env.setattr("src.portfolio_ledger._ports.ShanghaiClock.today", lambda self: DAY)
    codes = [f"60000{i}" for i in range(1, 7)]
    path = tmp_path / "data" / "etf_account.json"
    adapters = build_production_adapters(
        path,
        clock=FixedClock(DAY),
        close_prices=_CloseFeed(dict.fromkeys(codes, 20)),
    )
    ledger = PortfolioLedger.initialize(
        path,
        asof="2026-09-30",
        cash=5000,
        positions=[dict(code=c, count=1000, price=20, strategy="quality") for c in codes],
        budgets={"quality": 1.0},
        cash_allocations={"quality": 5000},
        adapters=adapters,
    )
    ledger.reconcile({"close"}, asof="2026-10-01")
    _patch_signal_data(env, universe=set(codes))
    _patch_execute_data(env, dict.fromkeys(codes, 20))

    env.setattr("src.portfolio_ledger._store.DEFAULT_PATH", path)
    env.setattr("src.portfolio_ledger._ledger.DEFAULT_PATH", path)
    env.setattr("src.portfolio_ledger.DEFAULT_PATH", path)
    env.chdir(tmp_path)
    env.setattr(entry, "notify", lambda text: True)
    synced = []
    env.setattr(
        "src.mx_zixuan.sync_watchlist",
        lambda codes, **kwargs: (synced.append(tuple(codes)), mx_zixuan.SyncResult(status="ok"))[1],
    )

    outcome = account_advice.publish_quality_cycle(DAY.isoformat(), path=path)
    assert outcome.watchlist_codes is None
    assert "watchlist_snapshot" not in read_ledger_raw(path)["quality_state"]
    entry.run(DAY)
    assert synced == []


def test_paused_cycle_skips_sync(env, tmp_path):
    import quality_pool as entry

    env.chdir(tmp_path)
    synced = []
    env.setattr(entry, "notify", lambda text: True)
    env.setattr(
        "src.account_advice.publish_quality_cycle",
        lambda day, **kwargs: account_advice.QualityCycleReport(
            advice_text="本轮暂停",
            screening_text=None,
            notify_text="本轮暂停",
            full_text="本轮暂停",
            has_actionable_orders=False,
            watchlist_codes=("600001",),
        ),
    )
    env.setattr(
        "src.mx_zixuan.sync_watchlist",
        lambda codes, **kwargs: (synced.append(tuple(codes)), mx_zixuan.SyncResult(status="ok"))[1],
    )

    entry.run(DAY)
    assert entry._last_run_result["status"] == "paused"
    assert synced == []
