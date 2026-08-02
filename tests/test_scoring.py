from datetime import date
from decimal import Decimal

from deals.config import ThresholdsCfg
from deals.providers.base import FareResult
from deals.scoring import RouteBaseline, score


def fare(price: str, length: int = 5) -> FareResult:
    return FareResult(
        origin="YVR",
        dest="LAX",
        depart_date=date(2026, 10, 1),
        return_date=date(2026, 10, 1 + length),
        price=Decimal(price),
        currency="CAD",
    )


THRESH = ThresholdsCfg(max_price={"short": 350}, below_median_pct=25, min_history_points=5)


def baseline(median: str, points: int = 10) -> RouteBaseline:
    m = Decimal(median)
    return RouteBaseline(median=m, min=m * Decimal("0.8"), points=points)


def test_absolute_threshold():
    assert score(fare("300"), "short", THRESH).abs_ok
    assert not score(fare("400"), "short", THRESH).abs_ok


def test_no_threshold_for_haul_means_no_abs_deal():
    assert not score(fare("300"), "long", THRESH).abs_ok


def test_history_pct_computed_with_enough_history():
    s = score(fare("300"), "long", THRESH, baseline("400"))
    assert s.history_pct == 25.0
    assert s.is_deal(25)


def test_insufficient_points_disables_history_rule():
    s = score(fare("300"), "long", THRESH, baseline("400", points=3))
    assert s.history_pct is None
    assert not s.is_deal(25)


def test_above_median_is_negative_pct():
    s = score(fare("500"), "long", THRESH, baseline("400"))
    assert s.history_pct == -25.0
    assert not s.is_deal(25)


def test_price_per_day():
    s = score(fare("500", length=5), "short", THRESH)
    assert s.price_per_day == Decimal("100")


def test_abs_ok_above_median_with_history_is_not_deal():
    # Routinely-cheap route: under the cap but above its own median.
    s = score(fare("300"), "short", THRESH, baseline("250"))
    assert s.abs_ok
    assert not s.abs_deal
    assert not s.is_deal(25)


def test_abs_ok_at_or_below_median_with_history_is_deal():
    s = score(fare("300"), "short", THRESH, baseline("300"))
    assert s.abs_deal
    assert s.is_deal(25)


def test_abs_ok_without_history_is_deal():
    s = score(fare("300"), "short", THRESH)
    assert s.abs_deal
    assert s.is_deal(25)

    # Baseline present but too thin to count still behaves as "no history".
    s = score(fare("300"), "short", THRESH, baseline("250", points=3))
    assert s.history_pct is None
    assert s.abs_deal
    assert s.is_deal(25)


def test_abs_requires_history_ok_false_restores_cap_only_behavior():
    thresh = ThresholdsCfg(
        max_price={"short": 350},
        below_median_pct=25,
        min_history_points=5,
        abs_requires_history_ok=False,
    )
    s = score(fare("300"), "short", thresh, baseline("250"))
    assert s.abs_ok
    assert s.abs_deal
    assert s.is_deal(25)
