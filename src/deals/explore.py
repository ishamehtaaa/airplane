"""Explore: your places on any dates, for free.

Trips only price their own dates. Explore asks the Travelpayouts (Aviasales)
Data API, which is free and holds cached prices from real searches a few days
old, for round trips to each of your places in every month Google prices, and
picks the cheapest dates for each. The scan then prices those on Google, which
also says what they usually cost; only deals (prices.py) are shown."""

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

import httpx

from .config import Config
from .places import haul
from .store import Store

API_URL = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
CONFIRM = 10  # places priced on Google per scan (one query each)


class ExploreAuthError(Exception):
    """The API rejected the token."""


@dataclass(frozen=True)
class Find:
    dest: str
    name: str
    haul: str
    depart: date
    ret: date
    below: float  # share under the place's median cached price


def _months(first: date, last: date) -> list[str]:
    out, (y, m) = [], (first.year, first.month)
    while (y, m) <= (last.year, last.month):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _fetch(client: httpx.Client, token: str, origin: str, dest: str, month: str, currency: str) -> list:
    params = {"origin": origin, "destination": dest, "departure_at": month, "one_way": "false", "direct": "false",
              "sorting": "price", "limit": 1000, "currency": currency.lower()}
    r = client.get(API_URL, params=params, headers={"X-Access-Token": token})
    if r.status_code in (401, 403):
        raise ExploreAuthError(f"Travelpayouts rejected TRAVELPAYOUTS_TOKEN (HTTP {r.status_code})")
    r.raise_for_status()
    body = r.json()
    if not body.get("success"):
        raise ValueError(body.get("error", "API error"))
    return body.get("data") or []


def _parse(row: dict) -> tuple[date, date, Decimal] | None:
    try:
        dep = date.fromisoformat(row["departure_at"][:10])
        ret = date.fromisoformat(row["return_at"][:10])
        price = Decimal(str(row["price"]))
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None  # one-way or malformed row
    return (dep, ret, price) if ret > dep and price > 0 else None


def sweep(cfg: Config, store: Store, token: str, today: date) -> tuple[list[Find], int]:
    """(each place's cheapest dates, biggest bargains first; failed calls)"""
    origin = cfg.general.origins[0]
    first = today + timedelta(days=cfg.general.lead_days)
    last = today + timedelta(days=cfg.general.horizon_days)
    finds, calls, errors = [], 0, 0
    with httpx.Client(timeout=30) as client:
        for place in cfg.destinations.curated:
            h = haul(cfg, store, place.code, place.haul)
            nights = cfg.trip_length[h]
            fares = []
            for month in _months(first, last):
                if calls:
                    time.sleep(0.2)  # API allows ~300 calls/min
                calls += 1
                try:
                    rows = _fetch(client, token, origin, place.code, month, cfg.general.currency)
                except (httpx.HTTPError, ValueError):
                    errors += 1
                    continue
                fares += filter(None, map(_parse, rows))
            fits = [f for f in fares if first <= f[0] and f[1] <= last and nights.min <= (f[1] - f[0]).days <= nights.max]
            if fits:
                dep, ret, price = min(fits, key=lambda f: f[2])
                median = Decimal(statistics.median(f[2] for f in fares))
                finds.append(Find(place.code, place.name, h, dep, ret, float(1 - price / median)))
    finds.sort(key=lambda f: -f.below)
    return finds, errors
