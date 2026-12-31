import argparse
from datetime import datetime
import json
import logging
import os
import re
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from data_provider.security_names import is_listed_code
from src import portfolio_config
from src.config import setup_env
from src.portfolio_ledger import DEFAULT_PATH, PortfolioLedger, RecordEvent, StaleRevisionError
from src.portfolio_ledger._reminders import nth_trading_day_after
from src.strategy_jobs import LABELS as JOB_LABELS, ScheduleConflict, StrategyBusy, StrategyJobs
from src.trading_calendar import SHANGHAI


logger = logging.getLogger(__name__)
TRADE_COMMANDS = {"buy", "sell"}
OWNER_SHORTCUTS = {shortcut: key for key, shortcut in portfolio_config.OWNER_SHORTCUTS.items()}
OWNERS = {name: key for key, name in portfolio_config.OWNER_NAMES.items()}
RUN_TARGETS = {
    "q": "quality", "quality": "quality", "质量": "quality", "质量动量": "quality",
    "r": "rotation", "rotation": "rotation", "轮动": "rotation",
    "跨资产": "rotation", "跨资产动量": "rotation",
}
STATUS_LABELS = {
    "idle": "未启动", "running": "运行中", "success": "成功", "failed": "失败",
    "paused": "数据不完整，暂停", "skipped": "今日跳过", "dry_run": "只读试运行",
}
USAGE = (
    "help　查看指令\n"
    "pos 510300　查询账面持仓\n"
    "buy r 510300 100 4.200　登记已成交的场内买入\n"
    "sell r 510300 100 4.200　登记已成交的场内卖出\n"
    "buy c 110020 2500 [+1|2026-12-24]　登记场外基金申购金额（日期可选）\n"
    "sell c 110020 434.98 [0.5%] [+1|2026-12-24]　登记场外基金赎回份额（填费率自动确认）\n"
    "粘贴券商成交回报全文，末尾补策略简称（如 …流水尾号768327 c）　只记「委托已经成交」的回报\n"
    "run q　启动质量动量，run r 启动跨资产动量\n"
    "status　查看策略任务状态\n"
    "场内买卖参数依次为策略、证券代码、份额、成交价和可选的交易账户；\n"
    "场外基金依次为策略、基金代码、金额或份额、可选费率（仅赎回）、可选净值日（+1 为下个交易日）和可选的交易账户。\n"
    "策略简称：" + "、".join(f"{shortcut} {portfolio_config.OWNER_NAMES[key]}"
                              for shortcut, key in OWNER_SHORTCUTS.items())
)


def _trade_fields(content):
    fields = content.strip().split(maxsplit=6)
    if len(fields) < 4 or len(content) > 200 or len(content.strip().splitlines()) != 1:
        raise ValueError(USAGE)
    side, owner, code, value, *rest = fields
    strategy = OWNER_SHORTCUTS.get(owner.lower()) or OWNERS.get(owner)
    if side not in TRADE_COMMANDS or not strategy or not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError(USAGE)
    if is_listed_code(code):
        if not rest:
            raise ValueError(USAGE)
        qty, price, *account = [value, *rest]
        if len(account) > 1:
            account = [" ".join(account)]
        if not re.fullmatch(r"[0-9]{1,12}", qty) or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,8})?", price):
            raise ValueError("份额请填正整数，成交价请填正数。")
        return dict(side=side, strategy=strategy, code=code, qty=int(qty), price=float(price)), account
    if side == "buy":
        if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", value):
            raise ValueError("申购金额请填正数，最多两位小数。")
        order = dict(side="fund_pending", strategy=strategy, code=code, amount=float(value))
    else:
        if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,6})?", value):
            raise ValueError("赎回份额请填正数，最多六位小数。")
        order = dict(side="fund_redeem_pending", strategy=strategy, code=code, qty=float(value))
        if rest and re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,4})?%?", rest[0]):
            rate = float(rest[0].rstrip("%"))
            if not 0 <= rate < 100:
                raise ValueError("赎回费率须在 0%（含）至 100%（不含）之间。")
            order["redemption_rate"] = rate
            rest = rest[1:]
    if rest and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", rest[0]):
        order["nav_date"] = rest[0]
        rest = rest[1:]
    elif rest and re.fullmatch(r"[+-][0-9]{1,2}", rest[0]):
        offset = int(rest[0])
        if offset <= 0:
            raise ValueError("净值日偏移仅支持 +1 等正整数（留空即当天，补记历史请在看板操作）。")
        order["nav_day_offset"] = offset
        rest = rest[1:]
    if len(rest) > 1:
        rest = [" ".join(rest)]
    return order, rest


FILL_REQUIRED = ("证券代码", "买卖标识", "成交价格", "成交数量", "成交时间")
FILL_FILLED = "委托已经成交"


def _is_fill(content):
    return bool(re.search(r"^\s*证券代码[:：]", content, re.MULTILINE))


def _fill_fields(content):
    """解析券商成交回报，返回（记账字段，成交日，去重指纹）；策略简称须在末尾补写。"""
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    tokens = lines[-1].split()
    strategy = (OWNER_SHORTCUTS.get(tokens[-1].lower()) or OWNERS.get(tokens[-1])) if tokens else None
    if strategy:
        lines[-1] = " ".join(tokens[:-1])
    rows = {}
    for line in lines:
        if match := re.fullmatch(r"([^:：]+)[:：]\s*(.+)", line):
            rows.setdefault(match.group(1).strip(), match.group(2).strip())
    if missing := [key for key in FILL_REQUIRED if not rows.get(key)]:
        raise ValueError("成交回报缺少：" + "、".join(missing) + "。")
    if not strategy:
        raise ValueError("成交回报请在末尾补策略简称：" + "、".join(
            f"{shortcut} {portfolio_config.OWNER_NAMES[key]}" for shortcut, key in OWNER_SHORTCUTS.items()) + "。")
    code, flag = rows["证券代码"], rows["买卖标识"]
    if not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError("证券代码须为六位数字。")
    if not is_listed_code(code):
        raise ValueError("成交回报只支持场内证券。")
    if FILL_FILLED not in flag:
        raise ValueError(f"该回报状态为「{flag}」，只有「{FILL_FILLED}」才记账。")
    if ("买入" in flag) == ("卖出" in flag):
        raise ValueError("无法从买卖标识识别买卖方向。")
    side = "buy" if "买入" in flag else "sell"
    if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,8})?", rows["成交价格"]):
        raise ValueError("成交价格须为正数。")
    if not re.fullmatch(r"[0-9]{1,12}", rows["成交数量"]):
        raise ValueError("成交数量须为正整数。")
    price, qty = float(rows["成交价格"]), int(rows["成交数量"])
    if price <= 0 or qty <= 0:
        raise ValueError("成交价格和成交数量须大于零。")
    moment = re.search(r"([0-9]{4})-?([0-9]{2})-?([0-9]{2})\s+([0-9]{1,2}):([0-9]{2})", rows["成交时间"])
    if not moment:
        raise ValueError("成交时间须形如 20261231 14:39。")
    try:
        stamp = datetime(*(int(part) for part in moment.groups()))
    except ValueError:
        raise ValueError("成交时间无效。") from None
    tail = re.search(r"流水尾号\s*([0-9]+)", rows["成交时间"])
    fingerprint = "|".join([code, side, f"{price:.8f}", str(qty),
                           stamp.isoformat(timespec="minutes"), tail.group(1) if tail else "-"])
    order = dict(side=side, strategy=strategy, code=code, qty=qty, price=price)
    return order, stamp.date().isoformat(), fingerprint


def _existing(snap, request_id):
    return next((row for row in snap.events if row["id"] == request_id), None)


def _positions(path, args):
    if len(args) != 1 or not re.fullmatch(r"[0-9]{6}", args[0]):
        return "请输入 pos 加六位代码，例如 pos 510300。"
    code = args[0]
    try:
        snap = PortfolioLedger(path).snapshot()
    except FileNotFoundError:
        return "请检查投资账户和账户配置是否已初始化。"
    accounts = (snap.config.get("trading_accounts") or {}).get("accounts", {})
    lines = []
    for row in snap.positions_for(code=code):
        kind = "场内" if row["kind"] == "listed" else "场外基金"
        owner = portfolio_config.OWNER_NAMES[row["strategy"]]
        account = accounts.get(row["account"], {}).get("name", "待归属")
        qty = f"{row['qty']:,.2f}".rstrip("0").rstrip(".")
        lines.append(f"{kind} · {owner} · {account} · {qty} 份")
    if not lines:
        return f"{code} 当前无账面持仓。"
    return "\n".join([f"{code} 账面持仓", *lines])


def _jobs_root(path):
    resolved = Path(path).resolve()
    return resolved.parent.parent if resolved.parent.name == "data" else Path.cwd()


def _format_job_status(job):
    label = JOB_LABELS.get(job.get("key"), job.get("label") or job.get("key") or "任务")
    status = STATUS_LABELS.get(job.get("status"), job.get("status") or "未知")
    parts = [f"{label}：{status}"]
    if job.get("message"):
        parts.append(str(job["message"]))
    if job.get("started_at") and job.get("status") == "running":
        parts.append("开始于 " + str(job["started_at"]))
    elif job.get("finished_at"):
        parts.append("完成于 " + str(job["finished_at"]))
    return "，".join(parts)


def _start_job(jobs, key, request_id):
    try:
        job = jobs.start(key, trigger="feishu", trigger_id=request_id)
    except StrategyBusy as exc:
        return f"未启动。{exc}"
    except ScheduleConflict as exc:
        return f"未启动。{exc}"
    except Exception as exc:
        logger.exception("飞书启动策略任务失败")
        return f"未启动。{exc}"
    if job.get("duplicate"):
        return "该指令已处理。" + _format_job_status(job)
    return f"已启动{JOB_LABELS[key]}，完成后结果会推送到这里。"


def _book(path, request_id, create_time, content):
    fields, account = _trade_fields(content)
    try:
        day = datetime.fromtimestamp(int(create_time) / 1000, SHANGHAI).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        raise ValueError("无法识别消息日期，请在看板记账。") from None
    return _record(path, request_id, fields, day, account)


def _record(path, request_id, fields, day, account):
    ledger = PortfolioLedger(path)
    snap = ledger.snapshot()
    if existing := _existing(snap, request_id):
        return existing
    if fields["side"] == "fund_pending" and "fund_subscription_fee" not in snap.config:
        raise ValueError("账户未设置场外申购费，请先在账户设置中填写，或使用看板记账。")
    offset = fields.pop("nav_day_offset", None)
    if offset is not None:
        fields["nav_date"] = nth_trading_day_after(
            datetime.fromisoformat(day).date(), offset, ledger.adapters.calendar
        ).isoformat()
    payload = dict(fields, date=day)
    if fields["side"] == "fund_redeem_pending":
        nav_date = fields.get("nav_date", day)
        payload["nav_date"] = nav_date
        if "redemption_rate" in fields:
            payload.update(auto_confirm=True, expected_cash_date=nav_date)
    if account:
        channel = "fund" if fields["side"].startswith("fund_") else "listed"
        payload["trading_account"] = snap.resolve_custody_account(account[0], channel=channel)
    try:
        return ledger.apply(RecordEvent(payload, request_id=request_id, revision=snap.revision))
    except StaleRevisionError:
        fresh = ledger.snapshot()
        if existing := _existing(fresh, request_id):
            return existing
        raise


def _receipt(trade):
    owner = portfolio_config.OWNER_NAMES[trade["strategy"]]
    if trade["side"] == "fund_pending":
        return (f"已记账　{trade['date']}　{owner}\n"
                f"场外申购 {trade['code']} {trade['amount']:,.2f} 元 · 净值日 {trade['nav_date']}\n"
                "份额待公布净值后自动确认")
    if trade["side"] == "fund_redeem_pending":
        note = (
            f"费率 {trade['redemption_rate']:g}%，待公布净值后自动确认入账"
            if "redemption_rate" in trade
            else "待到账后在看板补记实收"
        )
        return (f"已记账　{trade['date']}　{owner}\n"
                f"场外赎回 {trade['code']} {trade['qty']:g} 份 · 净值日 {trade['nav_date']}\n"
                f"{note}")
    if trade["side"] not in TRADE_COMMANDS:
        return "原消息已记账，流水已在看板更正。"
    side = "买入" if trade["side"] == "buy" else "卖出"
    return (f"已记账　{trade['date']}　{owner}\n"
            f"{side} {trade['code']} {trade['qty']} 份 @ {trade['price']} 元\n"
            f"手续费 {trade['fee']:.2f} 元")


def _book_fill(path, tenant_key, content):
    try:
        fields, day, fingerprint = _fill_fields(content)
    except ValueError as exc:
        return f"未记账。{exc}"
    request_id = "feishu-fill-" + uuid5(NAMESPACE_URL, f"feishu/fill/{tenant_key}/{fingerprint}").hex
    try:
        return _receipt(_record(path, request_id, fields, day, []))
    except json.JSONDecodeError:
        raise
    except ValueError as exc:
        return f"未记账。{exc}"
    except FileNotFoundError:
        return "未记账。请检查投资账户和账户配置是否已初始化。"


def handle_message(event, *, path, allowed_open_id, identify=False, jobs=None):
    if event is None:
        return None
    message, sender = event.message, event.sender
    if not message or not sender or sender.sender_type != "user" or not sender.sender_id:
        return None
    if message.chat_type != "p2p" or message.message_type != "text" or not message.message_id:
        return None
    open_id = sender.sender_id.open_id
    if not open_id or (not identify and open_id != allowed_open_id):
        return None
    try:
        body = json.loads(message.content or "{}")
    except ValueError:
        return None
    content = body.get("text") if isinstance(body, dict) else None
    if not isinstance(content, str):
        return None
    content = content.strip()
    if identify:
        return f"你的飞书 Open ID：{open_id}（这条消息未记账）" if content == "身份" else None
    if content == "help":
        return USAGE
    parts = content.split(maxsplit=1)
    command = parts[0] if parts else ""
    argument = parts[1].strip() if len(parts) > 1 else ""
    if command == "pos":
        return _positions(path, parts[1:])
    if command in {"run", "启动"}:
        target = RUN_TARGETS.get(argument.lower()) if argument else None
        if not target:
            return "请发送 run q 启动质量动量，或 run r 启动跨资产动量。"
        if jobs is None:
            jobs = StrategyJobs(_jobs_root(path))
        request_id = "feishu-job-" + uuid5(
            NAMESPACE_URL, f"feishu/job/{sender.tenant_key}/{message.message_id}").hex
        return _start_job(jobs, target, request_id)
    if command in {"status", "任务状态"}:
        if jobs is None:
            jobs = StrategyJobs(_jobs_root(path))
        return "\n".join(_format_job_status(job) for job in jobs.statuses().values())
    if _is_fill(content):
        return _book_fill(path, sender.tenant_key, content)
    if command not in TRADE_COMMANDS:
        return "未知指令，发送 help 查看用法。"
    request_id = "feishu-" + uuid5(NAMESPACE_URL, f"feishu/{sender.tenant_key}/{message.message_id}").hex
    try:
        trade = _book(path, request_id, message.create_time, content)
    except json.JSONDecodeError:
        raise
    except ValueError as exc:
        return f"未记账。{exc}"
    except FileNotFoundError:
        return "未记账。请检查投资账户和账户配置是否已初始化。"
    return _receipt(trade)


def listen(app_id, secret, allowed_open_id, identify):
    import lark_oapi as lark
    from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

    client = lark.Client.builder().app_id(app_id).app_secret(secret).timeout(3).build()

    def on_message(data):
        text = handle_message(data.event, path=DEFAULT_PATH,
                              allowed_open_id=allowed_open_id, identify=identify)
        if text is None:
            return
        message_id = data.event.message.message_id
        body = (ReplyMessageRequestBody.builder().msg_type("text")
                .content(json.dumps({"text": text}, ensure_ascii=False))
                .uuid(uuid5(NAMESPACE_URL, f"feishu/reply/{message_id}/{text}").hex).build())
        response = client.im.v1.message.reply(
            ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
        )
        if not response.success():
            logger.error("飞书回执失败，错误码 %s", response.code)
            raise RuntimeError(f"飞书回执失败，错误码 {response.code}")

    handler = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(on_message).build()
    print("正在连接飞书（身份识别模式）" if identify else "正在连接飞书（私聊记账模式）", flush=True)
    lark.ws.Client(app_id, secret, event_handler=handler, log_level=lark.LogLevel.WARNING).start()


def main():
    parser = argparse.ArgumentParser(description="飞书私聊记账")
    parser.add_argument("--identify", action="store_true", help="只响应「身份」，用于获取自己的 Open ID")
    args = parser.parse_args()
    setup_env()
    keys = ["FEISHU_APP_ID", "FEISHU_APP_SECRET"]
    if not args.identify:
        keys.append("FEISHU_OPEN_ID")
    env = {key: os.getenv(key, "").strip() for key in keys}
    missing = [key for key in keys if not env[key]]
    if missing:
        parser.error("请先在 .env 设置 " + "、".join(missing))
    logging.basicConfig(level=logging.WARNING)
    listen(env["FEISHU_APP_ID"], env["FEISHU_APP_SECRET"], env.get("FEISHU_OPEN_ID"), args.identify)


if __name__ == "__main__":
    main()
