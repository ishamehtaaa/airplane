"""Static HTML dashboard generated from the latest stored scan."""

from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from jinja2 import Environment, FileSystemLoader
from markupsafe import Markup

from ..config import Config
from ..links import COSTCO_MARKETS, costco_link, google_flights_link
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


def build_rows(cfg: Config, store: Store) -> tuple[list[dict], dict] | None:
    latest = store.latest_scan()
    if latest is None:
        return None
    scan, results = latest
    windows = (
        {(w.depart, w.return_on): w.name for w in cfg.travel_windows}
        if scan["mode"] == "travel windows"
        else {}
    )
    baselines = store.baselines(currency=cfg.general.currency)
    histories = store.all_route_histories()
    pct = cfg.thresholds.below_median_pct

    scored = []
    for r in results:
        fare = _fare_from_row(r)
        s = score(fare, r["haul"], cfg.thresholds, baselines.get((fare.origin, fare.dest, r["trip_length"])))
        scored.append((r, fare, s))
    scored.sort(key=lambda t: rank_key(t[1], t[2], pct))

    rows = []
    for r, fare, s in scored:
        spark = sparkline_svg(histories.get((fare.origin, fare.dest), []), fare.currency)
        rows.append(
            {
                "dest_name": r["dest_name"],
                "route": f"{fare.origin} → {fare.dest}",
                "dates": f"{fare.depart_date:%a %b %d} → {fare.return_date:%a %b %d}",
                "depart_iso": fare.depart_date.isoformat(),
                "window": windows.get((fare.depart_date, fare.return_date)),
                "length": fare.trip_length + bool(windows),
                "price": fmt_price(fare.price, fare.currency),
                "price_num": float(fare.price),
                "non_home_currency": fare.currency != cfg.general.currency,
                "vs_median": s.history_pct,
                "per_day": fmt_price(s.price_per_day, fare.currency),
                "per_day_num": float(s.price_per_day),
                "is_deal": s.is_deal(pct),
                "spark": Markup(spark) if spark else None,
                "google_link": r["deep_link"]
                or google_flights_link(
                    fare.origin, fare.dest, fare.depart_date, fare.return_date,
                    fare.currency, cfg.general.country,
                ),
                "costco_link": costco_link(fare.dest),
                "costco_market": COSTCO_MARKETS.get(fare.dest),
            }
        )

    deals = [r for r in rows if r["is_deal"]]
    meta = {
        "scanned_at": datetime.fromisoformat(scan["started_at"]).strftime("%a %b %d, %H:%M"),
        "mode": scan["mode"],
        "travel_windows": sorted(windows.items()),
        "queries": scan["queries_planned"],
        "failures": scan["queries_failed"],
        "n_fares": len(rows),
        "n_deals": len(deals),
        "cheapest": min(rows, key=lambda r: r["price_num"]) if rows else None,
        "best_deal": deals[0] if deals else None,
        "currency": cfg.general.currency,
    }
    return rows, meta


def render_dashboard(cfg: Config, store: Store, out_path: Path) -> Path | None:
    built = build_rows(cfg, store)
    if built is None:
        return None
    rows, meta = built
    env = Environment(
        loader=FileSystemLoader(Path(__file__).parent / "templates"),
        autoescape=True,
    )
    html = env.get_template("dashboard.html.j2").render(rows=rows, meta=meta)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # write-then-rename so the serve thread never reads a half-written page
    tmp = out_path.with_name(out_path.name + ".tmp")
    tmp.write_text(html, encoding="utf-8")
    os.replace(tmp, out_path)
    return out_path
