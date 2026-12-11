"""Telegram messages. Credentials come from the TELEGRAM_BOT_TOKEN and
TELEGRAM_CHAT_ID environment variables (.env locally, env_file on the server)."""

from __future__ import annotations

import html
import os
import time
from dataclasses import dataclass
from datetime import date
from typing import TypeVar

import httpx

MAX_CHARS = 3800  # Telegram allows 4096 per message
T = TypeVar("T")


@dataclass(frozen=True)
class DealAlert:
    dest_name: str
    route: str  # "YVR→NRT"
    depart: date
    ret: date
    price: str  # "C$959"
    pct_below: float | None  # % under the usual price, when that's why it's a deal
    link: str


def configured() -> bool:
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"))


def send(text: str) -> str | None:
    """Send one HTML message; returns an error description, or None when sent."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    payload = {"chat_id": os.environ.get("TELEGRAM_CHAT_ID", ""), "text": text,
               "parse_mode": "HTML", "disable_web_page_preview": True}
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        r = httpx.post(url, json=payload, timeout=15)
        if r.status_code == 429:  # wait as told (capped), then try once more
            wait = r.json().get("parameters", {}).get("retry_after", 3)
            time.sleep(min(float(wait), 60))
            r = httpx.post(url, json=payload, timeout=15)
        r.raise_for_status()
        return None
    except Exception as e:  # the token is in the URL; keep it out of logs
        return str(e).replace(token, "***") if token else str(e)


def messages(title: str, entries: list[tuple[str, str, T]]) -> list[tuple[str, list[T]]]:
    """(group header, line, item) entries -> Telegram-sized messages, lines
    grouped under their headers. Returns each message with the items it carries,
    so callers mark only what was actually sent."""
    chunks: list[tuple[list[str], list[T]]] = []
    lines: list[str] = []
    items: list[T] = []
    last = None
    for header, line, item in entries:
        if lines and sum(len(x) + 1 for x in lines) + len(header) + len(line) > MAX_CHARS:
            chunks.append((lines, items))
            lines, items, last = [], [], None
        if header != last:
            lines += ([""] if lines else []) + [header]
            last = header
        lines.append(line)
        items.append(item)
    if lines:
        chunks.append((lines, items))
    n = len(chunks)
    return [
        (f"<b>{title}{f' ({i + 1}/{n})' if n > 1 else ''}</b>\n\n" + "\n".join(body), covered)
        for i, (body, covered) in enumerate(chunks)
    ]


def deal_messages(alerts: list[DealAlert]) -> list[tuple[str, list[DealAlert]]]:
    def dates(a: DealAlert) -> str:
        if a.depart.month == a.ret.month:
            return f"{a.depart:%b} {a.depart.day}–{a.ret.day}"
        return f"{a.depart:%b} {a.depart.day} – {a.ret:%b} {a.ret.day}"

    entries = []
    for a in sorted(alerts, key=lambda a: (a.dest_name, a.route, a.depart)):
        line = (f'<a href="{html.escape(a.link, quote=True)}">{dates(a)}</a>'
                f" · {(a.ret - a.depart).days}d · <b>{html.escape(a.price)}</b>")
        if a.pct_below is not None:
            line += f" · {a.pct_below:.0f}%↓"
        entries.append((f"<b>{html.escape(a.dest_name)}</b> · {html.escape(a.route)}", line, a))
    n = len(alerts)
    return messages(f"✈️ {n} new flight deal{'s' if n != 1 else ''}", entries)


def send_all(msgs: list[tuple[str, list[T]]]) -> tuple[list[T], list[str]]:
    """Send messages ~1/s (Telegram's pace). Returns (items sent, errors)."""
    sent: list[T] = []
    errors: list[str] = []
    for i, (text, covered) in enumerate(msgs):
        if i:
            time.sleep(1.1)
        err = send(text)
        if err:
            errors.append(err)
        else:
            sent.extend(covered)
    return sent, errors
