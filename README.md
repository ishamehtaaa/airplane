# deals: personal flight-deals scanner

Watches Google Flights prices from Vancouver for a few things:

1. **Your trips**: each trip (dates plus the places you'd go) is priced on its
   exact dates and a few days either side, every scan.
2. **Deals elsewhere**: Google's own list of cheap flights from Vancouver to
   anywhere, on each trip's dates (places you didn't pick for it) and on any
   dates, via [SerpApi](https://serpapi.com/google-flights-deals-api).

3. **Stays**: hotels and vacation rentals for each trip's places, on the
   trip's own dates, from Google Hotels via [SerpApi](https://serpapi.com/google-hotels-api)
   (cheapest first, rated 4+).

SerpApi's free plan is 250 searches a month, shared by usual prices, deals and
stays: each is repeated only every few days, and the monthly budget is spread
over the month (`stays` in settings). Everything goes into SQLite
(`var/deals.db`).

The website (`/flights`, also `deals.ishamehta.ca`) shows the results. This
repo writes `var/dashboard.json` for it and serves a small internal API;
your places and trips are edited on the website at
`/flights/settings` and stored in `var/settings.json`.

## Usage

```bash
uv run deals scan              # price trips, print deals, update dashboard data
uv run deals scan --dry-run    # show what would be priced
uv run deals scan --all        # every fare, not just deals
uv run deals scan --origin YVR --origin YXX
uv run deals dashboard         # rebuild var/dashboard.json from stored scans
uv run deals watch --serve 8080   # what the server runs
```

`config.toml` holds scanner settings: currency, origins, haul distances and scan
pacing.

Secrets go in `.env` (see `.env.example`): `SERPAPI_KEY` (without it: prices
only, no deals or stays),
and on the server `FLIGHTS_PROXY`.

## What counts as a deal

A fare at least 20% under Google's typical price, the same line Google draws
for its own "% less than usual" badge. For your trips the typical price is the
middle of the range Google gives for that place on the trip's dates (looked up
weekly); for deals elsewhere it's the average Google lists. When Google has no
typical price, the fare is shown without a verdict. See `prices.py`.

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
- Deals elsewhere can be a few days old; check the price before getting excited.
- Fares are round trip for one adult, priced in CAD. Check stops and arrival
  dates before booking.

## Layout

`src/deals/`: `cli.py` (commands, the scan routine), `scan.py` (queries and
running them), `google.py` (fli), `prices.py` (usual prices and deals),
`store.py` (SQLite), `dashboard.py` (website data),
`stays.py` (hotels and rentals), `server.py` (internal API), `places.py`
(haul and names), `config.py`.
