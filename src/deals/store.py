"""SQLite persistence: every scan's results, so scoring and the dashboard
can compare against history."""

from __future__ import annotations

import json
import sqlite3
import statistics
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from .scan import ScanOutcome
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
  raw_json TEXT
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
PRAGMA user_version = 3;
"""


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
        """Additive upgrades for DBs created before a column existed."""
        try:
            self.conn.execute(
                "ALTER TABLE notified ADD COLUMN currency TEXT NOT NULL DEFAULT ''"
            )
            self.conn.commit()
        except sqlite3.OperationalError:
            pass  # duplicate column name: already present
        try:
            self.conn.execute("ALTER TABLE scans ADD COLUMN queries_empty INTEGER")
            self.conn.commit()
        except sqlite3.OperationalError:
            pass

    def close(self) -> None:
        self.conn.close()

    def record_scan(
        self,
        outcome: ScanOutcome,
        provider: str,
        config_hash: str,
        started_at: datetime,
        finished_at: datetime,
        deep_link_for=None,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO scans (started_at, finished_at, mode, provider, config_hash,"
            " queries_planned, queries_failed, queries_empty) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                started_at.isoformat(timespec="seconds"),
                finished_at.isoformat(timespec="seconds"),
                outcome.mode,
                provider,
                config_hash,
                outcome.queries_planned,
                len(outcome.failures),
                getattr(outcome, "queries_empty", 0),
            ),
        )
        scan_id = cur.lastrowid
        rows = []
        for sf in outcome.fares:
            f = sf.fare
            rows.append(
                (
                    scan_id,
                    f.origin,
                    f.dest,
                    sf.query.dest.name,
                    sf.query.haul,
                    f.depart_date.isoformat(),
                    f.return_date.isoformat(),
                    f.trip_length,
                    int(
                        (Decimal(str(f.price)) * 100).quantize(
                            Decimal("1"), rounding=ROUND_HALF_UP
                        )
                    ),
                    f.currency,
                    f.stops,
                    f.airline,
                    deep_link_for(f) if deep_link_for else None,
                    json.dumps(f.raw) if f.raw else None,
                )
            )
        self.conn.executemany(
            "INSERT INTO results (scan_id, origin, dest, dest_name, haul, depart_date,"
            " return_date, trip_length, price_cents, currency, stops, airline, deep_link,"
            " raw_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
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
        # Latest calendar day still included in the baseline (computed in
        # Python, not SQL date('now'), so tests can control it via started_at).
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

    def route_history(self, origin: str, dest: str, days: int = 90) -> list[sqlite3.Row]:
        """Cheapest observed price per scan for one route, oldest first."""
        cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
        return self.conn.execute(
            """
            SELECT s.id AS scan_id, s.started_at, MIN(r.price_cents) AS min_cents,
                   r.currency
            FROM results r JOIN scans s ON s.id = r.scan_id
            WHERE r.origin = ? AND r.dest = ? AND s.started_at >= ?
            GROUP BY s.id ORDER BY s.started_at
            """,
            (origin, dest, cutoff),
        ).fetchall()

    def is_new_deal(self, origin: str, dest: str, depart: str, ret: str,
                    price_cents: int, renotify_drop_pct: float,
                    currency: str = "") -> bool:
        """True if this exact trip was never notified, its currency has since
        changed, or its price has since dropped by at least renotify_drop_pct."""
        row = self.conn.execute(
            "SELECT price_cents, currency FROM notified WHERE origin=? AND dest=? AND depart_date=? AND return_date=?",
            (origin, dest, depart, ret),
        ).fetchone()
        if row is None:
            return True
        # cents in different currencies aren't comparable; a currency switch
        # means the stored price can't suppress this alert. Legacy rows (and
        # callers) with '' are treated as same-currency.
        if currency and row["currency"] and row["currency"] != currency:
            return True
        # strict drop required: with renotify_drop_pct=0 an equal price must
        # NOT re-notify every scan
        return (
            price_cents < row["price_cents"]
            and price_cents <= row["price_cents"] * (1 - renotify_drop_pct / 100)
        )

    def mark_notified(self, origin: str, dest: str, depart: str, ret: str,
                      price_cents: int, currency: str = "") -> None:
        self.conn.execute(
            "INSERT INTO notified (origin, dest, depart_date, return_date, price_cents,"
            " currency, notified_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(origin, dest, depart_date, return_date)"
            " DO UPDATE SET price_cents=excluded.price_cents,"
            " currency=excluded.currency, notified_at=excluded.notified_at",
            (origin, dest, depart, ret, price_cents, currency,
             datetime.now().isoformat(timespec="seconds")),
        )
        self.conn.commit()

    def prune_notified(self, today: date | None = None) -> None:
        """Drop records for trips whose departure date has passed.

        Compared against the local calendar date computed in Python — SQLite's
        date('now') is UTC, which in an evening local run would treat today's
        departures as past, prune them, and let the next scan re-alert them.
        """
        if today is None:
            today = datetime.now().date()
        self.conn.execute(
            "DELETE FROM notified WHERE depart_date < ?", (today.isoformat(),)
        )
        self.conn.commit()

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

    # -- feed_seen: blog/RSS posts already announced (see feeds.py) ----------

    def seen_feed_sources(self) -> set[str]:
        """Source names with at least one feed_seen row (used to detect a
        source's very first poll, which is seeded silently)."""
        rows = self.conn.execute("SELECT DISTINCT source FROM feed_seen").fetchall()
        return {row["source"] for row in rows}

    def unseen_feed_items(self, items: list) -> list:
        """Items (anything with .source/.guid) whose (source, guid) is absent."""
        out = []
        for it in items:
            row = self.conn.execute(
                "SELECT 1 FROM feed_seen WHERE source = ? AND guid = ?",
                (it.source, it.guid),
            ).fetchone()
            if row is None:
                out.append(it)
        return out

    def mark_feed_seen(self, items: list) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        self.conn.executemany(
            "INSERT OR IGNORE INTO feed_seen (source, guid, title, seen_at) VALUES (?, ?, ?, ?)",
            [(it.source, it.guid, it.title, now) for it in items],
        )
        self.conn.commit()

    def prune_feed_seen(self, days: int = 90) -> None:
        cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
        self.conn.execute("DELETE FROM feed_seen WHERE seen_at < ?", (cutoff,))
        self.conn.commit()
