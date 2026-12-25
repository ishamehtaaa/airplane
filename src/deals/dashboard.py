"""Dashboard data (var/dashboard.json) built from the latest stored scan.

All the judgement lives here (status per trip, deal reasons, flex
alternatives, price movement); the website's flights page only draws it.
Everything is structured data, no sentences: the page decides the wording.
It sends only what the page reads (the website's src/server/flights.ts)."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from . import stays
from .config import Config, TravelWindow, write_atomic
from .google import FareResult, flights_link
from .scoring import rank_key, score_fare, score_surprise
from .store import Store

SCHEMA = 3
DASHBOARD_FILE = "dashboard.json"  # in the data dir; served as /data.json
OTHER_MAX = 100  # most fares outside any trip to list
CURRENCY_PREFIX = {"CAD": "C$", "USD": "US$", "EUR": "€", "GBP": "£"}


def fmt_price(amount: Decimal, currency: str) -> str:
    return f"{CURRENCY_PREFIX.get(currency, currency + ' ')}{amount:,.0f}"


def _fare_from_row(r: sqlite3.Row) -> FareResult:
    return FareResult(
        origin=r["origin"],
        dest=r["dest"],
        depart_date=date.fromisoformat(r["depart_date"]),
        return_date=date.fromisoformat(r["return_date"]),
        price=Decimal(r["price_cents"]) / 100,
        currency=r["currency"],
    )


def _iso(ts: str) -> str:
    """Stored times are the scanner's local time; give the browser the zone."""
    return datetime.fromisoformat(ts).astimezone().isoformat()


def _match_window(cfg: Config, fare: FareResult, any_place: bool = False) -> tuple[TravelWindow, int] | None:
    """The travel window a stored fare belongs to, and its departure shift in
    days from the window's own dates (0 = exact)."""
    for w in cfg.travel_windows:
        if (fare.dest not in w.destinations and not any_place) or fare.trip_length != w.nights:
            continue
        shift = (fare.depart_date - w.depart).days
        if abs(shift) <= w.flex_days:
            return w, shift
    return None


def _health(cfg: Config, latest: sqlite3.Row, shown: sqlite3.Row | None, now: datetime) -> list[dict]:
    """Problems with the data, most serious first, as plain facts."""
    issues = []
    counts = {
        "planned": latest["queries_planned"] or 0,
        "failed": latest["queries_failed"] or 0,
        "empty": latest["queries_empty"] or 0,
        "at": _iso(latest["started_at"]),
    }
    if shown is None or shown["id"] != latest["id"]:
        issues.append({"level": "bad", "kind": "no_prices", **counts,
                       "shown_at": _iso(shown["started_at"]) if shown is not None else None})
    elif counts["failed"] or counts["empty"]:
        issues.append({"level": "warn", "kind": "partial", **counts})
    age_h = (now - datetime.fromisoformat(latest["started_at"])).total_seconds() / 3600
    if age_h > cfg.dashboard.stale_after_hours:
        issues.append({"level": "warn", "kind": "stale", "hours": round(age_h, 1)})
    return issues


def _change(cfg: Config, hist: list[tuple[str, int]], cents: int, currency: str) -> dict | None:
    """How this exact trip's price has moved since the previous scan that priced it."""
    if len(hist) < 2:
        return None
    prev_ts, prev = hist[-2]
    diff = cents - prev
    if abs(diff) < cfg.dashboard.min_change * 100:
        return None
    return {"dir": "down" if diff < 0 else "up", "amount": fmt_price(Decimal(abs(diff)) / 100, currency),
            "since": prev_ts[:10]}


def build_rows(cfg: Config, store: Store, now: datetime | None = None) -> dict | None:
    now = now or datetime.now()
    latest_scan = store.latest_scan()
    if latest_scan is None:
        return None
    good = store.latest_scan(priced=True)
    scan = good if good is not None else latest_scan
    results = store.results(good["id"]) if good is not None else []
    baselines = store.baselines(cfg.general.currency)
    itins = store.itinerary_histories()
    pct = cfg.thresholds.below_median_pct
    cur = cfg.general.currency

    scored = []
    surprises: dict[str, list[tuple]] = {}  # trip name -> cheap places you didn't pick
    for r in results:
        fare = _fare_from_row(r)
        typical = None if r["typical_cents"] is None else Decimal(r["typical_cents"]) / 100
        # a surprise whose place you've since picked is an ordinary trip fare
        if r["found_by"] and _match_window(cfg, fare) is None:
            s = score_surprise(cfg, fare, typical)
            w = _match_window(cfg, fare, any_place=True)
            if w is None or not s.is_deal(pct):
                continue  # that trip is gone, or Google says it's not cheap
            surprises.setdefault(w[0].name, []).append((r, fare, s))
            continue
        s = score_fare(cfg, baselines, fare, r["haul"], typical)
        scored.append((r, fare, s))
    scored.sort(key=lambda t: rank_key(t[2], pct))

    by_window: dict[str | None, list[dict]] = {}  # trip name (None: no trip) -> fares, best first
    for r, fare, s in scored:
        matched = _match_window(cfg, fare)
        is_deal = s.is_deal(pct)
        deal_by = None
        if is_deal:
            deal_by = "median" if s.history_pct is not None and s.history_pct >= pct else "cap"
        hist = itins.get((fare.origin, fare.dest, r["depart_date"], r["return_date"]), [])
        by_window.setdefault(matched[0].name if matched else None, []).append(
            {
                "dest": fare.dest,
                "dest_name": r["dest_name"],
                "origin": fare.origin,
                "depart": fare.depart_date.isoformat(),
                "return": fare.return_date.isoformat(),
                "shift": matched[1] if matched else None,
                "nights": fare.trip_length,
                "price": fmt_price(fare.price, cur),
                "price_num": float(fare.price),
                "vs_median": None if s.history_pct is None else round(s.history_pct, 1),
                "is_deal": is_deal,
                "deal_by": deal_by,
                "change": _change(cfg, hist, r["price_cents"], cur),
                "link": r["deep_link"]
                or flights_link(fare.origin, fare.dest, fare.depart_date, fare.return_date, cur, cfg.general.country),
            }
        )

    def surprise(r: sqlite3.Row, fare: FareResult, s) -> dict:
        hist = itins.get((fare.origin, fare.dest, r["depart_date"], r["return_date"]), [])
        return {
            "dest": fare.dest,
            "dest_name": r["dest_name"],
            "origin": fare.origin,
            "depart": fare.depart_date.isoformat(),
            "return": fare.return_date.isoformat(),
            "nights": fare.trip_length,
            "price": fmt_price(fare.price, cur),
            "vs_median": round(s.history_pct, 1),  # % under `reference`
            "reference": fmt_price(Decimal(r["typical_cents"]) / 100, cur),
            "found_by": r["found_by"],
            "is_deal": True,
            "change": _change(cfg, hist, r["price_cents"], cur),
            "link": r["deep_link"],
        }

    extra = {name: [surprise(*t) for t in sorted(found, key=lambda t: -t[2].history_pct)]
             for name, found in surprises.items()}
    today = now.date()
    hauls = {r["dest"]: r["haul"] for r in results}
    windows = _build_windows(cfg, store, by_window, hauls, today)
    for w in windows:
        w["surprises"] = extra.get(w["name"], [])
    other = by_window.get(None, [])[:OTHER_MAX]
    health = _health(cfg, latest_scan, good, now)
    levels = [w["level"] for w in windows]
    meta = {
        "schema": SCHEMA,
        "today": today.isoformat(),
        "scanned_at": _iso(scan["started_at"]),
        "queries": scan["queries_planned"],
        "health": health,
        "status": "bad" if any(h["level"] == "bad" for h in health) else ("warn" if health else "ok"),
        "origins": sorted({r["origin"] for r in results}) or cfg.general.origins,
        "priced_until": (today + timedelta(days=cfg.general.horizon_days)).isoformat(),
        "counts": {
            "trips": len(windows),
            **{lvl: levels.count(lvl) for lvl in ("book", "watch", "soon", "closed", "none")},
            "other": len(other),
            "other_deals": sum(1 for r in other if r["is_deal"]),
        },
    }
    return {"meta": meta, "windows": windows, "other": other}


def _build_windows(cfg: Config, store: Store, by_window: dict[str | None, list[dict]], hauls: dict[str, str],
                   today: date) -> list[dict]:
    horizon = today + timedelta(days=cfg.general.horizon_days)
    names = {d.code: d.name for d in cfg.destinations.curated}
    out = []
    for w in sorted(cfg.travel_windows, key=lambda w: w.depart):
        if w.return_on < today:
            continue
        by_route: dict[tuple[str, str], list[dict]] = {}
        for r in by_window.get(w.name, []):
            by_route.setdefault((r["origin"], r["dest"]), []).append(r)

        fares = []
        for group in by_route.values():
            group.sort(key=lambda r: r["shift"])
            exact = next((r for r in group if r["shift"] == 0), None)
            base = dict(exact or min(group, key=lambda r: r["price_num"]))  # exact dates unpriced: nearest stand-in
            # Every priced departure in the flex range: one cell per day on the page.
            base["flex"] = [
                {k: r[k] for k in ("shift", "depart", "return", "price", "price_num", "is_deal", "deal_by", "link")}
                for r in group
            ]
            fares.append(base)
        fares.sort(key=lambda r: min(p["price_num"] for p in r["flex"]))

        priced = {r["dest"] for r in fares}
        days_away = (w.depart - today).days
        # the cheapest place's haul; no prices yet: the widest booking window
        sweet = cfg.dashboard.sweet_spot.get(hauls[fares[0]["dest"]] if fares else "long")
        lo, hi = (sweet.min, sweet.max) if sweet else (0, 0)

        if not fares:
            level = "closed" if w.return_on > horizon else "none"
        elif any(r["is_deal"] for r in fares):
            level = "book"
        else:
            level = "soon" if days_away < lo else "watch"

        out.append(
            {
                "name": w.name,
                "id": "w-" + w.depart.isoformat(),
                "depart": w.depart.isoformat(),
                "return": w.return_on.isoformat(),
                "nights": w.nights,
                "days_away": days_away,
                "pto": [d.isoformat() for d in w.pto],
                "wfh": [d.isoformat() for d in w.wfh],
                "flex_days": w.flex_days,
                "level": level,
                "booking": {
                    "sweet_from": (w.depart - timedelta(days=hi)).isoformat(),
                    "sweet_to": (w.depart - timedelta(days=lo)).isoformat(),
                    "opens": (w.return_on - timedelta(days=cfg.general.horizon_days)).isoformat(),
                },
                # The cheapest cell in the trip's grid, any destination, any flex day.
                "cheapest": min(
                    ({**p, "dest": r["dest"], "dest_name": r["dest_name"]} for r in fares for p in r["flex"]),
                    key=lambda p: p["price_num"], default=None),
                "fares": fares,
                "missing": [{"dest": c, "dest_name": names.get(c, c)} for c in w.destinations if c not in priced],
                "stays": _stays(cfg, store, w, names),
            }
        )
    return out


def _stays(cfg: Config, store: Store, w: TravelWindow, names: dict[str, str]) -> list[dict]:
    """The last hotel and rental search for each of the trip's places, cheapest first."""
    if not cfg.stays.enabled:
        return []
    cur = cfg.general.currency
    out = []
    for code in w.destinations:
        for kind in stays.KINDS:
            found = store.latest_stays(code, kind, w.depart, w.return_on, cfg.stays.guests)
            if found is None:
                continue
            at, saved = found
            items = []
            for x in saved:
                night = Decimal(x["night_cents"]) / 100
                total = Decimal(x["total_cents"]) / 100 if x.get("total_cents") else night * w.nights
                items.append({
                    "name": x["name"],
                    "type": x.get("type"),
                    "night": fmt_price(night, cur),
                    "night_num": float(night),
                    "total": fmt_price(total, cur),
                    "total_num": float(total),
                    "rating": x.get("rating"),
                    "reviews": x.get("reviews"),
                    "thumbnail": x.get("thumbnail"),
                    "link": x["link"],
                })
            out.append({"dest": code, "dest_name": names.get(code, code), "kind": kind,
                        "searched_at": _iso(at), "guests": cfg.stays.guests, "items": items})
    return out


def write_dashboard(cfg: Config, store: Store, data_dir: Path) -> Path | None:
    built = build_rows(cfg, store)
    if built is None:
        return None
    out = data_dir / DASHBOARD_FILE
    write_atomic(out, json.dumps(built, ensure_ascii=False))
    return out
