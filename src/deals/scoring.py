"""Pure deal scoring: price + optional route history -> DealScore."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .config import Config, ThresholdsCfg
from .google import FareResult


@dataclass(frozen=True)
class RouteBaseline:
    """Historical stats for an (origin, dest, trip_length) route from prior scans."""

    median: Decimal
    points: int  # number of daily observations (distinct scan days)


@dataclass(frozen=True)
class DealScore:
    abs_deal: bool  # under the price cap for the haul, qualified by history (see thresholds.abs_requires_history_ok)
    history_pct: float | None  # % below historical median; None without enough history
    price_per_day: Decimal

    def is_deal(self, below_median_pct: float) -> bool:
        if self.abs_deal:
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
        and baseline.median > 0
    ):
        history_pct = float((baseline.median - fare.price) / baseline.median * 100)

    # A cap-price fare on a route with enough history only counts as a deal if it
    # isn't above the historical median; without history the cap works as before.
    abs_deal = abs_ok and (
        history_pct is None
        or not thresholds.abs_requires_history_ok
        or history_pct >= 0
    )

    length = max(fare.trip_length, 1)
    return DealScore(
        abs_deal=abs_deal,
        history_pct=history_pct,
        price_per_day=fare.price / length,
    )


def thresholds_for(cfg: Config, dest: str) -> ThresholdsCfg:
    """Your price limits only apply to your own places; anything else is a
    deal only by being well under its usual price."""
    if any(p.code == dest for p in cfg.destinations.curated):
        return cfg.thresholds
    return cfg.thresholds.model_copy(update={"max_price": {}})


def baseline_for(cfg: Config, baselines: dict, fare: FareResult, typical: Decimal | None) -> RouteBaseline | None:
    """The route's Google price history; for explore fares without enough of
    it yet, the usual cached price explore compared against."""
    b = baselines.get((fare.origin, fare.dest, fare.trip_length))
    if (b is None or b.points < cfg.thresholds.min_history_points) and typical is not None:
        return RouteBaseline(median=typical, points=cfg.thresholds.min_history_points)
    return b


def score_fare(cfg: Config, baselines: dict, fare: FareResult, haul: str, typical: Decimal | None = None) -> DealScore:
    """A Google fare against your limits and the route's history."""
    return score(fare, haul, thresholds_for(cfg, fare.dest), baseline_for(cfg, baselines, fare, typical))


def score_surprise(cfg: Config, fare: FareResult, reference: Decimal) -> DealScore:
    """A place you didn't pick, on a trip's dates: only against the price
    explore compared it with. It has no fair Google history (it is only priced
    when it looks cheap), and your price limits aren't about surprises."""
    points = cfg.thresholds.min_history_points
    return score(fare, "", cfg.thresholds.model_copy(update={"max_price": {}}), RouteBaseline(reference, points))


def rank_key(s: DealScore, below_median_pct: float) -> tuple:
    """Sort ascending: deals first, most-below-median first, cheapest per day first."""
    return (
        0 if s.is_deal(below_median_pct) else 1,
        -(s.history_pct if s.history_pct is not None else -999.0),
        s.price_per_day,
    )
