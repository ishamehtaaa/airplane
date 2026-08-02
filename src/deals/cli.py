"""CLI entry point: deals scan / history / dashboard / config check."""

from __future__ import annotations

import hashlib
import random
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn

from .config import Config, load_config
from .destinations import curated_destinations, wide_destinations
from .scan import build_query_plan, run_scan
from .schedule import describe_weekdays
from .render.table import render_scan_table

app = typer.Typer(help="Personal flight-deals scanner tuned to your schedule.")
config_app = typer.Typer(help="Inspect and validate config.toml.")
app.add_typer(config_app, name="config")

console = Console()

CONFIG_OPT = typer.Option(None, "--config", "-c", help="Path to config.toml")


def _load(config_path: Optional[Path]) -> tuple[Config, Path]:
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
    max_queries: Optional[int] = typer.Option(None, help="Override scan.max_queries"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the query plan and exit (no Google calls)"),
    no_cache: bool = typer.Option(False, "--no-cache", help="Skip the response cache and query Google fresh"),
    show_all: bool = typer.Option(False, "--all", help="Show every fare found, not just deals"),
    open_dash: bool = typer.Option(False, "--open", help="Open the HTML dashboard when done"),
    notify: bool = typer.Option(False, "--notify", help="Push new deals to Telegram"),
) -> None:
    """Scan your curated destination list (or --wide) for deals matching your schedule."""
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

    try:
        dests = wide_destinations(cfg) if wide else curated_destinations(cfg, only=dest)
    except ValueError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1)

    lengths_limit = cfg.wide.trip_lengths_per_dest if wide else 3
    plan = build_query_plan(cfg, dests, origins, lengths_limit=lengths_limit)
    cap = max_queries or cfg.scan.max_queries
    if len(plan) > cap:
        console.print(
            f"[red]plan needs {len(plan)} queries > cap {cap}.[/] "
            "Reduce origins/destinations/trip-length spans, or raise scan.max_queries."
        )
        raise typer.Exit(1)

    if dry_run:
        console.print(f"[bold]{len(plan)} queries[/] across {len(dests)} destinations x {len(origins)} origins:")
        for q in plan:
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
            cfg, plan, provider_obj, mode="wide" if wide else "curated", on_progress=on_progress
        )
        finished = datetime.now()

    store = _open_store(cfg, cfg_path)
    _record_and_refresh(cfg, cfg_path, store, outcome, provider_obj.name, started, finished)
    baselines = store.baselines(currency=cfg.general.currency)  # excludes the trailing 2 days
    render_scan_table(console, cfg, outcome, baselines=baselines, show_all=show_all)

    if notify:
        _notify_new_deals(cfg, store, outcome, baselines)

    dash_path = cfg.data_dir(cfg_path) / "dashboard.html"
    console.print(f"[dim]dashboard: {dash_path}[/]")
    if open_dash:
        subprocess.run(["open", str(dash_path)], check=False)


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
    dests = curated_destinations(cfg)
    total = 0
    for d in dests:
        rules = resolve_rules(cfg, d.cfg, d.haul, today)
        lengths = pick_lengths(rules.length_min, rules.length_max, offset=today.toordinal())
        n = len(lengths) * len(cfg.origins.default)
        total += n
        console.print(
            f"  {d.code}  {d.name:<16} {d.haul:<6} lengths {lengths} "
            f"dep {describe_weekdays(rules.departure_weekdays):<12} → {n} queries"
        )
    console.print(f"[bold]default scan total: {total} queries[/] (cap {cfg.scan.max_queries})")


@app.command()
def dashboard(
    config_path: Optional[Path] = CONFIG_OPT,
    open_dash: bool = typer.Option(False, "--open", help="Open in the browser"),
) -> None:
    """Regenerate the HTML dashboard from the latest stored scan."""
    from .render.dashboard import render_dashboard

    cfg, cfg_path = _load(config_path)
    store = _open_store(cfg, cfg_path)
    out = cfg.data_dir(cfg_path) / "dashboard.html"
    result = render_dashboard(cfg, store, out)
    if result is None:
        console.print("[yellow]no scans recorded yet — run `deals scan` first[/]")
        raise typer.Exit(1)
    console.print(f"dashboard written to {result}")
    if open_dash:
        subprocess.run(["open", str(result)], check=False)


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


def next_wake(now: datetime, every_hours: float, from_hour: int, to_hour: int) -> datetime:
    """Next scan time: `every_hours` from now, clamped into the [from_hour, to_hour) window."""
    candidate = now + timedelta(hours=every_hours)
    day_start = candidate.replace(hour=from_hour, minute=0, second=0, microsecond=0)
    if candidate.hour >= to_hour:
        return day_start + timedelta(days=1)
    if candidate.hour < from_hour:
        return day_start
    return candidate


@app.command()
def watch(
    config_path: Optional[Path] = CONFIG_OPT,
    every_hours: float = typer.Option(3, help="Hours between scans"),
    from_hour: int = typer.Option(6, help="No scans before this local hour"),
    to_hour: int = typer.Option(23, help="No scans at/after this local hour"),
    wide_every: int = typer.Option(0, help="Every Nth scan is a wide sweep (0 = never)"),
    serve: int = typer.Option(0, "--serve", help="Serve the dashboard over HTTP on this port (0 = off)"),
) -> None:
    """Run forever: scan + notify on a schedule. Designed for a container.

    Plain-line logging (no progress bars), config reloaded before every scan,
    always fresh prices (no response cache).
    """
    if serve:
        cfg, cfg_path = _load(config_path)
        _start_dashboard_server(cfg.data_dir(cfg_path), serve)
    n = 0
    while True:
        cfg, cfg_path = _load(config_path)  # reload so config edits apply live
        now = datetime.now()
        if from_hour <= now.hour < to_hour:
            n += 1
            wide = wide_every > 0 and n % wide_every == 0
            try:
                _watch_scan_once(cfg, cfg_path, wide=wide)
            except Exception as e:  # a bad scan must not kill the watcher
                print(f"[watch] scan crashed: {e}", flush=True)
        target = next_wake(datetime.now(), every_hours, from_hour, to_hour)
        wait = max((target - datetime.now()).total_seconds(), 60) + random.uniform(0, 600)
        print(f"[watch] next scan ~{target:%a %H:%M} +jitter", flush=True)
        time.sleep(wait)


def _start_dashboard_server(var_dir: Path, port: int) -> None:
    """Serve ONLY the dashboard page — never the db or cache files beside it."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] not in ("/", "/dashboard.html", "/index.html"):
                self.send_error(404)
                return
            page = var_dir / "dashboard.html"
            if not page.exists():
                self.send_error(503, "no scan recorded yet")
                return
            body = page.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # journald doesn't need per-hit lines
            pass

    httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True, name="dashboard-http").start()
    print(f"[watch] dashboard being served on port {port}", flush=True)


def _watch_scan_once(cfg: Config, cfg_path: Path, wide: bool) -> None:
    mode = "wide" if wide else "curated"
    origins = cfg.wide.origins if (wide and cfg.wide.origins) else cfg.origins.default
    dests = wide_destinations(cfg) if wide else curated_destinations(cfg)
    lengths_limit = cfg.wide.trip_lengths_per_dest if wide else 3
    plan = build_query_plan(cfg, dests, origins, lengths_limit=lengths_limit)
    if len(plan) > cfg.scan.max_queries:
        dropped = len(plan) - cfg.scan.max_queries
        print(
            f"[scan] WARNING: plan needs {len(plan)} queries > cap {cfg.scan.max_queries}; "
            f"dropping {dropped} queries from the tail and proceeding",
            flush=True,
        )
        plan = plan[: cfg.scan.max_queries]

    print(f"[scan] {mode}: {len(plan)} queries from {'/'.join(origins)}", flush=True)
    provider = _make_provider(cfg)  # no cache wrapper: scheduled runs want fresh prices

    started = datetime.now()
    outcome = run_scan(cfg, plan, provider, mode=mode)
    finished = datetime.now()

    for q, err in outcome.failures[:10]:
        print(f"[scan] {q.label} failed: {err}", flush=True)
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
        f"{len(outcome.failures)} failures",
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


def _notify_new_deals(cfg: Config, store, outcome, baselines) -> None:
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
        f = sf.fare
        s = score(f, sf.query.dest.haul, cfg.thresholds, baselines.get((f.origin, f.dest, f.trip_length)))
        if not s.is_deal(pct):
            continue
        depart, ret = f.depart_date.isoformat(), f.return_date.isoformat()
        cents = int(f.price * 100)
        if not store.is_new_deal(f.origin, f.dest, depart, ret, cents, cfg.notify.renotify_drop_pct):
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
        keys.append((f.origin, f.dest, depart, ret, cents))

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
    from .render.dashboard import render_dashboard

    config_hash = hashlib.sha256(cfg.model_dump_json().encode()).hexdigest()[:16]
    store.record_scan(
        outcome,
        provider=provider_name,
        config_hash=config_hash,
        started_at=started,
        finished_at=finished,
        deep_link_for=lambda f: fare_link(f, cfg.general.country),
    )
    render_dashboard(cfg, store, cfg.data_dir(cfg_path) / "dashboard.html")


def _make_provider(cfg: Config):
    from .providers.fli_provider import FliProvider

    return FliProvider(currency=cfg.general.currency, country=cfg.general.country)


if __name__ == "__main__":
    app()
