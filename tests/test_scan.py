import threading
import time
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from deals.config import Config
from deals.destinations import Destination
from deals.config import DestinationCfg
from deals.providers.base import FareResult, ProviderError
from deals.scan import build_query_plan, run_scan

MINIMAL = {
    "origins": {"airports": ["YVR"]},
    "schedule": {
        "trip_length": {
            "short": {"min": 4, "max": 4},
            "medium": {"min": 6, "max": 6},
            "long": {"min": 10, "max": 10},
        }
    },
    "destinations": {"curated": [{"code": "LAX", "name": "Los Angeles"}]},
    "scan": {"workers": 4, "delay_seconds": {"min": 0, "max": 0}, "keep_per_query": 2},
}


def make_cfg() -> Config:
    return Config.model_validate(MINIMAL)


def make_dest(code: str) -> Destination:
    return Destination(code=code, name=code, haul="short", cfg=DestinationCfg(code=code, name=code))


class FakeProvider:
    """Returns two fares per query; fails for dest XXX; tracks peak concurrency."""

    name = "fake"

    def __init__(self):
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0

    def search_date_grid(self, origin, dest, window_start, window_end, trip_length_days):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(0.02)
        try:
            if dest == "XXX":
                raise ProviderError("boom")
            depart = window_start + timedelta(days=1)
            return [
                FareResult(origin, dest, depart, depart + timedelta(days=trip_length_days),
                           Decimal(300), "CAD"),
                FareResult(origin, dest, depart + timedelta(days=2),
                           depart + timedelta(days=2 + trip_length_days), Decimal(250), "CAD"),
                FareResult(origin, dest, depart + timedelta(days=4),
                           depart + timedelta(days=4 + trip_length_days), Decimal(400), "CAD"),
            ]
        finally:
            with self.lock:
                self.active -= 1


def test_parallel_scan_processes_all_queries_and_isolates_failures():
    cfg = make_cfg()
    dests = [make_dest(c) for c in ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG", "XXX"]]
    plan = build_query_plan(cfg, dests, ["YVR"])
    assert len(plan) == 8

    provider = FakeProvider()
    outcome = run_scan(cfg, plan, provider)

    assert outcome.queries_run == 8
    assert len(outcome.failures) == 1
    assert outcome.failures[0][0].dest.code == "XXX"
    # 7 successful queries x keep_per_query=2 cheapest fares
    assert len(outcome.fares) == 14
    assert provider.peak > 1, "queries never actually overlapped"


def test_keeps_cheapest_fares_per_query():
    cfg = make_cfg()
    plan = build_query_plan(cfg, [make_dest("AAA")], ["YVR"])
    outcome = run_scan(cfg, plan, FakeProvider())
    prices = sorted(f.fare.price for f in outcome.fares)
    assert prices == [Decimal(250), Decimal(300)]  # the C$400 fare is dropped


def test_single_worker_path():
    cfg = Config.model_validate({**MINIMAL, "scan": {"workers": 1, "delay_seconds": {"min": 0, "max": 0}}})
    plan = build_query_plan(cfg, [make_dest("AAA"), make_dest("XXX")], ["YVR"])
    outcome = run_scan(cfg, plan, FakeProvider())
    assert outcome.queries_run == 2
    assert len(outcome.failures) == 1


def test_wall_clock_budget_abandons_remaining_queries():
    cfg = Config.model_validate(
        {**MINIMAL, "scan": {"workers": 1, "delay_seconds": {"min": 0, "max": 0}, "max_minutes": 1}}
    )
    plan = build_query_plan(cfg, [make_dest(c) for c in ["AAA", "BBB", "CCC"]], ["YVR"])

    fake_now = {"t": 0.0}
    provider = FakeProvider()
    inner = provider.search_date_grid

    def slow_query(*args, **kwargs):
        fake_now["t"] += 40.0  # each query "takes" 40s against a 60s budget
        return inner(*args, **kwargs)

    provider.search_date_grid = slow_query
    outcome = run_scan(cfg, plan, provider, clock=lambda: fake_now["t"])

    assert outcome.queries_run == 3
    assert len(outcome.fares) == 4  # first two queries complete, keep 2 fares each
    assert len(outcome.failures) == 1  # third is abandoned, not attempted
    assert "budget" in outcome.failures[0][1]


def test_zero_budget_means_no_limit():
    cfg = Config.model_validate(
        {**MINIMAL, "scan": {"workers": 1, "delay_seconds": {"min": 0, "max": 0}, "max_minutes": 0}}
    )
    plan = build_query_plan(cfg, [make_dest("AAA")], ["YVR"])
    outcome = run_scan(cfg, plan, FakeProvider(), clock=lambda: 1e12)
    assert outcome.queries_run == 1
    assert not outcome.failures


def test_unexpected_provider_exception_fails_query_not_scan():
    cfg = make_cfg()
    plan = build_query_plan(cfg, [make_dest("AAA"), make_dest("BBB"), make_dest("CCC")], ["YVR"])
    provider = FakeProvider()
    inner = provider.search_date_grid

    def sometimes_kaboom(origin, dest, *args, **kwargs):
        if dest == "BBB":
            raise ValueError("kaboom")  # not a ProviderError
        return inner(origin, dest, *args, **kwargs)

    provider.search_date_grid = sometimes_kaboom
    outcome = run_scan(cfg, plan, provider)

    assert outcome.queries_run == 3
    assert len(outcome.failures) == 1
    assert outcome.failures[0][0].dest.code == "BBB"
    assert "kaboom" in outcome.failures[0][1]
    assert len(outcome.fares) == 4  # the other two queries still keep 2 fares each


def test_query_haul_defaults_to_dest_haul():
    plan = build_query_plan(make_cfg(), [make_dest("AAA")], ["YVR"])
    assert plan[0].haul == "short"


def test_query_haul_resolved_per_origin_pair():
    plan = build_query_plan(
        make_cfg(),
        [make_dest("AAA")],
        ["YVR", "SEA"],
        haul_for=lambda origin, dest: "long" if origin == "SEA" else "short",
    )
    assert {q.origin: q.haul for q in plan} == {"YVR": "short", "SEA": "long"}


class _Datapoint:
    """fli datapoints are simple attribute holders: .date and .price."""

    def __init__(self, date, price):
        self.date = date
        self.price = price


def _fli_with_points(points):
    from deals.providers.fli_provider import FliProvider

    provider = FliProvider()

    class _Client:
        def search(self, filters, currency, country):
            return points

    provider._client = _Client()
    return provider


def _fli_search(provider):
    today = date.today()
    return provider.search_date_grid(
        "YVR", "LAX", today + timedelta(days=30), today + timedelta(days=60), 4
    )


def test_fli_skips_malformed_datapoints():
    today = date.today()
    good_depart = datetime.combine(today + timedelta(days=31), datetime.min.time())
    good = _Datapoint((good_depart, good_depart + timedelta(days=4)), 321.0)
    bad_date = _Datapoint(None, 200.0)  # unpacking None raises
    bad_price = _Datapoint((good_depart, good_depart + timedelta(days=4)), "n/a")

    results = _fli_search(_fli_with_points([bad_date, good, bad_price]))

    assert len(results) == 1
    assert results[0].price == Decimal("321.0")
    assert results[0].depart_date == good_depart.date()


def test_fli_raises_when_all_datapoints_malformed():
    provider = _fli_with_points([_Datapoint(None, 200.0), _Datapoint("junk", None)])
    with pytest.raises(ProviderError, match="malformed"):
        _fli_search(provider)
