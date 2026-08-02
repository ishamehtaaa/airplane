from datetime import timedelta
from decimal import Decimal

from deals.providers.base import FareResult, RateLimitedError
from deals.scan import (
    COOLDOWN_INITIAL_S,
    COOLDOWN_RESET_SUCCESSES,
    _Cooldown,
    build_query_plan,
    run_scan,
)
from tests.test_scan import MINIMAL, make_cfg, make_dest


class FlakyProvider:
    """429s on the first two calls for each query, then succeeds."""

    name = "flaky"

    def __init__(self, failures_per_query: int = 2):
        self.failures_per_query = failures_per_query
        self.attempts: dict[str, int] = {}

    def search_date_grid(self, origin, dest, window_start, window_end, trip_length_days):
        key = f"{origin}-{dest}-{trip_length_days}"
        self.attempts[key] = self.attempts.get(key, 0) + 1
        if self.attempts[key] <= self.failures_per_query:
            raise RateLimitedError(f"{key}: rate limited")
        depart = window_start + timedelta(days=1)
        return [FareResult(origin, dest, depart, depart + timedelta(days=trip_length_days),
                           Decimal(300), "CAD")]


def test_rate_limited_queries_are_retried_after_cooldown(monkeypatch):
    cfg = make_cfg()
    plan = build_query_plan(cfg, [make_dest("AAA"), make_dest("BBB")], ["YVR"])

    # fake clock: sleeping advances time, so cooldown waits terminate instantly
    clock = {"t": 0.0}
    lock = __import__("threading").Lock()

    def fake_sleep(s):
        with lock:
            clock["t"] += s
            sleeps.append(s)

    monkeypatch.setattr("deals.scan.time.monotonic", lambda: clock["t"])
    sleeps: list[float] = []
    provider = FlakyProvider(failures_per_query=2)
    outcome = run_scan(cfg, plan, provider, sleep=fake_sleep)

    assert outcome.failures == []
    assert len(outcome.fares) == 2
    # cooldown actually slept: at least one 60s penalty was served (in 5s slices)
    assert sum(sleeps) >= 60


def test_persistent_429_fails_after_retry_budget(monkeypatch):
    cfg = make_cfg()
    plan = build_query_plan(cfg, [make_dest("AAA")], ["YVR"])

    clock = {"t": 0.0}
    monkeypatch.setattr("deals.scan.time.monotonic", lambda: clock["t"])

    def fake_sleep(s):
        clock["t"] += s

    provider = FlakyProvider(failures_per_query=99)
    outcome = run_scan(cfg, plan, provider, sleep=fake_sleep)

    assert len(outcome.failures) == 1
    assert "3 attempts" in outcome.failures[0][1]
    assert provider.attempts["YVR-AAA-4"] == 3


def test_single_success_between_trips_does_not_reset_penalty():
    c = _Cooldown()
    p1 = c.trip()
    assert p1 == COOLDOWN_INITIAL_S
    c.success()  # one lucky success amid throttling
    p2 = c.trip()
    assert p2 == COOLDOWN_INITIAL_S * 2  # backoff kept doubling, not reset


def test_five_consecutive_successes_reset_penalty():
    c = _Cooldown()
    c.trip()
    c.trip()  # penalty escalated past initial
    for _ in range(COOLDOWN_RESET_SUCCESSES):
        c.success()
    assert c.trip() == COOLDOWN_INITIAL_S


def test_trip_zeroes_success_streak():
    c = _Cooldown()
    c.trip()
    for _ in range(COOLDOWN_RESET_SUCCESSES - 1):
        c.success()
    c.trip()  # resets the streak; penalty now doubled twice
    for _ in range(COOLDOWN_RESET_SUCCESSES - 1):
        c.success()  # still one short of a reset
    assert c.trip() == COOLDOWN_INITIAL_S * 4


def test_wait_staggers_only_after_actually_waiting(monkeypatch):
    clock = {"t": 0.0}
    monkeypatch.setattr("deals.scan.time.monotonic", lambda: clock["t"])
    monkeypatch.setattr("deals.scan.random.uniform", lambda a, b: 1.5)

    sleeps: list[float] = []

    def fake_sleep(s):
        clock["t"] += s
        sleeps.append(s)

    c = _Cooldown()
    c.wait(fake_sleep)
    assert sleeps == []  # no cooldown active: no sleep, no stagger

    c.trip()
    c.wait(fake_sleep)
    assert sleeps[-1] == 1.5  # random stagger after serving the cooldown
    assert sum(sleeps[:-1]) >= COOLDOWN_INITIAL_S
