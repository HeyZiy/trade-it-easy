"""看板路由防撞、写端点请求外壳与前端静态模块边界检查。"""

import base64
from pathlib import Path
import re
import socket
import threading
from http.server import ThreadingHTTPServer

import dashboard

DASHBOARD_DIR = Path(dashboard.__file__).resolve().parent / "dashboard"
AUTH = {"Authorization": "Basic " + base64.b64encode(b"trader:secret").decode()}


def _path_text(route):
    return route.path if isinstance(route.path, str) else route.path.pattern


def test_read_and_write_routes_do_not_collide():
    """同一路径允许 GET 与 POST 并存，但同方法内不得重复声明。"""
    seen = set()
    for route in dashboard.ROUTES:
        key = (route.method, _path_text(route))
        assert key not in seen, f"重复路由 {key}"
        seen.add(key)
    assert {route.method for route in dashboard.ROUTES} == {"GET", "POST"}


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


def test_module_imports_resolve_without_build_step():
    """没有构建链：相对 import 必须落在 dashboard/ 内的实体文件，才能被 /assets/ 取到。"""
    for path in sorted(DASHBOARD_DIR.rglob("*.js")):
        for target in re.findall(r"""from ['"]\./([^'"]+)['"]""", path.read_text(encoding="utf-8")):
            assert (path.parent / target).is_file(), f"{path.name} 引用了不存在的 {target}"
