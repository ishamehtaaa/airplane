"""Push notifications for new deals via Telegram.

Credentials come from [notify] in config.toml, overridable by env vars
(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID) — use env for the token if you
don't want it sitting in the config file.
"""

from __future__ import annotations

import html
import os
import time
from dataclasses import dataclass
from datetime import date
from typing import Callable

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


@dataclass(frozen=True)
class Message:
    """One outgoing notification message and the alerts it contains."""

    text: str
    alerts: list[DealAlert]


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


def build_messages(alerts: list[DealAlert], per_message: int = 20) -> list[Message]:
    """Every deal, grouped by destination, split into Telegram-sized chunks.

    Returns Messages pairing each HTML-formatted body (titles added per
    chunk) with the alerts it contains.
    """
    if not alerts:
        return []
    ordered = sorted(alerts, key=lambda a: (a.dest_name, a.route, a.price))

    chunks: list[tuple[str, list[DealAlert]]] = []
    lines: list[str] = []
    chunk_alerts: list[DealAlert] = []
    count = 0
    last_header: str | None = None

    def flush() -> None:
        nonlocal lines, chunk_alerts, count, last_header
        if lines:
            chunks.append(("\n".join(lines), chunk_alerts))
        lines, chunk_alerts, count, last_header = [], [], 0, None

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
        chunk_alerts.append(a)
        count += 1
    flush()

    n = len(chunks)
    total = len(alerts)
    title = f"✈️ {total} new flight deal{'s' if total != 1 else ''}"
    if n == 1:
        body, contained = chunks[0]
        return [Message(f"<b>{title}</b>\n\n{body}", contained)]
    return [
        Message(f"<b>{title} ({i + 1}/{n})</b>\n\n{body}", contained)
        for i, (body, contained) in enumerate(chunks)
    ]


def _len(lines: list[str]) -> int:
    return sum(len(ln) + 1 for ln in lines)


class TelegramNotifier:
    channel = "telegram"

    # Longest we'll honor Telegram's 429 retry_after before giving up.
    MAX_RETRY_AFTER = 60.0

    def __init__(
        self,
        token: str,
        chat_id: str,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.token = token
        self.chat_id = chat_id
        self._sleep = sleep

    def _post(self, text: str) -> httpx.Response:
        return httpx.post(
            f"https://api.telegram.org/bot{self.token}/sendMessage",
            json={
                "chat_id": self.chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )

    def _redact(self, detail: str) -> str:
        """The bot token is in the request URL, and httpx errors echo the URL;
        keep it out of anything callers might print or log."""
        return detail.replace(self.token, "***") if self.token else detail

    def send(self, text: str) -> NotifyResult:
        try:
            r = self._post(text)
            if r.status_code == 429:
                # Telegram says how long to back off (parameters.retry_after,
                # seconds); wait it out (capped) and retry once.
                try:
                    wait = float(r.json()["parameters"]["retry_after"])
                except Exception:
                    wait = 3.0
                self._sleep(min(max(wait, 0.0), self.MAX_RETRY_AFTER))
                r = self._post(text)
            r.raise_for_status()
            return NotifyResult(self.channel, True)
        except Exception as e:
            return NotifyResult(self.channel, False, self._redact(str(e)))


def make_notifiers(cfg: Config) -> list:
    n = cfg.notify
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", n.telegram_bot_token)
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", n.telegram_chat_id)

    notifiers = []
    if tg_token and tg_chat:
        notifiers.append(TelegramNotifier(tg_token, tg_chat))
    return notifiers


def send_alerts(
    cfg: Config,
    alerts: list[DealAlert],
    sleep: Callable[[float], None] = time.sleep,
) -> list[tuple[NotifyResult, list[DealAlert]]]:
    """Send alerts on every configured channel, paced to respect Telegram's
    ~1 msg/sec rate limit.

    Returns one (result, alerts covered by that message) pair per
    (notifier, message) send, so callers can tell exactly which alerts went out.
    """
    if not alerts:
        return []
    notifiers = make_notifiers(cfg)
    messages = build_messages(alerts, cfg.notify.max_lines)
    results: list[tuple[NotifyResult, list[DealAlert]]] = []
    for n in notifiers:
        for m in messages:
            if results:
                sleep(1.1)
            results.append((n.send(m.text), m.alerts))
    return results
