"""看板端点契约：路由清单、写端点请求字段、读端点响应字段与前端端点常量。

快照文件 `snapshots/dashboard_endpoints.json` 记录当前对外契约；改变意图时用
`UPDATE_SNAPSHOTS=1 python -m pytest tests/test_dashboard_routes.py` 重新生成并复核 diff。
"""

import base64
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import socket
import threading
from http.server import ThreadingHTTPServer
import urllib.error
import urllib.request

import pytest

import dashboard
from src.dashboard_quotes import QuoteRefresh
from src.dashboard_timing import TimingReports

SNAPSHOT_PATH = Path(__file__).with_name("snapshots") / "dashboard_endpoints.json"
DASHBOARD_DIR = Path(dashboard.__file__).resolve().parent / "dashboard"
AUTH = {"Authorization": "Basic " + base64.b64encode(b"trader:secret").decode()}


def _check(name, actual):
    """与快照比对；UPDATE_SNAPSHOTS=1 时以实际值重写对应片段。"""
    snapshot = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8")) if SNAPSHOT_PATH.exists() else {}
    if os.environ.get("UPDATE_SNAPSHOTS") == "1":
        snapshot[name] = actual
        SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
        SNAPSHOT_PATH.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return
    assert snapshot.get(name) == actual, f"端点契约快照 {name} 与实现不一致"


def _path_text(route):
    return route.path if isinstance(route.path, str) else route.path.pattern


def inventory():
    """路由表的对外清单：方法、路径、写端点的体积上限与返回形态。"""
    rows = []
    for route in dashboard.ROUTES:
        spec = route.write
        row = {"method": route.method, "path": _path_text(route), "kind": "write" if spec else "action"}
        if spec is not None:
            row.update(limit=spec.limit, wrap="result" if spec.result else "ok", rebuild=spec.rebuild)
        rows.append(row)
    return rows


def test_route_inventory_matches_snapshot():
    _check("routes", inventory())


def test_read_and_write_routes_do_not_collide():
    """同一路径允许 GET 与 POST 并存，但同方法内不得重复声明。"""
    seen = set()
    for route in dashboard.ROUTES:
        key = (route.method, _path_text(route))
        assert key not in seen, f"重复路由 {key}"
        seen.add(key)
    assert {route.method for route in dashboard.ROUTES} == {"GET", "POST"}


class _AnyLedger:
    """账本替身：拦住所有调用，避免契约测试触碰真实数据或联网。"""

    def __init__(self, *args, **kwargs):
        pass

    def __getattr__(self, name):
        return _AnyLedger()

    def __call__(self, *args, **kwargs):
        return _AnyLedger()


class _FieldProbe(dict):
    """记录处理器读过的请求字段名，取值一律为 None。"""

    def __init__(self):
        super().__init__()
        self.read = []

    def get(self, key, default=None):
        self.read.append(key)
        return default

    def __getitem__(self, key):
        self.read.append(key)
        return None


def test_write_endpoints_request_fields(tmp_path, monkeypatch):
    """快照每个写端点路由层读取的请求字段。

    `/api/etf/event`、DCA 与卖出提醒把整个请求体交给账本层解析，路由层不读字段，
    快照里是空列表；这些端点的字段契约由账本层测试覆盖。
    """
    monkeypatch.setattr(dashboard, "PortfolioLedger", _AnyLedger)
    monkeypatch.setattr(dashboard.HISTORY, "start", lambda *args, **kwargs: {"status": "idle"})
    app = dashboard.DashboardApp(root=tmp_path, auth_delay=0)
    fields = {}
    for route in dashboard.ROUTES:
        spec = route.write
        if spec is None:
            continue
        probe = _FieldProbe()
        with suppress(Exception):
            spec.handler(app.ledger_path(), probe)
        fields[_path_text(route)] = list(dict.fromkeys(probe.read))
    _check("write_request_fields", fields)


def test_write_envelope_follows_declared_wrap(tmp_path):
    """result=True 的端点原样返回处理器结果，其余统一包成 {"ok": True}。"""
    app = dashboard.DashboardApp(root=tmp_path, auth_delay=0)
    body = {"rows": [], "revision": "r1"}
    for route in dashboard.ROUTES:
        if route.write is None:
            continue
        spec = dashboard.WriteSpec(handler=lambda path, payload: dict(body), result=route.write.result)
        assert dashboard.apply_write(app, spec, {}) == (body if spec.result else {"ok": True})


def _post_status(port, path, headers):
    """按声明的请求头发一个不带请求体的 POST，只取状态码。

    超限用例只需声明超大 Content-Length，不必真的传满上限。
    """
    head = "".join(f"{key}: {value}\r\n" for key, value in headers.items())
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(f"POST {path} HTTP/1.0\r\nHost: 127.0.0.1\r\n{head}\r\n".encode())
        raw = b""
        while chunk := sock.recv(65536):
            raw += chunk
    return int(raw.split(b"\r\n", 1)[0].split()[1])


def test_write_endpoints_reject_missing_headers_and_bad_bodies(tmp_path, monkeypatch):
    """写端点共用的外壳：缺请求头 403、空体与超限体 400、未知路径 404。"""
    monkeypatch.setattr(dashboard, "AUTH_DELAY", 0)
    monkeypatch.setenv("TRADE_DASHBOARD_PASSWORD", "secret")
    monkeypatch.delenv("TRADE_DASHBOARD_TAILSCALE_LOGIN", raising=False)
    monkeypatch.setattr(dashboard.HISTORY, "start", lambda *args, **kwargs: {"status": "idle"})
    server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.DashboardApp(root=tmp_path, auth_delay=0).make_handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    headers = {**AUTH, "Content-Type": "application/json", "X-Trade-Request": "dashboard"}
    try:
        assert _post_status(server.server_port, "/api/etf/unknown", headers) == 404
        for route in dashboard.ROUTES:
            spec = route.write
            if spec is None:
                continue
            path = _path_text(route)
            assert _post_status(server.server_port, path, AUTH) == 403
            assert _post_status(server.server_port, path, {**headers, "Content-Length": "0"}) == 400
            oversized = {**headers, "Content-Length": str(spec.limit + 1)}
            assert _post_status(server.server_port, path, oversized) == 400
    finally:
        server.shutdown()
        server.server_close()


def test_read_endpoints_response_fields(tmp_path, monkeypatch):
    from src import portfolio_config

    monkeypatch.setattr(dashboard, "AUTH_DELAY", 0)
    monkeypatch.setenv("TRADE_DASHBOARD_PASSWORD", "secret")
    monkeypatch.delenv("TRADE_DASHBOARD_TAILSCALE_LOGIN", raising=False)
    monkeypatch.setattr(dashboard, "ROOT", tmp_path)
    portfolio_config.create(
        portfolio_config.path_for(tmp_path / "data" / "etf_account.json"), portfolio_config.example()
    )
    app = dashboard.DashboardApp(
        root=tmp_path,
        quotes=QuoteRefresh(),
        timing=TimingReports(tmp_path / "timing_reports", tmp_path / "market_cache"),
        auth_delay=0,
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    result = {}
    try:
        for path in ("/api/overview", "/api/strategies/jobs", "/api/etf/config", "/api/research/timing"):
            request = urllib.request.Request(base + path, headers=AUTH)
            with urllib.request.urlopen(request) as response:
                result[path] = {"status": response.status, "fields": sorted(json.load(response))}
        overview = json.loads(
            urllib.request.urlopen(urllib.request.Request(base + "/api/overview", headers=AUTH)).read()
        )
        result["/api/overview/*"] = {
            "account": sorted(overview["accounts"][0]),
            "strategy": sorted(overview["strategies"][0]),
        }
        with pytest.raises(urllib.error.HTTPError) as absent:
            urllib.request.urlopen(urllib.request.Request(base + "/api/report/missing.md", headers=AUTH))
        result["/api/report/{name}"] = absent.value.code
    finally:
        server.shutdown()
        server.server_close()
    _check("read_responses", result)


def _frontend_endpoints():
    """解析 dashboard/endpoints.js，返回 {点号键名: 路径模板}。"""
    constants = {}
    stack = []
    for line in (DASHBOARD_DIR / "endpoints.js").read_text(encoding="utf-8").splitlines():
        if match := re.match(r"\s*(\w+): Object\.freeze\(\{$", line):
            stack.append(match.group(1))
        elif re.match(r"\s*\}\);$", line):
            stack.clear()
        elif re.match(r"\s*\}\),$", line):
            assert stack, f"endpoints.js 结构无法解析：{line!r}"
            stack.pop()
        elif match := re.match(r"\s*(\w+): '([^']*)',\s*$", line):
            constants[".".join([*stack, match.group(1)])] = match.group(2)
        elif match := re.match(r"\s*(\w+): [\w]+ => `([^`]*)`,\s*$", line):
            constants[".".join([*stack, match.group(1)])] = re.sub(r"\$\{[^}]*\}", "*", match.group(2))
    return constants


def test_frontend_endpoints_resolve_to_backend_routes():
    """前端每个端点常量都必须落在后端路由表里，避免改名后只剩 404。"""
    declared = _frontend_endpoints()
    assert declared, "endpoints.js 未解析出端点常量"
    for key, template in declared.items():
        sample = template.replace("*", "rotation")
        assert any(dashboard.resolve(method, sample)[0] for method in ("GET", "POST")), (
            f"前端端点 {key} 指向后端未声明的路径 {template}"
        )


def test_frontend_api_paths_live_only_in_endpoints_module():
    """路径字面量只允许出现在 endpoints.js，其余页面必须复用 API 常量。"""
    offenders = {}
    for path in sorted(DASHBOARD_DIR.rglob("*.js")):
        if path.name == "endpoints.js":
            continue
        found = re.findall(r"""['"`](/api/[^'"`]*)['"`]""", path.read_text(encoding="utf-8"))
        if found:
            offenders[path.name] = found
    assert offenders == {}


def test_frontend_uses_declared_endpoint_constants_only():
    declared = set(_frontend_endpoints())
    used = set()
    for path in sorted(DASHBOARD_DIR.rglob("*.js")):
        if path.name == "endpoints.js":
            continue
        for match in re.finditer(r"API((?:\.\w+)+)", path.read_text(encoding="utf-8")):
            used.add(match.group(1).lstrip("."))
    assert used <= declared, f"页面引用了未声明的端点常量 {sorted(used - declared)}"


def test_module_imports_resolve_without_build_step():
    """没有构建链：相对 import 必须落在 dashboard/ 内的实体文件，才能被 /assets/ 取到。"""
    for path in sorted(DASHBOARD_DIR.rglob("*.js")):
        for target in re.findall(r"""from ['"]\./([^'"]+)['"]""", path.read_text(encoding="utf-8")):
            assert (path.parent / target).is_file(), f"{path.name} 引用了不存在的 {target}"
