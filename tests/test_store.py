"""Store: baselines (daily-min aggregation, lag exclusion, keying, currency),
connection pragmas, cents rounding, schema migration, and prune timezone."""

import sqlite3
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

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


# -- connection pragmas -------------------------------------------------------


def test_connection_uses_wal_and_busy_timeout(store):
    assert store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert store.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000


# -- record_scan cents rounding -----------------------------------------------


def make_outcome(prices: list) -> SimpleNamespace:
    """A minimal ScanOutcome stand-in with one fare per price."""
    fares = []
    for p in prices:
        fare = SimpleNamespace(
            origin="YVR",
            dest="NRT",
            depart_date=date(2026, 10, 1),
            return_date=date(2026, 10, 11),
            trip_length=10,
            price=p,
            currency="CAD",
            stops=0,
            airline="AC",
            raw=None,
        )
        query = SimpleNamespace(dest=SimpleNamespace(name="Tokyo"), haul="long")
        fares.append(SimpleNamespace(fare=fare, query=query))
    return SimpleNamespace(
        mode="curated", queries_planned=len(prices), failures=[], fares=fares
    )


def test_record_scan_rounds_cents_half_up(store):
    now = datetime.now()
    # 123.455 * 100 = 12345.5 -> 12346 half-up (truncation gave 12345);
    # float 19.99 * 100 = 1998.999... -> 1999 (truncation gave 1998)
    store.record_scan(make_outcome([Decimal("123.455"), 19.99]), "test", "hash", now, now)
    rows = store.conn.execute("SELECT price_cents FROM results ORDER BY id").fetchall()
    assert [r["price_cents"] for r in rows] == [12346, 1999]


# -- airports: lazy idempotent seed from airportsdata -------------------------


def test_airports_seed_and_lookup(tmp_path: Path):
    s = Store(tmp_path / "deals.db")
    yvr = s.airport("YVR")
    assert "Vancouver" in yvr["name"]
    assert 49 < yvr["lat"] < 50 and -124 < yvr["lon"] < -123
    assert yvr["country"] == "CA" and yvr["tz"] == "America/Vancouver"
    n = s.conn.execute("SELECT COUNT(*) FROM airports").fetchone()[0]
    assert n > 7000
    s.close()

    # reopening never re-seeds or duplicates
    s2 = Store(tmp_path / "deals.db")
    assert s2.airport("LHR") is not None
    assert s2.conn.execute("SELECT COUNT(*) FROM airports").fetchone()[0] == n
    s2.close()


def test_airports_seed_is_lazy(store):
    # opening a store without touching hauls must not pay for the seed
    assert store.conn.execute("SELECT COUNT(*) FROM airports").fetchone()[0] == 0


def test_unknown_airport_returns_none(store):
    assert store.airport("QZX") is None


# -- notified: prune timezone, currency migration -----------------------------


def test_prune_notified_compares_against_injected_local_date(store):
    store.mark_notified("YVR", "NRT", "2026-08-01", "2026-08-10", 95900)
    store.mark_notified("YVR", "NRT", "2026-08-02", "2026-08-10", 95900)
    store.mark_notified("YVR", "NRT", "2026-08-03", "2026-08-10", 95900)

    # Local calendar date is Aug 2; even if UTC has already rolled to Aug 3
    # (evening in Vancouver), today's departure must survive the prune.
    store.prune_notified(today=date(2026, 8, 2))

    rows = store.conn.execute(
        "SELECT depart_date FROM notified ORDER BY depart_date"
    ).fetchall()
    assert [r["depart_date"] for r in rows] == ["2026-08-02", "2026-08-03"]


def test_migration_adds_currency_to_legacy_notified_table(tmp_path: Path):
    db = tmp_path / "deals.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE notified (
          origin TEXT NOT NULL,
          dest TEXT NOT NULL,
          depart_date TEXT NOT NULL,
          return_date TEXT NOT NULL,
          price_cents INTEGER NOT NULL,
          notified_at TEXT NOT NULL,
          PRIMARY KEY (origin, dest, depart_date, return_date)
        );
        INSERT INTO notified VALUES
          ('YVR', 'NRT', '2099-01-01', '2099-01-10', 95900, '2026-08-01T10:00:00');
        """
    )
    conn.commit()
    conn.close()

    s = Store(db)
    cols = [r[1] for r in s.conn.execute("PRAGMA table_info(notified)")]
    assert "currency" in cols
    # legacy row survives with '' currency and still dedups in any currency
    assert s.conn.execute("SELECT currency FROM notified").fetchone()[0] == ""
    assert not s.is_new_deal(
        "YVR", "NRT", "2099-01-01", "2099-01-10", 95900, 5, currency="CAD"
    )
    s.close()

    # reopening is idempotent (ALTER tolerates the existing column)
    s2 = Store(db)
    assert s2.conn.execute("SELECT COUNT(*) FROM notified").fetchone()[0] == 1
    s2.close()
