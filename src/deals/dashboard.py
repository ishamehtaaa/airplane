"""Dashboard data (var/dashboard.json) built from the latest stored scan.

All the judgement lives here (status per trip, deal reasons, flex
alternatives, price movement); the website's flights page only draws it.
Everything is structured data, no sentences: the page decides the wording.
Limits come from the dashboard settings and are echoed under `settings`."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from .config import HAUL_CLASSES, Config, TravelWindow
from .google import FareResult, flights_link
from .scoring import RouteBaseline, rank_key, score
from .store import Store

SCHEMA = 3
OTHER_MAX = 100  # most fares outside any trip to list
CURRENCY_PREFIX = {"CAD": "C$", "USD": "US$", "EUR": "€", "GBP": "£"}


def fmt_price(amount: Decimal, currency: str) -> str:
    return f"{CURRENCY_PREFIX.get(currency, currency + ' ')}{amount:,.0f}"


def thresholds_for(cfg: Config, dest: str):
    """Your price limits only apply to your own places; anything else is a
    deal only by being well under its usual price."""
    if any(p.code == dest for p in cfg.destinations.curated):
        return cfg.thresholds
    return cfg.thresholds.model_copy(update={"max_price": {}})


def baseline_for(cfg: Config, baselines: dict, fare: FareResult, typical: Decimal | None) -> RouteBaseline | None:
    """The route's Google price history; for explore fares without enough of
    it yet, the usual cached price explore compared against."""
    b = baselines.get((fare.origin, fare.dest, fare.trip_length))
    if (b is None or b.points < cfg.thresholds.min_history_points) and typical is not None:
        return RouteBaseline(median=typical, min=typical, points=cfg.thresholds.min_history_points)
    return b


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


def _match_window(cfg: Config, fare: FareResult) -> tuple[TravelWindow, int] | None:
    """The travel window a stored fare belongs to, and its departure shift in
    days from the window's own dates (0 = exact)."""
    for w in cfg.travel_windows:
        nights = (w.return_on - w.depart).days
        if fare.dest not in w.destinations or fare.trip_length != nights:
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


def _movement(cfg: Config, hist: list[tuple[str, int]], cents: int, currency: str) -> dict:
    """How this exact trip's price has moved since the previous scan that
    priced it, and whether it is the lowest seen."""
    out: dict = {"tracked": len(hist), "change": None, "lowest": False}
    if len(hist) < 2:
        return out
    prev_ts, prev = hist[-2]
    diff = cents - prev
    if abs(diff) >= cfg.dashboard.min_change * 100:
        out["change"] = {
            "dir": "down" if diff < 0 else "up",
            "amount": fmt_price(Decimal(abs(diff)) / 100, currency),
            "amount_num": abs(diff) / 100,
            "since": prev_ts[:10],
        }
    out["lowest"] = len(hist) >= cfg.dashboard.lowest_after_scans and cents <= min(c for _, c in hist)
    return out


def build_rows(cfg: Config, store: Store, now: datetime | None = None) -> dict | None:
    now = now or datetime.now()
    latest = store.latest_scan()
    if latest is None:
        return None
    latest_scan = latest[0]
    good = store.latest_good_scan()
    scan, results = good if good is not None else (latest_scan, [])
    baselines = store.baselines(currency=cfg.general.currency)
    routes = store.all_route_histories()
    itins = store.itinerary_histories()
    pct = cfg.thresholds.below_median_pct
    caps = cfg.thresholds.max_price
    cur = cfg.general.currency

    scored = []
    for r in results:
        fare = _fare_from_row(r)
        typical = None if r["typical_cents"] is None else Decimal(r["typical_cents"]) / 100
        s = score(fare, r["haul"], thresholds_for(cfg, fare.dest), baseline_for(cfg, baselines, fare, typical))
        scored.append((r, fare, s))
    scored.sort(key=lambda t: rank_key(t[1], t[2], pct))

    rows = []
    for r, fare, s in scored:
        cents = r["price_cents"]
        hist = itins.get((fare.origin, fare.dest, r["depart_date"], r["return_date"]), [])
        trend = hist if len(hist) >= 2 else routes.get((fare.origin, fare.dest), [])
        matched = _match_window(cfg, fare)
        is_deal = s.is_deal(pct)
        deal_by = None
        if is_deal:
            deal_by = "median" if s.history_pct is not None and s.history_pct >= pct else "cap"
        cap = thresholds_for(cfg, fare.dest).max_price.get(r["haul"])
        rows.append(
            {
                "dest": fare.dest,
                "dest_name": r["dest_name"],
                "origin": fare.origin,
                "depart": fare.depart_date.isoformat(),
                "return": fare.return_date.isoformat(),
                "window": matched[0].name if matched else None,
                "shift": matched[1] if matched else None,
                "nights": fare.trip_length,
                "haul": r["haul"],
                "stops": r["stops"],
                "airline": r["airline"],
                "price": fmt_price(fare.price, cur),
                "price_num": float(fare.price),
                "cap": cap,
                "vs_median": None if s.history_pct is None else round(s.history_pct, 1),
                "per_day_num": round(float(s.price_per_day), 2),
                "is_deal": is_deal,
                "deal_by": deal_by,
                **_movement(cfg, hist, cents, cur),
                "trend": [[ts[:10], c / 100] for ts, c in trend],
                "link": r["deep_link"]
                or flights_link(fare.origin, fare.dest, fare.depart_date, fare.return_date, cur, cfg.general.country),
            }
        )

    today = now.date()
    windows = _build_windows(cfg, store, rows, today)
    other = [r for r in rows if r["window"] is None][:OTHER_MAX]
    health = _health(cfg, latest_scan, good[0] if good else None, now)
    levels = [w["level"] for w in windows]
    meta = {
        "schema": SCHEMA,
        "today": today.isoformat(),
        "scanned_at": _iso(scan["started_at"]),
        "latest_at": _iso(latest_scan["started_at"]),
        "mode": scan["mode"],
        "queries": scan["queries_planned"],
        "health": health,
        "status": "bad" if any(h["level"] == "bad" for h in health) else ("warn" if health else "ok"),
        "origins": sorted({r["origin"] for r in rows}) or cfg.general.origins,
        "currency": cur,
        "priced_until": (today + timedelta(days=cfg.general.horizon_days)).isoformat(),
        "counts": {
            "trips": len(windows),
            **{lvl: levels.count(lvl) for lvl in ("book", "watch", "soon", "closed", "none")},
            "other": len(other),
            "other_deals": sum(1 for r in other if r["is_deal"]),
        },
    }
    d = cfg.dashboard
    settings = {
        "stale_after_hours": d.stale_after_hours,
        "below_median_pct": pct,
        "max_price": caps,
        "sweet_spot": {h: [r.min, r.max] for h, r in d.sweet_spot.items()},
        "horizon_days": cfg.general.horizon_days,
    }
    return {"meta": meta, "settings": settings, "windows": windows, "other": other}


def _sweet(cfg: Config, haul: str) -> tuple[int, int]:
    rng = cfg.dashboard.sweet_spot.get(haul)
    return (rng.min, rng.max) if rng else (0, 0)


def _build_windows(cfg: Config, store: Store, rows: list[dict], today: date) -> list[dict]:
    horizon = today + timedelta(days=cfg.general.horizon_days)
    names = {d.code: d.name for d in cfg.destinations.curated}
    out = []
    for w in sorted(cfg.travel_windows, key=lambda w: w.depart):
        if w.return_on < today:
            continue
        mine = [r for r in rows if r["window"] == w.name]
        by_route: dict[tuple[str, str], list[dict]] = {}
        for r in mine:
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
        best = fares[0] if fares else None
        days_away = (w.depart - today).days
        not_open = w.return_on > horizon
        haul = best["haul"] if best else max(
            (r["haul"] for r in fares), key=HAUL_CLASSES.index, default="long")
        lo, hi = _sweet(cfg, haul)
        phase = "early" if days_away > hi else ("sweet" if days_away >= lo else "late")

        if best is None:
            level = "closed" if not_open else "none"
        elif any(r["is_deal"] for r in fares):
            level = "book"
        else:
            level = "soon" if phase == "late" else "watch"

        cap = cfg.thresholds.max_price.get(haul)
        out.append(
            {
                "name": w.name,
                "id": "w-" + w.depart.isoformat(),
                "depart": w.depart.isoformat(),
                "return": w.return_on.isoformat(),
                "nights": (w.return_on - w.depart).days,
                "days_away": days_away,
                "pto": [d.isoformat() for d in w.pto],
                "wfh": [d.isoformat() for d in w.wfh],
                "flex_days": w.flex_days,
                "max_stops": w.max_stops,
                "haul": haul,
                "cap": cap,
                "level": level,
                "phase": phase,
                "booking": {
                    "sweet_from": (w.depart - timedelta(days=hi)).isoformat(),
                    "sweet_to": (w.depart - timedelta(days=lo)).isoformat(),
                    "opens": (w.return_on - timedelta(days=cfg.general.horizon_days)).isoformat(),
                },
                "best": best,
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
    nights = max((w.return_on - w.depart).days, 1)
    out = []
    for code in w.destinations:
        for kind in ("hotel", "rental"):
            found = store.latest_stays(code, kind, w.depart.isoformat(), w.return_on.isoformat(), cfg.stays.guests)
            if found is None:
                continue
            at, stays = found
            items = []
            for x in stays:
                night = Decimal(x["night_cents"]) / 100
                total = Decimal(x["total_cents"]) / 100 if x.get("total_cents") else night * nights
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


def write_dashboard(cfg: Config, store: Store, out_path: Path) -> Path | None:
    built = build_rows(cfg, store)
    if built is None:
        return None
    _write_atomic(out_path, json.dumps(built, default=_json_default, ensure_ascii=False))
    return out_path


def _json_default(o: object) -> object:
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    if isinstance(o, Decimal):
        return float(o)
    raise TypeError(type(o).__name__)


def _write_atomic(path: Path, text: str) -> None:
    """Write-then-rename so the serve thread never reads a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
