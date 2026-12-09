"""Provider abstraction: the seam that isolates reverse-engineered backends."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Protocol


class ProviderError(Exception):
    """Any failure talking to a flight-data backend. One route failing must
    never kill a scan — callers catch this per query."""


class RateLimitedError(ProviderError):
    """Backend said slow down (HTTP 429). The scan loop reacts by pausing
    all workers and retrying, rather than failing the route."""


@dataclass(frozen=True)
class FareResult:
    origin: str
    dest: str
    depart_date: date
    return_date: date
    price: Decimal
    currency: str
    stops: int | None = None
    airline: str | None = None
    raw: dict = field(default_factory=dict)

    @property
    def trip_length(self) -> int:
        return (self.return_date - self.depart_date).days


class FlightProvider(Protocol):
    name: str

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
        """Cheapest round-trip price per departure date for a fixed stay length
        across [window_start, window_end]. Returns [] when Google has no fares."""
        ...
