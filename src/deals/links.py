"""Booking deep links: Google Flights (reliable q= form) and best-effort Costco."""

from __future__ import annotations

from datetime import date
from urllib.parse import quote_plus

from .providers.base import FareResult


def google_flights_link(
    origin: str,
    dest: str,
    depart: date,
    ret: date,
    currency: str = "CAD",
    country: str = "CA",
) -> str:
    q = f"Flights from {origin} to {dest} on {depart.isoformat()} returning {ret.isoformat()}"
    return (
        f"https://www.google.com/travel/flights?q={quote_plus(q)}"
        f"&curr={currency}&gl={country}"
    )


def fare_link(fare: FareResult, country: str = "CA") -> str:
    return google_flights_link(
        fare.origin, fare.dest, fare.depart_date, fare.return_date, fare.currency, country
    )


# Destinations Costco Travel (Canada) actually packages, mapped to their site's
# market names. Costco's search is JS-driven behind bot protection, so these are
# landing-page links for a manual look — labeled best-effort in the UI.
COSTCO_MARKETS: dict[str, str] = {
    "HNL": "Hawaii: Oahu",
    "OGG": "Hawaii: Maui",
    "KOA": "Hawaii: Big Island",
    "LIH": "Hawaii: Kauai",
    "CUN": "Mexico: Cancun",
    "PVR": "Mexico: Puerto Vallarta",
    "SJD": "Mexico: Los Cabos",
    "MBJ": "Caribbean: Jamaica",
    "PUJ": "Caribbean: Punta Cana",
    "NAS": "Caribbean: Bahamas",
    "AUA": "Caribbean: Aruba",
    "SJU": "Caribbean: Puerto Rico",
    "LAS": "Las Vegas",
    "MCO": "Orlando",
    "LIR": "Costa Rica",
}


def costco_link(dest_code: str) -> str | None:
    if dest_code not in COSTCO_MARKETS:
        return None
    return "https://www.costcotravel.ca/Vacation-Packages/"
