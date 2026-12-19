"""Stays: hotels and vacation rentals for your trips, from Google Hotels via
SerpApi (https://serpapi.com/google-hotels-api).

Each of your trips' places is searched on the trip's own dates, once for
hotels and once for rentals, cheapest first among places rated 4+. SerpApi's
free plan is 250 searches a month, so searches are rationed: a place is only
searched again after `stays.refresh_days`, never more than
`stays.monthly_searches` in a calendar month, and that budget is spread
evenly over the month so it can't all go in the first week."""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Callable
from urllib.parse import quote_plus

import httpx

from .config import Config
from .store import Store

API_URL = "https://serpapi.com/search"
KINDS = ("hotel", "rental")
KEEP = 5  # stays kept per search (the page shows the first few)


class StaysAuthError(Exception):
    """SerpApi rejected the key, or the account is out of searches."""


@dataclass(frozen=True)
class Search:
    window: str
    dest: str
    dest_name: str
    kind: str
    check_in: date
    check_out: date


def _num(v) -> Decimal | None:
    try:
        d = Decimal(str(v))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return d if d > 0 else None


def hotels_link(name: str, place: str, check_in: date, check_out: date) -> str:
    q = f"{name} {place}"
    return (f"https://www.google.com/travel/search?q={quote_plus(q)}"
            f"&checkin={check_in.isoformat()}&checkout={check_out.isoformat()}")


def fetch(client: httpx.Client, key: str, s: Search, guests: int, currency: str, country: str) -> list[dict]:
    params = {
        "engine": "google_hotels",
        "q": s.dest_name,
        "check_in_date": s.check_in.isoformat(),
        "check_out_date": s.check_out.isoformat(),
        "adults": guests,
        "currency": currency,
        "gl": country.lower(),
        "hl": "en",
        "sort_by": 3,  # lowest price
        "rating": 8,  # 4.0+
        "api_key": key,
    }
    if s.kind == "rental":
        params["vacation_rentals"] = "true"
    r = client.get(API_URL, params=params)
    if r.status_code in (401, 403, 429):
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        raise StaysAuthError(body.get("error") or f"SerpApi answered {r.status_code}")
    r.raise_for_status()
    body = r.json()
    if body.get("error"):
        # "hasn't returned any results" is an empty answer, not a failure
        if "any results" in body["error"]:
            return []
        raise ValueError(body["error"])

    out = []
    for p in body.get("properties") or []:
        night = _num((p.get("rate_per_night") or {}).get("extracted_lowest"))
        if not p.get("name") or night is None:
            continue
        total = _num((p.get("total_rate") or {}).get("extracted_lowest"))
        images = p.get("images") or [{}]
        out.append({
            "name": p["name"],
            "night_cents": int(night * 100),
            "total_cents": None if total is None else int(total * 100),
            "rating": p.get("overall_rating"),
            "reviews": p.get("reviews"),
            "type": p.get("type"),
            "thumbnail": images[0].get("thumbnail"),
            "link": p.get("link") or hotels_link(p["name"], s.dest_name, s.check_in, s.check_out),
        })
    out.sort(key=lambda x: x["night_cents"])
    return out[:KEEP]


def plan(cfg: Config, store: Store, today: date) -> list[Search]:
    """Every (trip, place, kind) due a search, most overdue first, then soonest trip."""
    names = {p.code: p.name for p in cfg.destinations.curated}
    guests = cfg.stays.guests
    due = []
    for w in cfg.travel_windows:
        if w.depart <= today:
            continue
        for code in w.destinations:
            for kind in KINDS:
                s = Search(w.name, code, names.get(code, code), kind, w.depart, w.return_on)
                last = store.latest_stays(code, kind, w.depart, w.return_on, guests)
                age = (today - datetime.fromisoformat(last[0]).date()).days if last else 10_000
                if age >= cfg.stays.refresh_days:
                    due.append((-age, w.depart, s))
    due.sort(key=lambda t: (t[0], t[1]))
    return [s for _, _, s in due]


def allowance(cfg: Config, store: Store, now: datetime) -> int:
    """Searches this scan may spend: what's left of today's even share of the
    monthly budget, and never past the month's total."""
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    used_month = store.stay_searches_since(start_of_day.replace(day=1))
    used_today = store.stay_searches_since(start_of_day)
    days_left = calendar.monthrange(now.year, now.month)[1] - now.day + 1  # today included
    # what was left this morning, shared evenly over the rest of the month
    share = -(-(cfg.stays.monthly_searches - used_month + used_today) // days_left)  # ceil
    return max(0, min(cfg.stays.monthly_searches - used_month, share - used_today))


def refresh(cfg: Config, store: Store, key: str, log: Callable[[str], None]) -> None:
    if not cfg.stays.enabled:
        return
    now = datetime.now()
    due = plan(cfg, store, now.date())
    budget = allowance(cfg, store, now)
    if not due:
        return
    if budget <= 0:
        log(f"stays: {len(due)} searches due, none left in today's share of the monthly budget")
        return
    run = due[:budget]
    ok = failed = 0
    with httpx.Client(timeout=30) as client:
        for s in run:
            try:
                stays = fetch(client, key, s, cfg.stays.guests, cfg.general.currency, cfg.general.country)
            except StaysAuthError as e:
                log(f"stays: {e}")
                store.record_stay_search(s, cfg.stays.guests, cfg.general.currency, None, str(e))
                break
            except (httpx.HTTPError, ValueError) as e:
                failed += 1
                store.record_stay_search(s, cfg.stays.guests, cfg.general.currency, None, str(e))
                continue
            ok += 1
            store.record_stay_search(s, cfg.stays.guests, cfg.general.currency, stays, None)
    log(f"stays: {ok} searched, {failed} failed, {len(due) - len(run)} waiting for budget")
