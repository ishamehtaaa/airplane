"""SQLite persistence: every scan's results, so scoring and the dashboard
can compare against history."""

from __future__ import annotations

import json
import sqlite3
import statistics
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from .scoring import RouteBaseline

# Scans from the trailing N calendar days are excluded from baselines so a live
# sale doesn't fold into its own comparison median.
BASELINE_LAG_DAYS = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
  id INTEGER PRIMARY KEY,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  mode TEXT NOT NULL,
  provider TEXT NOT NULL,
  config_hash TEXT NOT NULL,
  queries_planned INTEGER,
  queries_failed INTEGER,
  queries_empty INTEGER
);
CREATE TABLE IF NOT EXISTS results (
  id INTEGER PRIMARY KEY,
  scan_id INTEGER NOT NULL REFERENCES scans(id),
  origin TEXT NOT NULL,
  dest TEXT NOT NULL,
  dest_name TEXT NOT NULL,
  haul TEXT NOT NULL,
  depart_date TEXT NOT NULL,
  return_date TEXT NOT NULL,
  trip_length INTEGER NOT NULL,
  price_cents INTEGER NOT NULL,
  currency TEXT NOT NULL,
  stops INTEGER,
  airline TEXT,
  deep_link TEXT,
  raw_json TEXT,
  typical_cents INTEGER
);
CREATE INDEX IF NOT EXISTS idx_results_route ON results(origin, dest, trip_length);
CREATE INDEX IF NOT EXISTS idx_results_scan ON results(scan_id);
CREATE TABLE IF NOT EXISTS notified (
  origin TEXT NOT NULL,
  dest TEXT NOT NULL,
  depart_date TEXT NOT NULL,
  return_date TEXT NOT NULL,
  price_cents INTEGER NOT NULL,
  currency TEXT NOT NULL DEFAULT '',
  notified_at TEXT NOT NULL,
  PRIMARY KEY (origin, dest, depart_date, return_date)
);
CREATE TABLE IF NOT EXISTS feed_seen (
  source TEXT NOT NULL,
  guid TEXT NOT NULL,
  title TEXT NOT NULL,
  seen_at TEXT NOT NULL,
  PRIMARY KEY (source, guid)
);
CREATE TABLE IF NOT EXISTS airports (
  iata TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  city TEXT NOT NULL,
  country TEXT NOT NULL,
  lat REAL NOT NULL,
  lon REAL NOT NULL,
  tz TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stay_searches (
  id INTEGER PRIMARY KEY,
  searched_at TEXT NOT NULL,
  dest TEXT NOT NULL,
  kind TEXT NOT NULL,
  check_in TEXT NOT NULL,
  check_out TEXT NOT NULL,
  guests INTEGER NOT NULL,
  currency TEXT NOT NULL,
  stays_json TEXT,
  error TEXT
);
CREATE INDEX IF NOT EXISTS idx_stay_searches_trip ON stay_searches(dest, kind, check_in, check_out, guests);
PRAGMA user_version = 3;
"""


def cents(amount: Decimal) -> int:
    return int((Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


class Store:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        # WAL + a generous busy timeout so a manual `deals scan` and the watch
        # daemon can share the DB without "database is locked" discarding a
        # scan after its provider queries were already spent.
        self.conn = sqlite3.connect(db_path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self._airports_checked = False

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(results)")}
        if "typical_cents" not in cols:  # added Dec 2026 for explore fares
            self.conn.execute("ALTER TABLE results ADD COLUMN typical_cents INTEGER")
            self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def record_scan(self, outcome, started_at: datetime, finished_at: datetime, link_for) -> int:
        """Store a scan.ScanOutcome; link_for(fare) gives each fare's booking link."""
        cur = self.conn.execute(
            "INSERT INTO scans (started_at, finished_at, mode, provider, config_hash,"
            " queries_planned, queries_failed, queries_empty) VALUES (?, ?, 'scan', 'fli', '', ?, ?, ?)",
            (
                started_at.isoformat(timespec="seconds"),
                finished_at.isoformat(timespec="seconds"),
                outcome.queries_planned,
                len(outcome.failures),
                outcome.queries_empty,
            ),
        )
        scan_id = cur.lastrowid
        self.conn.executemany(
            "INSERT INTO results (scan_id, origin, dest, dest_name, haul, depart_date,"
            " return_date, trip_length, price_cents, currency, deep_link, typical_cents)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    scan_id, f.origin, f.dest, sf.query.dest_name, sf.query.haul,
                    f.depart_date.isoformat(), f.return_date.isoformat(), f.trip_length,
                    cents(f.price), f.currency, link_for(f),
                    None if sf.query.typical is None else cents(sf.query.typical),
                )
                for sf in outcome.fares
                for f in [sf.fare]
            ],
        )
        self.conn.commit()
        return scan_id

    def baselines(
        self, days: int = 90, currency: str | None = None
    ) -> dict[tuple[str, str, int], RouteBaseline]:
        """Median/min per (origin, dest, trip_length) over the trailing window.

        Prices are first aggregated to one point per calendar day (the MIN seen
        that day), so scan frequency and duplicate re-scans don't skew the
        median. The trailing BASELINE_LAG_DAYS calendar days are excluded so a
        live sale doesn't erase itself from the comparison.
        """
        now = datetime.now()
        cutoff = (now - timedelta(days=days)).isoformat(timespec="seconds")
        lag_day = (now - timedelta(days=BASELINE_LAG_DAYS)).date().isoformat()
        sql = """
            SELECT r.origin, r.dest, r.trip_length,
                   date(s.started_at) AS scan_day,
                   MIN(r.price_cents) AS day_min_cents
            FROM results r JOIN scans s ON s.id = r.scan_id
            WHERE s.started_at >= ? AND date(s.started_at) <= ?
            """
        params: list = [cutoff, lag_day]
        if currency is not None:
            sql += " AND r.currency = ?"
            params.append(currency)
        sql += " GROUP BY r.origin, r.dest, r.trip_length, scan_day"
        rows = self.conn.execute(sql, params).fetchall()

        by_route: dict[tuple[str, str, int], list[int]] = {}
        for row in rows:
            by_route.setdefault(
                (row["origin"], row["dest"], row["trip_length"]), []
            ).append(row["day_min_cents"])

        out: dict[tuple[str, str, int], RouteBaseline] = {}
        for route, daily_mins in by_route.items():
            daily_mins.sort()
            out[route] = RouteBaseline(
                median=Decimal(statistics.median(daily_mins)) / 100,
                min=Decimal(daily_mins[0]) / 100,
                points=len(daily_mins),
            )
        return out

    def latest_scan(self) -> tuple[sqlite3.Row, list[sqlite3.Row]] | None:
        scan = self.conn.execute("SELECT * FROM scans ORDER BY id DESC LIMIT 1").fetchone()
        if scan is None:
            return None
        results = self.conn.execute(
            "SELECT * FROM results WHERE scan_id = ? ORDER BY price_cents", (scan["id"],)
        ).fetchall()
        return scan, results

    def latest_good_scan(self) -> tuple[sqlite3.Row, list[sqlite3.Row]] | None:
        """Most recent scan that produced at least one fare."""
        scan = self.conn.execute(
            "SELECT * FROM scans s WHERE EXISTS (SELECT 1 FROM results r WHERE r.scan_id = s.id)"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if scan is None:
            return None
        results = self.conn.execute(
            "SELECT * FROM results WHERE scan_id = ? ORDER BY price_cents", (scan["id"],)
        ).fetchall()
        return scan, results

    def all_route_histories(self, days: int = 90) -> dict[tuple[str, str], list[tuple[str, int]]]:
        """(origin, dest) -> [(scan started_at, min price_cents)], oldest first."""
        cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
        rows = self.conn.execute(
            """
            SELECT r.origin, r.dest, s.started_at, MIN(r.price_cents) AS min_cents
            FROM results r JOIN scans s ON s.id = r.scan_id
            WHERE s.started_at >= ?
            GROUP BY r.origin, r.dest, s.id ORDER BY s.started_at
            """,
            (cutoff,),
        ).fetchall()
        out: dict[tuple[str, str], list[tuple[str, int]]] = {}
        for row in rows:
            out.setdefault((row["origin"], row["dest"]), []).append(
                (row["started_at"], row["min_cents"])
            )
        return out

    def itinerary_histories(
        self, days: int = 120
    ) -> dict[tuple[str, str, str, str], list[tuple[str, int]]]:
        """(origin, dest, depart, return) -> [(scan started_at, price_cents)],
        oldest first: how one exact trip's price has moved scan to scan."""
        cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
        rows = self.conn.execute(
            """
            SELECT r.origin, r.dest, r.depart_date, r.return_date, s.started_at,
                   MIN(r.price_cents) AS cents
            FROM results r JOIN scans s ON s.id = r.scan_id
            WHERE s.started_at >= ?
            GROUP BY r.origin, r.dest, r.depart_date, r.return_date, s.id
            ORDER BY s.started_at
            """,
            (cutoff,),
        ).fetchall()
        out: dict[tuple[str, str, str, str], list[tuple[str, int]]] = {}
        for row in rows:
            key = (row["origin"], row["dest"], row["depart_date"], row["return_date"])
            out.setdefault(key, []).append((row["started_at"], row["cents"]))
        return out

    # -- stays: one row per SerpApi search (failed ones too: they're budget) --

    def record_stay_search(self, s, guests: int, currency: str, stays: list[dict] | None, error: str | None) -> None:
        self.conn.execute(
            "INSERT INTO stay_searches (searched_at, dest, kind, check_in, check_out, guests, currency,"
            " stays_json, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (datetime.now().isoformat(timespec="seconds"), s.dest, s.kind, s.check_in.isoformat(),
             s.check_out.isoformat(), guests, currency,
             None if stays is None else json.dumps(stays, ensure_ascii=False), error),
        )
        self.conn.commit()

    def stay_searches_since(self, since: datetime) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM stay_searches WHERE searched_at >= ?", (since.isoformat(timespec="seconds"),)
        ).fetchone()[0]

    def _last_stays(self, dest: str, kind: str, check_in: str, check_out: str, guests: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM stay_searches WHERE dest = ? AND kind = ? AND check_in = ? AND check_out = ?"
            " AND guests = ? AND stays_json IS NOT NULL ORDER BY id DESC LIMIT 1",
            (dest, kind, check_in, check_out, guests),
        ).fetchone()

    def last_stay_search(self, dest: str, kind: str, check_in, check_out, guests: int) -> datetime | None:
        row = self._last_stays(dest, kind, check_in.isoformat(), check_out.isoformat(), guests)
        return None if row is None else datetime.fromisoformat(row["searched_at"])

    def latest_stays(self, dest: str, kind: str, check_in: str, check_out: str, guests: int) -> tuple[str, list[dict]] | None:
        """(searched_at, stays) from the last search that worked."""
        row = self._last_stays(dest, kind, check_in, check_out, guests)
        return None if row is None else (row["searched_at"], json.loads(row["stays_json"]))

    # -- airports: IATA coordinates for distance-derived haul (see geo.py) ---

    def airport(self, iata: str) -> sqlite3.Row | None:
        self._seed_airports()
        return self.conn.execute(
            "SELECT * FROM airports WHERE iata = ?", (iata,)
        ).fetchone()

    def search_airports(self, q: str, limit: int = 12) -> list[sqlite3.Row]:
        """Airports matching a code, city or name, exact codes first."""
        self._seed_airports()
        q = q.strip()
        like = f"%{q}%"
        return self.conn.execute(
            "SELECT iata, name, city, country FROM airports"
            " WHERE iata = ? COLLATE NOCASE OR city LIKE ? OR name LIKE ?"
            " ORDER BY iata = ? COLLATE NOCASE DESC, city LIKE ? DESC, name LIKE '%International%' DESC, city"
            " LIMIT ?",
            (q, like, like, q, f"{q}%", limit),
        ).fetchall()

    def _seed_airports(self) -> None:
        """Idempotent bulk seed from the bundled airportsdata package (no
        network). Lazy — run on first airport lookup — so opening the store
        for scans/history never pays for parsing ~7,900 entries."""
        if self._airports_checked:
            return
        self._airports_checked = True
        if self.conn.execute("SELECT 1 FROM airports LIMIT 1").fetchone():
            return
        import airportsdata

        self.conn.executemany(
            "INSERT OR IGNORE INTO airports (iata, name, city, country, lat, lon, tz)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (a["iata"], a["name"], a["city"], a["country"], a["lat"], a["lon"], a["tz"])
                for a in airportsdata.load("IATA").values()
            ],
        )
        self.conn.commit()
