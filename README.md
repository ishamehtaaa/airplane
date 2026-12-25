# deals: personal flight-deals scanner

Watches Google Flights prices from Vancouver for a few things:

1. **Your trips**: each trip (dates plus the places you'd go) is priced on its
   exact dates and a few days either side, every scan.
2. **Explore**: everything else. Each scan pulls cached prices from YVR to
   *anywhere*, and to each of your places, for every month Google prices, from the free
   [Travelpayouts](https://www.travelpayouts.com) (Aviasales) Data API. Fares well under a
   route's usual price, or under your price limit for your own places, are
   confirmed on Google Flights (at most 10 queries) before they are shown.
   This catches the cheap week in Lisbon you'd never have thought to search.

3. **Surprises**: for each trip, places you *didn't* pick that are unusually
   cheap on its dates. Explore saves the cached price to everywhere it sees,
   every day, for each trip's dates; a place at least `below_median_pct` under
   its usual price, or under what those same dates have been going for lately
   (a sudden drop, once 5 days are saved), is confirmed on Google (5 per trip,
   15 per scan) and shown on the trip.

4. **Stays**: hotels and vacation rentals for each trip's places, on the
   trip's own dates, from Google Hotels via [SerpApi](https://serpapi.com/google-hotels-api)
   (cheapest first, rated 4+). The free plan is 250 searches a month, so they
   are rationed: a place is searched again only every few days, and the
   monthly budget is spread evenly over the month (`stays` in settings).

Prices go into SQLite (`var/deals.db`), so each route learns its own usual
price over time.

The website (`/flights`, also `deals.ishamehta.ca`) shows the results. This
repo writes `var/dashboard.json` for it and serves a small internal API;
your places, trips and price limits are edited on the website at
`/flights/settings` and stored in `var/settings.json`.

## Usage

```bash
uv run deals scan              # price trips + explore, print deals, update dashboard data
uv run deals scan --dry-run    # show what would be priced (explore still reads cached prices)
uv run deals scan --no-explore # trips only
uv run deals scan --all        # every fare, not just deals
uv run deals scan --origin YVR --origin YXX
uv run deals dashboard         # rebuild var/dashboard.json from stored scans
uv run deals watch --serve 8080   # what the server runs
```

`config.toml` holds scanner settings: currency, origins, how many nights
you'd stay per haul (short/medium/long by distance), and scan pacing.

Secrets go in `.env` (see `.env.example`): `TRAVELPAYOUTS_TOKEN` (explore is skipped without it),
`SERPAPI_KEY` (stays are skipped without it),
and on the server `FLIGHTS_PROXY`.

## What counts as a deal

A fare is a deal when it is under your price limit for its haul (unless its
history shows that's not cheap for the route), or at least `below_median_pct`
under the route's usual price. "Usual" is the median of past Google
prices once a route has been seen on 5 days, and before that, for explore
fares, the median cached price explore saw. Price limits only apply to your
own places, so a C$300 Calgary flight isn't a deal just because it's under
the short-haul limit.

## Server

`deals watch` loops forever: scan, then sleep until the next slot (every 3 h,
06:00–23:00, plus up to 10 minutes of jitter). Saving settings on the website
triggers a scan.

With `--serve 8080` it serves, on the internal Docker network only:
`GET /data.json`, `GET|PUT /settings`, `GET /airports?q=`.

Pushes to `main` deploy via the GitHub Actions **deploy** workflow (SSH to
the VM and run the `deploy` repo's `deploy.sh`, which rebuilds `flight-deals`).
Price history lives in the `deals_data` volume. Google throttles the VM's IP,
so Google requests go through Cloudflare WARP (`FLIGHTS_PROXY`).

## Caveats

- `fli` uses Google's private API; if Google changes it, scans break until
  the library catches up. Only `google.py` imports it.
- Cached explore prices are a few days old and coverage is thinner for
  remote places; that's why every find is confirmed on Google first.
- Fares are round trip for one adult, priced in CAD. Check stops and arrival
  dates before booking.

## Layout

`src/deals/`: `cli.py` (commands, the scan routine), `scan.py` (queries and
running them), `explore.py` (cached-price sweep), `google.py` (fli),
`scoring.py`, `store.py` (SQLite), `dashboard.py` (website data),
`stays.py` (hotels and rentals), `server.py` (internal API), `places.py`
(haul and names), `config.py`.
