"""Scan orchestration: build a bounded query plan, execute it politely
(and concurrently), filter results against schedule rules."""

from __future__ import annotations

import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Callable

from .config import Config
from .destinations import Destination
from .providers.base import FareResult, FlightProvider, ProviderError, RateLimitedError
from .schedule import TripRules, pick_lengths, resolve_rules, trip_allowed

RATE_LIMIT_RETRIES = 3
COOLDOWN_INITIAL_S = 60.0
COOLDOWN_MAX_S = 300.0
COOLDOWN_RESET_SUCCESSES = 5


class _Cooldown:
    """Shared brake: a 429 on any worker pauses all workers, with the pause
    doubling on repeated trips and resetting only after a sustained run of
    successes (so one lucky response between 429s doesn't defeat the backoff)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._until = 0.0
        self._penalty = COOLDOWN_INITIAL_S
        self._successes = 0

    def wait(self, sleep, deadline: float | None = None, clock=time.monotonic) -> None:
        waited = False
        while True:
            with self._lock:
                remaining = self._until - time.monotonic()
            if remaining <= 0:
                if waited:
                    # stagger resumption so workers don't fire in lockstep
                    sleep(random.uniform(0, 2.0))
                return
            if deadline is not None and clock() >= deadline:
                return  # caller's scan budget is up; let it abandon the query
            waited = True
            sleep(min(remaining, 5.0))

    def trip(self) -> float:
        with self._lock:
            self._successes = 0
            penalty = self._penalty
            self._until = max(self._until, time.monotonic() + penalty)
            self._penalty = min(self._penalty * 2, COOLDOWN_MAX_S)
            return penalty

    def success(self) -> None:
        with self._lock:
            self._successes += 1
            if self._successes >= COOLDOWN_RESET_SUCCESSES:
                self._penalty = COOLDOWN_INITIAL_S


@dataclass(frozen=True)
class Query:
    origin: str
    dest: Destination
    trip_length: int
    rules: TripRules
    haul: str = "medium"  # of this (origin, dest) pair; price caps/scoring use it
    travel_window: str | None = None
    max_stops: int | None = None
    # Travel windows only: the exact departure the trip is planned around. The
    # query's grid spans a few days either side (same request, no extra cost)
    # so cheaper neighbouring departures can be suggested.
    target_depart: date | None = None

    @property
    def label(self) -> str:
        route = f"{self.origin}->{self.dest.code} {self.trip_length}d"
        return f"{route} · {self.travel_window}" if self.travel_window else route


@dataclass(frozen=True)
class ScanFare:
    query: Query
    fare: FareResult

    @property
    def is_flex(self) -> bool:
        """A travel-window fare on dates other than the window's own."""
        q = self.query
        return q.target_depart is not None and (
            self.fare.depart_date != q.target_depart
            or self.fare.trip_length != q.trip_length
        )


@dataclass
class ScanOutcome:
    mode: str
    fares: list[ScanFare] = field(default_factory=list)
    failures: list[tuple[Query, str]] = field(default_factory=list)
    queries_planned: int = 0
    queries_run: int = 0
    # Queries that came back with no prices at all. For popular routes this
    # almost never happens legitimately: a scan where every query is empty
    # usually means Google is silently blocking the caller.
    queries_empty: int = 0


def build_query_plan(
    cfg: Config,
    destinations: list[Destination],
    origins: list[str],
    today: date | None = None,
    lengths_limit: int = 3,
    haul_for: Callable[[str, Destination], str] | None = None,
) -> list[Query]:
    today = today or date.today()
    plan: list[Query] = []
    for dest in destinations:
        # Trip-length rules use the primary origin's haul (dest.haul): schedule
        # rules are per destination, and the configured origins (YVR/YXX/SEA)
        # are within ~200 km of each other, so a per-origin haul difference
        # can't change trip length in practice.
        rules = resolve_rules(cfg, dest.cfg, dest.haul, today)
        for length in pick_lengths(
            rules.length_min, rules.length_max, limit=lengths_limit, offset=today.toordinal()
        ):
            for origin in origins:
                haul = haul_for(origin, dest) if haul_for else dest.haul
                plan.append(
                    Query(origin=origin, dest=dest, trip_length=length, rules=rules, haul=haul)
                )
    return plan


def build_travel_plan(
    cfg: Config,
    destinations: list[Destination],
    origins: list[str],
    today: date | None = None,
    haul_for: Callable[[str, Destination], str] | None = None,
) -> list[Query]:
    today = today or date.today()
    earliest = today + timedelta(days=cfg.general.lead_days)
    latest = today + timedelta(days=cfg.general.horizon_days)
    blackouts = tuple((b.start, b.end) for b in cfg.schedule.blackout)
    by_code = {dest.code: dest for dest in destinations}
    plan: list[Query] = []
    for window in sorted(cfg.travel_windows, key=lambda item: item.depart):
        length = (window.return_on - window.depart).days
        # Skip a window only when not even its earliest flex departure can be
        # priced yet; otherwise the reachable part of the flex range is searched.
        flex_start = window.depart - timedelta(days=window.flex_days)
        if window.depart < earliest or flex_start + timedelta(days=length) > latest:
            continue
        rules = TripRules(
            length_min=length,
            length_max=length,
            departure_weekdays=frozenset(),
            return_weekdays=frozenset(),
            blackouts=blackouts,
            window_start=max(earliest, window.depart - timedelta(days=window.flex_days)),
            window_end=window.depart + timedelta(days=window.flex_days),
        )
        if not trip_allowed(window.depart, length, rules):
            continue
        for code in window.destinations:
            dest = by_code.get(code)
            if dest is None:
                continue
            for origin in origins:
                haul = haul_for(origin, dest) if haul_for else dest.haul
                plan.append(
                    Query(
                        origin, dest, length, rules, haul, window.name,
                        window.max_stops, target_depart=window.depart,
                    )
                )
    return plan


def window_highlights(fares: list[ScanFare]) -> list[ScanFare]:
    """What to list in a terminal summary of travel-window fares: per query,
    the exact-dates fare plus the cheapest neighbouring departure if it beats
    it. (The scan keeps every priced day of the flex range; the dashboard
    shows them all as a grid.) Fares outside travel windows pass through."""
    by_query: dict[int, list[ScanFare]] = {}  # by query identity
    out = []
    for sf in fares:
        if sf.query.target_depart is None:
            out.append(sf)
        else:
            by_query.setdefault(id(sf.query), []).append(sf)
    for group in by_query.values():
        exact = next((sf for sf in group if not sf.is_flex), None)
        best = min(group, key=lambda sf: sf.fare.price)
        if exact:
            out.append(exact)
        if best is not exact and (exact is None or best.fare.price < exact.fare.price):
            out.append(best)
    return out


def run_scan(
    cfg: Config,
    plan: list[Query],
    provider: FlightProvider,
    mode: str = "curated",
    on_progress: Callable[[Query, int, str], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> ScanOutcome:
    """Execute the plan across cfg.scan.workers threads.

    The provider must be thread-safe (FliProvider is: fli keeps one HTTP
    session per thread and a global 10 req/s token bucket; CachedProvider's
    hit flag is thread-local). Each worker thread additionally jitter-sleeps
    between its own network calls so traffic stays organic-looking.
    """
    outcome = ScanOutcome(mode=mode, queries_planned=len(plan))
    delay = cfg.scan.delay_seconds
    lock = threading.Lock()
    tls = threading.local()
    cooldown = _Cooldown()
    budget_s = cfg.scan.max_minutes * 60
    deadline = clock() + budget_s if budget_s > 0 else None

    def out_of_time() -> bool:
        return deadline is not None and clock() >= deadline

    def worker(q: Query) -> tuple[Query, list[FareResult] | None, str | None]:
        last_err = "rate limited"
        for _attempt in range(RATE_LIMIT_RETRIES):
            if out_of_time():
                return q, None, "scan wall-clock budget exceeded"
            cooldown.wait(sleep, deadline, clock)
            if out_of_time():
                return q, None, "scan wall-clock budget exceeded"
            # sleep between this thread's consecutive network calls, not before
            # its first, and not after a cache hit
            if getattr(tls, "made_call", False) and not getattr(provider, "last_was_hit", False):
                sleep(random.uniform(delay.min, delay.max))
            tls.made_call = True
            try:
                filters = {} if q.max_stops is None else {"max_stops": q.max_stops}
                fares = provider.search_date_grid(
                    q.origin, q.dest.code, q.rules.window_start, q.rules.window_end,
                    q.trip_length, **filters,
                )
            except RateLimitedError as e:
                last_err = str(e)
                cooldown.trip()
                continue
            except ProviderError as e:
                return q, None, str(e)
            except Exception as e:  # one route must never kill the scan
                return q, None, f"unexpected error: {e!r}"
            cooldown.success()
            return q, fares, None
        return q, None, f"{last_err} ({RATE_LIMIT_RETRIES} attempts)"

    def record(q: Query, fares: list[FareResult] | None, err: str | None) -> None:
        with lock:
            outcome.queries_run += 1
            if err is not None:
                outcome.failures.append((q, err))
                if on_progress:
                    on_progress(q, 0, "failed")
                return
            if not fares:
                outcome.queries_empty += 1
            valid = [
                f for f in fares
                if trip_allowed(f.depart_date, q.trip_length, q.rules)
                and (q.travel_window is None or f.trip_length == q.trip_length)
            ]
            valid.sort(key=lambda f: f.price)
            # Travel windows keep every priced day of the flex range (it is
            # one query either way); the dashboard draws them as a grid.
            kept = valid if q.target_depart is not None else valid[: cfg.scan.keep_per_query]
            outcome.fares.extend(ScanFare(query=q, fare=f) for f in kept)
            if on_progress:
                on_progress(q, len(kept), "ok")

    workers = min(cfg.scan.workers, len(plan)) or 1
    if workers == 1:
        for q in plan:
            record(*worker(q))
        return outcome

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(worker, q): q for q in plan}
        for fut in as_completed(futures):
            try:
                record(*fut.result())
            except Exception as e:  # backstop: a broken worker fails its query only
                record(futures[fut], None, f"unexpected error: {e!r}")
    return outcome
