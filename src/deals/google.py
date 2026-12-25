"""Google Flights prices via the `fli` library, the only module that imports it."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import quote_plus

from fli.models import Airport, DateSearchFilters, FlightSegment, MaxStops, PassengerInfo, TripType
from fli.search import SearchDates
from fli.search import dates as fli_dates
from fli.search.exceptions import SearchHTTPError

# Google prices round trips whose return is at most ~330 days out
# (checked Dec 2026: return at +330 priced, +334 empty).
MAX_DAYS_AHEAD = 331


class ProviderError(Exception):
    """A query failed. One route failing never kills a scan."""


class RateLimitedError(ProviderError):
    """HTTP 429: the scan pauses and retries."""


@dataclass(frozen=True)
class FareResult:
    origin: str
    dest: str
    depart_date: date
    return_date: date
    price: Decimal
    currency: str
    usual: Decimal | None = None  # what Google says this trip usually costs

    @property
    def trip_length(self) -> int:
        return (self.return_date - self.depart_date).days


def flights_link(origin: str, dest: str, depart: date, ret: date, currency: str, country: str) -> str:
    q = f"Flights from {origin} to {dest} on {depart.isoformat()} returning {ret.isoformat()}"
    return f"https://www.google.com/travel/flights?q={quote_plus(q)}&curr={currency}&gl={country}"


def usual_price(payload) -> Decimal | None:
    """The usual price in a Google results page, the one behind its "prices are
    currently low/typical/high" note; None when Google doesn't give one.
    Block 5 is [level, [_, cheapest now], [_, usual], [_, difference], …]
    (checked Dec 2026 against SerpApi's price insights and deals)."""
    try:
        now, usual, diff = (payload[5][i][1] for i in (1, 2, 3))
        # the three must agree, or the page's layout has changed
        return Decimal(str(usual)) if usual > 0 and abs((usual - now) - diff) <= 2 else None
    except (IndexError, KeyError, TypeError):
        return None


_page = threading.local()  # fli prices each date on its own thread, one page each
_fetch_payload = fli_dates.fetch_payload


def _remember_page(client, url):
    _page.payload = _fetch_payload(client, url)
    return _page.payload


fli_dates.fetch_payload = _remember_page


class _Search(SearchDates):
    """fli's date search, also keeping each date's usual price."""

    def __init__(self) -> None:
        super().__init__()
        self.usual: dict[date, Decimal | None] = {}

    def _price_one_date(self, filters, day, **kw):
        _page.payload = None
        out = super()._price_one_date(filters, day, **kw)
        self.usual[day.date()] = usual_price(_page.payload)
        return out


class Google:
    def __init__(self, currency: str, country: str) -> None:
        self.currency = currency
        self.country = country
        self._search = _Search()
        # Google throttles cloud IPs, so the server sends these requests (and
        # only these) through a proxy, e.g. socks5h://warp:1080.
        proxy = os.environ.get("FLIGHTS_PROXY", "").strip()
        if proxy:
            client = self._search.client
            make_session = type(client)._session

            def session():
                s = make_session(client)
                s.proxies = {"http": proxy, "https": proxy}
                return s

            client._session = session

    def date_grid(
        self, origin: str, dest: str, start: date, end: date, nights: int, max_stops: int | None = None
    ) -> list[FareResult]:
        """Cheapest round-trip price for each departure date in [start, end]."""
        end = min(end, date.today() + timedelta(days=MAX_DAYS_AHEAD - nights - 1))
        if end < start:
            return []
        label = f"{origin}->{dest} ({nights}d)"
        try:
            o, d = Airport[origin], Airport[dest]
        except KeyError as e:
            raise ProviderError(f"{label}: airport {e} unknown to Google Flights") from None
        filters = DateSearchFilters(
            trip_type=TripType.ROUND_TRIP,
            stops=MaxStops.ANY if max_stops is None else MaxStops(max_stops + 1),
            passenger_info=PassengerInfo(adults=1),
            flight_segments=[
                FlightSegment(departure_airport=[[o, 0]], arrival_airport=[[d, 0]],
                              travel_date=start.isoformat()),
                FlightSegment(departure_airport=[[d, 0]], arrival_airport=[[o, 0]],
                              travel_date=(start + timedelta(days=nights)).isoformat()),
            ],
            from_date=start.isoformat(),
            to_date=end.isoformat(),
            duration=nights,
        )
        self._search.usual = {}
        try:
            points = self._search.search(filters, currency=self.currency, country=self.country) or []
        except SearchHTTPError as e:
            if e.status_code == 429:
                raise RateLimitedError(f"{label}: rate limited") from e
            raise ProviderError(f"{label}: {e}") from e
        except Exception as e:  # fli raises many exception types
            raise ProviderError(f"{label}: {e}") from e

        out, unreadable = [], 0
        for p in points:
            try:
                dep, ret = p.date
                if p.price and p.price > 0:
                    out.append(FareResult(origin, dest, dep.date(), ret.date(),
                                          Decimal(str(p.price)), self.currency,
                                          self._search.usual.get(dep.date())))
            except (TypeError, ValueError, AttributeError):
                unreadable += 1  # response shape changed for this point
        if points and unreadable == len(points):
            raise ProviderError(f"{label}: none of {len(points)} prices could be read")
        return out
