"""Terminal output: ranked deals table via rich."""

from __future__ import annotations

from decimal import Decimal

from rich.console import Console
from rich.table import Table

from ..config import Config
from ..scan import ScanOutcome
from ..scoring import DealScore, rank_key, score

CURRENCY_PREFIX = {"CAD": "C$", "USD": "US$", "EUR": "€", "GBP": "£"}


def fmt_price(amount: Decimal, currency: str) -> str:
    prefix = CURRENCY_PREFIX.get(currency, f"{currency} ")
    return f"{prefix}{amount:,.0f}"


def fmt_dates(depart, ret, length: int) -> str:
    return f"{depart:%a %b %d} → {ret:%a %b %d} ({length}d)"


def render_scan_table(
    console: Console,
    cfg: Config,
    outcome: ScanOutcome,
    baselines: dict[tuple[str, str, int], object] | None = None,
    show_all: bool = False,
) -> None:
    baselines = baselines or {}
    scored: list[tuple] = []
    for sf in outcome.fares:
        s = score(
            sf.fare,
            sf.query.dest.haul,
            cfg.thresholds,
            baselines.get((sf.fare.origin, sf.fare.dest, sf.fare.trip_length)),
        )
        scored.append((sf, s))
    scored.sort(key=lambda t: rank_key(t[0].fare, t[1], cfg.thresholds.below_median_pct))

    pct = cfg.thresholds.below_median_pct
    deals = [(sf, s) for sf, s in scored if s.is_deal(pct)]
    rows = scored if show_all else deals

    title = f"{len(deals)} deal{'s' if len(deals) != 1 else ''} found"
    if not show_all and len(scored) > len(deals):
        title += f" ({len(scored) - len(deals)} more fares hidden; use --all)"
    table = Table(title=title)
    table.add_column("Dest")
    table.add_column("Route")
    table.add_column("Dates")
    table.add_column("Price", justify="right")
    table.add_column("vs median", justify="right")
    table.add_column("$/day", justify="right")
    table.add_column("")

    for sf, s in rows:
        f = sf.fare
        if s.history_pct is None:
            vs_median = "–"
        elif s.history_pct >= 0:
            vs_median = f"[green]{s.history_pct:.0f}% below[/]"
        else:
            vs_median = f"[red]{-s.history_pct:.0f}% above[/]"
        badge = "[bold green]DEAL[/]" if s.is_deal(pct) else ""
        table.add_row(
            sf.query.dest.name,
            f"{f.origin}→{f.dest}",
            fmt_dates(f.depart_date, f.return_date, f.trip_length),
            fmt_price(f.price, f.currency),
            vs_median,
            fmt_price(s.price_per_day, f.currency),
            badge,
        )

    console.print(table)
    if outcome.failures:
        console.print(f"[yellow]{len(outcome.failures)} route quer{'ies' if len(outcome.failures) != 1 else 'y'} failed:[/]")
        for q, err in outcome.failures:
            console.print(f"  [dim]{q.label}: {err}[/]")
