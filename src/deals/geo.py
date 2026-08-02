"""Great-circle distance and distance-derived haul classification.

Airport coordinates come from the store's `airports` table (seeded from the
bundled airportsdata package). No I/O beyond the store — pure math otherwise.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from .config import HaulsCfg

if TYPE_CHECKING:
    from .store import Store

EARTH_RADIUS_KM = 6371.0


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def classify_haul(km: float, hauls: HaulsCfg) -> str:
    if km <= hauls.short_max_km:
        return "short"
    if km <= hauls.medium_max_km:
        return "medium"
    return "long"


class HaulResolver:
    """Haul per (origin, dest) pair from great-circle distance, with an
    optional per-destination config override that always wins. Codes missing
    from the airports table are collected in `missing` and fall back to
    "medium" — call sites warn; `deals config check` fails loudly."""

    def __init__(self, store: Store, hauls: HaulsCfg) -> None:
        self._store = store
        self._hauls = hauls
        self._coords: dict[str, tuple[float, float] | None] = {}
        self.missing: set[str] = set()

    def coords(self, code: str) -> tuple[float, float] | None:
        if code not in self._coords:
            row = self._store.airport(code)
            self._coords[code] = None if row is None else (row["lat"], row["lon"])
            if row is None:
                self.missing.add(code)
        return self._coords[code]

    def distance_km(self, origin: str, dest: str) -> float | None:
        a, b = self.coords(origin), self.coords(dest)
        if a is None or b is None:
            return None
        return haversine_km(a[0], a[1], b[0], b[1])

    def haul(self, origin: str, dest: str, override: str | None = None) -> str:
        if override:
            return override
        km = self.distance_km(origin, dest)
        return "medium" if km is None else classify_haul(km, self._hauls)
