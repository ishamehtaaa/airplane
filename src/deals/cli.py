"""deals scan / watch / dashboard / feeds / notify-test."""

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

from . import explore
from . import notify as tg
from .config import Config, load_config, load_env_file
from .dashboard import baseline_for, fmt_price, thresholds_for, write_dashboard
from .feeds import poll as poll_feeds
from .google import Google, flights_link
from .scan import ScanFare, ScanOutcome, explore_queries, run_scan, trip_queries
from .scoring import rank_key, score
from .store import Store, cents

app = typer.Typer(help="Personal flight-deals scanner tuned to your schedule.", no_args_is_help=True)
console = Console()
CONFIG_OPT = typer.Option(None, "--config", "-c", help="Path to config.toml")
Log = Callable[[str], None]


def _load(config_path: Optional[Path]) -> tuple[Config, Path]:
    load_env_file((config_path or Path(__file__).resolve().parents[2] / "config.toml").parent / ".env")
    try:
        return load_config(config_path)
    except Exception as e:
        console.print(f"[red]config error:[/] {e}")
        raise typer.Exit(1)


def _store(cfg: Config, cfg_path: Path) -> Store:
    return Store(cfg.data_dir(cfg_path) / "deals.db")


def scan_once(
    cfg: Config, cfg_path: Path, origins: list[str], log: Log, *,
    use_explore: bool = True, dry_run: bool = False, notify: bool = False, verbose: bool = False,
) -> ScanOutcome | None:
    """Price your trips, plus whatever explore finds; record it, rebuild the
    dashboard data, and (with notify) send new deals to Telegram."""
    today = date.today()
    store = _store(cfg, cfg_path)
    try:
        plan = trip_queries(cfg, store, origins, today)
        log(f"trips: {len(plan)} queries from {'/'.join(origins)}")
        if use_explore:
            token = os.environ.get("TRAVELPAYOUTS_TOKEN", "").strip()
            if not token:
                log("explore: skipped, TRAVELPAYOUTS_TOKEN is not set")
            else:
                try:
                    sw = explore.sweep(cfg, store, token, today)
                except explore.ExploreAuthError as e:
                    log(f"explore: {e}")
                else:
                    finds = sw.finds[: explore.CONFIRM]
                    log(f"explore: cached prices to {sw.routes} places ({sw.calls} calls, {sw.errors} failed); "
                        f"{len(sw.finds)} look cheap, confirming {len(finds)} on Google")
                    plan += explore_queries(cfg, store, finds, today)
        if dry_run or verbose:
            for q in plan:
                extra = f" · usual ~{q.typical:.0f}" if q.typical else ""
                log(f"  {q.label} · departing {q.start:%b %d}–{q.end:%b %d}{extra}")
        if dry_run or not plan:
            return None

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
        write_dashboard(cfg, store, cfg.data_dir(cfg_path) / "dashboard.json")

        log(f"done in {(finished - started).total_seconds() / 60:.1f}m: {len(outcome.fares)} fares, "
            f"{len(outcome.failures)} failed, {outcome.queries_empty} empty")
        for q, err in outcome.failures[:10]:
            log(f"  failed {q.label}: {err}")
        if outcome.queries_run and outcome.queries_empty == outcome.queries_run:
            log("WARNING: every query came back empty. Google is probably blocking this machine; "
                "the dashboard keeps the last good scan.")
        if notify:
            _notify(cfg, store, outcome, log)
        return outcome
    finally:
        store.close()


def _is_deal(cfg: Config, baselines: dict, sf: ScanFare):
    s = score(sf.fare, sf.query.haul, thresholds_for(cfg, sf.fare.dest), baseline_for(cfg, baselines, sf.fare, sf.query.typical))
    return s, s.is_deal(cfg.thresholds.below_median_pct)


def _notify(cfg: Config, store: Store, outcome: ScanOutcome, log: Log) -> None:
    if not tg.configured():
        log("telegram: not configured, no alerts sent")
        return
    store.prune_notified()
    baselines = store.baselines(currency=cfg.general.currency)
    pct = cfg.thresholds.below_median_pct
    alerts, keys = [], {}
    for sf in outcome.fares:
        if sf.is_flex:  # neighbouring trip dates are dashboard suggestions, not alerts
            continue
        s, deal = _is_deal(cfg, baselines, sf)
        f = sf.fare
        key = (f.origin, f.dest, f.depart_date.isoformat(), f.return_date.isoformat(), cents(f.price), f.currency)
        if not deal or not store.is_new_deal(*key[:5], cfg.notify.renotify_drop_pct, f.currency):
            continue
        a = tg.DealAlert(
            dest_name=sf.query.dest_name, route=f"{f.origin}→{f.dest}", depart=f.depart_date,
            ret=f.return_date, price=fmt_price(f.price, f.currency),
            pct_below=s.history_pct if s.history_pct is not None and s.history_pct >= pct else None,
            link=flights_link(f.origin, f.dest, f.depart_date, f.return_date, f.currency, cfg.general.country),
        )
        alerts.append(a)
        keys[id(a)] = key
    if not alerts:
        log("telegram: no new deals")
        return
    sent, errors = tg.send_all(tg.deal_messages(alerts))
    for a in sent:
        store.mark_notified(*keys[id(a)])
    for err in errors:
        log(f"telegram failed: {err}")
    log(f"telegram: {len(sent)}/{len(alerts)} new deals sent")


def _print_fares(cfg: Config, cfg_path: Path, outcome: ScanOutcome, show_all: bool) -> None:
    """Deals (or with --all, every fare): for trips, the exact dates plus the
    cheapest neighbouring departure when it beats them."""
    store = _store(cfg, cfg_path)
    try:
        baselines = store.baselines(currency=cfg.general.currency)
    finally:
        store.close()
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

    rows = []
    for sf in shown:
        s, deal = _is_deal(cfg, baselines, sf)
        if deal or show_all:
            rows.append((rank_key(sf.fare, s, cfg.thresholds.below_median_pct), sf, s, deal))
    rows.sort(key=lambda r: r[0])

    table = Table(title=f"{sum(r[3] for r in rows)} deals" + (" (all fares)" if show_all else ""))
    for col in ("Place", "Route", "Dates", "Price", "vs usual", ""):
        table.add_column(col, justify="right" if col in ("Price", "vs usual") else "left")
    for _, sf, s, deal in rows:
        f, q = sf.fare, sf.query
        vs = "–" if s.history_pct is None else f"{abs(s.history_pct):.0f}% {'below' if s.history_pct >= 0 else 'above'}"
        what = q.window or "explore"
        if sf.is_flex:
            what = f"{(f.depart_date - q.target).days:+d}d vs {q.window}"
        table.add_row(q.dest_name, f"{f.origin}→{f.dest}",
                      f"{f.depart_date:%a %b %d} → {f.return_date:%a %b %d} ({f.trip_length}d)\n[dim]{what}[/]",
                      fmt_price(f.price, f.currency), vs, "[bold green]DEAL[/]" if deal else "")
    console.print(table)


@app.command()
def scan(
    config_path: Optional[Path] = CONFIG_OPT,
    origin: Optional[list[str]] = typer.Option(None, "--origin", help="Fly from these instead (e.g. --origin YVR --origin YXX)"),
    no_explore: bool = typer.Option(False, "--no-explore", help="Only price your trips"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be priced; no Google queries"),
    show_all: bool = typer.Option(False, "--all", help="Show every fare, not just deals"),
    notify: bool = typer.Option(False, "--notify", help="Send new deals to Telegram"),
) -> None:
    """Price your trips and explore for cheap fares elsewhere."""
    cfg, cfg_path = _load(config_path)
    origins = [o.upper() for o in origin] if origin else cfg.general.origins
    log = lambda m: console.print(m, markup=False, highlight=False)  # noqa: E731
    outcome = scan_once(cfg, cfg_path, origins, log, use_explore=not no_explore,
                        dry_run=dry_run, notify=notify, verbose=True)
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
    """Run forever: scan, alert and poll feeds on a schedule. Made for a container."""
    from .server import serve as start_server
    from .server import settings_saved

    if from_hour >= to_hour:
        console.print(f"[red]--from-hour {from_hour} must be earlier than --to-hour {to_hour}[/]")
        raise typer.Exit(1)
    cfg, cfg_path = _load(config_path)
    log = lambda m: print(f"[watch] {m}", flush=True)  # noqa: E731
    if serve:
        store = _store(cfg, cfg_path)
        try:  # fresh data before the first scan finishes (e.g. after a deploy)
            write_dashboard(cfg, store, cfg.data_dir(cfg_path) / "dashboard.json")
        finally:
            store.close()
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
                scan_once(cfg, cfg_path, cfg.general.origins, log, notify=True)
            except Exception as e:  # a bad scan must not kill the watcher
                log(f"scan crashed: {e!r}")
        if cfg.feeds.sources:  # deal blogs are polled every loop, even at night
            store = _store(cfg, cfg_path)
            try:
                poll_feeds(cfg, store, notify=True, log=log)
            except Exception as e:
                log(f"feed poll crashed: {e!r}")
            finally:
                store.close()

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
    store = _store(cfg, cfg_path)
    try:
        out = write_dashboard(cfg, store, cfg.data_dir(cfg_path) / "dashboard.json")
    finally:
        store.close()
    if out is None:
        console.print("[yellow]no scans recorded yet; run `deals scan` first[/]")
        raise typer.Exit(1)
    console.print(f"wrote {out}")


@app.command()
def feeds(
    config_path: Optional[Path] = CONFIG_OPT,
    notify: bool = typer.Option(False, "--notify", help="Send new posts to Telegram"),
) -> None:
    """Check the deal-blog feeds in config.toml for new posts."""
    cfg, cfg_path = _load(config_path)
    store = _store(cfg, cfg_path)
    try:
        fresh = poll_feeds(cfg, store, notify=notify, log=lambda m: console.print(m, markup=False))
    finally:
        store.close()
    for it in fresh:
        console.print(f"{it.source} · {it.title}\n  [dim]{it.link}[/]")
    if not fresh:
        console.print("[dim]no new posts[/]")


@app.command("notify-test")
def notify_test(config_path: Optional[Path] = CONFIG_OPT) -> None:
    """Send a test message to Telegram."""
    _load(config_path)
    if not tg.configured():
        console.print("[red]set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (in .env)[/]")
        raise typer.Exit(1)
    err = tg.send("✈️ <b>Test</b>: flight-deal alerts work.")
    console.print("[green]sent[/]" if err is None else f"[red]failed:[/] {err}")
    if err:
        raise typer.Exit(1)
