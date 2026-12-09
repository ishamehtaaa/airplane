"""Static HTML dashboard generated from the latest stored scan."""

from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from jinja2 import Environment, FileSystemLoader
from markupsafe import Markup

from ..config import Config, TravelWindow
from ..links import google_flights_link
from ..providers.base import FareResult
from ..scoring import rank_key, score
from ..store import Store
from .table import CURRENCY_PREFIX, fmt_price

SPARK_W, SPARK_H, SPARK_PAD = 120, 32, 4


def sparkline_svg(points: list[tuple[str, int]], currency: str) -> str | None:
    """Inline SVG price trend: one line series, dot on the latest point,
    native tooltips per observation. Returns None with <2 points."""
    if len(points) < 2:
        return None
    prices = [cents for _, cents in points]
    lo, hi = min(prices), max(prices)
    span = (hi - lo) or 1
    n = len(points)

    def xy(i: int, cents: int) -> tuple[float, float]:
        x = SPARK_PAD + i * (SPARK_W - 2 * SPARK_PAD) / (n - 1)
        y = SPARK_PAD + (hi - cents) * (SPARK_H - 2 * SPARK_PAD) / span
        return round(x, 1), round(y, 1)

    coords = [xy(i, c) for i, (_, c) in enumerate(points)]
    polyline = " ".join(f"{x},{y}" for x, y in coords)
    last_x, last_y = coords[-1]

    hovers = []
    for (ts, cents), (x, y) in zip(points, coords):
        day = ts[:10]
        price = fmt_price(Decimal(cents) / 100, currency)
        hovers.append(
            f'<circle cx="{x}" cy="{y}" r="6" fill="transparent">'
            f"<title>{day}: {price}</title></circle>"
        )

    return (
        f'<svg width="{SPARK_W}" height="{SPARK_H}" viewBox="0 0 {SPARK_W} {SPARK_H}" '
        f'role="img" aria-label="price trend, {len(points)} scans">'
        f'<polyline points="{polyline}" fill="none" stroke="var(--series-1)" '
        f'stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>'
        f'<circle cx="{last_x}" cy="{last_y}" r="3" fill="var(--series-1)"/>'
        f"{''.join(hovers)}</svg>"
    )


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


def build_rows(cfg: Config, store: Store, now: datetime | None = None) -> tuple[list[dict], dict] | None:
    now = now or datetime.now()
    latest = store.latest_scan()
    if latest is None:
        return None
    latest_scan = latest[0]
    good = store.latest_good_scan()
    scan, results = good if good is not None else (latest_scan, [])
    baselines = store.baselines(currency=cfg.general.currency)
    histories = store.all_route_histories()
    pct = cfg.thresholds.below_median_pct
    country = cfg.general.country

    scored = []
    for r in results:
        fare = _fare_from_row(r)
        s = score(fare, r["haul"], cfg.thresholds, baselines.get((fare.origin, fare.dest, r["trip_length"])))
        scored.append((r, fare, s))
    scored.sort(key=lambda t: rank_key(t[1], t[2], pct))

    rows = []
    for r, fare, s in scored:
        spark = sparkline_svg(histories.get((fare.origin, fare.dest), []), fare.currency)
        matched = _match_window(cfg, fare)
        rows.append(
            {
                "dest_name": r["dest_name"],
                "dest": fare.dest,
                "origin": fare.origin,
                "route": f"{fare.origin} → {fare.dest}",
                "dates": f"{fare.depart_date:%a %b %d} → {fare.return_date:%a %b %d}",
                "depart": fare.depart_date,
                "depart_iso": fare.depart_date.isoformat(),
                "window": matched[0].name if matched else None,
                "window_exact": bool(matched and matched[1]),
                "nights": fare.trip_length,
                "price": fmt_price(fare.price, fare.currency),
                "price_num": float(fare.price),
                "currency": fare.currency,
                "non_home_currency": fare.currency != cfg.general.currency,
                "vs_median": s.history_pct,
                "per_day": fmt_price(s.price_per_day, fare.currency),
                "per_day_num": float(s.price_per_day),
                "is_deal": s.is_deal(pct),
                "spark": Markup(spark) if spark else None,
                "google_link": r["deep_link"]
                or google_flights_link(
                    fare.origin, fare.dest, fare.depart_date, fare.return_date,
                    fare.currency, country,
                ),
            }
        )

    windows = _build_windows(cfg, rows, now.date())
    other = [r for r in rows if r["window"] is None]
    deals = [r for r in rows if r["is_deal"] and (r["window"] is None or r["window_exact"])]
    priced = [r for r in rows if r["window"] is None or r["window_exact"]]
    meta = {
        "scanned_at": _fmt_ts(scan["started_at"]),
        "latest_at": _fmt_ts(latest_scan["started_at"]),
        "mode": scan["mode"],
        "queries": scan["queries_planned"],
        "health": _health(latest_scan, good[0] if good else None, now),
        "n_fares": len(priced),
        "n_deals": len(deals),
        "cheapest": min(priced, key=lambda r: r["price_num"]) if priced else None,
        "best_deal": deals[0] if deals else None,
        "currency": cfg.general.currency,
        "pct": pct,
    }
    return {"windows": windows, "other": other, "all": rows}, meta


def _build_windows(cfg: Config, rows: list[dict], today: date) -> list[dict]:
    horizon = today + timedelta(days=cfg.general.horizon_days)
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
        for key, alt in flex_best.items():
            base = by_route.get(key)
            if base is None or alt["price_num"] >= base["price_num"]:
                continue
            shift = (alt["depart"] - w.depart).days
            base["flex"] = {
                "dates": alt["dates"],
                "shift": f"{abs(shift)} day{'s' if abs(shift) != 1 else ''} "
                + ("earlier" if shift < 0 else "later"),
                "save": fmt_price(Decimal(str(base["price_num"] - alt["price_num"])), alt["currency"]),
                "price": alt["price"],
                "link": alt["google_link"],
            }
        top = max((r["price_num"] for r in exact), default=0) or 1
        for r in exact:
            r["bar_pct"] = round(max(r["price_num"] / top * 100, 4), 1)
        priced = {r["dest"] for r in exact}
        names = {d.code: d.name for d in cfg.destinations.curated}
        opens = w.return_on - timedelta(days=cfg.general.horizon_days)
        out.append(
            {
                "name": w.name,
                "id": "w-" + w.depart.isoformat(),
                "dates": f"{w.depart:%a %b %d} → {w.return_on:%a %b %d, %Y}",
                "nights": (w.return_on - w.depart).days,
                "days_away": (w.depart - today).days,
                "fares": exact,
                "cheapest": exact[0] if exact else None,
                "missing": [names.get(c, c) for c in w.destinations if c not in priced],
                "not_open": w.return_on > horizon,
                "opens": opens,
                "max_stops": w.max_stops,
            }
        )
    return out


def render_dashboard(cfg: Config, store: Store, out_path: Path) -> Path | None:
    built = build_rows(cfg, store)
    if built is None:
        return None
    rows, meta = built
    env = Environment(
        loader=FileSystemLoader(Path(__file__).parent / "templates"),
        autoescape=True,
    )
    html = env.get_template("dashboard.html.j2").render(data=rows, meta=meta)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # write-then-rename so the serve thread never reads a half-written page
    tmp = out_path.with_name(out_path.name + ".tmp")
    tmp.write_text(html, encoding="utf-8")
    os.replace(tmp, out_path)
    return out_path
