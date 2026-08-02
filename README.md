# deals — personal flight-deals scanner

Like Google Flights' "explore anywhere", but tuned to **your** schedule: your trip
lengths, your departure days, your blackout dates, your airports (YVR / YXX / SEA).

Data comes from Google Flights itself via the [`fli`](https://github.com/punitarani/fli)
library (reverse-engineered API, no scraping infra needed). Every scan is stored in
SQLite, so over time the tool learns what "normal" prices look like per route and can
flag fares that are genuinely below typical — not just below an arbitrary number.

## Usage

```bash
uv run deals scan                    # scan your curated list, print deals, update dashboard
uv run deals scan --open             # …and open the HTML dashboard when done
uv run deals scan --wide             # sweep the built-in ~120-destination list
uv run deals scan --dest NRT --dest LHR   # just these curated destinations
uv run deals scan --origin YVR --origin YXX
uv run deals scan --dry-run          # show the query plan, no Google calls
uv run deals scan --all              # show every fare kept, not just deals

uv run deals dashboard --open        # regenerate + open the dashboard from the last scan
uv run deals history YVR-NRT         # cheapest observed price per scan for a route
uv run deals config check            # validate config.toml, preview the scan plan
```

## Configure

Everything personal lives in [`config.toml`](config.toml):

- **`[schedule]`** — allowed departure weekdays, return weekdays, blackout date ranges.
- **`[schedule.trip_length]`** — how long you stay, per haul class (short/medium/long).
- **`[destinations]`** — your curated list; per-destination overrides for trip length
  and weekdays beat the global rules.
- **`[thresholds]`** — what counts as a deal: absolute price caps per haul class, or
  ≥ N% below the historical median for the route (needs ~5 scans of history).
- **`[origins]` / `[wide]`** — airports to fly from, and wide-sweep settings.

Run `uv run deals config check` after editing.

## How it works

1. Schedule rules are resolved per destination and turned into a bounded query plan:
   one Google query per (origin, destination, trip length) — *not* per date pair.
   When a destination's trip-length range is wider than the per-scan sample limit,
   the sampled lengths rotate day by day so every length in the range gets covered
   over successive scans.
2. Each query returns a full price-per-departure-date calendar; dates violating your
   rules are filtered client-side, and the cheapest valid dates are kept.
3. Results are stored in `var/deals.db`; deal scoring compares against your own
   90-day price history per route once enough scans exist.
4. Output: terminal table + self-contained `var/dashboard.html` (sortable, price
   sparklines, Google Flights booking links, works offline).

Queries run across `scan.workers` threads (default 4; fli enforces a global
10 req/s ceiling regardless), are jitter-delayed per worker, capped
(`scan.max_queries`), and cached for `scan.cache_ttl_hours`, so re-runs are
instant and Google isn't hammered. One route failing never kills a scan —
failures are listed at the end.

## Run it on a server (always-on deal watching)

`deals watch` loops forever: scan → push new deals to Telegram → sleep until the
next slot (default every 3h, 06:00–23:00 local, +10 min jitter). A deal is only
alerted once per exact trip, and re-alerted only if its price drops another
`renotify_drop_pct` percent. Failed sends retry on the next scan; departed trips
are pruned automatically. Config is reloaded before every scan, so editing
config.toml doesn't need a restart. `--wide-every 4` makes every 4th scan a wide
sweep.

Setup:

1. Create a bot with [@BotFather](https://t.me/BotFather), message it once,
   read your chat id from `api.telegram.org/bot<TOKEN>/getUpdates`.
2. `cp .env.example .env`, fill in both values (`.env` is git-ignored).
3. Verify with `uv run deals notify-test`.

Deploy (the `deploy` repo's docker-compose already has the service):

```bash
# on the VM, next to the deploy/ checkout:
git clone <this repo> airplane && cp <secrets> airplane/.env
cd deploy && docker compose up -d --build flight-deals
docker compose logs -f flight-deals        # watch it work
```

Price history lives in the `deals_data` volume; rebuilds never touch it.

The container also serves the dashboard on port 8080 (`watch --serve 8080`):
only `dashboard.html` is exposed — the db and cache stay private. Caddy proxies
it at `deals.ishamehta.ca` (needs a DNS A record pointing at the VM).

## Caveats

- `fli` rides Google's private API; if Google changes it, scans break until the
  library updates. The provider layer (`src/deals/providers/`) is a seam — a
  different backend (fast-flights, SerpAPI) can be swapped in without touching
  the rest.
- Prices are requested in CAD for all origins, including SEA.
- Costco Travel has no API and aggressive bot protection, so dashboard rows for
  Costco-packaged markets (Hawaii, Mexico, Caribbean…) just link to
  costcotravel.ca for a manual look.

## Development

```bash
uv sync
uv run pytest
```

Layout: `src/deals/` — `schedule.py` (pure date rules), `scan.py` (query planning +
execution), `providers/` (fli behind an interface + file cache), `store.py` (SQLite),
`scoring.py` (deal logic), `render/` (rich table + HTML dashboard).
