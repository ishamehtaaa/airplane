import threading
import time
from datetime import date, timedelta
from decimal import Decimal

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
