"""File cache wrapping any FlightProvider — makes re-runs and crash-resumes
nearly free and spares Google repeated identical queries."""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import date
from decimal import Decimal
from pathlib import Path

from .base import FareResult, FlightProvider

# Empty payloads expire fast: a transient "no fares" response from Google
# shouldn't blank a route for the full TTL.
EMPTY_TTL_SECONDS = 3600.0
# Prune-on-init keeps files a little past their TTL before deleting them.
PRUNE_SLACK_SECONDS = 24 * 3600.0


class CachedProvider:
    """Delegates to `inner`, caching each (route, length, window) grid on disk.

    `last_was_hit` tells the scan loop whether this thread's previous call
    touched the network, so politeness delays only apply to real requests.
    It is thread-local: worker threads track their own calls independently.

    `hits` / `misses` count cache outcomes across all threads.
    """

    def __init__(self, inner: FlightProvider, cache_dir: Path, ttl_hours: float) -> None:
        self.inner = inner
        self.name = inner.name
        self.cache_dir = cache_dir
        self.ttl_seconds = ttl_hours * 3600
        self.hits = 0
        self.misses = 0
        self._tls = threading.local()
        self._lock = threading.Lock()
        cache_dir.mkdir(parents=True, exist_ok=True)
        self._prune()

    @property
    def last_was_hit(self) -> bool:
        return getattr(self._tls, "hit", False)

    @last_was_hit.setter
    def last_was_hit(self, value: bool) -> None:
        self._tls.hit = value

    def _path(self, origin: str, dest: str, start: date, end: date, length: int) -> Path:
        cur = getattr(self.inner, "currency", "")
        suffix = f"-{cur}" if cur else ""
        return self.cache_dir / f"{origin}-{dest}-{length}d-{start}-{end}{suffix}.json"

    def _prune(self) -> None:
        """Delete cache files (and stale temp files) well past their TTL —
        date-stamped filenames mean nothing else ever cleans them up."""
        if self.ttl_seconds <= 0:
            return
        cutoff = time.time() - (self.ttl_seconds + PRUNE_SLACK_SECONDS)
        for f in self.cache_dir.glob("*.json*"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                pass

    def _load(self, path: Path) -> list[dict] | None:
        """Read cached entries; a corrupt file (e.g. truncated by a mid-write
        kill) is deleted and treated as a miss instead of poisoning the TTL."""
        try:
            return json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            path.unlink(missing_ok=True)
            return None

    def search_date_grid(
        self,
        origin: str,
        dest: str,
        window_start: date,
        window_end: date,
        trip_length_days: int,
        *,
        max_stops: int | None = None,
    ) -> list[FareResult]:
        path = self._path(origin, dest, window_start, window_end, trip_length_days)
        if max_stops is not None:
            path = path.with_name(f"{path.stem}-stops{max_stops}.json")
        if self.ttl_seconds > 0 and path.exists():
            age = time.time() - path.stat().st_mtime
            if age < self.ttl_seconds:
                entries = self._load(path)
                fresh = entries is not None and (
                    entries or age < min(self.ttl_seconds, EMPTY_TTL_SECONDS)
                )
                if fresh:
                    self.last_was_hit = True
                    with self._lock:
                        self.hits += 1
                    return [
                        FareResult(
                            origin=e["origin"],
                            dest=e["dest"],
                            depart_date=date.fromisoformat(e["depart_date"]),
                            return_date=date.fromisoformat(e["return_date"]),
                            price=Decimal(e["price"]),
                            currency=e["currency"],
                            stops=e.get("stops"),
                            airline=e.get("airline"),
                        )
                        for e in entries
                    ]

        self.last_was_hit = False
        with self._lock:
            self.misses += 1
        filters = {} if max_stops is None else {"max_stops": max_stops}
        results = self.inner.search_date_grid(
            origin, dest, window_start, window_end, trip_length_days, **filters
        )
        payload = json.dumps(
            [
                {
                    "origin": f.origin,
                    "dest": f.dest,
                    "depart_date": f.depart_date.isoformat(),
                    "return_date": f.return_date.isoformat(),
                    "price": str(f.price),
                    "currency": f.currency,
                    "stops": f.stops,
                    "airline": f.airline,
                }
                for f in results
            ]
        )
        # write-then-rename so a mid-write kill never leaves truncated JSON
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(payload)
        os.replace(tmp, path)
        return results
