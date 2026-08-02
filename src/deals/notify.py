"""Push notifications for new deals via Telegram.

Credentials come from [notify] in config.toml, overridable by env vars
(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID) — use env for the token if you
don't want it sitting in the config file.
"""

from __future__ import annotations

import html
import os
from dataclasses import dataclass
from datetime import date

import httpx

from .config import Config

# Telegram hard limit is 4096 chars/message; leave headroom for the title line.
MAX_MESSAGE_CHARS = 3800


@dataclass(frozen=True)
class DealAlert:
    dest_name: str
    route: str  # "YVR→NRT"
    depart: date
    ret: date
    days: int
    price: str  # "C$959"
    pct_below: float | None  # % below historical median, when that's why it's a deal
    link: str


@dataclass(frozen=True)
class NotifyResult:
    channel: str
    ok: bool
    detail: str = ""


def _dates(depart: date, ret: date) -> str:
    if depart.month == ret.month:
        return f"{depart:%b} {depart.day}–{ret.day}"
    return f"{depart:%b} {depart.day} – {ret:%b} {ret.day}"


def _deal_line(a: DealAlert) -> str:
    line = (
        f'<a href="{html.escape(a.link, quote=True)}">{_dates(a.depart, a.ret)}</a>'
        f" · {a.days}d · <b>{html.escape(a.price)}</b>"
    )
    if a.pct_below is not None:
        line += f" · {a.pct_below:.0f}%↓"
    return line


def _group_header(a: DealAlert) -> str:
    return f"<b>{html.escape(a.dest_name)}</b> · {html.escape(a.route)}"


def build_messages(alerts: list[DealAlert], per_message: int = 20) -> list[str]:
    """Every deal, grouped by destination, split into Telegram-sized chunks.

    Returns HTML-formatted message bodies (titles added per chunk).
    """
    if not alerts:
        return []
    ordered = sorted(alerts, key=lambda a: (a.dest_name, a.route, a.price))

    bodies: list[str] = []
    lines: list[str] = []
    count = 0
    last_header: str | None = None

    def flush() -> None:
        nonlocal lines, count, last_header
        if lines:
            bodies.append("\n".join(lines))
        lines, count, last_header = [], 0, None

    for a in ordered:
        header = _group_header(a)
        line = _deal_line(a)
        needed = len(header) + len(line) + 2
        if count >= per_message or (lines and _len(lines) + needed > MAX_MESSAGE_CHARS):
            flush()
        if header != last_header:
            if lines:
                lines.append("")  # blank line between destination groups
            lines.append(header)
            last_header = header
        lines.append(line)
        count += 1
    flush()

    n = len(bodies)
    total = len(alerts)
    title = f"✈️ {total} new flight deal{'s' if total != 1 else ''}"
    if n == 1:
        return [f"<b>{title}</b>\n\n{bodies[0]}"]
    return [f"<b>{title} ({i + 1}/{n})</b>\n\n{b}" for i, b in enumerate(bodies)]


def _len(lines: list[str]) -> int:
    return sum(len(ln) + 1 for ln in lines)


class TelegramNotifier:
    channel = "telegram"

    def __init__(self, token: str, chat_id: str) -> None:
        self.token = token
        self.chat_id = chat_id

    def send(self, text: str) -> NotifyResult:
        try:
            r = httpx.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json={
                    "chat_id": self.chat_id,
                    "text": text,
                    "parse_mode": "HTML",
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
    messages = build_messages(alerts, cfg.notify.max_lines)
    results: list[NotifyResult] = []
    for n in notifiers:
        for m in messages:
            results.append(n.send(m))
    return results
