"""Radar: wide deal detection over cached Aviasales prices.

Google Flights (via fli) restricts query volume, so those queries are scarce.
The Travelpayouts/Aviasales Data API is free and serves *cached* prices from
real user searches (typically 2-7 days stale) — good enough to nominate
(origin, destination) routes worth confirming, never good enough to book from.
`deals radar` sweeps it wide; `deals radar --confirm` spends Google queries
only on what the radar flags.

Endpoint: GET https://api.travelpayouts.com/aviasales/v3/prices_for_dates
(token via X-Access-Token header). Cached coverage on YVR routes can be
sparse: a route/month with no data is normal, not an error, so coverage is
counted and reported instead.

No provider imports — one plain HTTPS JSON API behind an injectable fetch.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Callable

import httpx

from .config import Config
from .destinations import Destination
from .providers.base import FareResult
from .schedule import resolve_rules, trip_allowed
from .scoring import DealScore, RouteBaseline, rank_key, score

API_URL = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
AVIASALES_BASE = "https://www.aviasales.com"
API_DELAY_S = 0.2  # limit is ~300 req/min; this is generous
MAX_MONTHS = 12


class RadarError(Exception):
    """Talking to the Aviasales Data API failed for one route/month."""


class RadarAuthError(RadarError):
    """The API rejected the token — retrying other routes is pointless."""


@dataclass(frozen=True)
class RadarCandidate:
    """One cached round-trip price, normalized from an API row."""

    origin: str
    dest: str
    depart_date: date
    return_date: date
    trip_length: int
    price: Decimal
    currency: str
    source_link: str | None = None


@dataclass(frozen=True)
class RadarHit:
    """A kept candidate with its deal score (flagged iff score.is_deal)."""

    dest: Destination
    candidate: RadarCandidate
    score: DealScore


@dataclass
class RadarOutcome:
    months: list[str]
    kept: list[RadarHit] = field(default_factory=list)  # cheapest few per route
    flagged: list[RadarHit] = field(default_factory=list)  # deals only, best first
    routes_total: int = 0
    routes_with_data: int = 0
    empty_routes: list[tuple[str, str]] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)  # (label, message)
    api_calls: int = 0


def radar_months(today: date, lead_days: int, horizon_days: int, months_ahead: int) -> list[str]:
    """YYYY-MM strings from today+lead_days through today+horizon_days,
    capped at months_ahead (hard cap MAX_MONTHS)."""
    start = today + timedelta(days=lead_days)
    end = today + timedelta(days=horizon_days)
    cap = max(1, min(months_ahead, MAX_MONTHS))
    months: list[str] = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month) and len(months) < cap:
        months.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return months


def _parse_iso_date(value) -> date | None:
    """'2026-10-28T07:00:00+02:00' (or plain date) -> date, None if malformed."""
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _parse_row(row, origin: str, dest: str, fallback_currency: str) -> RadarCandidate | None:
    """One API data row -> candidate; None for anything malformed or one-way.

    Keys are taken from the *request* (origin/dest), not the row, so baseline
    lookups stay aligned with how every other part of the tool keys routes.
    """
    if not isinstance(row, dict):
        return None
    price = row.get("price")
    if price is None or isinstance(price, bool):
        return None
    try:
        price_dec = Decimal(str(price))
    except InvalidOperation:
        return None
    if price_dec <= 0:
        return None
    depart = _parse_iso_date(row.get("departure_at"))
    ret = _parse_iso_date(row.get("return_at"))
    if depart is None or ret is None:  # no return_at = one-way row; skip
        return None
    length = (ret - depart).days
    if length <= 0:
        return None
    link = row.get("link")
    source_link = f"{AVIASALES_BASE}{link}" if isinstance(link, str) and link.startswith("/") else None
    currency = row.get("currency")
    return RadarCandidate(
        origin=origin,
        dest=dest,
        depart_date=depart,
        return_date=ret,
        trip_length=length,
        price=price_dec,
        currency=(currency if isinstance(currency, str) and currency else fallback_currency).upper(),
        source_link=source_link,
    )


def fetch_route(
    client: httpx.Client,
    token: str,
    origin: str,
    dest: str,
    month: str,
    currency: str = "cad",
) -> list[RadarCandidate]:
    """One API call: cached round-trip prices for origin->dest departing in
    `month` (YYYY-MM). Malformed rows are skipped; HTTP/auth trouble raises
    RadarError (RadarAuthError for a bad token)."""
    params = {
        "origin": origin,
        "destination": dest,
        "departure_at": month,
        "one_way": "false",  # round trips only, so rows carry return_at
        "direct": "false",
        "sorting": "price",
        "limit": 1000,
        "currency": currency.lower(),
    }
    label = f"{origin}->{dest} {month}"
    try:
        r = client.get(API_URL, params=params, headers={"X-Access-Token": token}, timeout=30.0)
    except httpx.HTTPError as e:
        raise RadarError(f"{label}: network error: {e}") from e
    if r.status_code in (401, 403):
        raise RadarAuthError(
            f"Aviasales Data API rejected the token (HTTP {r.status_code}) — "
            "check TRAVELPAYOUTS_TOKEN (a free travelpayouts.com account provides one)"
        )
    if r.status_code != 200:
        raise RadarError(f"{label}: HTTP {r.status_code}: {r.text[:200]}")
    try:
        payload = r.json()
    except ValueError as e:
        raise RadarError(f"{label}: non-JSON response") from e
    if not isinstance(payload, dict) or not payload.get("success"):
        detail = payload.get("error", "unknown error") if isinstance(payload, dict) else payload
        raise RadarError(f"{label}: API error: {detail}")
    rows = payload.get("data") or []
    if not isinstance(rows, list):
        raise RadarError(f"{label}: unexpected response shape (data is not a list)")
    fallback_currency = str(payload.get("currency") or currency)
    out = []
    for row in rows:
        c = _parse_row(row, origin, dest, fallback_currency)
        if c is not None:
            out.append(c)
    return out


def _as_fare(c: RadarCandidate) -> FareResult:
    """Bridge to the existing scoring machinery (trip_length is derived and
    matches by construction)."""
    return FareResult(
        origin=c.origin,
        dest=c.dest,
        depart_date=c.depart_date,
        return_date=c.return_date,
        price=c.price,
        currency=c.currency,
    )


FetchFn = Callable[[str, str, str], list[RadarCandidate]]


def run_radar(
    cfg: Config,
    destinations: list[Destination],
    origins: list[str],
    today: date,
    token: str,
    baselines: dict[tuple[str, str, int], RouteBaseline],
    *,
    fetch: FetchFn | None = None,
    months_ahead: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
    haul_for: Callable[[str, Destination], str] | None = None,
) -> RadarOutcome:
    """Sweep every (origin, destination) over each month in the window, filter
    candidates through the schedule rules, score against baselines, and keep
    the cheapest few per route (cfg.scan.keep_per_query).

    `fetch(origin, dest, month)` is injectable for tests; the default wraps
    fetch_route with a shared httpx client. Empty data for a route is counted
    as missing coverage, not an error; RadarAuthError aborts the whole run.
    """
    months = radar_months(
        today, cfg.general.lead_days, cfg.general.horizon_days, months_ahead or cfg.radar.months_ahead
    )
    outcome = RadarOutcome(months=months)
    pct = cfg.thresholds.below_median_pct

    client: httpx.Client | None = None
    if fetch is None:
        client = httpx.Client(timeout=30.0)
        currency = cfg.general.currency

        def fetch(o: str, d: str, m: str) -> list[RadarCandidate]:
            return fetch_route(client, token, o, d, m, currency)

    try:
        for dest in destinations:
            # Rules (trip length) come from the primary origin's haul; the
            # per-pair haul below only affects price caps in scoring.
            rules = resolve_rules(cfg, dest.cfg, dest.haul, today)
            for origin in origins:
                pair_haul = haul_for(origin, dest) if haul_for else dest.haul
                outcome.routes_total += 1
                raw: list[RadarCandidate] = []
                for month in months:
                    if outcome.api_calls:  # politeness gap between calls
                        sleep(API_DELAY_S)
                    outcome.api_calls += 1
                    try:
                        raw.extend(fetch(origin, dest.code, month))
                    except RadarAuthError:
                        raise  # bad token fails everywhere; stop immediately
                    except RadarError as e:
                        outcome.errors.append((f"{origin}->{dest.code} {month}", str(e)))
                        break  # this route is failing; don't burn its other months
                if not raw:
                    outcome.empty_routes.append((origin, dest.code))
                    continue
                outcome.routes_with_data += 1

                scored: list[tuple[FareResult, RadarCandidate, DealScore]] = []
                for c in raw:
                    # trip_allowed covers window/weekdays/blackouts (as in scan.py);
                    # length bounds are extra here because cached rows carry
                    # arbitrary stay lengths, unlike per-length Google queries.
                    if not rules.length_min <= c.trip_length <= rules.length_max:
                        continue
                    if not trip_allowed(c.depart_date, c.trip_length, rules):
                        continue
                    fare = _as_fare(c)
                    s = score(
                        fare, pair_haul, cfg.thresholds, baselines.get((c.origin, c.dest, c.trip_length))
                    )
                    scored.append((fare, c, s))
                scored.sort(key=lambda t: t[0].price)
                kept = scored[: cfg.scan.keep_per_query]
                outcome.kept.extend(RadarHit(dest, c, s) for _, c, s in kept)
                outcome.flagged.extend(RadarHit(dest, c, s) for _, c, s in kept if s.is_deal(pct))
    finally:
        if client is not None:
            client.close()

    outcome.flagged.sort(key=lambda h: rank_key(_as_fare(h.candidate), h.score, pct))
    return outcome
