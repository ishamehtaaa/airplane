"""Explore: cheap fares you weren't looking for.

Trips only price your own dates and places. Explore asks the Travelpayouts
(Aviasales) Data API, which is free and holds cached prices from real searches,
a few days old, for the cheapest round trips from your first origin to
anywhere, plus each of your places, for every month Google prices, and to
anywhere on each departure day of your trips.

A fare is a find when it's well under that route's usual cached price, or, for
your own places, under your price limit. The scan then spends a few Google
queries confirming the best finds before anything is shown or alerted.

A surprise is a find for one of your trips: a place you didn't pick, on the
trip's own dates, that is well under either the route's usual cached price or
what the same dates have been going for lately (every place's price on every
trip's dates is saved daily for that)."""

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

import httpx

from .config import Config, TravelWindow
from .google import FareResult
from .places import METRO_AIRPORT, haul
from .scoring import RouteBaseline, score, score_surprise, thresholds_for
from .store import Store

API_URL = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
CONFIRM = 10  # finds confirmed on Google per scan (one query each)
SURPRISES_PER_TRIP = 5  # surprises confirmed on Google per trip per scan (one query each)…
SURPRISES_MAX = 15  # …and per scan, soonest trips first
NIGHTS_SLACK = 2  # cached trips this many nights longer or shorter still say something about yours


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


@dataclass(frozen=True)
class Surprise:
    """A place you didn't pick for a trip that looks cheap on its dates."""

    trip: TravelWindow
    dest: str
    haul: str
    start: date  # departures to price
    end: date
    price: Decimal
    reference: Decimal  # what it's cheap against:
    found_by: str  # "usual" (the route's median) or "drop" (these dates' recent median)
    below_pct: float


@dataclass
class Sweep:
    finds: list[Find] = field(default_factory=list)  # best first
    surprises: list[Surprise] = field(default_factory=list)  # the ones to confirm
    calls: int = 0
    errors: int = 0
    routes: int = 0  # destinations with any cached price


def _months(first: date, last: date) -> list[str]:
    out, (y, m) = [], (first.year, first.month)
    while (y, m) <= (last.year, last.month):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _fetch(client: httpx.Client, token: str, origin: str, dest: str | None, when: str, currency: str) -> list:
    params = {"origin": origin, "departure_at": when, "one_way": "false", "direct": "false",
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

    trips_on = [(w, days) for w in sorted(cfg.travel_windows, key=lambda w: w.depart)
                if (days := cfg.trip_departures(w, today))]
    trip_days = sorted({start + timedelta(days=i) for _, (start, end) in trips_on for i in range((end - start).days + 1)})
    asks = [(month, dest) for month in _months(first, last) for dest in [None, *places]]  # None = anywhere
    asks += [(day.isoformat(), None) for day in trip_days]

    prices: dict[str, dict[tuple[date, date], Decimal]] = {}
    with httpx.Client(timeout=30) as client:
        for when, dest in asks:
            if out.calls:
                time.sleep(0.2)  # API allows ~300 calls/min
            out.calls += 1
            try:
                rows = _fetch(client, token, origin, dest, when, cfg.general.currency)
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
        baseline = RouteBaseline(median=typical, points=len(all_prices))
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
    out.surprises = _surprises(cfg, store, prices, trips_on, today)
    return out


def _surprises(cfg: Config, store: Store, prices: dict[str, dict[tuple[date, date], Decimal]],
               trips_on: list[tuple[TravelWindow, tuple[date, date]]], today: date) -> list[Surprise]:
    """Save today's price to every place on each trip's dates, and pick the
    ones worth confirming: a few per trip, taking turns so an early trip
    can't use up the scan's share."""
    origin, currency = cfg.general.origins[0], cfg.general.currency
    enough = cfg.thresholds.min_history_points
    overrides = {p.code: p.haul for p in cfg.destinations.curated}
    usual = {code: Decimal(statistics.median(t.values())) for code, t in prices.items() if len(t) >= enough}

    def city(code: str) -> tuple[str, str]:
        a = store.airport(code)
        return (a["city"], a["country"]) if a is not None and a["city"] else (code, "")

    per_trip: list[list[Surprise]] = []
    for w, (start, end) in trips_on:
        low: dict[str, Decimal] = {}
        for code, trips in prices.items():
            on_dates = [p for (dep, ret), p in trips.items()
                        if start <= dep <= end and abs((ret - dep).days - w.nights) <= NIGHTS_SLACK]
            if on_dates:
                low[code] = min(on_dates)
        history = store.trip_price_history(today, origin, w.depart, w.return_on, currency)
        store.record_trip_prices(today, origin, w.depart, w.return_on, currency, low)
        duds = store.trip_duds(today, origin, w.depart, w.return_on)
        picked = {city(c) for c in w.destinations}  # Gatwick is no surprise when you picked Heathrow

        found = []
        for code, price in low.items():
            if code in duds or code in w.destinations or city(code) in picked:
                continue
            h = haul(cfg, store, code, overrides.get(code))
            if w.nights * 3 < cfg.trip_length[h].min * 2:
                continue  # too far for so few nights
            refs = []
            if code in usual:
                refs.append((usual[code], "usual"))
            if len(history.get(code, [])) >= enough:
                refs.append((Decimal(statistics.median(history[code])), "drop"))
            if not refs:
                continue
            reference, found_by = max(refs)
            below = float((reference - price) / reference * 100)
            if below >= cfg.thresholds.below_median_pct:
                found.append(Surprise(w, code, h, start, end, price, reference, found_by, below))
        found.sort(key=lambda s: -s.below_pct)
        per_trip.append(found[:SURPRISES_PER_TRIP])
    turns = [found[i] for i in range(SURPRISES_PER_TRIP) for found in per_trip if i < len(found)]
    return turns[:SURPRISES_MAX]


def note_duds(cfg: Config, store: Store, surprises: list[Surprise], fares: list[FareResult], failed: set[str],
              today: date) -> None:
    """Surprises Google didn't back up aren't asked about again until
    tomorrow, so the next-best places get their turn. failed: "trip/place"
    of queries that never got an answer."""
    for s in surprises:
        if f"{s.trip.name}/{s.dest}" in failed:
            continue
        cheap = any(
            f.dest == s.dest and f.trip_length == s.trip.nights and s.start <= f.depart_date <= s.end
            and score_surprise(cfg, f, s.reference).is_deal(cfg.thresholds.below_median_pct)
            for f in fares
        )
        if not cheap:
            store.mark_trip_dud(today, cfg.general.origins[0], s.dest, s.trip.depart, s.trip.return_on)
