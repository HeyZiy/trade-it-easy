"""投资账户、策略建议与研究报告看板。"""

import argparse
import base64
from datetime import datetime
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from html import escape
from html.parser import HTMLParser
import hmac
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Callable

from src.account_advice import strategy_identity
from src.dashboard_quotes import QuoteRefresh
from src.dashboard_timing import QueueFull, TimingReports
from src.portfolio_config import HOLDING_AREA, OWNER_NAMES, STRATEGY_NAMES
from src.strategy_jobs import ScheduleConflict, StrategyBusy, StrategyJobs
from src.portfolio_ledger import (
    CashRebalancePreviewQuery,
    DeleteDcaPlan,
    DeleteSellReminder,
    DeleteSubscription,
    DeleteSubscriptionPreviewQuery,
    DismissSuggestion,
    EditContextQuery,
    EditEvent,
    EventPreviewQuery,
    FILENAME as ETF_FILENAME,
    FundNavQuoteQuery,
    PortfolioLedger,
    HistoryJobs,
    RecordDcaInstallment,
    RecordEvent,
    SaveDcaPlan,
    SaveSellReminder,
    SellDatePreviewQuery,
    fund_code,
)
from src.trading_calendar import SHANGHAI

APP_ROOT = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("TRADE_DASHBOARD_ROOT", APP_ROOT)).resolve()
AUTH_REALM = 'Basic realm="trade-dashboard", charset="UTF-8"'
AUTH_DELAY = 0.5
ASSET_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
}
COMPRESSIBLE = {"text/html", "text/plain", "text/css", "text/javascript", "application/json"}
QUOTES = QuoteRefresh()
HISTORY = HistoryJobs()
TIMING_URL = "/research/timing"
TIMING_API = "/api" + TIMING_URL
TIMING = TimingReports(ROOT / "data" / "timing_reports", APP_ROOT / "research" / "data" / "etf_daily_ad")

_JSON_RESULT_ENDPOINTS = frozenset({
    "/api/etf/history/preview", "/api/etf/history/review", "/api/etf/history/save",
    "/api/etf/event/context",
    "/api/etf/event/preview",
    "/api/etf/cash/rebalance",
    "/api/etf/fund/nav",
    "/api/etf/fund/names",
    "/api/etf/fund/sell-date-preview",
    "/api/etf/security/names",
})


class ReportHTML(HTMLParser):
    """Keep report formatting while dropping links, scripts and all HTML attributes."""

    TAGS = {
        "p", "h1", "h2", "h3", "h4", "h5", "h6", "strong", "em", "del",
        "ul", "ol", "li", "blockquote", "pre", "code", "hr", "br",
        "table", "thead", "tbody", "tr", "th", "td",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self.TAGS:
            self.parts.append(f"<{tag}>")

    def handle_endtag(self, tag):
        if tag in self.TAGS and tag not in {"hr", "br"}:
            self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        self.parts.append(escape(data))


def markdown_html(markdown: str) -> str:
    import markdown2

    cleaner = ReportHTML()
    cleaner.feed(
        markdown2.markdown(
            markdown,
            safe_mode="escape",
            extras=["tables", "fenced-code-blocks", "strike"],
        )
    )
    cleaner.close()
    return "".join(cleaner.parts)


def auth_config() -> tuple[str, str]:
    """口令只从环境变量读取；未配置时服务拒绝提供内容。"""
    return (
        os.environ.get("TRADE_DASHBOARD_USER", "trader"),
        os.environ.get("TRADE_DASHBOARD_PASSWORD", ""),
    )


def authorized(header: str, user: str, password: str) -> bool:
    """校验 Basic 头；口令为空一律拒绝，避免漏配时裸奔。"""
    if not header or not password:
        return False
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "basic" or not value:
        return False
    try:
        raw = base64.b64decode(value, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return False
    got_user, _, got_password = raw.partition(":")
    user_ok = hmac.compare_digest(got_user.encode("utf-8"), user.encode("utf-8"))
    pass_ok = hmac.compare_digest(got_password.encode("utf-8"), password.encode("utf-8"))
    return user_ok and pass_ok


class DashboardApp:
    """Encapsulated dashboard application coordinating ledger views, quotes, timing, and HTTP writes."""

    def __init__(
        self,
        *,
        root: Path | str | None = None,
        app_root: Path | str | None = None,
        quotes: QuoteRefresh | None = None,
        timing: TimingReports | None = None,
        strategies: StrategyJobs | None = None,
        auth_delay: float | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.root = Path(root).resolve() if root is not None else ROOT
        self.app_root = Path(app_root).resolve() if app_root is not None else APP_ROOT
        self.quotes = quotes if quotes is not None else QUOTES
        self.timing = timing if timing is not None else TIMING
        self.strategies = strategies if strategies is not None else StrategyJobs(self.root, now_fn=self._shanghai_now)
        self.auth_delay = AUTH_DELAY if auth_delay is None else auth_delay
        self.now_fn = now_fn or (lambda: datetime.now(SHANGHAI))
        self._write_handlers = self._build_write_handlers()

    def _shanghai_now(self) -> datetime:
        return datetime.now(SHANGHAI)

    def strategy_statuses(self) -> dict:
        return {"jobs": self.strategies.statuses()}

    def start_strategy(self, key: str) -> dict:
        job = self.strategies.start(key, trigger="web")
        return {"ok": True, "job": job}

    def ledger_path(self) -> Path:
        return self.root / "data" / ETF_FILENAME

    def account_data(self) -> dict:
        path = self.ledger_path()
        refresh = self.quotes.read(path)
        # 先读任务状态。若读账本途中完成重算，客户端还会轮询一次获取新曲线。
        job = HISTORY.read(path)
        account = PortfolioLedger(path).valuation(include_dca=True).to_dict()
        account["history_job"] = job
        account["quote_refresh"] = refresh if refresh and refresh["date"] == account["valuation_date"] else None
        return account

    def report_files(self) -> list[dict]:
        """最近报告清单：按前缀取最新一份，供总览与 /report/ 白名单共用。"""
        report_dir = self.root / "reports"
        reports = []
        for prefix, label in (("etf_rotation_advice", "跨资产动量"), ("quality_pool_advice", "质量动量")):
            files = sorted(report_dir.glob(prefix + "_????????.md"), reverse=True)
            if files:
                reports.append({"name": label, "file": files[0].name, "date": files[0].stem[-8:]})
        return reports

    def report_data(self, name: str) -> dict:
        """Render only a whitelisted latest report for reading inside the dashboard."""
        report = next((r for r in self.report_files() if r["file"] == name), None)
        if report is None:
            raise FileNotFoundError(name)
        markdown = (self.root / "reports" / name).read_text(encoding="utf-8")
        return {**report, "html": markdown_html(markdown)}

    def overview(self) -> dict:
        try:
            account = self.account_data()
        except FileNotFoundError:
            account = {"error": "投资账户尚未初始化", "positions": [], "trades": []}
        except Exception:
            logging.exception("读取投资账户失败")
            account = {"error": "账户数据读取失败，请检查服务器日志。", "positions": [], "trades": []}
        strategies = account.pop("strategies", None)
        if strategies is None:
            strategies = [
                {
                    **strategy_identity(key),
                    "positions": [],
                    "trades": [],
                    "allocation_groups": [],
                    "budget": None,
                    "budget_pct": None,
                    "invested": 0,
                    "buying_power": None,
                    "suggestions": [],
                    "status": "账户未初始化",
                    "history": [],
                    "performance": None,
                }
                for key in OWNER_NAMES
            ]
        account["holding_area"] = next((row for row in strategies if row["id"] == HOLDING_AREA), None)
        strategies = [row for row in strategies if row["id"] in STRATEGY_NAMES]
        account.update(id="etf", name="投资账户")
        return {
            "generated_at": datetime.now().astimezone().isoformat(),
            "accounts": [account],
            "strategies": strategies,
            "reports": self.report_files(),
        }

    def config_data(self) -> dict:
        from data_provider import fund_names
        from data_provider.security_names import names
        from src.portfolio_config import allocation_rows, data

        result = data(self.ledger_path())
        funds = {code for row in allocation_rows(result["config"]) for code in row.get("fund_codes", [])}
        funds.update(result["config"].get("fund_confirm_lags", {}))
        result.update(names=names(), fund_names=fund_names.names_for(funds), strategy_names=STRATEGY_NAMES)
        return result

    def start_refresh(self) -> None:
        now = self.now_fn()
        self.quotes.start(self.ledger_path(), now.date(), now=now)

    def export_workbook(self) -> tuple[bytes, str]:
        from src.portfolio_export import export_workbook

        now = self.now_fn()
        body = export_workbook(self.ledger_path(), now=now)
        return body, f"portfolio-{now:%Y%m%d-%H%M%S}.xlsx"

    def _build_write_handlers(self) -> dict:
        from data_provider import fund_names
        from data_provider.security_names import is_listed_code, lookup as lookup_security_directory
        from src.portfolio_config import classify_asset, set_budgets, update

        def _lookup_security_names(_path, body):
            codes = body.get("codes")
            if not isinstance(codes, list) or not 1 <= len(codes) <= 100:
                raise ValueError("请提供一至一百个证券代码")
            if not all(is_listed_code(code) for code in codes):
                raise ValueError("请输入六位股票或 ETF 代码")
            return {"names": lookup_security_directory(set(codes))}

        def _lookup_fund_names(_path, body):
            codes = body.get("codes")
            if not isinstance(codes, list) or not 1 <= len(codes) <= 100:
                raise ValueError("请提供一至一百个基金代码")
            return {"names": fund_names.lookup({fund_code(code) for code in codes})}

        def _set_budgets(account_path, body):
            if body.get("revision") != PortfolioLedger(account_path).snapshot().revision:
                raise ValueError("账户已更新，请刷新后重试")
            set_budgets(account_path, body.get("budgets"))

        def _sell_date_preview(account_path, body):
            if not isinstance(body, dict):
                raise ValueError("预约计算参数缺失")
            raw_days = body.get("target_days", 7)
            raw_lag = body.get("confirm_lag", 1)
            if isinstance(raw_days, bool) or not isinstance(raw_days, int):
                raise ValueError("目标持有天数须为整数")
            if isinstance(raw_lag, bool) or not isinstance(raw_lag, int):
                raise ValueError("申购确认周期须为 1 或 2")
            return PortfolioLedger(account_path).preview(
                SellDatePreviewQuery(
                    buy_date=str(body.get("buy_date") or "").strip(),
                    target_days=raw_days,
                    confirm_lag=raw_lag,
                    confirm_date=str(body["confirm_date"]).strip() if body.get("confirm_date") else None,
                )
            )

        return {
            "/api/etf/history/preview": lambda p, body: PortfolioLedger(p).history_rows(),
            "/api/etf/history/review": lambda p, body: PortfolioLedger(p).review_history(body),
            "/api/etf/history/save": lambda p, body: PortfolioLedger(p).correct_history(body),
            "/api/etf/history/rebuild": lambda p, body: HISTORY.start(p),
            "/api/etf/event": lambda p, body: PortfolioLedger(p).apply(RecordEvent(body)),
            "/api/etf/dismiss": lambda p, body: PortfolioLedger(p).apply(
                DismissSuggestion(body.get("id", ""), body.get("revision", ""))
            ),
            "/api/etf/budgets": _set_budgets,
            "/api/etf/event/edit": lambda p, body: PortfolioLedger(p).apply(
                EditEvent(body.get("event_id", ""), body)
            ),
            "/api/etf/event/delete-subscription": lambda p, body: PortfolioLedger(p).apply(
                DeleteSubscription(
                    body.get("event_id", ""),
                    request_id=body.get("request_id"),
                    revision=body.get("revision"),
                )
            ),
            "/api/etf/event/preview-delete-subscription": lambda p, body: PortfolioLedger(p).preview(
                DeleteSubscriptionPreviewQuery(body.get("event_id", ""), body.get("revision", ""))
            ),
            "/api/etf/event/context": lambda p, body: PortfolioLedger(p).preview(
                EditContextQuery(body.get("event_id", ""), body.get("revision", ""))
            ),
            "/api/etf/event/preview": lambda p, body: PortfolioLedger(p).preview(
                EventPreviewQuery(
                    payload=body.get("payload") if isinstance(body.get("payload"), dict) else body,
                    event_id=body.get("event_id"),
                    revision=body.get("revision"),
                    reference_price=body.get("reference_price"),
                    actual_cash=body.get("actual_cash"),
                )
            ),
            "/api/etf/fund/nav": lambda p, body: PortfolioLedger(p).preview(
                FundNavQuoteQuery(
                    code=body.get("code"),
                    day=body.get("date"),
                    redemption_id=body.get("redemption_id"),
                )
            ),
            "/api/etf/cash/rebalance": lambda p, body: PortfolioLedger(p).preview(
                CashRebalancePreviewQuery(body.get("revision", ""))
            ),
            "/api/etf/fund/names": _lookup_fund_names,
            "/api/etf/security/names": _lookup_security_names,
            "/api/etf/config": update,
            "/api/etf/asset/classify": classify_asset,
            "/api/etf/dca/save": lambda p, body: PortfolioLedger(p).apply(SaveDcaPlan(body)),
            "/api/etf/dca/delete": lambda p, body: PortfolioLedger(p).apply(
                DeleteDcaPlan(str((body or {}).get("id") or ""))
            ),
            "/api/etf/dca/record": lambda p, body: PortfolioLedger(p).apply(RecordDcaInstallment(body)),
            "/api/etf/fund/sell-date-preview": _sell_date_preview,
            "/api/etf/sell-reminders/save": lambda p, body: PortfolioLedger(p).apply(SaveSellReminder(body)),
            "/api/etf/sell-reminders/delete": lambda p, body: PortfolioLedger(p).apply(
                DeleteSellReminder(str((body or {}).get("id") or ""))
            ),
        }

    def has_write_handler(self, path: str) -> bool:
        return path in self._write_handlers

    def dispatch_write(self, path: str, payload: dict) -> dict:
        result = self._write_handlers[path](self.ledger_path(), payload)
        if path == "/api/etf/history/save" or (
            path in {"/api/etf/event", "/api/etf/event/edit", "/api/etf/event/delete-subscription", "/api/etf/dca/record"}
            and PortfolioLedger(self.ledger_path()).needs_history_rebuild()
        ):
            HISTORY.start(self.ledger_path(), changed=True)
        return result if path in _JSON_RESULT_ENDPOINTS else {"ok": True}

    def make_handler(self) -> type[BaseHTTPRequestHandler]:
        bound_app = self

        class BoundHandler(Handler):
            _app = bound_app

        return BoundHandler


def _module_app() -> DashboardApp:
    return DashboardApp(
        root=ROOT,
        app_root=APP_ROOT,
        quotes=QUOTES,
        timing=TIMING,
        auth_delay=AUTH_DELAY,
        now_fn=lambda: datetime.now(SHANGHAI),
    )


def account_data(root: Path) -> dict:
    return DashboardApp(root=root, quotes=QUOTES).account_data()


def dashboard_data(root: Path = ROOT) -> dict:
    return DashboardApp(root=root, quotes=QUOTES).overview()


def report_data(root: Path, name: str) -> dict:
    return DashboardApp(root=root).report_data(name)


class Handler(BaseHTTPRequestHandler):
    _app: DashboardApp | None = None

    def current_app(self) -> DashboardApp:
        return self._app if self._app is not None else _module_app()

    def check_access(self, *, json_response: bool = False) -> bool:
        app = self.current_app()
        tailscale_login = os.environ.get("TRADE_DASHBOARD_TAILSCALE_LOGIN")
        headers = None
        if tailscale_login:
            if self.headers.get_all("Tailscale-User-Login") == [tailscale_login]:
                return True
            status, message = 403, "此 Tailscale 账号无权访问。"
        else:
            user, password = auth_config()
            if not password:
                status, message = 503, "服务未配置访问口令。"
            elif authorized(self.headers.get("Authorization", ""), user, password):
                return True
            else:
                logging.warning("鉴权失败 %s %s", self.client_address[0], self.path)
                time.sleep(app.auth_delay)
                status, message = 401, "需要登录。"
                headers = {"WWW-Authenticate": AUTH_REALM}
        body = b"{}" if json_response else message.encode("utf-8")
        content_type = "application/json" if json_response else "text/plain; charset=utf-8"
        self.respond(body, content_type, status=status, headers=headers)
        return False

    def timing_json(self, result, status: int = 200) -> None:
        body = json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.respond(body, "application/json; charset=utf-8", status=status)

    json_response = timing_json

    def read_timing(self) -> None:
        timing = self.current_app().timing
        try:
            if self.path == TIMING_API:
                self.timing_json({"reports": timing.catalog()})
                return
            match = re.fullmatch(r"/([0-9]{6})(?:/([a-z-]+))?", self.path.removeprefix(TIMING_API))
            if not match:
                raise FileNotFoundError
            code, group = match.groups()
            if group == "case" and code == "159915":
                result = {"html": markdown_html(timing.case_study().read_text(encoding="utf-8"))}
            else:
                result = timing.group(code, group) if group else timing.overview(code)
            self.timing_json(result)
        except FileNotFoundError:
            self.timing_json({"error": "未找到该研究结果。"}, 404)
        except ValueError as error:
            self.timing_json({"error": str(error)}, 400)
        except Exception:
            logging.exception("读取 ETF 择时研究失败")
            self.timing_json({"error": "无法读取报告，请稍后重试。"}, 500)

    def start_timing(self) -> None:
        timing = self.current_app().timing
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 1024:
                raise ValueError("请求内容无效。")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("请求内容无效。")
            phase = timing.start(payload.get("code"), payload.get("refresh", False), payload.get("index_code"))
            self.timing_json({"phase": phase}, 200 if phase == "existing" else 202)
        except ValueError as error:
            self.timing_json({"error": str(error)}, 400)
        except QueueFull as error:
            self.timing_json({"error": str(error)}, 429)

    def do_POST(self) -> None:
        if not self.check_access(json_response=True):
            return
        if (
            self.headers.get("X-Trade-Request") != "dashboard"
            or self.headers.get("Content-Type") != "application/json"
        ):
            self.respond(b"{}", "application/json", status=403)
            return
        if self.path == TIMING_API:
            self.start_timing()
            return
        strategy_match = re.fullmatch(r"/api/strategies/([a-z]+)/run", self.path)
        if strategy_match:
            app = self.current_app()
            try:
                result = app.start_strategy(strategy_match.group(1))
            except (StrategyBusy, ScheduleConflict) as error:
                self.json_response({"error": str(error)}, 409)
            except ValueError as error:
                self.json_response({"error": str(error)}, 400)
            except Exception:
                logging.exception("启动策略任务失败")
                self.json_response({"error": "无法启动策略任务，请稍后重试。"}, 500)
            else:
                self.json_response(result, 202)
            return
        app = self.current_app()
        if self.path == "/api/etf/refresh":
            try:
                app.start_refresh()
            except Exception:
                logging.exception("启动网页估值刷新失败")
                self.respond(
                    json.dumps({"error": "无法刷新估值，请检查账户数据后重试。"}, ensure_ascii=False).encode(),
                    "application/json; charset=utf-8",
                    status=503,
                )
                return
            self.respond(b'{"ok":true}', "application/json; charset=utf-8", status=202)
            return
        if not app.has_write_handler(self.path):
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            limit = 1024 * 1024 if self.path in {"/api/etf/config", "/api/etf/history/review", "/api/etf/history/save"} else 16384
            if not 0 < length <= limit:
                raise ValueError("请求内容过长或为空")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("记账内容须为对象")
            result = app.dispatch_write(self.path, payload)
        except (ValueError, TypeError, KeyError) as error:
            self.respond(
                json.dumps({"error": str(error)}, ensure_ascii=False).encode(),
                "application/json; charset=utf-8",
                status=400,
            )
            return
        except Exception:
            logging.exception("投资账户写入失败")
            self.respond(
                json.dumps({"error": "保存失败，请刷新核对后重试。"}, ensure_ascii=False).encode(),
                "application/json; charset=utf-8",
                status=500,
            )
            return
        self.respond(json.dumps(result, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def download_portfolio(self) -> None:
        try:
            body, filename = self.current_app().export_workbook()
        except FileNotFoundError:
            self.respond("投资账户尚未初始化。".encode(), "text/plain; charset=utf-8", status=404)
            return
        except Exception:
            logging.exception("导出投资账户失败")
            self.respond(
                "无法导出配置和持仓，请检查账户数据后重试。".encode(),
                "text/plain; charset=utf-8",
                status=500,
            )
            return
        self.respond(
            body,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    def do_GET(self) -> None:
        if not self.check_access():
            return
        app = self.current_app()
        if self.path == "/api/etf/config":
            try:
                result = app.config_data()
            except ValueError as error:
                self.respond(
                    json.dumps({"error": str(error)}, ensure_ascii=False).encode(),
                    "application/json; charset=utf-8",
                    status=400,
                )
                return
            self.respond(json.dumps(result, ensure_ascii=False).encode(), "application/json; charset=utf-8")
        elif self.path == "/api/etf/export":
            self.download_portfolio()
        elif self.path == "/":
            self.respond((app.app_root / "dashboard" / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path.rstrip("/") == "/settings/bond":
            self.send_response(302)
            self.send_header("Location", "/settings/core")
            self.end_headers()
        elif re.fullmatch(r"/settings(?:/(?:budgets|fees|accounts|core|rotation|history))?/?", self.path):
            self.respond((app.app_root / "dashboard" / "settings.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path == TIMING_URL or re.fullmatch(TIMING_URL + r"/[0-9]{6}", self.path):
            self.respond((app.app_root / "dashboard" / "timing.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/research/rotation":
            self.send_response(302)
            self.send_header("Location", "/research/rotation/")
            self.end_headers()
        elif self.path == "/research/rotation/":
            self.respond((app.app_root / "dashboard/rotation/index.html").read_bytes(), "text/html; charset=utf-8")
        elif re.fullmatch(r"/research/rotation/(?:rotation\.css|(?:history|holdings|candles|time)\.js)", self.path):
            self.serve_asset(app.app_root / "dashboard/rotation" / Path(self.path).name)
        elif self.path == TIMING_API or self.path.startswith(TIMING_API + "/"):
            self.read_timing()
        elif self.path.startswith("/assets/") and Path(self.path).suffix in ASSET_TYPES:
            self.serve_asset(app.app_root / "dashboard" / Path(self.path).name)
        elif self.path == "/favicon.svg" or self.path == "/favicon.ico":
            self.serve_asset(app.app_root / "dashboard" / "favicon.svg")
        elif self.path == "/api/overview":
            body = json.dumps(app.overview(), ensure_ascii=False, allow_nan=False).encode("utf-8")
            self.respond(body, "application/json; charset=utf-8")
        elif self.path == "/api/strategies/jobs":
            body = json.dumps(app.strategy_statuses(), ensure_ascii=False, allow_nan=False).encode("utf-8")
            self.respond(body, "application/json; charset=utf-8")
        elif self.path.startswith("/api/report/"):
            name = self.path.removeprefix("/api/report/")
            try:
                report = app.report_data(name)
            except FileNotFoundError:
                self.send_error(404)
                return
            self.respond(json.dumps(report, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
        elif self.path.startswith("/report/"):
            name = self.path.removeprefix("/report/")
            allowed = {r["file"] for r in app.report_files()}
            if name not in allowed:
                self.send_error(404)
                return
            self.respond((app.root / "reports" / name).read_bytes(), "text/plain; charset=utf-8")
        else:
            self.send_error(404)

    def serve_asset(self, path: Path) -> None:
        """静态资源带 ETag 协商缓存：内容未变时返回 304，不再整份重传。"""
        try:
            stat = path.stat()
            body = path.read_bytes()
        except OSError:
            self.send_error(404)
            return
        etag = f'W/"{int(stat.st_mtime)}-{stat.st_size}"'
        if self.headers.get("If-None-Match") == etag:
            self.respond(b"", "text/plain; charset=utf-8", status=304, etag=etag)
            return
        self.respond(body, ASSET_TYPES[path.suffix], etag=etag)

    def respond(self, body: bytes, content_type: str, status: int = 200, headers=None, *, etag=None) -> None:
        body, gzip_used = self.maybe_gzip(body, content_type)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if gzip_used:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if etag:
            self.send_header("ETag", etag)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; base-uri 'none'; frame-ancestors 'none'",
        )
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def maybe_gzip(self, body: bytes, content_type: str) -> tuple[bytes, bool]:
        """对可压缩类型按 Accept-Encoding 协商 gzip，太小或不支持则原样返回。"""
        accepts = (self.headers.get("Accept-Encoding") or "").lower()
        if len(body) >= 1024 and "gzip" in accepts and content_type.split(";")[0] in COMPRESSIBLE:
            return gzip.compress(body, 6), True
        return body, False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    app = _module_app()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), app.make_handler())
    logging.info("看板只监听本机 127.0.0.1:%s", args.port)
    if os.environ.get("TRADE_DASHBOARD_TAILSCALE_LOGIN"):
        logging.info("看板使用 Tailscale Serve 登录身份")
    elif not auth_config()[1]:
        logging.error("TRADE_DASHBOARD_PASSWORD 未设置，所有请求将返回 503")
    server.serve_forever()


if __name__ == "__main__":
    main()
