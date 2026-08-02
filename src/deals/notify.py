"""Push notifications for new deals via Telegram.

Credentials come from [notify] in config.toml, overridable by env vars
(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID) — use env for the token if you
don't want it sitting in the config file.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import httpx

from .config import Config


@dataclass(frozen=True)
class DealAlert:
    """One notifiable deal, already formatted for humans."""

    dest_name: str
    route: str  # "YVR→NRT"
    dates: str  # "Wed Nov 25 → Sat Dec 05 (10d)"
    price: str  # "C$959"
    reason: str  # "under C$1200 cap" / "27% below median"
    link: str


@dataclass(frozen=True)
class NotifyResult:
    channel: str
    ok: bool
    detail: str = ""


def build_digest(alerts: list[DealAlert], max_lines: int) -> tuple[str, str]:
    """Returns (title, plain-text body)."""
    if len(alerts) == 1:
        a = alerts[0]
        return (
            f"✈️ {a.dest_name} {a.price}",
            f"{a.route} · {a.dates}\n{a.reason}\n{a.link}",
        )
    title = f"✈️ {len(alerts)} new flight deals"
    lines = [
        f"{a.dest_name} {a.price} · {a.dates} · {a.reason}\n{a.link}"
        for a in alerts[:max_lines]
    ]
    if len(alerts) > max_lines:
        lines.append(f"…and {len(alerts) - max_lines} more on the dashboard")
    return title, "\n\n".join(lines)


class TelegramNotifier:
    channel = "telegram"

    def __init__(self, token: str, chat_id: str) -> None:
        self.token = token
        self.chat_id = chat_id

    def send(self, title: str, body: str, click_url: str | None = None) -> NotifyResult:
        try:
            r = httpx.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json={
                    "chat_id": self.chat_id,
                    "text": f"{title}\n\n{body}",
                    "disable_web_page_preview": True,
                },
                timeout=15,
            )
            r.raise_for_status()
            return NotifyResult(self.channel, True)
        except Exception as e:
            return NotifyResult(self.channel, False, str(e))


def make_notifiers(cfg: Config) -> list:
    n = cfg.notify
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", n.telegram_bot_token)
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", n.telegram_chat_id)

    notifiers = []
    if tg_token and tg_chat:
        notifiers.append(TelegramNotifier(tg_token, tg_chat))
    return notifiers


def send_alerts(cfg: Config, alerts: list[DealAlert]) -> list[NotifyResult]:
    if not alerts:
        return []
    notifiers = make_notifiers(cfg)
    title, body = build_digest(alerts, cfg.notify.max_lines)
    click = alerts[0].link if len(alerts) == 1 else None
    return [n.send(title, body, click) for n in notifiers]
