"""Google Flights via the `fli` library (pip package `flights`).

This is the ONLY module allowed to import fli. Everything it returns is
normalized into FareResult so the rest of the app never sees fli types.
"""

from __future__ import annotations

import os
from datetime import date, timedelta
from decimal import Decimal

from fli.models import (
    Airport,
    DateSearchFilters,
    FlightSegment,
    MaxStops,
    PassengerInfo,
    TripType,
)
from fli.search import SearchDates
from fli.search.exceptions import SearchHTTPError

from .base import FareResult, ProviderError, RateLimitedError

# Google Flights prices round trips whose return is at most ~330 days out
# (checked Dec 2026: return at +330 priced, +334 empty).
MAX_DAYS_AHEAD = 331

# Google throttles cloud-server IPs, so on the server Google Flights requests go
# through a proxy (e.g. socks5h://warp:1080, Cloudflare WARP).
# A dedicated variable rather than HTTPS_PROXY: only these requests use it, and
# Telegram/feeds/radar (httpx, which can't speak SOCKS without extras) don't.
PROXY_ENV = "FLIGHTS_PROXY"


def _route_through_proxy(client, proxy: str) -> None:
    """Make fli's shared client open every per-thread session via `proxy`."""
    if getattr(client, "_deals_proxy", None) == proxy:
        return
    make_session = type(client)._session

    def session():
        s = make_session(client)
        s.proxies = {"http": proxy, "https": proxy}
        return s

    client._session = session
    client._deals_proxy = proxy


class FliProvider:
    name = "fli"

    def __init__(self, currency: str = "CAD", country: str = "CA") -> None:
        self.currency = currency
        self.country = country
        self._client = SearchDates()
        proxy = os.environ.get(PROXY_ENV, "").strip()
        if proxy:
            _route_through_proxy(self._client.client, proxy)

    def _airport(self, code: str) -> Airport:
        try:
            return Airport[code]
        except KeyError:
            raise ProviderError(f"airport {code!r} not known to Google Flights") from None

    def search_date_grid(
        self,
        origin: str,
        dest: str,
        window_start: date,
        window_end: date,
        trip_length_days: int,
        *,
        max_stops: int | None = None,
    ) -> list[FareResult]:
        max_end = date.today() + timedelta(days=MAX_DAYS_AHEAD - trip_length_days - 1)
        window_end = min(window_end, max_end)
        if window_end < window_start:
            return []

        origin_ap = self._airport(origin)
        dest_ap = self._airport(dest)
        filters = DateSearchFilters(
            trip_type=TripType.ROUND_TRIP,
            stops=MaxStops.ANY if max_stops is None else MaxStops(max_stops + 1),
            passenger_info=PassengerInfo(adults=1),
            flight_segments=[
                FlightSegment(
                    departure_airport=[[origin_ap, 0]],
                    arrival_airport=[[dest_ap, 0]],
                    travel_date=window_start.isoformat(),
                ),
                FlightSegment(
                    departure_airport=[[dest_ap, 0]],
                    arrival_airport=[[origin_ap, 0]],
                    travel_date=(window_start + timedelta(days=trip_length_days)).isoformat(),
                ),
            ],
            from_date=window_start.isoformat(),
            to_date=window_end.isoformat(),
            duration=trip_length_days,
        )

        try:
            points = self._client.search(
                filters, currency=self.currency, country=self.country
            )
        except SearchHTTPError as e:
            if e.status_code == 429:
                raise RateLimitedError(f"{origin}->{dest} ({trip_length_days}d): rate limited") from e
            raise ProviderError(f"{origin}->{dest} ({trip_length_days}d): {e}") from e
        except Exception as e:  # fli raises a zoo of exception types; contain them all
            raise ProviderError(f"{origin}->{dest} ({trip_length_days}d): {e}") from e

        points = points or []
        results: list[FareResult] = []
        malformed = 0
        for dp in points:
            try:
                depart_dt, return_dt = dp.date  # round-trip grid: (depart, return) datetimes
                if dp.price is None or dp.price <= 0:
                    continue
                results.append(
                    FareResult(
                        origin=origin,
                        dest=dest,
                        depart_date=depart_dt.date(),
                        return_date=return_dt.date(),
                        price=Decimal(str(dp.price)),
                        currency=self.currency,
                    )
                )
            except Exception:  # fli response shape changed: skip the bad point
                malformed += 1
        if malformed and malformed == len(points):
            raise ProviderError(
                f"{origin}->{dest} ({trip_length_days}d): "
                f"all {malformed} datapoints malformed"
            )
        return results
