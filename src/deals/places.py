"""Where a place is: its haul class (great-circle distance from your first
origin) and a display name, from the airports table in the store."""

from __future__ import annotations

import math

from .config import Config
from .store import Store

# Aviasales reports some destinations as metro-area codes; Google needs an airport.
METRO_AIRPORT = {
    "YTO": "YYZ", "YEA": "YEG", "YMQ": "YUL", "NYC": "JFK", "WAS": "IAD", "CHI": "ORD",
    "LON": "LHR", "PAR": "CDG", "ROM": "FCO", "MIL": "MXP", "STO": "ARN", "TYO": "NRT",
    "OSA": "KIX", "SEL": "ICN", "BJS": "PEK", "SHA": "PVG", "SAO": "GRU", "BUE": "EZE",
}


def km_between(a: tuple[float, float], b: tuple[float, float]) -> float:
    (lat1, lon1), (lat2, lon2) = map(lambda p: (math.radians(p[0]), math.radians(p[1])), (a, b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(h))


def haul(cfg: Config, store: Store, code: str, override: str | None = None) -> str:
    """short / medium / long; "medium" when the airport is unknown."""
    if override:
        return override
    a, b = store.airport(cfg.general.origins[0]), store.airport(code)
    if a is None or b is None:
        return "medium"
    km = km_between((a["lat"], a["lon"]), (b["lat"], b["lon"]))
    if km <= cfg.hauls.short_max_km:
        return "short"
    return "medium" if km <= cfg.hauls.medium_max_km else "long"


def name(store: Store, code: str) -> str:
    row = store.airport(code)
    return (row["city"] or row["name"]) if row is not None else code
