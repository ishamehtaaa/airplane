"""Dashboard data (var/dashboard.json) built from the latest stored scan.

All the judgement lives here: verdicts, headline, flex tips, price movement.
The website's flights page only displays it."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from ..config import Config, TravelWindow
from ..links import google_flights_link
from ..providers.base import FareResult
from ..scoring import rank_key, score
from ..store import Store
from .table import CURRENCY_PREFIX, fmt_price

def _fare_from_row(r: sqlite3.Row) -> FareResult:
    return FareResult(
        origin=r["origin"],
        dest=r["dest"],
        depart_date=date.fromisoformat(r["depart_date"]),
        return_date=date.fromisoformat(r["return_date"]),
        price=Decimal(r["price_cents"]) / 100,
        currency=r["currency"],
        stops=r["stops"],
        airline=r["airline"],
    )


def _fmt_ts(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%a %b %d, %H:%M")


def _match_window(cfg: Config, fare: FareResult) -> tuple[TravelWindow, bool] | None:
    """The travel window a stored fare belongs to, and whether it is on the
    window's exact dates (False = a flex alternative a few days off)."""
    for w in cfg.travel_windows:
        nights = (w.return_on - w.depart).days
        if fare.dest not in w.destinations or fare.trip_length != nights:
            continue
        shift = abs((fare.depart_date - w.depart).days)
        if shift <= w.flex_days:
            return w, shift == 0
    return None


def _health(latest: sqlite3.Row, shown: sqlite3.Row | None, now: datetime) -> list[dict]:
    """Problems worth putting at the top of the page, most serious first."""
    issues = []
    planned = latest["queries_planned"] or 0
    failed = latest["queries_failed"] or 0
    empty = latest["queries_empty"] or 0
    when = _fmt_ts(latest["started_at"])
    if shown is None or shown["id"] != latest["id"]:
        detail = (
            f"{failed} failed, {empty} returned nothing"
            if latest["queries_empty"] is not None
            else f"{failed} failed"
        )
        msg = f"The last scan ({when}, {planned} queries: {detail}) got no prices back."
        if failed < planned:
            msg += " Google is probably blocking or rate-limiting the server."
        if shown is not None:
            msg += f" Showing the last good scan from {_fmt_ts(shown['started_at'])}."
        issues.append({"level": "bad", "text": msg})
    elif failed or empty:
        bits = []
        if failed:
            bits.append(f"{failed} of {planned} queries failed")
        if empty:
            bits.append(f"{empty} returned no prices")
        issues.append({"level": "warn", "text": f"Last scan: {' and '.join(bits)}."})
    age_h = (now - datetime.fromisoformat(latest["started_at"])).total_seconds() / 3600
    if age_h > 12:
        issues.append(
            {"level": "warn", "text": f"No scan for {age_h / 24:.1f} days. Is the watcher running?"}
            if age_h >= 48
            else {"level": "warn", "text": f"No scan for {age_h:.0f} hours. Is the watcher running?"}
        )
    return issues


# Rule of thumb for when round-trip economy fares from Canada tend to be at
# their lowest, in days before departure, by haul class.
SWEET_SPOT = {"short": (21, 75), "medium": (45, 120), "long": (60, 210)}
HAUL_WORD = {"short": "short-haul", "medium": "mid-haul", "long": "long-haul"}


def _span(a: date, b: date) -> str:
    """'Feb 10 – 15, 2027' / 'Jun 30 – Jul 5, 2027'."""
    if a.year != b.year:
        return f"{a:%b} {a.day}, {a.year} – {b:%b} {b.day}, {b.year}"
    if a.month == b.month:
        return f"{a:%b} {a.day} – {b.day}, {b.year}"
    return f"{a:%b} {a.day} – {b:%b} {b.day}, {b.year}"


def _trip_dates(a: date, b: date) -> str:
    return f"{a:%a} {a:%b} {a.day} → {b:%a} {b:%b} {b.day}"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _movement(hist: list[tuple[str, int]], cents: int, currency: str) -> dict:
    """How this exact trip's price has moved: change since the previous scan
    that priced it, and whether it is the lowest seen."""
    out: dict = {"tracked": len(hist), "change": None, "lowest": False}
    if len(hist) < 2:
        return out
    prev_ts, prev = hist[-2]
    diff = cents - prev
    if abs(diff) >= 100:  # ignore sub-dollar noise
        out["change"] = {
            "dir": "down" if diff < 0 else "up",
            "amount": fmt_price(Decimal(abs(diff)) / 100, currency),
            "since": f"{datetime.fromisoformat(prev_ts):%b} {datetime.fromisoformat(prev_ts).day}",
        }
    out["lowest"] = len(hist) >= 3 and cents <= min(c for _, c in hist)
    return out


def build_rows(cfg: Config, store: Store, now: datetime | None = None) -> tuple[dict, dict] | None:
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
    country = cfg.general.country

    scored = []
    for r in results:
        fare = _fare_from_row(r)
        s = score(fare, r["haul"], cfg.thresholds, baselines.get((fare.origin, fare.dest, r["trip_length"])))
        scored.append((r, fare, s))
    scored.sort(key=lambda t: rank_key(t[1], t[2], pct))

    rows = []
    for r, fare, s in scored:
        cents = r["price_cents"]
        hist = itins.get((fare.origin, fare.dest, r["depart_date"], r["return_date"]), [])
        trend = hist if len(hist) >= 2 else routes.get((fare.origin, fare.dest), [])
        matched = _match_window(cfg, fare)
        is_deal = s.is_deal(pct)
        reason = None
        if is_deal:
            if s.history_pct is not None and s.history_pct >= pct:
                reason = f"{s.history_pct:.0f}% below what this route usually costs"
            elif r["haul"] in caps:
                reason = f"under your {fmt_price(Decimal(str(caps[r['haul']])), cfg.general.currency)} {HAUL_WORD.get(r['haul'], r['haul'])} limit"
        rows.append(
            {
                "dest_name": r["dest_name"],
                "dest": fare.dest,
                "origin": fare.origin,
                "route": f"{fare.origin} – {fare.dest}",
                "dates": _trip_dates(fare.depart_date, fare.return_date),
                "depart": fare.depart_date,
                "depart_iso": fare.depart_date.isoformat(),
                "window": matched[0].name if matched else None,
                "window_exact": bool(matched and matched[1]),
                "nights": fare.trip_length,
                "haul": r["haul"],
                "price": fmt_price(fare.price, fare.currency),
                "price_num": float(fare.price),
                "currency": fare.currency,
                "vs_median": s.history_pct,
                "per_day": fmt_price(s.price_per_day, fare.currency),
                "per_day_num": float(s.price_per_day),
                "is_deal": is_deal,
                "reason": reason,
                **_movement(hist, cents, fare.currency),
                "trend": [[ts[:10], c / 100] for ts, c in trend],
                "google_link": r["deep_link"]
                or google_flights_link(
                    fare.origin, fare.dest, fare.depart_date, fare.return_date,
                    fare.currency, country,
                ),
            }
        )

    windows = _build_windows(cfg, rows, now.date())
    other = [r for r in rows if r["window"] is None]
    booked = [w for w in windows if w["verdict"]["level"] == "book"]
    priced = [w for w in windows if w["best"]]
    closed = [w for w in windows if w["verdict"]["level"] == "closed"]
    other_deals = [r for r in other if r["is_deal"]]

    if booked:
        headline = f"{_plural(len(booked), 'trip').capitalize()} worth booking now." if len(booked) > 1 \
            else f"{booked[0]['name']} is worth booking now."
    elif priced:
        headline = "Nothing is a deal yet. Keep watching."
    elif windows and closed and len(closed) == len(windows):
        headline = "Your trips aren't on sale yet."
    else:
        headline = "No prices yet."
    bits = []
    if windows:
        bits.append(f"Tracking {_plural(len(windows), 'trip')}")
    if closed and len(closed) < len(windows):
        bits.append(f"{len(closed)} not on sale yet")
    if other:
        bits.append(
            f"{_plural(len(other), 'other fare')}"
            + (f", {_plural(len(other_deals), 'deal')} among them" if other_deals else "")
        )
    lede = ", ".join(bits) + "." if bits else ""

    health = _health(latest_scan, good[0] if good else None, now)
    meta = {
        "scanned_at": _fmt_ts(scan["started_at"]),
        # stored times are the scanner's local time; give the browser the zone
        "scanned_iso": datetime.fromisoformat(scan["started_at"]).astimezone().isoformat(),
        "latest_at": _fmt_ts(latest_scan["started_at"]),
        "mode": scan["mode"],
        "queries": scan["queries_planned"],
        "health": health,
        "status": "bad" if any(h["level"] == "bad" for h in health) else ("warn" if health else "ok"),
        "headline": headline,
        "lede": lede,
        "origins": sorted({r["origin"] for r in rows}) or cfg.origins.default,
        "currency": cfg.general.currency,
        "pct": pct,
    }
    return {"windows": windows, "other": other, "all": rows}, meta


def _timing(haul: str, days_away: int, depart: date) -> dict:
    lo, hi = SWEET_SPOT.get(haul, SWEET_SPOT["long"])
    word = HAUL_WORD.get(haul, haul)
    if days_away > hi:
        starts = depart - timedelta(days=hi)
        return {"phase": "early", "text": f"Early. {word.capitalize()} fares are usually lowest "
                f"{lo // 30 if lo >= 60 else lo // 7}{'' if lo >= 60 else ' weeks'}–{hi // 30} months out, "
                f"from about {starts:%b} {starts.day}. No rush unless it's a deal."}
    if days_away >= lo:
        return {"phase": "sweet", "text": f"In the usual sweet spot for booking {word} trips."}
    return {"phase": "late", "text": f"Under {lo} days out: {word} fares tend to climb from here."}


def _build_windows(cfg: Config, rows: list[dict], today: date) -> list[dict]:
    horizon = today + timedelta(days=cfg.general.horizon_days)
    names = {d.code: d.name for d in cfg.destinations.curated}
    out = []
    for w in sorted(cfg.travel_windows, key=lambda w: w.depart):
        if w.return_on < today:
            continue
        mine = [r for r in rows if r["window"] == w.name]
        exact = sorted((r for r in mine if r["window_exact"]), key=lambda r: r["price_num"])
        by_route = {(r["origin"], r["dest"]): r for r in exact}
        flex_best: dict[tuple[str, str], dict] = {}
        for r in mine:
            if r["window_exact"]:
                continue
            key = (r["origin"], r["dest"])
            if key not in flex_best or r["price_num"] < flex_best[key]["price_num"]:
                flex_best[key] = r
        fares = list(exact)
        for key, alt in flex_best.items():
            shift = (alt["depart"] - w.depart).days
            shift_txt = f"{_plural(abs(shift), 'day')} {'earlier' if shift < 0 else 'later'}"
            base = by_route.get(key)
            if base is None:
                # exact dates not priced (e.g. not on sale yet): show the alternative
                fares.append({**alt, "alt": shift_txt})
            elif alt["price_num"] < base["price_num"]:
                base["flex"] = {
                    "dates": alt["dates"],
                    "shift": shift_txt,
                    "save": fmt_price(Decimal(str(base["price_num"] - alt["price_num"])), alt["currency"]),
                    "price": alt["price"],
                    "price_num": alt["price_num"],
                    "link": alt["google_link"],
                }
        fares.sort(key=lambda r: r["price_num"])
        top = max((r["price_num"] for r in fares), default=0) or 1
        for r in fares:
            r["bar_pct"] = round(max(r["price_num"] / top * 100, 3), 1)
        priced = {r["dest"] for r in fares}
        best = fares[0] if fares else None
        days_away = (w.depart - today).days
        not_open = w.return_on > horizon
        opens = w.return_on - timedelta(days=cfg.general.horizon_days)
        hauls = [r["haul"] for r in fares] or ["long"]
        timing = _timing(best["haul"] if best else max(hauls, key=["short", "medium", "long"].index),
                         days_away, w.depart)

        if best is None and not_open:
            verdict = {"level": "closed", "label": "Not on sale yet",
                       "text": f"Google starts pricing these dates on {opens:%b} {opens.day} "
                               f"(in {_plural((opens - today).days, 'day')})."}
        elif best is None:
            verdict = {"level": "none", "label": "No prices",
                       "text": "No prices came back for this trip in the last good scan."}
        elif deal := next((r for r in fares if r["is_deal"]), None):
            verdict = {"level": "book", "label": "Book it",
                       "text": f"{deal['dest_name']} at {deal['price']} is {deal['reason']}."}
        else:
            text = f"Cheapest is {best['dest_name']} at {best['price']}"
            if best["lowest"]:
                text += ", the lowest we've tracked for these dates"
            elif best["change"]:
                c = best["change"]
                text += f", {c['dir']} {c['amount']} since {c['since']}"
            text += "."
            level, label = "watch", "Watching"
            if timing["phase"] == "late":
                level, label = "soon", "Decide soon"
            verdict = {"level": level, "label": label, "text": text}

        # the cheapest fare of all may be a few days off the window's dates
        flex_rows = [r for r in fares if r.get("flex")]
        cheapest_flex = min(flex_rows, key=lambda r: r["flex"]["price_num"], default=None)
        if best is not None and cheapest_flex is not None:
            fx = cheapest_flex["flex"]
            if fx["price_num"] < best["price_num"]:
                verdict["text"] += (f" Flexible? Leaving {fx['shift']}, {cheapest_flex['dest_name']}"
                                    f" is {fx['price']}.")

        out.append(
            {
                "name": w.name,
                "id": "w-" + w.depart.isoformat(),
                "span": _span(w.depart, w.return_on),
                "mon": f"{w.depart:%b}",
                "day": w.depart.day,
                "dow": f"{w.depart:%a} – {w.return_on:%a}",
                "nights": (w.return_on - w.depart).days,
                "days_away": days_away,
                "fares": fares,
                "best": best,
                "verdict": verdict,
                "timing": timing,
                "missing": [names.get(c, c) for c in w.destinations if c not in priced],
                "not_open": not_open,
                "max_stops": w.max_stops,
                "n_dest": len(w.destinations),
            }
        )
    return out


def write_dashboard(cfg: Config, store: Store, out_path: Path) -> Path | None:
    built = build_rows(cfg, store)
    if built is None:
        return None
    rows, meta = built
    _write_atomic(out_path, json.dumps(
        {"meta": meta, "windows": rows["windows"], "other": rows["other"]},
        default=_json_default, ensure_ascii=False,
    ))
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
