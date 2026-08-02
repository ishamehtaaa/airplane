"""Pure deal scoring: price + optional route history -> DealScore."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .config import ThresholdsCfg
from .providers.base import FareResult


@dataclass(frozen=True)
class RouteBaseline:
    """Historical stats for an (origin, dest) route from prior scans."""

    median: Decimal
    p25: Decimal
    min: Decimal
    points: int  # number of observations
    scan_days: int  # distinct scan days behind those observations


@dataclass(frozen=True)
class DealScore:
    abs_ok: bool
    history_pct: float | None  # % below historical median; None without enough history
    price_per_day: Decimal

    def is_deal(self, below_median_pct: float) -> bool:
        if self.abs_ok:
            return True
        return self.history_pct is not None and self.history_pct >= below_median_pct


def score(
    fare: FareResult,
    haul: str,
    thresholds: ThresholdsCfg,
    baseline: RouteBaseline | None = None,
) -> DealScore:
    max_price = thresholds.max_price.get(haul)
    abs_ok = max_price is not None and fare.price <= Decimal(str(max_price))

    history_pct: float | None = None
    if (
        baseline is not None
        and baseline.points >= thresholds.min_history_points
        and baseline.scan_days >= 3
        and baseline.median > 0
    ):
        history_pct = float((baseline.median - fare.price) / baseline.median * 100)

    length = max(fare.trip_length, 1)
    return DealScore(
        abs_ok=abs_ok,
        history_pct=history_pct,
        price_per_day=fare.price / length,
    )


def rank_key(fare: FareResult, s: DealScore, below_median_pct: float) -> tuple:
    """Sort ascending: deals first, most-below-median first, cheapest per day first."""
    return (
        0 if s.is_deal(below_median_pct) else 1,
        -(s.history_pct if s.history_pct is not None else -999.0),
        s.price_per_day,
    )
