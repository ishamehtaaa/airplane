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
uv run deals scan --haul short            # only short-haul destinations (also works with radar)
uv run deals scan --origin YVR --origin YXX
uv run deals scan --dry-run          # show the query plan, no Google calls
uv run deals scan --all              # show every fare kept, not just deals

uv run deals dashboard --open        # regenerate + open the dashboard from the last scan
uv run deals history YVR-NRT         # cheapest observed price per scan for a route
uv run deals destinations            # each destination with distance (km) + computed haul
uv run deals destinations --wide --haul long   # …for the wide list, filtered by haul
uv run deals config check            # validate config.toml, preview the scan plan
```

## Configure

Everything personal lives in [`config.toml`](config.toml):

- **`[schedule]`** — allowed departure weekdays, return weekdays, blackout date ranges.
- **`[schedule.trip_length]`** — how long you stay, per haul class (short/medium/long).
- **`[hauls]`** — haul class is *derived* from great-circle distance to each
  destination (airport coordinates live in the SQLite store, seeded from the
  bundled `airportsdata` package — no maintenance, no network). Defaults:
  short ≤ 2,800 km < medium ≤ 5,500 km < long. A per-destination `haul = "…"`
  is an optional override that always wins.
- **`[destinations]`** — your curated list; per-destination overrides for trip length,
  weekdays, and haul beat the global rules.
- **`[thresholds]`** — what counts as a deal: absolute price caps per haul class, or
  ≥ N% below the historical median for the route (needs ~5 scans of history).
- **`[origins]` / `[wide]`** — airports to fly from, and wide-sweep settings.

Run `uv run deals config check` after editing.

## 2027 travel windows

Edit the `[[travel_windows]]` blocks in `config.toml` to change the dates or
the airports compared for each trip. To add a new airport, add its code and name
to `[destinations].curated` first. `uv run deals config check` summarizes the
calendar and PTO/WFH allocations. `uv run deals scan --dry-run` lists the
queries eligible today, without contacting Google Flights.

When travel windows are configured, the default scan and scheduled watcher
compare fares on the exact dates in each window, subject to the lead time,
rolling search horizon, and blackouts. Travel windows allow at most one stop by
default. Set `max_stops = 0` in a window to search for nonstop flights only.
`--wide` still runs the general sweep.
The dashboard's **Trip window** filter lets you compare destinations on the same
dates. PTO and WFH dates stay in the config and are excluded from the dashboard.

Trip calendar days include both endpoints. The return date sent to Google
Flights is the departure date of the flight home. Check arrival dates and
stop counts on the itinerary before choosing a fare.

## How it works

1. Each destination is classified short/medium/long haul by distance from your
   primary origin (`deals destinations` shows the result; `--haul` filters any
   scan/radar/listing by it). Schedule rules are resolved per destination and turned into a bounded query plan:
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
failures are listed at the end. Each scan also has a wall-clock budget
(`scan.max_minutes`, default 30): if rate-limit cooldowns drag a scan past it,
the remaining queries fail fast and simply retry on the next scan instead of
grinding on for hours.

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

### Production deployment

Pushes to `main` run the GitHub Actions **deploy** workflow. You can also run
it from the Actions tab on `main`. It updates the production checkout,
rebuilds the `flight-deals` service, and checks its dashboard server on port
8080. Price history remains in the existing `deals_data` volume.

Set `SSH_HOST`, `SSH_USER`, and `SSH_KEY` in this repository's Actions
secrets. The workflow expects the production Compose checkout at `~/deploy`
and builds from the sibling `airplane` checkout. Set `COMPOSE_DIR` in Actions
secrets if the Compose checkout lives elsewhere.

For a manual deployment (the `deploy` repo already defines the service):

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

## Radar: free wide coverage from cached prices

Google restricts query volume, so `deals scan --wide` is a budgeted treat.
`deals radar` gets wide coverage for free instead: it sweeps the
Travelpayouts/Aviasales Data API — *cached* prices from real user searches,
typically 2–7 days stale — over your destinations for the coming months,
filters them through the same schedule rules, and scores them against your
price history. Zero Google queries; Google is then spent only on confirming
what the radar flags:

```bash
uv run deals radar                # curated list, cached prices only
uv run deals radar --wide         # sweep the built-in ~120-destination list
uv run deals radar --confirm      # live-confirm flagged routes on Google Flights
uv run deals radar --months 3     # nearer-term sweep (default: radar.months_ahead)
```

Setup: a free [travelpayouts.com](https://www.travelpayouts.com) account gives
an API token — put it in `.env` as `TRAVELPAYOUTS_TOKEN` (or under `[radar]` in
config.toml). Two caveats: cached coverage on thinner YVR routes is spotty (the
output's coverage line shows how many routes had any data), and cached prices
are hints, not bookable fares — always verify, which is what `--confirm` is for.

## Caveats

- `fli` rides Google's private API; if Google changes it, scans break until the
  library updates. The provider layer (`src/deals/providers/`) is a seam — a
  different backend (fast-flights, SerpAPI) can be swapped in without touching
  the rest.
- Prices are requested in CAD for all origins, including SEA.
- Costco Travel has no API and aggressive bot protection, so dashboard rows for
  Costco-packaged markets (Hawaii, Mexico, Caribbean…) just link to
  costcotravel.ca for a manual look.

## Deal-blog feeds (mistake fares & flash sales)

Price scanning structurally misses mistake fares and flash sales — they're
gone before a 3-hourly sweep, or hide behind booking tricks a calendar query
can't see. The `[feeds]` config section subscribes to deal blogs instead:
`deals feeds` polls each RSS/Atom source, remembers which posts it has seen
(SQLite `feed_seen` table), and `deals feeds --notify` pushes only *new* posts
to the same Telegram bot. `deals watch` polls feeds automatically on every
loop iteration — even during hours when price scans are skipped.

- Ships with [YVR Deals](https://www.yvrdeals.com/) (`https://www.yvrdeals.com/atom/1`,
  Atom) enabled. Secret Flying is included commented-out: its feed currently
  sits behind a Cloudflare browser challenge that blocks feed readers.
- The first poll of a source is *seeded*: its current backlog is marked seen
  without notifying, so a new subscription never spams old posts.
- `include` / `exclude` are case-insensitive substring filters on
  title+summary (exclude wins) — e.g. `exclude = ["business class"]`.
- A post is only marked seen after its Telegram message actually sends;
  failed sends retry on the next poll. Seen posts are pruned after 90 days
  (feeds only carry recent items, so they can't reappear).

## Development

```bash
uv sync
uv run pytest
```

Layout: `src/deals/` — `schedule.py` (pure date rules), `scan.py` (query planning +
execution), `providers/` (fli behind an interface + file cache), `store.py` (SQLite),
`scoring.py` (deal logic), `render/` (rich table + HTML dashboard).
