"""Email notices about orders: sent when an order ends at the close without filling
(or only partly), and when the app cannot check its orders because the IBKR login is gone.

Mail goes out through an SMTP server named in config.yaml (`notify`). The password is
read from the environment (SMTP_PASSWORD, usually in .env) and never stored or printed.
For Gmail it is an app password (Google account, Security, App passwords).
"""

from __future__ import annotations

import os
import smtplib
import ssl
from email.message import EmailMessage
from typing import Mapping, Optional

from .config import NotifySettings

PASSWORD_ENV = "SMTP_PASSWORD"


class Mailer:
    def __init__(self, settings: NotifySettings, environ: Optional[Mapping[str, str]] = None):
        self.settings = settings
        self.environ = os.environ if environ is None else environ

    @property
    def password(self) -> str:
        return self.environ.get(PASSWORD_ENV, "")

    @property
    def ready(self) -> bool:
        s = self.settings
        return bool(s.email_to and s.smtp_host and s.smtp_user and self.password)

    def missing(self) -> str:
        s = self.settings
        if not s.email_to:
            return "config.yaml의 notify.email_to (받는 주소)가 비어 있어요."
        if not s.smtp_host or not s.smtp_user:
            return "config.yaml의 notify.smtp_host와 smtp_user를 채워 주세요."
        if not self.password:
            return f".env에 {PASSWORD_ENV} (보내는 계정의 앱 비밀번호)가 없어요."
        return ""

    def send(self, subject: str, body: str) -> None:
        s = self.settings
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = s.smtp_user
        msg["To"] = s.email_to
        msg.set_content(body)
        context = ssl.create_default_context()
        if s.smtp_port == 465:
            with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, context=context, timeout=30) as smtp:
                smtp.login(s.smtp_user, self.password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=30) as smtp:
                smtp.starttls(context=context)
                smtp.login(s.smtp_user, self.password)
                smtp.send_message(msg)


def _qty(v) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return str(int(f)) if f == int(f) else f"{f:g}"


def unfilled_mail(orders: list[dict], link: str = "") -> tuple[str, str]:
    """Subject and body for orders that ended without filling completely."""
    names = ", ".join(str(o.get("symbol")) for o in orders)
    lines = ["장이 끝날 때까지 체결되지 않은 주문이 있어요.", ""]
    for o in orders:
        side = "매수" if o.get("side") == "BUY" else "매도"
        filled = float(o.get("filled") or 0)
        head = f"- {o.get('symbol')}: {side} {_qty(o.get('quantity'))}주, 지정가 ${float(o.get('limit') or 0):,.2f}"
        if filled > 0:
            lines.append(f"{head} (일부 체결 {_qty(filled)}주, 나머지는 취소됨)")
        else:
            lines.append(f"{head} (체결 없이 취소됨)")
    lines += [
        "",
        "당일 주문이라 IBKR이 장 마감 때 취소했어요. 돈은 그대로 현금으로 남아 있어요.",
        "주문을 하나도 체결하지 못한 달은 다시 열려서, 주문 계획 보기에서 다시 보낼 수 있어요.",
    ]
    if link:
        lines += ["", link]
    return f"[포트폴리오] 체결 안 된 주문: {names}", "\n".join(lines)


def login_mail(symbols: list[str], hours: float, link: str = "") -> tuple[str, str]:
    lines = [
        f"IBKR 로그인이 {hours:.0f}시간 넘게 끊겨 있어서 체결 결과를 확인하지 못하고 있어요.",
        f"확인을 기다리는 주문: {', '.join(symbols)}",
        "",
        "웹 화면에서 IBKR 로그인을 다시 해 주세요. 로그인하면 결과를 다시 확인하고, 체결되지 않았으면 메일로 알려 드려요.",
    ]
    if link:
        lines += ["", link]
    return "[포트폴리오] IBKR 로그인이 필요해요", "\n".join(lines)
