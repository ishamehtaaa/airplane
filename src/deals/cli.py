"""CLI entry point: deals scan / history / dashboard / config check."""

from __future__ import annotations

import hashlib
import json
import os
import random
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn

from .config import HAUL_CLASSES, Config, load_config, load_env_file
from .destinations import curated_destinations, wide_destinations
from .scan import build_query_plan, build_travel_plan, run_scan
from .schedule import describe_weekdays
from .render.table import render_scan_table

app = typer.Typer(help="Personal flight-deals scanner tuned to your schedule.")
config_app = typer.Typer(help="Inspect and validate config.toml.")
app.add_typer(config_app, name="config")
console = Console()

CONFIG_OPT = typer.Option(None, "--config", "-c", help="Path to config.toml")


def _resolve_destinations(cfg: Config, store, wide: bool, only, haul: Optional[str], primary_origin: str):
    """Destination list with distance-derived hauls, plus the resolver for
    per-(origin, dest) haul lookups. Warns about codes the airports table
    doesn't know (their haul falls back to medium)."""
    from .geo import HaulResolver

    if haul is not None and haul not in HAUL_CLASSES:
        console.print(f"[red]--haul must be one of {'/'.join(HAUL_CLASSES)}[/]")
        raise typer.Exit(1)
    resolver = HaulResolver(store, cfg.hauls)
    try:
        dests = (
            wide_destinations(cfg, resolver, primary_origin)
            if wide
            else curated_destinations(cfg, resolver, primary_origin, only=only)
        )
    except ValueError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1)
    if resolver.missing:
        console.print(
            "[yellow]not in the airports table (haul falls back to medium): "
            f"{', '.join(sorted(resolver.missing))}[/]"
        )
    if haul:
        dests = [d for d in dests if d.haul == haul]
    return dests, resolver


def _pair_haul(resolver):
    """haul_for callback for build_query_plan/run_radar: per-(origin, dest)
    distance haul, with the destination's config override winning."""
    return lambda origin, dest: resolver.haul(origin, dest.code, dest.cfg.haul)


def _plan_scan(cfg, dests, origins, wide, resolver):
    haul_for = _pair_haul(resolver)
    if cfg.travel_windows and not wide:
        return "travel windows", build_travel_plan(cfg, dests, origins, haul_for=haul_for)
    lengths_limit = cfg.wide.trip_lengths_per_dest if wide else 3
    plan = build_query_plan(cfg, dests, origins, lengths_limit=lengths_limit, haul_for=haul_for)
    return ("wide" if wide else "curated"), plan


def _load(config_path: Optional[Path]) -> tuple[Config, Path]:
    # .env next to the config file actually in use (repo root for the default
    # config); real env vars take precedence over file values
    load_env_file(config_path.parent / ".env" if config_path else None)
    try:
        return load_config(config_path)
    except Exception as e:
        console.print(f"[red]config error:[/] {e}")
        raise typer.Exit(1)


@app.command()
def scan(
    config_path: Optional[Path] = CONFIG_OPT,
    wide: bool = typer.Option(False, "--wide", help="Sweep the built-in ~120-destination list instead of your curated one"),
    origin: Optional[list[str]] = typer.Option(None, "--origin", help="Override origin airports"),
    dest: Optional[list[str]] = typer.Option(None, "--dest", help="Scan only these curated destinations"),
    haul: Optional[str] = typer.Option(None, "--haul", help="Only destinations of this computed haul class (short/medium/long)"),
    max_queries: Optional[int] = typer.Option(None, help="Override scan.max_queries"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the query plan and exit (no Google calls)"),
    no_cache: bool = typer.Option(False, "--no-cache", help="Skip the response cache and query Google fresh"),
    show_all: bool = typer.Option(False, "--all", help="Show every fare found, not just deals"),
    notify: bool = typer.Option(False, "--notify", help="Push new deals to Telegram"),
) -> None:
    """Scan your travel windows or curated destinations (or use --wide)."""
    cfg, cfg_path = _load(config_path)

    if wide and dest:
        console.print("[red]--wide and --dest can't be combined[/]")
        raise typer.Exit(1)

    if origin:
        origins = [o.upper() for o in origin]
    elif wide and cfg.wide.origins:
        origins = cfg.wide.origins
    else:
        origins = cfg.origins.default
    unknown = set(origins) - set(cfg.origins.airports)
    if unknown:
        console.print(f"[red]unknown origins:[/] {sorted(unknown)} (add to [origins].airports first)")
        raise typer.Exit(1)

    store = _open_store(cfg, cfg_path)
    dests, resolver = _resolve_destinations(
        cfg, store, wide=wide, only=dest, haul=haul, primary_origin=origins[0]
    )
    if not dests:
        console.print(f"[yellow]no destinations to scan (haul filter: {haul})[/]")
        return

    mode, plan = _plan_scan(cfg, dests, origins, wide, resolver)
    if not plan and not dry_run:
        console.print("[yellow]No travel-window queries are in range for this scan.[/]")
        return
    cap = max_queries or cfg.scan.max_queries
    if len(plan) > cap:
        over_cap = (
            f"plan needs {len(plan)} queries > cap {cap}. "
            "Reduce origins/destinations/trip-length spans, or raise scan.max_queries."
        )
        if not dry_run:  # inspecting an over-cap plan is exactly what --dry-run is for
            console.print(f"[red]{over_cap}[/]")
            raise typer.Exit(1)
        console.print(f"[yellow]{over_cap}[/]")

    if dry_run:
        planned_destinations = len({q.dest.code for q in plan})
        planned_origins = len({q.origin for q in plan})
        console.print(
            f"[bold]{len(plan)} queries[/] across {planned_destinations} destinations "
            f"and {planned_origins} origins:"
        )
        for q in plan:
            if q.travel_window:
                depart = q.target_depart
                return_on = depart + timedelta(days=q.trip_length)
                console.print(
                    f"  {q.label} · {depart} to {return_on} · max stops {q.max_stops}"
                    f" · flex {q.rules.window_start:%b %d}–{q.rules.window_end:%b %d}"
                )
            else:
                console.print(
                    f"  {q.label:<18} window {q.rules.window_start} .. {q.rules.window_end}, "
                    f"dep {describe_weekdays(q.rules.departure_weekdays)}"
                )
        return

    provider_obj = _make_provider(cfg)
    if not no_cache and cfg.scan.cache_ttl_hours > 0:
        from .providers.cache import CachedProvider

        provider_obj = CachedProvider(
            provider_obj, cfg.data_dir(cfg_path) / "cache", cfg.scan.cache_ttl_hours
        )
    workers = min(cfg.scan.workers, len(plan)) or 1
    est_low = len(plan) * (2 + cfg.scan.delay_seconds.min) / workers
    est_high = len(plan) * (4 + cfg.scan.delay_seconds.max) / workers
    console.print(
        f"Scanning {len(dests)} destinations from {'/'.join(origins)} "
        f"({len(plan)} queries, {workers} workers, ~{max(est_low / 60, 1):.0f}-{max(est_high / 60, 1):.0f} min)…"
    )

    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total}"),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("scanning", total=len(plan))

        def on_progress(q, kept, status):
            marker = "[red]x[/]" if status == "failed" else f"{kept} kept"
            progress.update(task, advance=1, description=f"{q.label} ({marker})")

        started = datetime.now()
        outcome = run_scan(
            cfg, plan, provider_obj, mode=mode, on_progress=on_progress
        )
        finished = datetime.now()

    _record_and_refresh(cfg, cfg_path, store, outcome, provider_obj.name, started, finished)
    baselines = store.baselines(currency=cfg.general.currency)  # excludes the trailing 2 days
    render_scan_table(console, cfg, outcome, baselines=baselines, show_all=show_all)

    if notify:
        _notify_new_deals(cfg, store, outcome, baselines)



@config_app.command("check")
def config_check(config_path: Optional[Path] = CONFIG_OPT) -> None:
    """Validate config.toml and print the resolved scan plan."""
    from datetime import date

    from .schedule import pick_lengths, resolve_rules

    cfg, cfg_path = _load(config_path)
    console.print(f"[green]config OK:[/] {cfg_path}")
    console.print(
        f"origins: {', '.join(cfg.origins.airports)} (default scan: {', '.join(cfg.origins.default)})"
    )
    if cfg.schedule.blackout:
        for b in cfg.schedule.blackout:
            console.print(f"blackout: {b.start} .. {b.end}")

    today = date.today()
    store = _open_store(cfg, cfg_path)
    dests, resolver = _resolve_destinations(
        cfg, store, wide=False, only=None, haul=None, primary_origin=cfg.origins.default[0]
    )
    if cfg.travel_windows:
        _, plan = _plan_scan(cfg, dests, cfg.origins.default, False, resolver)
        windows = sorted(cfg.travel_windows, key=lambda window: window.depart)
        for window in windows:
            console.print(
                f"  {window.depart} to {window.return_on} · {window.name} · "
                f"{len(window.pto)} PTO / {len(window.wfh)} WFH · {', '.join(window.destinations)}"
            )
        trip_days = sum((w.return_on - w.depart).days + 1 for w in windows)
        pto_days = sum(len(w.pto) for w in windows)
        wfh_days = sum(len(w.wfh) for w in windows)
        console.print(f"{len(windows)} trips · {trip_days} calendar days · {pto_days} PTO · {wfh_days} WFH")
        console.print(f"[bold]default scan total: {len(plan)} queries[/] (cap {cfg.scan.max_queries})")
        store.close()
        return

    total = 0
    for d in dests:
        rules = resolve_rules(cfg, d.cfg, d.haul, today)
        lengths = pick_lengths(rules.length_min, rules.length_max, offset=today.toordinal())
        n = len(lengths) * len(cfg.origins.default)
        total += n
        km = f"{d.distance_km:,.0f} km" if d.distance_km is not None else "? km"
        haul_txt = f"{d.haul}*" if d.cfg.haul else d.haul
        console.print(
            f"  {d.code}  {d.name:<16} {km:>9}  {haul_txt:<7} lengths {lengths} "
            f"dep {describe_weekdays(rules.departure_weekdays):<12} → {n} queries"
        )
    if any(d.cfg.haul for d in dests):
        console.print("[dim]* haul overridden in config.toml (distance-derived otherwise)[/]")
    console.print(f"[bold]default scan total: {total} queries[/] (cap {cfg.scan.max_queries})")

    missing = {o for o in cfg.origins.airports if resolver.coords(o) is None} | resolver.missing
    if missing:
        console.print(
            f"[red]not in the airports table: {', '.join(sorted(missing))} — haul can't be "
            "derived (scans fall back to medium). Fix the code or set a per-destination haul override.[/]"
        )
        raise typer.Exit(1)


@app.command()
def destinations(
    config_path: Optional[Path] = CONFIG_OPT,
    wide: bool = typer.Option(False, "--wide", help="List the built-in wide sweep list instead of your curated one"),
    haul: Optional[str] = typer.Option(None, "--haul", help="Only this computed haul class (short/medium/long)"),
) -> None:
    """List destinations with computed distance and haul from the primary origin."""
    from rich.table import Table

    cfg, cfg_path = _load(config_path)
    store = _open_store(cfg, cfg_path)
    primary = cfg.origins.default[0]
    dests, _ = _resolve_destinations(
        cfg, store, wide=wide, only=None, haul=haul, primary_origin=primary
    )
    dests = sorted(dests, key=lambda d: (d.distance_km is None, d.distance_km or 0))

    label = "wide" if wide else "curated"
    table = Table(title=f"{len(dests)} {label} destination{'s' if len(dests) != 1 else ''} from {primary}")
    table.add_column("Code")
    table.add_column("Name")
    table.add_column("Region")
    table.add_column("Distance", justify="right")
    table.add_column("Haul")
    for d in dests:
        km = f"{d.distance_km:,.0f} km" if d.distance_km is not None else "?"
        haul_txt = f"{d.haul} (override)" if d.cfg.haul else d.haul
        table.add_row(d.code, d.name, d.region or "–", km, haul_txt)
    console.print(table)


@app.command()
def dashboard(config_path: Optional[Path] = CONFIG_OPT) -> None:
    """Rebuild var/dashboard.json (what the website's flights page shows)
    from the latest stored scan."""
    from .render.dashboard import write_dashboard

    cfg, cfg_path = _load(config_path)
    store = _open_store(cfg, cfg_path)
    result = write_dashboard(cfg, store, cfg.data_dir(cfg_path) / "dashboard.json")
    if result is None:
        console.print("[yellow]no scans recorded yet — run `deals scan` first[/]")
        raise typer.Exit(1)
    console.print(f"dashboard data written to {result}")


@app.command()
def history(
    route: Optional[str] = typer.Argument(None, help="Route like YVR-NRT (default: all routes)"),
    days: int = typer.Option(90, help="Trailing window in days"),
    config_path: Optional[Path] = CONFIG_OPT,
) -> None:
    """Cheapest observed price per scan, oldest first."""
    from rich.table import Table

    cfg, cfg_path = _load(config_path)
    store = _open_store(cfg, cfg_path)

    if route:
        try:
            origin, dest = route.upper().split("-")
        except ValueError:
            console.print("[red]route must look like YVR-NRT[/]")
            raise typer.Exit(1)
        routes = {(origin, dest): store.route_history(origin, dest, days)}
        routes = {k: [(r["started_at"], r["min_cents"]) for r in v] for k, v in routes.items()}
    else:
        routes = store.all_route_histories(days)

    if not any(routes.values()):
        console.print("[yellow]no history yet — run `deals scan` a few times[/]")
        return

    table = Table(title=f"cheapest price per scan (last {days} days)")
    table.add_column("Route")
    table.add_column("Scan")
    table.add_column("Min price", justify="right")
    for (origin, dest), points in sorted(routes.items()):
        for ts, cents in points:
            from decimal import Decimal

            from .render.table import fmt_price

            table.add_row(f"{origin}→{dest}", ts[:16], fmt_price(Decimal(cents) / 100, cfg.general.currency))
    console.print(table)


@app.command()
def feeds(
    config_path: Optional[Path] = CONFIG_OPT,
    notify: bool = typer.Option(False, "--notify", help="Push new posts to Telegram"),
) -> None:
    """Poll deal-blog RSS/Atom feeds (the \\[feeds] config section) for new posts."""
    cfg, cfg_path = _load(config_path)
    if not cfg.feeds.sources:
        console.print("[yellow]no feed sources configured — add \\[feeds] sources to config.toml[/]")
        raise typer.Exit(1)
    store = _open_store(cfg, cfg_path)
    try:
        _poll_feeds(cfg, store, notify=notify)
    finally:
        store.close()


def _poll_feeds(cfg: Config, store, notify: bool) -> None:
    """Fetch all configured feeds, print new posts, optionally push them to
    Telegram. First poll of a source seeds its backlog silently. Items are
    marked seen after printing, or (with notify) only after their message
    actually sent, so failed sends retry next poll."""
    import httpx
    from rich.table import Table

    from .feeds import build_feed_chunks, fetch_feed, filter_items, parse_feed, partition_new
    from .notify import make_notifiers

    store.prune_feed_seen()

    items = []
    with httpx.Client() as client:
        for src in cfg.feeds.sources:
            try:
                items.extend(parse_feed(fetch_feed(client, src.url), src.name))
            except Exception as e:  # one bad source never kills the poll
                console.print(f"[yellow]feed {src.name} failed: {e}[/]")
    items = filter_items(items, cfg.feeds.include, cfg.feeds.exclude)

    fresh, seed = partition_new(store, items)
    if seed:
        store.mark_feed_seen(seed)
        counts: dict[str, int] = {}
        for it in seed:
            counts[it.source] = counts.get(it.source, 0) + 1
        for source, n in sorted(counts.items()):
            console.print(f"[dim]seeded {n} items from {source}[/]")
    if not fresh:
        console.print("[dim]no new feed posts[/]")
        return

    table = Table(title=f"{len(fresh)} new feed post{'s' if len(fresh) != 1 else ''}")
    table.add_column("Source")
    table.add_column("Date")
    table.add_column("Title")
    from rich.text import Text

    for it in fresh:
        when = f"{it.published:%b} {it.published.day}" if it.published else "-"
        if console.is_terminal:
            title = Text(it.title, style=f"link {it.link}")
        else:
            title = Text.assemble(it.title, "\n", (it.link, "dim"))
        table.add_row(it.source, when, title)
    console.print(table)

    if not notify:
        store.mark_feed_seen(fresh)
        return

    notifiers = make_notifiers(cfg)
    if not notifiers:
        console.print("[yellow]notify requested but no channels configured; marking seen anyway[/]")
        store.mark_feed_seen(fresh)
        return

    sent = failed = 0
    first = True
    for text, covered in build_feed_chunks(fresh):
        delivered = False
        for n in notifiers:
            if not first:
                time.sleep(1.1)  # Telegram ~1 msg/sec pacing (same as send_alerts)
            first = False
            r = n.send(text)
            mark = "[green]ok[/]" if r.ok else f"[red]FAILED[/] {r.detail}"
            console.print(f"  notify {r.channel}: {mark}")
            delivered = delivered or r.ok
        # mark only items whose message actually went out, so failures retry
        if delivered:
            store.mark_feed_seen(covered)
            sent += len(covered)
        else:
            failed += len(covered)
    if sent:
        console.print(f"[green]notified {sent} new post{'s' if sent != 1 else ''}[/]")
    if failed:
        console.print(f"[yellow]{failed} post{'s' if failed != 1 else ''} failed to send; will retry next poll[/]")


def next_wake(now: datetime, every_hours: float, from_hour: int, to_hour: int) -> datetime:
    """Next scan time: `every_hours` from now, clamped into the [from_hour, to_hour) window."""
    candidate = now + timedelta(hours=every_hours)
    day_start = candidate.replace(hour=from_hour, minute=0, second=0, microsecond=0)
    if candidate.hour >= to_hour:
        return day_start + timedelta(days=1)
    if candidate.hour < from_hour:
        return day_start
    return candidate


def _reload_config(config_path: Optional[Path], last_good: tuple[Config, Path]) -> tuple[Config, Path]:
    """Reload config for the next watch iteration. Saving a half-edited or
    invalid config.toml while the daemon runs must not kill it: warn and keep
    the last-good config instead."""
    try:
        return load_config(config_path)
    except Exception as e:
        print(f"[watch] config reload failed ({e}); keeping last-good config", flush=True)
        return last_good


@app.command()
def watch(
    config_path: Optional[Path] = CONFIG_OPT,
    every_hours: float = typer.Option(3, help="Hours between scans"),
    from_hour: int = typer.Option(6, min=0, max=23, help="No scans before this local hour"),
    to_hour: int = typer.Option(23, min=0, max=23, help="No scans at/after this local hour"),
    wide_every: int = typer.Option(0, help="Every Nth scan is a wide sweep (0 = never)"),
    serve: int = typer.Option(0, "--serve", help="Serve the dashboard data (/data.json) over HTTP on this port (0 = off)"),
) -> None:
    """Run forever: scan + notify on a schedule. Designed for a container.

    Plain-line logging (no progress bars), config reloaded before every scan,
    always fresh prices (no response cache).
    """
    if from_hour >= to_hour:  # inverted window would sleep forever without error
        console.print(f"[red]--from-hour {from_hour} must be earlier than --to-hour {to_hour}[/]")
        raise typer.Exit(1)
    cfg, cfg_path = _load(config_path)  # a bad config at startup still exits loudly
    if serve:
        # rebuild from stored scans first, so the page has data (and fresh
        # wording after a deploy) before the next scan finishes
        from .render.dashboard import write_dashboard

        store = _open_store(cfg, cfg_path)
        try:
            write_dashboard(cfg, store, cfg.data_dir(cfg_path) / "dashboard.json")
        finally:
            store.close()
        _start_dashboard_server(config_path, cfg.data_dir(cfg_path), serve)
    n = 0
    last_start: datetime | None = None
    while True:
        # reload so config edits apply live; a bad edit keeps the last-good config
        cfg, cfg_path = _reload_config(config_path, (cfg, cfg_path))
        now = datetime.now()
        if from_hour <= now.hour < to_hour:
            n += 1
            last_start = now
            wide = wide_every > 0 and n % wide_every == 0
            try:
                _watch_scan_once(cfg, cfg_path, wide=wide)
            except Exception as e:  # a bad scan must not kill the watcher
                print(f"[watch] scan crashed: {e}", flush=True)
        if cfg.feeds.sources:  # poll deal blogs every loop, even outside scan hours
            try:
                feed_store = _open_store(cfg, cfg_path)
                try:
                    _poll_feeds(cfg, feed_store, notify=True)
                finally:
                    feed_store.close()
            except Exception as e:  # a bad feed poll must not kill the watcher
                print(f"[watch] feed poll crashed: {e}", flush=True)
        target = next_wake(datetime.now(), every_hours, from_hour, to_hour)
        wait = max((target - datetime.now()).total_seconds(), 60) + random.uniform(0, 600)
        print(f"[watch] next scan ~{target:%a %H:%M} +jitter", flush=True)
        # a settings save from the website wakes us early, but never sooner
        # than scan.min_gap_minutes after the last scan started
        if _settings_saved.wait(wait):
            _settings_saved.clear()
            if last_start is not None:
                gap = (last_start + timedelta(minutes=cfg.scan.min_gap_minutes) - datetime.now()).total_seconds()
                if gap > 0:
                    print(f"[watch] settings changed; scanning in {gap / 60:.0f}m", flush=True)
                    time.sleep(gap)


_settings_saved = threading.Event()  # set by the settings API; wakes the watch loop


def _start_dashboard_server(config_path: Optional[Path], var_dir: Path, port: int) -> None:
    """Internal-network API for the website (never proxied publicly):

    GET /data.json          the dashboard data
    GET /settings           your places, trips and limits (+ resolved hauls)
    PUT /settings           validate and save them, rebuild data.json, scan soon
    GET /airports?q=lisbon  airport lookup for adding places

    PUT needs `Authorization: Bearer $FLIGHTS_SETTINGS_TOKEN` when that env var
    is set on the scanner."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlsplit

    from pydantic import ValidationError

    from .config import editable_settings, save_settings
    from .render.dashboard import write_dashboard

    def settings_payload(cfg: Config, cfg_path: Path) -> dict:
        from .geo import HaulResolver

        store = _open_store(cfg, cfg_path)
        try:
            resolver = HaulResolver(store, cfg.hauls)
            origin = cfg.origins.default[0]
            hauls = {d.code: resolver.haul(origin, d.code, d.haul) for d in cfg.destinations.curated}
            names = {}
            for d in cfg.destinations.curated:
                row = store.airport(d.code)
                names[d.code] = None if row is None else f"{row['name']}, {row['country']}"
        finally:
            store.close()
        return {
            "settings": editable_settings(cfg),
            "hauls": hauls,
            "airports": names,
            "origin": origin,
            "currency": cfg.general.currency,
        }

    class Handler(BaseHTTPRequestHandler):
        def _json(self, status: int, payload: object) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == "/data.json":
                page = var_dir / "dashboard.json"
                if not page.exists():
                    self.send_error(503, "no scan recorded yet")
                    return
                body = page.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif url.path == "/settings":
                cfg, cfg_path = load_config(config_path)
                self._json(200, settings_payload(cfg, cfg_path))
            elif url.path == "/airports":
                q = parse_qs(url.query).get("q", [""])[0]
                if len(q.strip()) < 2:
                    self._json(200, [])
                    return
                cfg, cfg_path = load_config(config_path)
                store = _open_store(cfg, cfg_path)
                try:
                    rows = [dict(r) for r in store.search_airports(q)]
                finally:
                    store.close()
                self._json(200, rows)
            else:
                self.send_error(404)

        def do_PUT(self):
            if urlsplit(self.path).path != "/settings":
                self.send_error(404)
                return
            token = os.environ.get("FLIGHTS_SETTINGS_TOKEN", "").strip()
            if token and self.headers.get("Authorization", "") != f"Bearer {token}":
                self._json(401, {"error": "bad settings token"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > 1_000_000:
                    self._json(413, {"error": "too big"})
                    return
                new = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(new, dict):
                    raise ValueError("expected an object")
                codes = [d.get("code", "") for d in new.get("destinations", {}).get("curated", [])]
                cur, cur_path = load_config(config_path)
                store = _open_store(cur, cur_path)
                try:
                    unknown = [c for c in codes if isinstance(c, str) and len(c) == 3 and store.airport(c) is None]
                finally:
                    store.close()
                if unknown:
                    raise ValueError(f"unknown airport code: {', '.join(unknown)}")
                cfg = save_settings(new, config_path)
            except ValidationError as e:
                errors = [
                    {"loc": [str(p) for p in err["loc"]], "msg": err["msg"].removeprefix("Value error, ")}
                    for err in e.errors()
                ]
                self._json(400, {"error": "; ".join(e["msg"] for e in errors), "errors": errors})
                return
            except ValueError as e:
                self._json(400, {"error": str(e)})
                return
            _, cfg_path = load_config(config_path)
            store = _open_store(cfg, cfg_path)
            try:
                write_dashboard(cfg, store, var_dir / "dashboard.json")
            finally:
                store.close()
            _settings_saved.set()
            print("[watch] settings saved from the website; scanning soon", flush=True)
            self._json(200, settings_payload(cfg, cfg_path))

        def log_message(self, *args):  # journald doesn't need per-hit lines
            pass

    httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True, name="dashboard-http").start()
    print(f"[watch] dashboard data + settings API on :{port}", flush=True)


def _watch_scan_once(cfg: Config, cfg_path: Path, wide: bool) -> None:
    from .geo import HaulResolver

    origins = cfg.wide.origins if (wide and cfg.wide.origins) else cfg.origins.default
    dest_store = _open_store(cfg, cfg_path)  # for the airports table only
    try:
        resolver = HaulResolver(dest_store, cfg.hauls)
        dests = (
            wide_destinations(cfg, resolver, origins[0])
            if wide
            else curated_destinations(cfg, resolver, origins[0])
        )
        if resolver.missing:
            print(
                "[scan] WARNING: not in the airports table (haul falls back to medium): "
                f"{', '.join(sorted(resolver.missing))}",
                flush=True,
            )
        mode, plan = _plan_scan(cfg, dests, origins, wide, resolver)
    finally:
        dest_store.close()
    if not plan and cfg.travel_windows and not wide:
        print("[scan] no travel-window queries in range", flush=True)
        return
    if len(plan) > cfg.scan.max_queries:
        dropped = len(plan) - cfg.scan.max_queries
        print(
            f"[scan] WARNING: plan needs {len(plan)} queries > cap {cfg.scan.max_queries}; "
            f"dropping {dropped} queries from the tail and proceeding",
            flush=True,
        )
        plan = plan[: cfg.scan.max_queries]

    via = " via FLIGHTS_PROXY" if os.environ.get("FLIGHTS_PROXY", "").strip() else ""
    print(f"[scan] {mode}: {len(plan)} queries from {'/'.join(origins)}{via}", flush=True)
    provider = _make_provider(cfg)  # no cache wrapper: scheduled runs want fresh prices

    started = datetime.now()
    outcome = run_scan(cfg, plan, provider, mode=mode)
    finished = datetime.now()

    for q, err in outcome.failures[:10]:
        print(f"[scan] {q.label} failed: {err}", flush=True)
    if outcome.queries_run and outcome.queries_empty == outcome.queries_run:
        print(
            f"[scan] WARNING: all {outcome.queries_run} queries came back with no prices. "
            "Google is likely blocking this host; the dashboard keeps the last good scan.",
            flush=True,
        )
    if len(outcome.failures) > 10:
        print(f"[scan] …and {len(outcome.failures) - 10} more failures", flush=True)

    store = _open_store(cfg, cfg_path)
    try:
        _record_and_refresh(cfg, cfg_path, store, outcome, provider.name, started, finished)
        baselines = store.baselines(currency=cfg.general.currency)
        _notify_new_deals(cfg, store, outcome, baselines)
    finally:
        store.close()
    mins = (finished - started).total_seconds() / 60
    print(
        f"[scan] done in {mins:.1f}m: {len(outcome.fares)} fares kept, "
        f"{len(outcome.failures)} failures, {outcome.queries_empty} empty",
        flush=True,
    )


@app.command("notify-test")
def notify_test(config_path: Optional[Path] = CONFIG_OPT) -> None:
    """Send a test notification to every configured channel."""
    from .notify import DealAlert, make_notifiers, send_alerts

    cfg, _ = _load(config_path)
    if not make_notifiers(cfg):
        console.print(
            "[red]Telegram not configured.[/] Set telegram_bot_token + telegram_chat_id "
            "in config.toml \\[notify], or TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID env vars."
        )
        raise typer.Exit(1)
    from datetime import date, timedelta

    results = send_alerts(
        cfg,
        [
            DealAlert(
                dest_name="Test Deal (notifications work)",
                route="YVR→TST",
                depart=date.today() + timedelta(days=30),
                ret=date.today() + timedelta(days=35),
                days=5,
                price="C$0",
                pct_below=None,
                link="https://www.google.com/travel/flights",
            )
        ],
    )
    for r, _ in results:
        mark = "[green]ok[/]" if r.ok else f"[red]FAILED[/] {r.detail}"
        console.print(f"  {r.channel}: {mark}")
    if not all(r.ok for r, _ in results):
        raise typer.Exit(1)


@app.command()
def radar(
    config_path: Optional[Path] = CONFIG_OPT,
    wide: bool = typer.Option(False, "--wide", help="Sweep the built-in ~120-destination list instead of your curated one"),
    origin: Optional[list[str]] = typer.Option(None, "--origin", help="Override origin airports"),
    haul: Optional[str] = typer.Option(None, "--haul", help="Only destinations of this computed haul class (short/medium/long)"),
    confirm: bool = typer.Option(False, "--confirm", help="Live-confirm flagged routes with Google Flights queries"),
    months: Optional[int] = typer.Option(None, "--months", help="Override radar.months_ahead"),
) -> None:
    """Wide deal radar over cached Aviasales prices — no Google queries unless --confirm."""
    import os
    from datetime import date

    from rich.table import Table

    from .radar import RadarAuthError, RadarError, run_radar

    cfg, cfg_path = _load(config_path)

    token = os.environ.get("TRAVELPAYOUTS_TOKEN", cfg.radar.token)
    if not token:
        console.print(
            "[red]no Travelpayouts token.[/] Sign up free at travelpayouts.com, then set the "
            "TRAVELPAYOUTS_TOKEN env var (preferred) or \\[radar].token in config.toml."
        )
        raise typer.Exit(1)

    if origin:
        origins = [o.upper() for o in origin]
    elif wide and cfg.wide.origins:
        origins = cfg.wide.origins
    else:
        origins = cfg.origins.default
    unknown = set(origins) - set(cfg.origins.airports)
    if unknown:
        console.print(f"[red]unknown origins:[/] {sorted(unknown)} (add to [origins].airports first)")
        raise typer.Exit(1)

    store = _open_store(cfg, cfg_path)
    dests, resolver = _resolve_destinations(
        cfg, store, wide=wide, only=None, haul=haul, primary_origin=origins[0]
    )
    if not dests:
        console.print(f"[yellow]no destinations to sweep (haul filter: {haul})[/]")
        return
    baselines = store.baselines(currency=cfg.general.currency)

    console.print(
        f"Radar: {len(dests)} destinations x {'/'.join(origins)}, cached Aviasales prices…"
    )
    try:
        out = run_radar(
            cfg, dests, origins, date.today(), token, baselines,
            months_ahead=months, haul_for=_pair_haul(resolver),
        )
    except RadarAuthError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1)
    except RadarError as e:
        console.print(f"[red]radar failed:[/] {e}")
        raise typer.Exit(1)

    from .render.table import fmt_dates, fmt_price

    n = len(out.flagged)
    table = Table(
        title=f"{n} radar candidate{'s' if n != 1 else ''} "
        "(cached prices via Aviasales — verify before booking)"
    )
    table.add_column("Dest")
    table.add_column("Route")
    table.add_column("Dates")
    table.add_column("Cached price", justify="right")
    table.add_column("vs median", justify="right")
    for h in out.flagged:
        c, s = h.candidate, h.score
        if s.history_pct is None:
            vs_median = "–"
        elif s.history_pct >= 0:
            vs_median = f"[green]{s.history_pct:.0f}% below[/]"
        else:
            vs_median = f"[red]{-s.history_pct:.0f}% above[/]"
        table.add_row(
            h.dest.name,
            f"{c.origin}→{c.dest}",
            fmt_dates(c.depart_date, c.return_date, c.trip_length),
            fmt_price(c.price, c.currency),
            vs_median,
        )
    console.print(table)

    span = f" over {out.months[0]}..{out.months[-1]}" if out.months else ""
    console.print(
        f"[dim]coverage: {out.routes_with_data}/{out.routes_total} routes had cached data "
        f"({out.api_calls} API calls{span})[/]"
    )
    if out.empty_routes:
        if len(out.empty_routes) <= 10:
            console.print(f"[dim]no cached data: {', '.join(f'{o}→{d}' for o, d in out.empty_routes)}[/]")
        else:
            console.print(f"[dim]no cached data on {len(out.empty_routes)} routes[/]")
    for label, err in out.errors[:10]:
        console.print(f"[yellow]{label}: {err}[/]")
    if len(out.errors) > 10:
        console.print(f"[yellow]…and {len(out.errors) - 10} more errors[/]")

    if not confirm:
        return
    if not out.flagged:
        console.print("[dim]nothing flagged — skipping confirmation scan[/]")
        return

    flagged_codes = {h.dest.code for h in out.flagged}
    confirm_dests = [d for d in dests if d.code in flagged_codes]
    lengths_limit = cfg.wide.trip_lengths_per_dest if wide else 3
    plan = build_query_plan(
        cfg, confirm_dests, origins, lengths_limit=lengths_limit, haul_for=_pair_haul(resolver)
    )
    if len(plan) > cfg.scan.max_queries:
        console.print(
            f"[yellow]confirmation plan needs {len(plan)} queries > cap {cfg.scan.max_queries}; "
            "trimming to the cap[/]"
        )
        plan = plan[: cfg.scan.max_queries]

    provider_obj = _make_provider(cfg)
    if cfg.scan.cache_ttl_hours > 0:
        from .providers.cache import CachedProvider

        provider_obj = CachedProvider(
            provider_obj, cfg.data_dir(cfg_path) / "cache", cfg.scan.cache_ttl_hours
        )

    console.print(
        f"Confirming {len(confirm_dests)} flagged destination{'s' if len(confirm_dests) != 1 else ''} "
        f"on Google Flights ({len(plan)} queries)…"
    )
    started = datetime.now()
    outcome = run_scan(cfg, plan, provider_obj, mode="radar-confirm")
    finished = datetime.now()
    _record_and_refresh(cfg, cfg_path, store, outcome, provider_obj.name, started, finished)
    baselines = store.baselines(currency=cfg.general.currency)
    render_scan_table(console, cfg, outcome, baselines=baselines)


def _notify_new_deals(cfg: Config, store, outcome, baselines) -> None:
    from decimal import ROUND_HALF_UP, Decimal

    from .links import fare_link
    from .notify import DealAlert, make_notifiers, send_alerts
    from .render.table import fmt_price
    from .scoring import score

    if not make_notifiers(cfg):
        console.print("[yellow]--notify set but no channels configured; skipping[/]")
        return

    store.prune_notified()
    pct = cfg.thresholds.below_median_pct
    alerts, keys = [], []
    for sf in outcome.fares:
        if sf.is_flex:  # off-window dates are dashboard suggestions, not alerts
            continue
        f = sf.fare
        s = score(f, sf.query.haul, cfg.thresholds, baselines.get((f.origin, f.dest, f.trip_length)))
        if not s.is_deal(pct):
            continue
        depart, ret = f.depart_date.isoformat(), f.return_date.isoformat()
        cents = int(
            (Decimal(str(f.price)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )
        if not store.is_new_deal(
            f.origin, f.dest, depart, ret, cents, cfg.notify.renotify_drop_pct, f.currency
        ):
            continue
        alerts.append(
            DealAlert(
                dest_name=sf.query.dest.name,
                route=f"{f.origin}→{f.dest}",
                depart=f.depart_date,
                ret=f.return_date,
                days=f.trip_length,
                price=fmt_price(f.price, f.currency),
                pct_below=s.history_pct if (s.history_pct is not None and s.history_pct >= pct) else None,
                link=fare_link(f, cfg.general.country),
            )
        )
        keys.append((f.origin, f.dest, depart, ret, cents, f.currency))

    if not alerts:
        console.print("[dim]no new deals to notify[/]")
        return

    key_by_alert = {id(a): k for a, k in zip(alerts, keys)}
    results = send_alerts(cfg, alerts)
    sent_ids: set[int] = set()
    for r, covered in results:
        mark = "[green]ok[/]" if r.ok else f"[red]FAILED[/] {r.detail}"
        console.print(f"  notify {r.channel}: {mark}")
        if r.ok:
            sent_ids.update(id(a) for a in covered)
    # only mark alerts whose message actually went out, so failed sends
    # retry next scan
    sent = [a for a in alerts if id(a) in sent_ids]
    for a in sent:
        store.mark_notified(*key_by_alert[id(a)])
    if sent:
        console.print(f"[green]notified {len(sent)} new deal{'s' if len(sent) != 1 else ''}[/]")
    failed = len(alerts) - len(sent)
    if failed:
        console.print(
            f"[yellow]{failed} deal{'s' if failed != 1 else ''} failed to send; "
            "will retry next scan[/]"
        )


def _open_store(cfg: Config, cfg_path: Path):
    from .store import Store

    return Store(cfg.data_dir(cfg_path) / "deals.db")


def _record_and_refresh(cfg, cfg_path, store, outcome, provider_name, started, finished) -> None:
    from .links import fare_link
    from .render.dashboard import write_dashboard

    config_hash = hashlib.sha256(cfg.model_dump_json().encode()).hexdigest()[:16]
    store.record_scan(
        outcome,
        provider=provider_name,
        config_hash=config_hash,
        started_at=started,
        finished_at=finished,
        deep_link_for=lambda f: fare_link(f, cfg.general.country),
    )
    write_dashboard(cfg, store, cfg.data_dir(cfg_path) / "dashboard.json")


def _make_provider(cfg: Config):
    from .providers.fli_provider import FliProvider

    return FliProvider(currency=cfg.general.currency, country=cfg.general.country)


if __name__ == "__main__":
    app()
