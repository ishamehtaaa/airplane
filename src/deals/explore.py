"""Explore: cheap fares you weren't looking for.

Trips only price your own dates and places. Explore asks the Travelpayouts
(Aviasales) Data API, which is free and holds cached prices from real searches,
a few days old, for the cheapest round trips from your first origin to
anywhere, plus each of your places, for every month Google prices.

A fare is a find when it's well under that route's usual cached price, or, for
your own places, under your price limit. The scan then spends a few Google
queries confirming the best finds before anything is shown or alerted."""

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

import httpx

from .config import Config
from .dashboard import thresholds_for
from .google import FareResult
from .places import METRO_AIRPORT, haul
from .scoring import RouteBaseline, score
from .store import Store

API_URL = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
CONFIRM = 10  # finds confirmed on Google per scan (one query each)


class ExploreAuthError(Exception):
    """The API rejected the token."""


@dataclass(frozen=True)
class Find:
    dest: str
    depart: date
    ret: date
    price: Decimal
    typical: Decimal | None  # median cached price for the route
    haul: str
    below_pct: float  # % under typical (0 when found by your price limit only)


@dataclass
class Sweep:
    finds: list[Find] = field(default_factory=list)  # best first
    calls: int = 0
    errors: int = 0
    routes: int = 0  # destinations with any cached price


def _months(first: date, last: date) -> list[str]:
    out, (y, m) = [], (first.year, first.month)
    while (y, m) <= (last.year, last.month):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _fetch(client: httpx.Client, token: str, origin: str, dest: str | None, month: str, currency: str) -> list:
    params = {"origin": origin, "departure_at": month, "one_way": "false", "direct": "false",
              "sorting": "price", "limit": 1000, "currency": currency.lower()}
    if dest:
        params["destination"] = dest
    r = client.get(API_URL, params=params, headers={"X-Access-Token": token})
    if r.status_code in (401, 403):
        raise ExploreAuthError(f"Travelpayouts rejected TRAVELPAYOUTS_TOKEN (HTTP {r.status_code})")
    r.raise_for_status()
    body = r.json()
    if not body.get("success"):
        raise ValueError(body.get("error", "API error"))
    return body.get("data") or []


def _parse(row: dict) -> tuple[str, date, date, Decimal] | None:
    try:
        dest = METRO_AIRPORT.get(row["destination"], row["destination"])
        dep = date.fromisoformat(row["departure_at"][:10])
        ret = date.fromisoformat(row["return_at"][:10])
        price = Decimal(str(row["price"]))
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None  # one-way or malformed row
    return (dest, dep, ret, price) if ret > dep and price > 0 else None


def sweep(cfg: Config, store: Store, token: str, today: date) -> Sweep:
    origin = cfg.general.origins[0]
    places = {p.code: p for p in cfg.destinations.curated}
    first = today + timedelta(days=cfg.general.lead_days)
    last = today + timedelta(days=cfg.general.horizon_days)
    out = Sweep()

    prices: dict[str, dict[tuple[date, date], Decimal]] = {}
    with httpx.Client(timeout=30) as client:
        for month in _months(first, last):
            for dest in [None, *places]:  # None = anywhere
                if out.calls:
                    time.sleep(0.2)  # API allows ~300 calls/min
                out.calls += 1
                try:
                    rows = _fetch(client, token, origin, dest, month, cfg.general.currency)
                except (httpx.HTTPError, ValueError):
                    out.errors += 1
                    continue
                for row in rows:
                    parsed = _parse(row)
                    if parsed is None or parsed[0] == origin:
                        continue
                    code, dep, ret, price = parsed
                    code = dest or code  # a place asked by name may come back as its metro code
                    trips = prices.setdefault(code, {})
                    trips[(dep, ret)] = min(price, trips.get((dep, ret), price))

    out.routes = len(prices)
    pct = cfg.thresholds.below_median_pct
    for code, trips in prices.items():
        place = places.get(code)
        h = haul(cfg, store, code, place.haul if place else None)
        all_prices = sorted(trips.values())
        typical = Decimal(statistics.median(all_prices))
        baseline = RouteBaseline(median=typical, min=all_prices[0], points=len(all_prices))
        has_typical = len(all_prices) >= cfg.thresholds.min_history_points
        thresholds = thresholds_for(cfg, code)
        nights = cfg.trip_length[h]
        best = None
        for (dep, ret), price in trips.items():
            if not (first <= dep <= last and nights.min <= (ret - dep).days <= nights.max):
                continue
            s = score(FareResult(origin, code, dep, ret, price, cfg.general.currency), h, thresholds, baseline)
            if s.is_deal(pct) and (best is None or price < best.price):
                best = Find(code, dep, ret, price, typical if has_typical else None, h,
                            max(s.history_pct or 0.0, 0.0))
        if best:
            out.finds.append(best)
    out.finds.sort(key=lambda f: -f.below_pct)
    return out
