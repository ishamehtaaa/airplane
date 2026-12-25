"""What counts as a deal, and Google's own deals list.

One rule everywhere: a deal is a fare at least DEAL_PCT under what Google says
it usually costs (the same line Google draws for its own "% less than usual"
badge). For fares the scan prices itself, the usual price comes with the page,
free (google.py). Deals to places you'd never have thought to search come from
Google's deals list via SerpApi (https://serpapi.com/google-flights-deals-api):
one search per trip, on its dates (surprises: places you didn't pick), and one
for any dates (other fares). They share the monthly SerpApi budget with stays;
nothing else uses it."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Callable

import httpx

from . import stays
from .config import Config
from .store import Store

API_URL = "https://serpapi.com/search"
DEAL_PCT = 20
REFRESH_DAYS = 4
NIGHTS_SLACK = 2  # surprises may be this many nights longer or shorter than the trip
MAX_FLYING = 0.2  # …and spend at most this share of it in the air


class AuthError(Exception):
    """SerpApi rejected the key, or the account is out of searches."""


@dataclass(frozen=True)
class Search:
    depart: str = ""  # a trip's dates; "" for any dates
    ret: str = ""
    flex_days: int = 0


def pct_under(price: Decimal | float, usual: Decimal | float | None) -> float | None:
    """How far under the usual price, in % (negative = over)."""
    if not usual:
        return None
    return float((Decimal(str(usual)) - Decimal(str(price))) / Decimal(str(usual)) * 100)


def is_deal(price: Decimal | float, usual: Decimal | float | None) -> bool:
    under = pct_under(price, usual)
    return under is not None and under >= DEAL_PCT


# ---- searching ----


def _params(cfg: Config, s: Search) -> dict:
    out = {"engine": "google_flights_deals", "departure_id": cfg.general.origins[0],
           "currency": cfg.general.currency, "gl": cfg.general.country.lower(), "hl": "en"}
    if s.depart:
        def around(day: str) -> str:
            d, flex = date.fromisoformat(day), timedelta(days=s.flex_days)
            first = max(d - flex, date.today() + timedelta(days=1))
            return f"{first},{d + flex}" if flex else day
        out |= {"outbound_date": around(s.depart), "return_date": around(s.ret)}
    return out


def fetch(client: httpx.Client, key: str, cfg: Config, s: Search) -> list[dict]:
    r = client.get(API_URL, params=_params(cfg, s) | {"api_key": key})
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code in (401, 403, 429):
        raise AuthError(body.get("error") or f"SerpApi answered {r.status_code}")
    error = body.get("error")
    if error and "any results" not in error:  # "hasn't returned any results" is an empty answer
        raise ValueError(error)
    if r.status_code != 200 and not error:  # never the URL: it has the key in it
        raise ValueError(f"SerpApi answered {r.status_code}")
    out = []
    for d in body.get("deals") or []:
        row = {"dest": d.get("arrival_airport_code"), "name": d.get("name"), "price": d.get("price"),
               "usual": d.get("average_price"), "depart": d.get("outbound_date"), "return": d.get("return_date"),
               "minutes": d.get("flight_duration") or 0, "link": d.get("flight_link")}
        if all(v is not None for v in row.values()) and is_deal(row["price"], row["usual"]):
            out.append(row)
    return out


def plan(cfg: Config, store: Store, now: datetime) -> tuple[list[Search], list[Search]]:
    """(never answered, due again), the latter most overdue first. A failed
    search waits a day before it is tried again."""
    wanted = [Search(w.depart.isoformat(), w.return_on.isoformat(), w.flex_days)
              for w in sorted(cfg.travel_windows, key=lambda w: w.depart) if cfg.trip_departures(w, now.date())]
    new, again = [], []
    for s in [*wanted, Search()]:
        answered, tried = store.deal_search_times(s.depart, s.ret, cfg.general.currency)
        if tried and now - datetime.fromisoformat(tried) < timedelta(days=1):
            continue
        if answered is None:
            new.append(s)
        elif now - datetime.fromisoformat(answered) >= timedelta(days=REFRESH_DAYS):
            again.append((answered, s))
    return new, [s for _, s in sorted(again, key=lambda t: t[0])]


def refresh(cfg: Config, store: Store, key: str, log: Callable[[str], None]) -> None:
    """New trips are searched at once, budget permitting; repeats use at most
    half the day's share, so stays get theirs."""
    now = datetime.now()
    new, again = plan(cfg, store, now)
    month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_left = max(cfg.stays.monthly_searches - store.searches_since(month), 0)
    run = new[:month_left]
    run += again[: max((stays.allowance(cfg, store, now) + 1) // 2 - len(run), 0)]
    if not run:
        if new or again:
            log(f"deals: {len(new) + len(again)} searches due, none left in the budget")
        return
    ok = failed = 0
    with httpx.Client(timeout=60) as client:
        for s in run:
            data, error, stop = None, None, False
            try:
                data = fetch(client, key, cfg, s)
                ok += 1
            except AuthError as e:
                error, stop = str(e), True
            except httpx.HTTPError as e:
                error = type(e).__name__
            except (ValueError, TypeError, AttributeError) as e:
                error = str(e)
            failed += error is not None
            store.record_deal_search(s.depart, s.ret, cfg.general.currency,
                                     None if data is None else json.dumps(data, ensure_ascii=False), error)
            if error:
                log(f"deals: {s.depart or 'any dates'}: {error}")
            if stop:
                break
    log(f"deals: {ok} searched, {failed} failed, {len(new) + len(again) - ok - failed} waiting")


# ---- reading ----


def deals(cfg: Config, store: Store, today: date, w=None) -> list[dict]:
    """Google's deals, best first: on a trip's dates to places you didn't pick
    for it, or (no trip) on any dates."""
    found = store.latest_deals(w.depart.isoformat() if w else "", w.return_on.isoformat() if w else "",
                               cfg.general.currency)

    def city(code: str) -> tuple[str, str]:
        a = store.airport(code)
        return (a["city"], a["country"]) if a is not None and a["city"] else (code, "")

    picked = {city(c) for c in w.destinations} if w else set()  # Gatwick is no surprise when you picked Heathrow
    out = []
    for d in found:
        depart, ret = date.fromisoformat(d["depart"]), date.fromisoformat(d["return"])
        nights = (ret - depart).days
        if depart <= today or city(d["dest"]) in picked:
            continue
        if w and (abs(nights - w.nights) > NIGHTS_SLACK or d["minutes"] * 2 > nights * 24 * 60 * MAX_FLYING):
            continue
        out.append(d | {"nights": nights, "under": pct_under(d["price"], d["usual"])})
    return sorted(out, key=lambda d: -d["under"])
