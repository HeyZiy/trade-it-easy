# -*- coding: utf-8 -*-
"""通知分发服务：基于通道适配器组合，统一分发 Email 与 Feishu。"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable, List, Optional, Protocol, Sequence

from src.config import get_config
from src.notify.email import EmailChannel
from src.notify.formatters import format_feishu_elements

logger = logging.getLogger(__name__)


class NotificationChannel(Protocol):
    """通知通道适配器协议。"""

    name: str

    def send(self, content: str) -> bool: ...


def _feishu_card(elements: List[dict]) -> dict:
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "elements": elements,
        },
    }


def _feishu_fragment(element: dict, lines: list) -> dict:
    if element["tag"] == "table":
        return {**element, "rows": lines}
    return {**element, "text": {**element["text"], "content": "\n".join(lines)}}


def _feishu_cards(content: str, max_bytes: int) -> List[dict]:
    """按完整行拆卡，表格续片保留列定义；单行超预算时整行放行。"""
    cards = []
    pending_elements = []
    for element in format_feishu_elements(content):
        is_table = element["tag"] == "table"
        lines = element["rows"] if is_table else element["text"]["content"].split("\n")
        table_count = sum(e["tag"] == "table" for e in pending_elements) + is_table
        fragment = None
        start = 0

        # 空表也需要保留列定义。
        for end in range(1, max(1, len(lines)) + 1):
            candidate = _feishu_fragment(element, lines[start:end])
            # 卡片体积按整个 JSON 序列化后计，默认转义非 ASCII 得到的是保守上限。
            size = len(json.dumps(_feishu_card([*pending_elements, candidate])).encode("utf-8"))
            if (pending_elements or fragment is not None) and (size > max_bytes or table_count > 5):
                if fragment is not None:
                    pending_elements.append(fragment)
                cards.append(_feishu_card(pending_elements))
                pending_elements = []
                table_count = int(is_table)
                start = end - 1
                candidate = _feishu_fragment(element, lines[start:end])
            fragment = candidate

        pending_elements.append(fragment)

    if not pending_elements:
        pending_elements = [{"tag": "div", "text": {"tag": "lark_md", "content": ""}}]
    cards.append(_feishu_card(pending_elements))
    return cards


class _FeishuSender:
    """自建应用机器人的单聊出口：与私聊记账共用同一套应用凭证。"""

    def __init__(self, app_id: str, app_secret: str, open_id: str, timeout: float = 15) -> None:
        import lark_oapi as lark
        self._client = (lark.Client.builder()
                        .app_id(app_id).app_secret(app_secret).timeout(timeout).build())
        self._open_id = open_id

    def __call__(self, payload: dict) -> None:
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

        body = (CreateMessageRequestBody.builder()
                .receive_id(self._open_id)
                .msg_type(payload["msg_type"])
                .content(json.dumps(payload["card"], ensure_ascii=False))
                .build())
        response = self._client.im.v1.message.create(
            CreateMessageRequest.builder().receive_id_type("open_id").request_body(body).build())
        if not response.success():
            raise RuntimeError(f"错误码 {response.code}：{response.msg}")


class FeishuChannel:
    """飞书自建应用机器人：单聊推送交互卡片，与私聊记账共用同一个机器人。"""

    name = "飞书"

    def __init__(
        self,
        app_id: Optional[str],
        app_secret: Optional[str],
        open_id: Optional[str],
        *,
        max_bytes: int = 20000,
        sender: Optional[Callable[[dict], Any]] = None,
        timeout: float = 15,
    ) -> None:
        credentials = tuple((value or "").strip() for value in (app_id, app_secret, open_id))
        self._configured = all(credentials)
        self._max_bytes = max(1, int(max_bytes or 20000))
        self._sender = sender or _FeishuSender(*credentials, timeout)

    @classmethod
    def from_config(cls, config) -> Optional["FeishuChannel"]:
        """应用凭证与接收人 Open ID 齐备才构造适配器，否则返回 None。"""
        values = [(getattr(config, key, None) or "").strip()
                  for key in ("feishu_app_id", "feishu_app_secret", "feishu_open_id")]
        if not all(values):
            return None
        return cls(*values, max_bytes=int(getattr(config, "feishu_max_bytes", 20000) or 20000))

    def send(self, content: str) -> bool:
        """按分片预算推送交互卡片；凭证不全时立即失败返回。"""
        if not self._configured:
            logger.error("飞书机器人未配置（FEISHU_APP_ID / FEISHU_APP_SECRET / FEISHU_OPEN_ID 有空值），无法推送")
            return False

        try:
            cards = _feishu_cards(content, self._max_bytes)
        except Exception as e:
            logger.error(f"飞书推送异常: {e}")
            return False

        delivered = 0
        for idx, payload in enumerate(cards, 1):
            try:
                self._sender(payload)
            except Exception as e:
                logger.error(f"飞书推送失败({idx}/{len(cards)}): {e}")
            else:
                delivered += 1
                logger.info(f"飞书推送成功({idx}/{len(cards)})")
        return delivered == len(cards)


def _build_channels(config) -> List[NotificationChannel]:
    channels: List[NotificationChannel] = []
    for factory in (EmailChannel.from_config, FeishuChannel.from_config):
        channel = factory(config)
        if channel is not None:
            channels.append(channel)
    return channels


class NotificationService:
    """统一通知服务：组合所有已配置通道适配器，逐一容错投递。"""

    def __init__(
        self,
        *,
        channels: Optional[Sequence[NotificationChannel]] = None,
        config: Any = None,
    ) -> None:
        if channels is not None:
            self._channels: List[NotificationChannel] = list(channels)
        else:
            cfg = config if config is not None else get_config()
            self._channels = _build_channels(cfg)

        if not self._channels:
            logger.error("未配置有效的通知渠道，将不发送推送通知")
        else:
            names = [channel.name for channel in self._channels]
            logger.info(f"已配置 {len(names)} 个通知渠道：{', '.join(names)}")

    def is_available(self) -> bool:
        """至少存在一个可用通道时返回 True。"""
        return bool(self._channels)

    def send(self, content: str) -> bool:
        """向所有已配置通道发送通知；任一通道成功即返回 True。"""
        if not self._channels:
            logger.warning("通知服务不可用，跳过推送")
            return False

        success_count = 0
        fail_count = 0
        for channel in self._channels:
            try:
                ok = channel.send(content)
            except Exception as e:
                logger.error(f"{channel.name} 发送失败: {e}")
                ok = False
            if ok:
                success_count += 1
            else:
                fail_count += 1

        logger.info(f"通知发送完成：成功 {success_count} 个，失败 {fail_count} 个")
        return success_count > 0
