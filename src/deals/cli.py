"""deals scan / watch / dashboard."""

from __future__ import annotations

import os
import random
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

import typer
from rich.console import Console
from rich.table import Table

from . import prices, stays
from .config import DEFAULT_CONFIG_PATH, Config, load_config, load_env_file
from .dashboard import fmt_price, write_dashboard
from .google import Google, flights_link
from .scan import ScanFare, ScanOutcome, run_scan, trip_queries
from .store import Store

app = typer.Typer(help="Personal flight-deals scanner tuned to your schedule.", no_args_is_help=True)
console = Console()
CONFIG_OPT = typer.Option(None, "--config", "-c", help="Path to config.toml")
Log = Callable[[str], None]


def _load(config_path: Optional[Path]) -> tuple[Config, Path]:
    load_env_file((config_path or DEFAULT_CONFIG_PATH).parent / ".env")
    try:
        return load_config(config_path)
    except Exception as e:
        console.print(f"[red]config error:[/] {e}")
        raise typer.Exit(1)


def scan_once(
    cfg: Config, cfg_path: Path, origins: list[str], log: Log, *,
    dry_run: bool = False, verbose: bool = False,
) -> ScanOutcome | None:
    """Price your trips, record it, look up what's due on SerpApi (usual prices,
    deals elsewhere, stays) and rebuild the dashboard data."""
    today = date.today()
    with Store.open(cfg, cfg_path) as store:
        plan = trip_queries(cfg, store, origins, today)
        log(f"trips: {len(plan)} queries from {'/'.join(origins)}")
        if dry_run or verbose:
            for q in plan:
                log(f"  {q.label} · departing {q.start:%b %d}–{q.end:%b %d}")
        if dry_run:
            return None
        outcome = None
        if plan:  # with no flights to price, stays may still be due
            progress = None
            if verbose:
                def progress(q, kept, err):
                    log(f"  {q.label}: {err or f'{kept} kept'}")

            via = " via FLIGHTS_PROXY" if os.environ.get("FLIGHTS_PROXY", "").strip() else ""
            log(f"scanning {len(plan)} queries on Google Flights{via}…")
            started = datetime.now()
            outcome = run_scan(cfg, plan, Google(cfg.general.currency, cfg.general.country), progress)
            finished = datetime.now()
            store.record_scan(outcome, started, finished,
                              lambda f: flights_link(f.origin, f.dest, f.depart_date, f.return_date,
                                                     f.currency, cfg.general.country))
        _refresh_serpapi(cfg, store, log)
        write_dashboard(cfg, store, cfg.data_dir(cfg_path))

    if outcome is not None:
        log(f"done in {(finished - started).total_seconds() / 60:.1f}m: {len(outcome.fares)} fares, "
            f"{len(outcome.failures)} failed, {outcome.queries_empty} empty")
        for q, err in outcome.failures[:10]:
            log(f"  failed {q.label}: {err}")
        if outcome.queries_run and outcome.queries_empty == outcome.queries_run:
            log("WARNING: every query came back empty. Google is probably blocking this machine; "
                "the dashboard keeps the last good scan.")
    return outcome


def _refresh_serpapi(cfg: Config, store: Store, log: Log) -> None:
    """Usual prices, then hotels and rentals, within the monthly SerpApi budget.
    Never lets a problem here cost the flight scan its dashboard."""
    key = os.environ.get("SERPAPI_KEY", "").strip()
    if not key:
        log("usual prices, deals and stays: skipped, SERPAPI_KEY is not set")
        return
    try:
        prices.refresh(cfg, store, key, log)
    except Exception as e:
        log(f"prices: crashed: {type(e).__name__}")
    if not cfg.stays.enabled:
        return
    try:
        stays.refresh(cfg, store, key, log)
    except Exception as e:
        log(f"stays: crashed: {e!r}")


def _print_fares(cfg: Config, cfg_path: Path, outcome: ScanOutcome, show_all: bool) -> None:
    """Deals (or with --all, every fare): for trips, the exact dates plus the
    cheapest neighbouring departure when it beats them."""
    shown: list[ScanFare] = []
    by_query: dict[int, list[ScanFare]] = {}
    for sf in outcome.fares:
        by_query.setdefault(id(sf.query), []).append(sf)
    for group in by_query.values():
        exact = next((sf for sf in group if not sf.is_flex), None)
        best = min(group, key=lambda sf: sf.fare.price)
        shown += [exact] if exact else []
        if best is not exact and (exact is None or best.fare.price < exact.fare.price):
            shown.append(best)

    windows = {w.name: w for w in cfg.travel_windows}
    rows = []
    with Store.open(cfg, cfg_path) as store:
        for sf in shown:
            w = windows[sf.query.window]
            usual = prices.middle(prices.usual_range(cfg, store, sf.fare.dest, w.depart, w.return_on))
            under, deal = prices.pct_under(sf.fare.price, usual), prices.is_deal(sf.fare.price, usual)
            if deal or show_all:
                rows.append((-(under if under is not None else -999), sf, under, deal))
    rows.sort(key=lambda r: r[0])

    table = Table(title=f"{sum(r[3] for r in rows)} deals" + (" (all fares)" if show_all else ""))
    for col in ("Place", "Route", "Dates", "Price", "vs usual", ""):
        table.add_column(col, justify="right" if col in ("Price", "vs usual") else "left")
    for _, sf, under, deal in rows:
        f, q = sf.fare, sf.query
        vs = "–" if under is None else f"{abs(under):.0f}% {'below' if under >= 0 else 'above'}"
        what = f"{(f.depart_date - q.target).days:+d}d vs {q.window}" if sf.is_flex else q.window
        table.add_row(q.dest_name, f"{f.origin}→{f.dest}",
                      f"{f.depart_date:%a %b %d} → {f.return_date:%a %b %d} ({f.trip_length}d)\n[dim]{what}[/]",
                      fmt_price(f.price, f.currency), vs, "[bold green]DEAL[/]" if deal else "")
    console.print(table)


@app.command()
def scan(
    config_path: Optional[Path] = CONFIG_OPT,
    origin: Optional[list[str]] = typer.Option(None, "--origin", help="Fly from these instead (e.g. --origin YVR --origin YXX)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be priced; no Google queries"),
    show_all: bool = typer.Option(False, "--all", help="Show every fare, not just deals"),
) -> None:
    """Price your trips and look up deals elsewhere."""
    cfg, cfg_path = _load(config_path)
    origins = [o.upper() for o in origin] if origin else cfg.general.origins
    log = lambda m: console.print(m, markup=False, highlight=False)  # noqa: E731
    outcome = scan_once(cfg, cfg_path, origins, log, dry_run=dry_run, verbose=True)
    if outcome is not None:
        _print_fares(cfg, cfg_path, outcome, show_all)


@app.command()
def watch(
    config_path: Optional[Path] = CONFIG_OPT,
    every_hours: float = typer.Option(3, help="Hours between scans"),
    from_hour: int = typer.Option(6, min=0, max=23, help="No scans before this local hour"),
    to_hour: int = typer.Option(23, min=0, max=23, help="No scans at/after this local hour"),
    serve: int = typer.Option(0, "--serve", help="Serve /data.json and the settings API on this port (0 = off)"),
) -> None:
    """Run forever: scan on a schedule. Made for a container."""
    from .server import serve as start_server
    from .server import settings_saved

    if from_hour >= to_hour:
        console.print(f"[red]--from-hour {from_hour} must be earlier than --to-hour {to_hour}[/]")
        raise typer.Exit(1)
    cfg, cfg_path = _load(config_path)
    log = lambda m: print(f"[watch] {m}", flush=True)  # noqa: E731
    if serve:
        with Store.open(cfg, cfg_path) as store:  # fresh data before the first scan finishes (e.g. after a deploy)
            write_dashboard(cfg, store, cfg.data_dir(cfg_path))
        start_server(config_path, serve)

    last_start: datetime | None = None
    while True:
        try:  # settings edits apply live; a broken edit keeps the last good config
            cfg, cfg_path = load_config(config_path)
        except Exception as e:
            log(f"config reload failed ({e}); keeping the last good one")
        now = datetime.now()
        if from_hour <= now.hour < to_hour:
            last_start = now
            try:
                scan_once(cfg, cfg_path, cfg.general.origins, log)
            except Exception as e:  # a bad scan must not kill the watcher
                log(f"scan crashed: {e!r}")
        wake = now + timedelta(hours=every_hours)
        if wake.hour >= to_hour:
            wake = (wake + timedelta(days=1)).replace(hour=from_hour, minute=0, second=0)
        elif wake.hour < from_hour:
            wake = wake.replace(hour=from_hour, minute=0, second=0)
        log(f"next scan ~{wake:%a %H:%M} +jitter")
        wait = max((wake - datetime.now()).total_seconds(), 60) + random.uniform(0, 600)
        # a settings save on the website wakes us early, but never sooner than
        # scan.min_gap_minutes after the last scan started
        if settings_saved.wait(wait):
            settings_saved.clear()
            if last_start:
                gap = (last_start + timedelta(minutes=cfg.scan.min_gap_minutes) - datetime.now()).total_seconds()
                if gap > 0:
                    log(f"settings changed; scanning in {gap / 60:.0f}m")
                    time.sleep(gap)


@app.command()
def dashboard(config_path: Optional[Path] = CONFIG_OPT) -> None:
    """Rebuild var/dashboard.json (what the website shows) from the stored scans."""
    cfg, cfg_path = _load(config_path)
    with Store.open(cfg, cfg_path) as store:
        out = write_dashboard(cfg, store, cfg.data_dir(cfg_path))
    if out is None:
        console.print("[yellow]no scans recorded yet; run `deals scan` first[/]")
        raise typer.Exit(1)
    console.print(f"wrote {out}")
