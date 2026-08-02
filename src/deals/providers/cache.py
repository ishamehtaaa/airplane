"""File cache wrapping any FlightProvider — makes re-runs and crash-resumes
nearly free and spares Google repeated identical queries."""

from __future__ import annotations

import json
import threading
import time
from datetime import date
from decimal import Decimal
from pathlib import Path

from .base import FareResult, FlightProvider


class CachedProvider:
    """Delegates to `inner`, caching each (route, length, window) grid on disk.

    `last_was_hit` tells the scan loop whether this thread's previous call
    touched the network, so politeness delays only apply to real requests.
    It is thread-local: worker threads track their own calls independently.
    """

    def __init__(self, inner: FlightProvider, cache_dir: Path, ttl_hours: float) -> None:
        self.inner = inner
        self.name = inner.name
        self.cache_dir = cache_dir
        self.ttl_seconds = ttl_hours * 3600
        self._tls = threading.local()
        cache_dir.mkdir(parents=True, exist_ok=True)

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

    def search_date_grid(
        self,
        origin: str,
        dest: str,
        window_start: date,
        window_end: date,
        trip_length_days: int,
    ) -> list[FareResult]:
        path = self._path(origin, dest, window_start, window_end, trip_length_days)
        if self.ttl_seconds > 0 and path.exists():
            age = time.time() - path.stat().st_mtime
            if age < self.ttl_seconds:
                self.last_was_hit = True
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
                    for e in json.loads(path.read_text())
                ]

        self.last_was_hit = False
        results = self.inner.search_date_grid(
            origin, dest, window_start, window_end, trip_length_days
        )
        path.write_text(
            json.dumps(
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
        )
        return results
