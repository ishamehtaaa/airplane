"""SQLite persistence: every scan's results, so scoring and the dashboard
can compare against history."""

from __future__ import annotations

import json
import sqlite3
import statistics
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from .scan import ScanOutcome
from .scoring import RouteBaseline

SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
  id INTEGER PRIMARY KEY,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  mode TEXT NOT NULL,
  provider TEXT NOT NULL,
  config_hash TEXT NOT NULL,
  queries_planned INTEGER,
  queries_failed INTEGER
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
  notified_at TEXT NOT NULL,
  PRIMARY KEY (origin, dest, depart_date, return_date)
);
PRAGMA user_version = 2;
"""


class Store:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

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
            " queries_planned, queries_failed) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                started_at.isoformat(timespec="seconds"),
                finished_at.isoformat(timespec="seconds"),
                outcome.mode,
                provider,
                config_hash,
                outcome.queries_planned,
                len(outcome.failures),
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
                    sf.query.dest.haul,
                    f.depart_date.isoformat(),
                    f.return_date.isoformat(),
                    f.trip_length,
                    int(f.price * 100),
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

    def baselines(self, days: int = 90) -> dict[tuple[str, str], RouteBaseline]:
        """Median/p25/min per route across scans in the trailing window,
        excluding the most recent scan (it shouldn't be its own baseline)."""
        cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
        latest = self.conn.execute("SELECT MAX(id) AS id FROM scans").fetchone()["id"]
        rows = self.conn.execute(
            """
            SELECT r.origin, r.dest, r.price_cents, date(s.started_at) AS scan_day
            FROM results r JOIN scans s ON s.id = r.scan_id
            WHERE s.started_at >= ? AND s.id != ?
            """,
            (cutoff, latest or -1),
        ).fetchall()

        by_route: dict[tuple[str, str], list[sqlite3.Row]] = {}
        for row in rows:
            by_route.setdefault((row["origin"], row["dest"]), []).append(row)

        out: dict[tuple[str, str], RouteBaseline] = {}
        for route, entries in by_route.items():
            prices = sorted(e["price_cents"] for e in entries)
            out[route] = RouteBaseline(
                median=Decimal(statistics.median(prices)) / 100,
                p25=Decimal(prices[len(prices) // 4]) / 100,
                min=Decimal(prices[0]) / 100,
                points=len(prices),
                scan_days=len({e["scan_day"] for e in entries}),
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
                    price_cents: int, renotify_drop_pct: float) -> bool:
        """True if this exact trip was never notified, or its price has since
        dropped by at least renotify_drop_pct."""
        row = self.conn.execute(
            "SELECT price_cents FROM notified WHERE origin=? AND dest=? AND depart_date=? AND return_date=?",
            (origin, dest, depart, ret),
        ).fetchone()
        if row is None:
            return True
        return price_cents <= row["price_cents"] * (1 - renotify_drop_pct / 100)

    def mark_notified(self, origin: str, dest: str, depart: str, ret: str, price_cents: int) -> None:
        self.conn.execute(
            "INSERT INTO notified (origin, dest, depart_date, return_date, price_cents, notified_at)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(origin, dest, depart_date, return_date)"
            " DO UPDATE SET price_cents=excluded.price_cents, notified_at=excluded.notified_at",
            (origin, dest, depart, ret, price_cents,
             datetime.now().isoformat(timespec="seconds")),
        )
        self.conn.commit()

    def prune_notified(self) -> None:
        """Drop records for trips whose departure date has passed."""
        self.conn.execute("DELETE FROM notified WHERE depart_date < date('now')")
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
