"""SQLite persistence: every scan's results, so scoring and the dashboard
can compare against history."""

from __future__ import annotations

import json
import sqlite3
import statistics
import unicodedata
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Self

from .scoring import RouteBaseline

# Airport sizes, by how many airports one has flights to (see search_airports)
MAIN_AIRPORT_ROUTES = 15
SMALL_AIRPORT_ROUTES = 5


def _fold(text: str) -> str:
    """Lowercase without accents, so "curacao" finds "Curaçao"."""
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)).lower()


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
  typical_cents INTEGER,
  found_by TEXT
);
CREATE INDEX IF NOT EXISTS idx_results_route ON results(origin, dest, trip_length);
CREATE INDEX IF NOT EXISTS idx_results_scan ON results(scan_id);
CREATE TABLE IF NOT EXISTS trip_prices (
  day TEXT NOT NULL,
  origin TEXT NOT NULL,
  dest TEXT NOT NULL,
  depart_date TEXT NOT NULL,
  return_date TEXT NOT NULL,
  currency TEXT NOT NULL,
  cents INTEGER NOT NULL,
  dud INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day, origin, dest, depart_date, return_date, currency)
);
CREATE TABLE IF NOT EXISTS airports (
  iata TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  city TEXT NOT NULL,
  country TEXT NOT NULL,
  lat REAL NOT NULL,
  lon REAL NOT NULL,
  tz TEXT NOT NULL,
  country_name TEXT NOT NULL DEFAULT '',
  region TEXT NOT NULL DEFAULT '',
  served INTEGER NOT NULL DEFAULT 0,
  place TEXT NOT NULL DEFAULT '',
  search TEXT NOT NULL DEFAULT ''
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
        if "found_by" not in cols:  # added Dec 2026 for surprises
            self.conn.execute("ALTER TABLE results ADD COLUMN found_by TEXT")
            self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @classmethod
    def open(cls, cfg, cfg_path: Path) -> Self:
        """The database in the config's data directory."""
        return cls(cfg.data_dir(cfg_path) / "deals.db")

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
            " return_date, trip_length, price_cents, currency, deep_link, typical_cents, found_by)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    scan_id, f.origin, f.dest, sf.query.dest_name, sf.query.haul,
                    f.depart_date.isoformat(), f.return_date.isoformat(), f.trip_length,
                    cents(f.price), f.currency, link_for(f),
                    None if sf.query.typical is None else cents(sf.query.typical),
                    sf.query.found_by,
                )
                for sf in outcome.fares
                for f in [sf.fare]
            ],
        )
        self.conn.commit()
        return scan_id

    def baselines(self, currency: str, days: int = 90) -> dict[tuple[str, str, int], RouteBaseline]:
        """Median per (origin, dest, trip_length) over the trailing window.

        Prices are first aggregated to one point per calendar day (the MIN seen
        that day), so scan frequency and duplicate re-scans don't skew the
        median. The trailing BASELINE_LAG_DAYS calendar days are excluded so a
        live sale doesn't erase itself from the comparison. Surprises are left
        out: they're only priced when cheap, which would drag "usual" down.
        """
        now = datetime.now()
        cutoff = (now - timedelta(days=days)).isoformat(timespec="seconds")
        lag_day = (now - timedelta(days=BASELINE_LAG_DAYS)).date().isoformat()
        rows = self.conn.execute(
            """
            SELECT r.origin, r.dest, r.trip_length,
                   date(s.started_at) AS scan_day,
                   MIN(r.price_cents) AS day_min_cents
            FROM results r JOIN scans s ON s.id = r.scan_id
            WHERE s.started_at >= ? AND date(s.started_at) <= ? AND r.currency = ?
              AND r.found_by IS NULL
            GROUP BY r.origin, r.dest, r.trip_length, scan_day
            """,
            (cutoff, lag_day, currency),
        ).fetchall()

        by_route: dict[tuple[str, str, int], list[int]] = {}
        for row in rows:
            by_route.setdefault(
                (row["origin"], row["dest"], row["trip_length"]), []
            ).append(row["day_min_cents"])

        return {
            route: RouteBaseline(median=Decimal(statistics.median(daily_mins)) / 100, points=len(daily_mins))
            for route, daily_mins in by_route.items()
        }

    def latest_scan(self, priced: bool = False) -> sqlite3.Row | None:
        """The most recent scan; with priced, the most recent that found any fare."""
        where = " WHERE EXISTS (SELECT 1 FROM results r WHERE r.scan_id = s.id)" if priced else ""
        return self.conn.execute(f"SELECT * FROM scans s{where} ORDER BY id DESC LIMIT 1").fetchone()

    def results(self, scan_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM results WHERE scan_id = ? ORDER BY price_cents", (scan_id,)
        ).fetchall()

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

    # -- trip_prices: per day, the cheapest cached price to every place on each
    #    trip's dates, picked or not (explore); how surprises know a drop --

    def record_trip_prices(self, day: date, origin: str, depart: date, ret: date, currency: str,
                           prices: dict[str, Decimal]) -> None:
        """Keeps the lowest seen that day."""
        self.conn.executemany(
            "INSERT INTO trip_prices (day, origin, dest, depart_date, return_date, currency, cents)"
            " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO UPDATE SET cents = MIN(cents, excluded.cents)",
            [(day.isoformat(), origin, dest, depart.isoformat(), ret.isoformat(), currency, cents(p))
             for dest, p in prices.items()],
        )
        self.conn.commit()

    def trip_price_history(self, day: date, origin: str, depart: date, ret: date, currency: str,
                           days: int = 30) -> dict[str, list[Decimal]]:
        """dest -> its price on each of the days before `day` that had one."""
        out: dict[str, list[Decimal]] = {}
        for r in self.conn.execute(
            "SELECT dest, cents FROM trip_prices WHERE origin = ? AND depart_date = ? AND return_date = ?"
            " AND currency = ? AND day < ? AND day >= ?",
            (origin, depart.isoformat(), ret.isoformat(), currency, day.isoformat(),
             (day - timedelta(days=days)).isoformat()),
        ):
            out.setdefault(r["dest"], []).append(Decimal(r["cents"]) / 100)
        return out

    def trip_duds(self, day: date, origin: str, depart: date, ret: date) -> set[str]:
        """Places Google already said no to that day, for these dates."""
        return {r["dest"] for r in self.conn.execute(
            "SELECT dest FROM trip_prices WHERE day = ? AND origin = ? AND depart_date = ? AND return_date = ? AND dud",
            (day.isoformat(), origin, depart.isoformat(), ret.isoformat()),
        )}

    def mark_trip_dud(self, day: date, origin: str, dest: str, depart: date, ret: date) -> None:
        self.conn.execute(
            "UPDATE trip_prices SET dud = 1 WHERE day = ? AND origin = ? AND dest = ? AND depart_date = ?"
            " AND return_date = ?",
            (day.isoformat(), origin, dest, depart.isoformat(), ret.isoformat()),
        )
        self.conn.commit()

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

    def latest_stays(self, dest: str, kind: str, check_in: date, check_out: date, guests: int) -> tuple[str, list[dict]] | None:
        """(searched_at, stays) from the last search that worked."""
        row = self.conn.execute(
            "SELECT searched_at, stays_json FROM stay_searches WHERE dest = ? AND kind = ? AND check_in = ?"
            " AND check_out = ? AND guests = ? AND stays_json IS NOT NULL ORDER BY id DESC LIMIT 1",
            (dest, kind, check_in.isoformat(), check_out.isoformat(), guests),
        ).fetchone()
        return None if row is None else (row["searched_at"], json.loads(row["stays_json"]))

    # -- airports: IATA coordinates for distance-derived haul (see places.py) ---

    def airport(self, iata: str) -> sqlite3.Row | None:
        self._seed_airports()
        return self.conn.execute(
            "SELECT * FROM airports WHERE iata = ?", (iata,)
        ).fetchone()

    def search_airports(self, q: str, limit: int = 12) -> list[dict]:
        """Airports with airline service matching a code, city, name, region,
        country or other name ("curacao", "hawaii", "oahu"), accents ignored:
        whole-word matches first, then the busiest.
        Each says how big it is next to the others found: "main" for the
        busiest, "big" for any near it, "small" for ones with few routes."""
        self._seed_airports()
        q = q.strip()
        rows = self.conn.execute(
            "SELECT iata, name, city, country_name AS country, region, served, place,"
            " iata = ? COLLATE NOCASE OR search LIKE ? AS whole FROM airports"
            " WHERE iata = ? COLLATE NOCASE OR (served != 0 AND search LIKE ?)"
            " ORDER BY iata = ? COLLATE NOCASE DESC, whole DESC, served DESC, city"
            " LIMIT ?",
            (q, f"% {_fold(q)} %", q, f"% {_fold(q)}%", q, limit),
        ).fetchall()
        found = [dict(r) for r in rows]
        # sizes compare the airports the search really meant: whole-word
        # matches when there are any ("bali" is Denpasar, not Kraków's Balice)
        best = [a for a in found if a["whole"]] or found
        top = max((a["served"] for a in best), default=0)
        compared = {a["iata"] for a in best}
        for a in found:
            n = a["served"]
            del a["whole"]
            a["size"] = (
                None if n < 0 or a["iata"] not in compared  # no route counts, or a by-the-way match
                else "main" if n == top and n >= MAIN_AIRPORT_ROUTES
                else "big" if n >= top / 2 and n >= MAIN_AIRPORT_ROUTES
                else "small" if n < SMALL_AIRPORT_ROUTES
                else None
            )
        return found

    def _seed_airports(self) -> None:
        """Idempotent bulk seed from the bundled airportsdata package plus
        airport_info.json (country names, routes per airport; see
        scripts/airport_info.py). No network. Lazy — run on first airport
        lookup — so opening the store for scans/history never pays for it."""
        if self._airports_checked:
            return
        self._airports_checked = True
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(airports)")}
        if "search" not in cols:  # seeded before Dec 2026's country search
            self.conn.execute("DROP TABLE airports")
            self.conn.executescript(SCHEMA)
        if self.conn.execute("SELECT 1 FROM airports LIMIT 1").fetchone():
            return
        import airportsdata

        info = json.loads((Path(__file__).parent / "airport_info.json").read_text(encoding="utf-8"))
        countries, served, aka = info["countries"], info["served"], info["aka"]
        airports = list(airportsdata.load("IATA").values())
        # an island or small country with one airport goes by the country's
        # name ("Curaçao", not "Willemstad")
        per_country: dict[str, int] = {}
        for a in airports:
            if served.get(a["iata"]):
                per_country[a["country"]] = per_country.get(a["country"], 0) + 1

        def row(a: dict) -> tuple:
            country = countries.get(a["country"], a["country"])
            only = per_country.get(a["country"]) == 1 and served.get(a["iata"])
            place = country if only else a["city"] or a["name"]
            # words start after a space, so "oahu" doesn't find "Coahuila"
            words = [a["iata"], a["city"], a["name"], a["subd"], country, aka.get(a["iata"], "")]
            search = " " + _fold(" ".join(words)).replace(",", " ").replace("-", " ").replace("(", " ").replace(")", " ") + " "
            return (a["iata"], a["name"], a["city"], a["country"], a["lat"], a["lon"], a["tz"],
                    country, a["subd"], served.get(a["iata"], 0), place, search)

        self.conn.executemany(
            "INSERT OR IGNORE INTO airports (iata, name, city, country, lat, lon, tz,"
            " country_name, region, served, place, search) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [row(a) for a in airports],
        )
        self.conn.commit()
