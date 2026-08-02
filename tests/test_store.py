"""Store.baselines(): daily-min aggregation, lag exclusion, keying, currency."""

from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from deals.store import BASELINE_LAG_DAYS, Store


@pytest.fixture
def store(tmp_path: Path):
    s = Store(tmp_path / "deals.db")
    yield s
    s.close()


def at(days_ago: int, hour: int = 8) -> datetime:
    """A timestamp `days_ago` calendar days back, at a fixed local hour so two
    calls with the same days_ago always land on the same calendar day."""
    return (datetime.now() - timedelta(days=days_ago)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )


def add_scan(store: Store, started_at: datetime, fares: list[tuple]) -> None:
    """fares: (origin, dest, trip_length, price_cents[, currency]) tuples."""
    cur = store.conn.execute(
        "INSERT INTO scans (started_at, finished_at, mode, provider, config_hash)"
        " VALUES (?, ?, 'curated', 'test', 'hash')",
        (
            started_at.isoformat(timespec="seconds"),
            started_at.isoformat(timespec="seconds"),
        ),
    )
    scan_id = cur.lastrowid
    for origin, dest, length, cents, *rest in fares:
        currency = rest[0] if rest else "CAD"
        store.conn.execute(
            "INSERT INTO results (scan_id, origin, dest, dest_name, haul,"
            " depart_date, return_date, trip_length, price_cents, currency)"
            " VALUES (?, ?, ?, ?, 'short', '2026-10-01', '2026-10-06', ?, ?, ?)",
            (scan_id, origin, dest, dest, length, cents, currency),
        )
    store.conn.commit()


def test_two_scans_same_day_collapse_to_daily_min(store):
    add_scan(store, at(5, hour=8), [("YVR", "LAX", 5, 40000)])
    add_scan(store, at(5, hour=12), [("YVR", "LAX", 5, 30000)])  # same day, cheaper
    add_scan(store, at(6), [("YVR", "LAX", 5, 50000)])

    b = store.baselines()[("YVR", "LAX", 5)]
    assert b.points == 2  # two distinct days, not three scans
    assert b.min == Decimal("300")
    assert b.median == Decimal("400")  # median of daily mins [300, 500]


def test_trailing_lag_days_excluded(store):
    add_scan(store, at(0), [("YVR", "LAX", 5, 10000)])  # today: live sale
    add_scan(store, at(1), [("YVR", "LAX", 5, 10000)])  # yesterday
    add_scan(store, at(BASELINE_LAG_DAYS), [("YVR", "LAX", 5, 20000)])  # oldest excluded-adjacent day, included
    add_scan(store, at(3), [("YVR", "LAX", 5, 30000)])

    b = store.baselines()[("YVR", "LAX", 5)]
    assert b.points == 2  # only days 2 and 3 back
    assert b.min == Decimal("200")  # the 100 sale never enters its own baseline
    assert b.median == Decimal("250")


def test_only_recent_rows_means_no_baseline(store):
    add_scan(store, at(0), [("YVR", "LAX", 5, 10000)])
    add_scan(store, at(1), [("YVR", "LAX", 5, 12000)])
    assert store.baselines() == {}


def test_baselines_keyed_by_trip_length(store):
    add_scan(store, at(3), [("YVR", "LAX", 5, 30000), ("YVR", "LAX", 10, 60000)])
    add_scan(store, at(4), [("YVR", "LAX", 5, 30000), ("YVR", "LAX", 10, 60000)])

    b = store.baselines()
    assert set(b) == {("YVR", "LAX", 5), ("YVR", "LAX", 10)}
    assert b[("YVR", "LAX", 5)].median == Decimal("300")
    assert b[("YVR", "LAX", 10)].median == Decimal("600")


def test_currency_filter(store):
    add_scan(store, at(3), [("YVR", "LAX", 5, 30000, "CAD")])
    add_scan(store, at(4), [("YVR", "LAX", 5, 40000, "USD")])

    cad = store.baselines(currency="CAD")[("YVR", "LAX", 5)]
    assert cad.points == 1
    assert cad.median == Decimal("300")

    usd = store.baselines(currency="USD")[("YVR", "LAX", 5)]
    assert usd.points == 1
    assert usd.median == Decimal("400")

    # No filter pools every currency (legacy behavior).
    assert store.baselines()[("YVR", "LAX", 5)].points == 2


def test_window_cutoff_excludes_old_rows(store):
    add_scan(store, at(95), [("YVR", "LAX", 5, 10000)])
    add_scan(store, at(3), [("YVR", "LAX", 5, 30000)])

    b = store.baselines(days=90)[("YVR", "LAX", 5)]
    assert b.points == 1
    assert b.min == Decimal("300")
