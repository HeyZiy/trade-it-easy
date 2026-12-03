import argparse
from datetime import datetime
import json
import logging
import os
import re
from uuid import NAMESPACE_URL, uuid5

from data_provider.security_names import is_listed_code
from src import etf_account, portfolio_config, trading_accounts
from src.config import setup_env
from src.trading_calendar import SHANGHAI, shanghai_today


logger = logging.getLogger(__name__)
TRADE_COMMANDS = {"buy", "sell"}
OWNER_SHORTCUTS = {"c": "core", "r": "rotation", "q": "quality", "h": portfolio_config.HOLDING_AREA}
OWNERS = {name: key for key, name in portfolio_config.OWNER_NAMES.items()}
USAGE = (
    "help　查看指令\n"
    "pos 510300　查询账面持仓\n"
    "buy r 510300 100 4.200　登记已成交的场内买入\n"
    "sell r 510300 100 4.200　登记已成交的场内卖出\n"
    "买卖参数依次为策略、证券代码、份额、成交价和可选的交易账户。\n"
    "策略简称：" + "、".join(f"{shortcut} {portfolio_config.OWNER_NAMES[key]}"
                              for shortcut, key in OWNER_SHORTCUTS.items())
)


def _trade_fields(content):
    fields = content.strip().split(maxsplit=5)
    if len(fields) < 5 or len(content) > 200 or len(content.strip().splitlines()) != 1:
        raise ValueError(USAGE)
    side, owner, code, qty, price, *account = fields
    strategy = OWNER_SHORTCUTS.get(owner.lower()) or OWNERS.get(owner)
    if side not in TRADE_COMMANDS or not strategy or not is_listed_code(code):
        raise ValueError(USAGE)
    if not re.fullmatch(r"[0-9]{1,12}", qty) or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,8})?", price):
        raise ValueError("份额请填正整数，成交价请填正数。")
    return dict(side=side, strategy=strategy, code=code, qty=int(qty), price=float(price)), account


def _trading_account(config, name):
    if name == "待归属":
        return trading_accounts.UNKNOWN
    accounts = (config.get("trading_accounts") or {}).get("accounts", {})
    matches = [key for key, row in accounts.items() if row["channel"] == "listed" and row["name"].strip() == name]
    if not matches:
        raise ValueError("请填写看板中显示的场内交易账户名称。")
    return matches[0]


def _existing(state, request_id):
    return next((row for row in state["events"] if row["id"] == request_id), None)


def _positions(path, args):
    if len(args) != 1 or not re.fullmatch(r"[0-9]{6}", args[0]):
        return "请输入 pos 加六位代码，例如 pos 510300。"
    code = args[0]
    try:
        state = etf_account.load(path)
    except FileNotFoundError:
        return "请检查投资账户和账户配置是否已初始化。"
    view = etf_account.snapshot(state, shanghai_today().isoformat())
    accounts = (state["_config"].get("trading_accounts") or {}).get("accounts", {})
    lines = []
    for row in view["custody_positions"]:
        if row["code"] != code:
            continue
        kind = "场内" if row["kind"] == "listed" else "场外基金"
        owner = portfolio_config.OWNER_NAMES[row["strategy"]]
        account = accounts.get(row["account"], {}).get("name", "待归属")
        qty = f"{row['qty']:,.2f}".rstrip("0").rstrip(".")
        lines.append(f"{kind} · {owner} · {account} · {qty} 份")
    if not lines:
        return f"{code} 当前无账面持仓。"
    return "\n".join([f"{code} 账面持仓", *lines])


def _book(path, request_id, create_time, content):
    state = etf_account.load(path)
    if existing := _existing(state, request_id):
        return existing
    fields, account = _trade_fields(content)
    try:
        day = datetime.fromtimestamp(int(create_time) / 1000, SHANGHAI).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        raise ValueError("无法识别消息日期，请在看板记账。") from None
    payload = dict(fields, date=day, request_id=request_id, revision=etf_account.revision(state))
    if account:
        payload["trading_account"] = _trading_account(state["_config"], account[0])
    try:
        return etf_account.record_event(path, payload)
    except ValueError:
        # 同一条消息可能在读取版本后由另一个进程先写入。
        if existing := _existing(etf_account.load(path), request_id):
            return existing
        raise


def handle_message(event, *, path, allowed_open_id, identify=False):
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
    if command == "pos":
        return _positions(path, parts[1:])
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
    if trade["side"] not in TRADE_COMMANDS:
        return "原消息已记账，流水已在看板更正。"
    side = "买入" if trade["side"] == "buy" else "卖出"
    owner = portfolio_config.OWNER_NAMES[trade["strategy"]]
    return (f"已记账　{trade['date']}　{owner}\n"
            f"{side} {trade['code']} {trade['qty']} 份 @ {trade['price']} 元\n"
            f"手续费 {trade['fee']:.2f} 元")


def listen(app_id, secret, allowed_open_id, identify):
    import lark_oapi as lark
    from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

    client = lark.Client.builder().app_id(app_id).app_secret(secret).timeout(3).build()

    def on_message(data):
        text = handle_message(data.event, path=etf_account.ACCOUNT_PATH,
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
        keys.append("FEISHU_BOOK_OPEN_ID")
    env = {key: os.getenv(key, "").strip() for key in keys}
    missing = [key for key in keys if not env[key]]
    if missing:
        parser.error("请先在 .env 设置 " + "、".join(missing))
    logging.basicConfig(level=logging.WARNING)
    listen(env["FEISHU_APP_ID"], env["FEISHU_APP_SECRET"], env.get("FEISHU_BOOK_OPEN_ID"), args.identify)


if __name__ == "__main__":
    main()
