"""One scan: Google date-grid queries for your trips plus explore's finds,
run one at a time with a little jitter."""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Callable

from . import places
from .config import Config
from .explore import Find, Surprise
from .google import FareResult, Google, ProviderError, RateLimitedError
from .store import Store

EXPLORE_FLEX = 2  # explore confirmations also price departures this many days either side
RATE_LIMIT_PAUSES = (60, 120, 300)  # seconds to wait after each 429 before retrying


@dataclass(frozen=True)
class Query:
    origin: str
    dest: str
    dest_name: str
    haul: str
    nights: int
    start: date  # departure range priced
    end: date
    window: str | None = None  # travel window name
    target: date | None = None  # the window's own departure
    max_stops: int | None = None
    typical: Decimal | None = None  # explore: the price it was compared against
    found_by: str | None = None  # surprises: "usual" or "drop" (see explore.Surprise)
    near: str | None = None  # surprises: the trip whose dates these are

    @property
    def label(self) -> str:
        route = f"{self.origin}->{self.dest} {self.nights}d"
        return f"{route} · {self.window or self.what}"

    @property
    def what(self) -> str:
        return f"instead, for {self.near}" if self.near else "explore"


@dataclass(frozen=True)
class ScanFare:
    query: Query
    fare: FareResult

    @property
    def is_flex(self) -> bool:
        """A travel-window fare on a departure other than the window's own."""
        return self.query.target is not None and self.fare.depart_date != self.query.target


@dataclass
class ScanOutcome:
    fares: list[ScanFare] = field(default_factory=list)
    failures: list[tuple[Query, str]] = field(default_factory=list)
    queries_planned: int = 0
    queries_run: int = 0
    # Queries with no prices at all. When every query is empty, Google is
    # almost certainly blocking this machine.
    queries_empty: int = 0


def trip_queries(cfg: Config, store: Store, origins: list[str], today: date) -> list[Query]:
    by_code = {p.code: p for p in cfg.destinations.curated}
    plan = []
    for w in sorted(cfg.travel_windows, key=lambda w: w.depart):
        days = cfg.trip_departures(w, today)
        if days is None:
            continue
        start, end = days
        for code in w.destinations:
            p = by_code[code]
            h = places.haul(cfg, store, code, p.haul)
            for origin in origins:
                plan.append(Query(origin, code, p.name, h, w.nights, start, end,
                                  window=w.name, target=w.depart, max_stops=w.max_stops))
    return plan


def explore_queries(cfg: Config, store: Store, finds: list[Find], today: date) -> list[Query]:
    earliest = today + timedelta(days=cfg.general.lead_days)
    origin = cfg.general.origins[0]
    names = {p.code: p.name for p in cfg.destinations.curated}
    return [
        Query(origin, f.dest, names.get(f.dest) or places.name(store, f.dest), f.haul,
              (f.ret - f.depart).days, max(earliest, f.depart - timedelta(days=EXPLORE_FLEX)),
              f.depart + timedelta(days=EXPLORE_FLEX), typical=f.typical)
        for f in finds
    ]


def surprise_queries(cfg: Config, store: Store, found: list[Surprise]) -> list[Query]:
    origin = cfg.general.origins[0]
    names = {p.code: p.name for p in cfg.destinations.curated}
    return [
        Query(origin, s.dest, names.get(s.dest) or places.name(store, s.dest), s.haul, s.trip.nights, s.start, s.end,
              max_stops=s.trip.max_stops, typical=s.reference, found_by=s.found_by, near=s.trip.name)
        for s in found
    ]


def run_scan(
    cfg: Config,
    plan: list[Query],
    google: Google,
    on_progress: Callable[[Query, int, str | None], None] | None = None,
) -> ScanOutcome:
    outcome = ScanOutcome(queries_planned=len(plan))
    budget = cfg.scan.max_minutes * 60
    deadline = time.monotonic() + budget if budget else None
    lo, hi = cfg.scan.delay_seconds

    for i, q in enumerate(plan):
        if deadline and time.monotonic() > deadline:
            outcome.failures.extend((rest, "scan time budget used up") for rest in plan[i:])
            break
        if i:
            time.sleep(random.uniform(lo, hi))
        fares, err = None, None
        for pause in (*RATE_LIMIT_PAUSES, None):
            try:
                fares = google.date_grid(q.origin, q.dest, q.start, q.end, q.nights, q.max_stops)
                break
            except RateLimitedError as e:
                err = str(e)
                if pause is None or (deadline and time.monotonic() + pause > deadline):
                    break
                time.sleep(pause)
            except ProviderError as e:
                err = str(e)
                break
            except Exception as e:  # one route must never kill the scan
                err = f"unexpected error: {e!r}"
                break
        outcome.queries_run += 1
        if fares is None:
            outcome.failures.append((q, err or "failed"))
            if on_progress:
                on_progress(q, 0, err)
            continue
        if not fares:
            outcome.queries_empty += 1
        valid = sorted((f for f in fares if q.start <= f.depart_date <= q.end and f.trip_length == q.nights),
                       key=lambda f: f.price)
        # trips keep every priced day (the website draws them as a grid);
        # explore keeps the cheapest
        kept = valid if q.window else valid[:1]
        outcome.fares.extend(ScanFare(q, f) for f in kept)
        if on_progress:
            on_progress(q, len(kept), None)
    return outcome
