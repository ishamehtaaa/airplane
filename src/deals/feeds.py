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


def poll(cfg, store, notify: bool, log=print) -> list[FeedItem]:
    """Fetch every feed and return its new posts, sending them to Telegram when
    `notify` is set. A source's first poll is seeded silently, so it doesn't
    announce its backlog. Posts are marked seen only once their message has
    sent, so failed sends retry next poll."""
    from . import notify as tg

    store.prune_feed_seen()
    items = []
    with httpx.Client() as client:
        for src in cfg.feeds.sources:
            try:
                items.extend(parse_feed(fetch_feed(client, src.url), src.name))
            except Exception as e:  # one bad source never stops the poll
                log(f"[feeds] {src.name} failed: {e}")
    fresh, seed = partition_new(store, filter_items(items, cfg.feeds.include, cfg.feeds.exclude))
    if seed:
        store.mark_feed_seen(seed)
        log(f"[feeds] seeded {len(seed)} existing posts")
    if not fresh:
        return []
    if not notify or not tg.configured():
        store.mark_feed_seen(fresh)
        return fresh
    n = len(fresh)
    entries = [(f"<b>{html.escape(it.source)}</b>", _item_line(it), it)
               for it in sorted(fresh, key=lambda it: it.source)]
    sent, errors = tg.send_all(tg.messages(f"📰 {n} new deal post{'s' if n != 1 else ''}", entries))
    store.mark_feed_seen(sent)
    for err in errors:
        log(f"[feeds] telegram failed: {err}")
    log(f"[feeds] {len(sent)}/{n} new posts sent")
    return fresh
