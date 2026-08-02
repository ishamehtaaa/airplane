import json
import os
import time
from datetime import date
from decimal import Decimal
from pathlib import Path

from deals.providers.base import FareResult
from deals.providers.cache import EMPTY_TTL_SECONDS, PRUNE_SLACK_SECONDS, CachedProvider

WS, WE = date(2026, 9, 1), date(2026, 9, 30)


def fare(price: int = 300) -> FareResult:
    return FareResult("YVR", "LAX", date(2026, 9, 2), date(2026, 9, 6), Decimal(price), "CAD")


class StubProvider:
    name = "stub"
    currency = "CAD"

    def __init__(self, results: list[FareResult]):
        self.results = results
        self.calls = 0

    def search_date_grid(self, origin, dest, window_start, window_end, trip_length_days):
        self.calls += 1
        return self.results


def make_cached(
    tmp_path: Path, results: list[FareResult] | None = None, ttl_hours: float = 24.0
) -> tuple[StubProvider, CachedProvider]:
    inner = StubProvider([fare()] if results is None else results)
    return inner, CachedProvider(inner, tmp_path / "cache", ttl_hours=ttl_hours)


def search(cached: CachedProvider) -> list[FareResult]:
    return cached.search_date_grid("YVR", "LAX", WS, WE, 4)


def cache_file(cached: CachedProvider) -> Path:
    (f,) = cached.cache_dir.glob("*.json")
    return f


def backdate(path: Path, seconds: float) -> None:
    t = time.time() - seconds
    os.utime(path, (t, t))


def test_second_call_hits_cache_and_roundtrips(tmp_path):
    inner, cached = make_cached(tmp_path)
    first = search(cached)
    second = search(cached)
    assert inner.calls == 1
    assert (cached.hits, cached.misses) == (1, 1)
    assert first == second == [fare()]
    assert cached.last_was_hit


def test_write_leaves_single_valid_file_no_temp(tmp_path):
    _, cached = make_cached(tmp_path)
    search(cached)
    files = sorted(cached.cache_dir.iterdir())
    assert len(files) == 1
    assert files[0].suffix == ".json"
    assert json.loads(files[0].read_text())[0]["price"] == "300"


def test_corrupt_file_deleted_and_refetched(tmp_path):
    inner, cached = make_cached(tmp_path)
    search(cached)
    cache_file(cached).write_text('[{"origin": "YVR", "de')  # truncated mid-write
    assert search(cached) == [fare()]
    assert inner.calls == 2  # corrupt file was a miss, not a crash
    assert search(cached) == [fare()]
    assert inner.calls == 2  # rewritten file serves hits again


def test_empty_payload_expires_after_short_ttl(tmp_path):
    inner, cached = make_cached(tmp_path, results=[])
    assert search(cached) == []
    backdate(cache_file(cached), EMPTY_TTL_SECONDS + 60)
    assert search(cached) == []
    assert inner.calls == 2  # 24h TTL, but the empty entry expired after ~1h
    assert search(cached) == []
    assert inner.calls == 2  # freshly rewritten empty entry still serves hits


def test_nonempty_payload_uses_full_ttl(tmp_path):
    inner, cached = make_cached(tmp_path)
    search(cached)
    backdate(cache_file(cached), EMPTY_TTL_SECONDS + 60)
    search(cached)
    assert inner.calls == 1


def test_prune_on_init_removes_stale_files(tmp_path):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    stale = cache_dir / "YVR-LAX-4d-2026-01-01-2026-01-30-CAD.json"
    stale.write_text("[]")
    leftover_tmp = cache_dir / "YVR-LAX-4d-2026-01-01-2026-01-30-CAD.json.tmp"
    leftover_tmp.write_text("[")
    fresh = cache_dir / "YVR-LAX-4d-2026-09-01-2026-09-30-CAD.json"
    fresh.write_text("[]")
    ttl_hours = 24.0
    past_cutoff = ttl_hours * 3600 + PRUNE_SLACK_SECONDS + 60
    backdate(stale, past_cutoff)
    backdate(leftover_tmp, past_cutoff)

    CachedProvider(StubProvider([]), cache_dir, ttl_hours=ttl_hours)

    assert not stale.exists()
    assert not leftover_tmp.exists()
    assert fresh.exists()


def test_zero_ttl_bypasses_cache_and_skips_prune(tmp_path):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    old = cache_dir / "old.json"
    old.write_text("[]")
    backdate(old, 365 * 24 * 3600)
    inner = StubProvider([fare()])
    cached = CachedProvider(inner, cache_dir, ttl_hours=0)
    assert old.exists()  # caching disabled: nothing pruned
    search(cached)
    search(cached)
    assert inner.calls == 2
    assert cached.hits == 0
