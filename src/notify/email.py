# -*- coding: utf-8 -*-
"""Email 推送适配器（SMTP）。"""

from datetime import datetime
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
import logging
import smtplib
from typing import Callable, List, Optional

from src.notify.formatters import markdown_to_html_document

logger = logging.getLogger(__name__)

# SMTP 服务器配置（自动识别）
SMTP_CONFIGS = {
    "qq.com": {"server": "smtp.qq.com", "port": 465, "ssl": True},
    "foxmail.com": {"server": "smtp.qq.com", "port": 465, "ssl": True},
    "163.com": {"server": "smtp.163.com", "port": 465, "ssl": True},
    "126.com": {"server": "smtp.126.com", "port": 465, "ssl": True},
    "gmail.com": {"server": "smtp.gmail.com", "port": 587, "ssl": False},
    "outlook.com": {"server": "smtp-mail.outlook.com", "port": 587, "ssl": False},
    "hotmail.com": {"server": "smtp-mail.outlook.com", "port": 587, "ssl": False},
    "live.com": {"server": "smtp-mail.outlook.com", "port": 587, "ssl": False},
    "sina.com": {"server": "smtp.sina.com", "port": 465, "ssl": True},
    "sohu.com": {"server": "smtp.sohu.com", "port": 465, "ssl": True},
    "aliyun.com": {"server": "smtp.aliyun.com", "port": 465, "ssl": True},
    "139.com": {"server": "smtp.139.com", "port": 465, "ssl": True},
}


class EmailChannel:
    """SMTP 邮件发送适配器。"""

    name = "邮件"

    def __init__(
        self,
        sender: Optional[str],
        password: Optional[str],
        receivers: Optional[List[str]] = None,
        *,
        sender_name: str = "投资账户助手",
        smtp_factory: Optional[Callable[[str, int, bool], smtplib.SMTP]] = None,
    ) -> None:
        self._sender = sender or ""
        self._password = password or ""
        self._receivers = list(receivers) if receivers else ([self._sender] if self._sender else [])
        self._sender_name = sender_name or "投资账户助手"
        self._smtp_factory = smtp_factory

    @classmethod
    def from_config(cls, config) -> Optional["EmailChannel"]:
        """若邮件发件人与授权码完整则构造通道适配器，否则返回 None。"""
        sender = getattr(config, "email_sender", None)
        password = getattr(config, "email_password", None)
        if not (sender and password):
            return None
        return cls(
            sender=sender,
            password=password,
            receivers=getattr(config, "email_receivers", None),
            sender_name=getattr(config, "email_sender_name", "投资账户助手"),
        )

    def _format_sender_address(self, sender: str) -> str:
        return formataddr((str(Header(str(self._sender_name), "utf-8")), sender))

    @staticmethod
    def _close_server(server: Optional[smtplib.SMTP]) -> None:
        if server is None:
            return
        try:
            server.quit()
        except Exception:
            try:
                server.close()
            except Exception:
                pass

    def _connect(self, server_host: str, port: int, use_ssl: bool) -> smtplib.SMTP:
        if self._smtp_factory is not None:
            return self._smtp_factory(server_host, port, use_ssl)
        if use_ssl:
            return smtplib.SMTP_SSL(server_host, port, timeout=30)
        server = smtplib.SMTP(server_host, port, timeout=30)
        server.starttls()
        return server

    def send(
        self,
        content: str,
        subject: Optional[str] = None,
        receivers: Optional[List[str]] = None,
    ) -> bool:
        """通过 SMTP 发送 Markdown 报告（同时附纯文本与 HTML）。"""
        if not (self._sender and self._password):
            logger.error("邮件配置不完整，无法推送")
            return False

        target_receivers = receivers or self._receivers
        server: Optional[smtplib.SMTP] = None
        try:
            if subject is None:
                subject = f"投资账户报告 - {datetime.now().strftime('%Y-%m-%d')}"

            html_content = markdown_to_html_document(content)
            msg = MIMEMultipart("alternative")
            msg["Subject"] = Header(subject, "utf-8")
            msg["From"] = self._format_sender_address(self._sender)
            msg["To"] = ", ".join(target_receivers)
            msg.attach(MIMEText(content, "plain", "utf-8"))
            msg.attach(MIMEText(html_content, "html", "utf-8"))

            domain = self._sender.split("@")[-1].lower()
            smtp_config = SMTP_CONFIGS.get(domain)
            if smtp_config:
                smtp_server = smtp_config["server"]
                smtp_port = smtp_config["port"]
                use_ssl = smtp_config["ssl"]
                logger.info(f"自动识别邮箱类型: {domain} -> {smtp_server}:{smtp_port}")
            else:
                smtp_server = f"smtp.{domain}"
                smtp_port = 465
                use_ssl = True
                logger.error(f"未知邮箱类型 {domain}，尝试通用配置: {smtp_server}:{smtp_port}")

            server = self._connect(smtp_server, smtp_port, use_ssl)
            server.login(self._sender, self._password)
            server.send_message(msg)
            logger.info(f"邮件发送成功，收件人: {target_receivers}")
            return True
        except smtplib.SMTPAuthenticationError:
            logger.error("邮件发送失败：认证错误，请检查邮箱和授权码是否正确")
            return False
        except smtplib.SMTPConnectError as e:
            logger.error(f"邮件发送失败：无法连接 SMTP 服务器 - {e}")
            return False
        except Exception as e:
            logger.error(f"发送邮件失败: {e}")
            return False
        finally:
            self._close_server(server)
