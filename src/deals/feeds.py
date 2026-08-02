"""Ingest flight-deal blog feeds (RSS 2.0 / Atom) and turn new posts into
Telegram messages.

Blogs like YVR Deals surface mistake fares and flash sales that price scanning
structurally misses (wrong booking class, package-only, error fares pulled in
hours). Sources live in [feeds] in config.toml; seen posts are tracked in the
feed_seen table so each post is announced once.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree as ET

import httpx

# Telegram hard limit is 4096 chars/message; leave headroom (same budget as notify.py).
MAX_MESSAGE_CHARS = 3800
SUMMARY_CHARS = 300
# Some WordPress/Cloudflare hosts 403 default python/curl User-Agents.
USER_AGENT = "Mozilla/5.0 (compatible; deals-feed-reader/1.0; personal flight-deals scanner)"

ATOM_NS = "{http://www.w3.org/2005/Atom}"


class FeedError(Exception):
    """A feed document that can't be parsed at all (single bad items are skipped)."""


@dataclass(frozen=True)
class FeedItem:
    source: str
    guid: str
    title: str
    link: str
    published: datetime | None
    summary: str  # plain text, truncated to ~SUMMARY_CHARS


def _clean_text(raw: str | None, limit: int = SUMMARY_CHARS) -> str:
    """HTML fragment -> collapsed plain text, truncated to `limit` chars."""
    text = re.sub(r"(?s)<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def _text(el: ET.Element | None) -> str:
    return (el.text or "").strip() if el is not None else ""


def _rss_item(el: ET.Element, source: str) -> FeedItem | None:
    title = _text(el.find("title"))
    link = _text(el.find("link"))
    if not title or not link:
        return None  # malformed item: skip, don't fail the feed
    guid = _text(el.find("guid")) or link
    published: datetime | None = None
    pub = _text(el.find("pubDate"))
    if pub:
        try:
            published = parsedate_to_datetime(pub)
        except (TypeError, ValueError):
            published = None
    return FeedItem(
        source=source,
        guid=guid,
        title=title,
        link=link,
        published=published,
        summary=_clean_text(_text(el.find("description"))),
    )


def _atom_date(el: ET.Element, tag: str) -> datetime | None:
    raw = _text(el.find(f"{ATOM_NS}{tag}"))
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _atom_entry(el: ET.Element, source: str) -> FeedItem | None:
    title = _text(el.find(f"{ATOM_NS}title"))
    link = ""
    links = el.findall(f"{ATOM_NS}link")
    for ln in links:  # prefer rel="alternate", fall back to any href
        if ln.get("rel", "alternate") == "alternate" and ln.get("href"):
            link = ln.get("href", "")
            break
    if not link:
        link = next((ln.get("href", "") for ln in links if ln.get("href")), "")
    if not title or not link:
        return None
    summary = _text(el.find(f"{ATOM_NS}summary")) or _text(el.find(f"{ATOM_NS}content"))
    return FeedItem(
        source=source,
        guid=_text(el.find(f"{ATOM_NS}id")) or link,
        title=title,
        link=link,
        published=_atom_date(el, "published") or _atom_date(el, "updated"),
        summary=_clean_text(summary),
    )


def parse_feed(xml_text: str, source: str) -> list[FeedItem]:
    """Parse an RSS 2.0 or Atom document. Malformed documents raise FeedError;
    malformed individual items are silently skipped."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        raise FeedError(f"{source}: not a valid feed: {e}") from e

    if root.tag == "rss":
        channel = root.find("channel")
        if channel is None:
            raise FeedError(f"{source}: RSS feed has no <channel>")
        parsed = [_rss_item(el, source) for el in channel.findall("item")]
    elif root.tag == f"{ATOM_NS}feed":
        parsed = [_atom_entry(el, source) for el in root.findall(f"{ATOM_NS}entry")]
    else:
        raise FeedError(f"{source}: unrecognized feed root element <{root.tag}>")
    return [it for it in parsed if it is not None]


def fetch_feed(client: httpx.Client, url: str) -> str:
    """GET a feed with a descriptive User-Agent (default clients get 403'd by
    some hosts) and a bounded timeout."""
    r = client.get(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.5",
        },
        timeout=20.0,
        follow_redirects=True,
    )
    r.raise_for_status()
    return r.text


def filter_items(items: list[FeedItem], include: list[str], exclude: list[str]) -> list[FeedItem]:
    """Case-insensitive substring filters over title+summary.

    Empty include = everything passes; exclude always wins over include.
    """
    inc = [s.lower() for s in include]
    exc = [s.lower() for s in exclude]
    out = []
    for it in items:
        haystack = f"{it.title} {it.summary}".lower()
        if any(s in haystack for s in exc):
            continue
        if inc and not any(s in haystack for s in inc):
            continue
        out.append(it)
    return out


def partition_new(store, items: list[FeedItem]) -> tuple[list[FeedItem], list[FeedItem]]:
    """Split current feed items into (fresh, seed).

    fresh: unseen items from sources we've polled before — announce these.
    seed: unseen items from never-before-seen sources — mark them seen
    silently so a new source doesn't spam its entire backlog on first poll.
    """
    seen_sources = store.seen_feed_sources()
    unseen = store.unseen_feed_items(items)
    fresh = [it for it in unseen if it.source in seen_sources]
    seed = [it for it in unseen if it.source not in seen_sources]
    return fresh, seed


def _item_line(it: FeedItem) -> str:
    line = f'<a href="{html.escape(it.link, quote=True)}">{html.escape(it.title)}</a>'
    if it.published is not None:
        line += f" · {it.published:%b} {it.published.day}"
    return line


def build_feed_chunks(items: list[FeedItem]) -> list[tuple[str, list[FeedItem]]]:
    """Telegram-HTML messages grouped by source under a bold header, chunked
    under the message budget. Returns (text, items covered) pairs so callers
    can mark exactly the items whose message actually went out."""
    if not items:
        return []
    ordered = sorted(items, key=lambda it: it.source)  # stable: keeps feed order per source

    chunks: list[tuple[list[str], list[FeedItem]]] = []
    lines: list[str] = []
    chunk_items: list[FeedItem] = []
    last_header: str | None = None

    def flush() -> None:
        nonlocal lines, chunk_items, last_header
        if lines:
            chunks.append((lines, chunk_items))
        lines, chunk_items, last_header = [], [], None

    for it in ordered:
        header = f"<b>{html.escape(it.source)}</b>"
        line = _item_line(it)
        needed = len(header) + len(line) + 2
        if lines and sum(len(ln) + 1 for ln in lines) + needed > MAX_MESSAGE_CHARS:
            flush()
        if header != last_header:
            if lines:
                lines.append("")  # blank line between source groups
            lines.append(header)
            last_header = header
        lines.append(line)
        chunk_items.append(it)
    flush()

    n = len(chunks)
    total = len(items)
    title = f"📰 {total} new deal post{'s' if total != 1 else ''}"
    out: list[tuple[str, list[FeedItem]]] = []
    for i, (body_lines, covered) in enumerate(chunks):
        head = f"<b>{title}</b>" if n == 1 else f"<b>{title} ({i + 1}/{n})</b>"
        out.append((head + "\n\n" + "\n".join(body_lines), covered))
    return out


def build_feed_messages(items: list[FeedItem]) -> list[str]:
    return [text for text, _ in build_feed_chunks(items)]
