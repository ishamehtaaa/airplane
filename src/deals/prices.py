"""What Google says a flight usually costs, via SerpApi. One rule everywhere:
a deal is a fare at least DEAL_PCT under Google's typical price (the same
line Google draws for its own "% less than usual" badge).

Two kinds of search:
- typical: a place on a trip, on the trip's dates. Google answers with the
  range such a flight usually costs; its middle is the typical price.
  (https://serpapi.com/google-flights-price-insights)
- deals: Google's own list of cheap flights to anywhere, for each trip's dates
  (surprises: places you didn't pick) and for any dates (other fares).
  (https://serpapi.com/google-flights-deals-api)

Typical prices move slowly, so searches are repeated only every few days and
share the monthly SerpApi budget with stays."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Callable

import httpx

from . import stays
from .config import Config
from .store import Store

API_URL = "https://serpapi.com/search"
DEAL_PCT = 20
REFRESH_DAYS = {"typical": 7, "deals": 4}
NIGHTS_SLACK = 2  # surprises may be this many nights longer or shorter than the trip
MAX_FLYING = 0.2  # …and spend at most this share of it in the air


class AuthError(Exception):
    """SerpApi rejected the key, or the account is out of searches."""


@dataclass(frozen=True)
class Search:
    kind: str  # "typical" or "deals"
    dest: str = ""  # typical only
    depart: str = ""  # the trip's dates; "" for deals on any dates
    ret: str = ""
    flex_days: int = 0


def pct_under(price: Decimal | float, usual: Decimal | float | None) -> float | None:
    """How far under the usual price, in % (negative = over)."""
    if not usual:
        return None
    return float((Decimal(str(usual)) - Decimal(str(price))) / Decimal(str(usual)) * 100)


def is_deal(price: Decimal | float, usual: Decimal | float | None) -> bool:
    under = pct_under(price, usual)
    return under is not None and under >= DEAL_PCT


# ---- searching ----


def _params(cfg: Config, s: Search) -> dict:
    out = {"departure_id": cfg.general.origins[0], "currency": cfg.general.currency,
           "gl": cfg.general.country.lower(), "hl": "en"}
    if s.kind == "typical":
        return out | {"engine": "google_flights", "arrival_id": s.dest,
                      "outbound_date": s.depart, "return_date": s.ret}
    out["engine"] = "google_flights_deals"
    if s.depart:
        def around(day: str) -> str:
            d, flex = date.fromisoformat(day), timedelta(days=s.flex_days)
            first = max(d - flex, date.today() + timedelta(days=1))
            return f"{first},{d + flex}" if flex else day
        out |= {"outbound_date": around(s.depart), "return_date": around(s.ret)}
    return out


def fetch(client: httpx.Client, key: str, cfg: Config, s: Search) -> dict | list:
    """typical: {"low", "high"} ({} when Google has no range). deals: a list."""
    r = client.get(API_URL, params=_params(cfg, s) | {"api_key": key})
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code in (401, 403, 429):
        raise AuthError(body.get("error") or f"SerpApi answered {r.status_code}")
    error = body.get("error")
    if error and "any results" not in error:  # "hasn't returned any results" is an empty answer
        raise ValueError(error)
    if r.status_code != 200 and not error:  # never the URL: it has the key in it
        raise ValueError(f"SerpApi answered {r.status_code}")
    if s.kind == "typical":
        span = (body.get("price_insights") or {}).get("typical_price_range") or []
        return {"low": span[0], "high": span[1]} if len(span) == 2 and 0 < span[0] <= span[1] else {}
    out = []
    for d in body.get("deals") or []:
        row = {"dest": d.get("arrival_airport_code"), "name": d.get("name"), "price": d.get("price"),
               "usual": d.get("average_price"), "depart": d.get("outbound_date"), "return": d.get("return_date"),
               "minutes": d.get("flight_duration") or 0, "link": d.get("flight_link")}
        if all(v is not None for v in row.values()) and is_deal(row["price"], row["usual"]):
            out.append(row)
    return out


def plan(cfg: Config, store: Store, now: datetime) -> tuple[list[Search], list[Search]]:
    """(never answered, due again), each most overdue first. A failed search
    waits a day before it is tried again."""
    today = now.date()
    wanted = []
    for w in sorted(cfg.travel_windows, key=lambda w: w.depart):
        if cfg.trip_departures(w, today) is None:
            continue
        dates = (w.depart.isoformat(), w.return_on.isoformat())
        wanted += [Search("typical", code, *dates) for code in w.destinations]
        wanted.append(Search("deals", "", *dates, w.flex_days))
    wanted.append(Search("deals"))
    new, again = [], []
    for s in wanted:
        answered, tried = store.price_search_times(s.kind, s.dest, s.depart, s.ret, cfg.general.currency)
        if tried and now - datetime.fromisoformat(tried) < timedelta(days=1):
            continue
        if answered is None:
            new.append(s)
            continue
        overdue = (now - datetime.fromisoformat(answered)) / timedelta(days=REFRESH_DAYS[s.kind])
        if overdue >= 1:
            again.append((-overdue, s))
    return new, [s for _, s in sorted(again, key=lambda t: t[0])]


def refresh(cfg: Config, store: Store, key: str, log: Callable[[str], None]) -> None:
    """New trips and places are searched at once, budget permitting; repeats
    use at most half the day's share, so stays get theirs."""
    now = datetime.now()
    new, again = plan(cfg, store, now)
    month_left = cfg.stays.monthly_searches - store.searches_since(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0))
    share = stays.allowance(cfg, store, now)
    run = new[:max(month_left, 0)]
    run += again[: max((share + 1) // 2 - len(run), 0)]
    if not run:
        if new or again:
            log(f"prices: {len(new) + len(again)} searches due, none left in the budget")
        return
    ok = failed = 0
    with httpx.Client(timeout=60) as client:
        for s in run:
            data, error, stop = None, None, False
            try:
                data = fetch(client, key, cfg, s)
                ok += 1
            except AuthError as e:
                error, stop = str(e), True
            except httpx.HTTPError as e:
                error = type(e).__name__
            except (ValueError, TypeError, AttributeError) as e:
                error = str(e)
            failed += error is not None
            store.record_price_search(s.kind, s.dest, s.depart, s.ret, cfg.general.currency,
                                      None if data is None else json.dumps(data, ensure_ascii=False), error)
            if error:
                log(f"prices: {s.kind} {s.dest} {s.depart}: {error}")
            if stop:
                break
    log(f"prices: {ok} searched, {failed} failed, {len(new) + len(again) - ok - failed} waiting")


# ---- reading ----


def usual_range(cfg: Config, store: Store, dest: str, depart: date, ret: date) -> tuple[int, int] | None:
    """What Google says this place usually costs on a trip's dates."""
    d = store.latest_price_search("typical", dest, depart.isoformat(), ret.isoformat(), cfg.general.currency)
    return (d["low"], d["high"]) if d else None


def middle(span: tuple[int, int] | None) -> float | None:
    return sum(span) / 2 if span else None


def deals(cfg: Config, store: Store, today: date, w=None) -> list[dict]:
    """Google's deals, best first: on a trip's dates to places you didn't pick
    for it, or (no trip) on any dates."""
    found = store.latest_price_search("deals", "", w.depart.isoformat() if w else "", w.return_on.isoformat() if w else "",
                                      cfg.general.currency) or []

    def city(code: str) -> tuple[str, str]:
        a = store.airport(code)
        return (a["city"], a["country"]) if a is not None and a["city"] else (code, "")

    picked = {city(c) for c in w.destinations} if w else set()  # Gatwick is no surprise when you picked Heathrow
    out = []
    for d in found:
        depart, ret = date.fromisoformat(d["depart"]), date.fromisoformat(d["return"])
        nights = (ret - depart).days
        if depart <= today or city(d["dest"]) in picked:
            continue
        if w and (abs(nights - w.nights) > NIGHTS_SLACK or d["minutes"] * 2 > nights * 24 * 60 * MAX_FLYING):
            continue
        out.append(d | {"nights": nights, "under": pct_under(d["price"], d["usual"])})
    return sorted(out, key=lambda d: -d["under"])
