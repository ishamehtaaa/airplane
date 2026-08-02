"""Radar tests: month windows, schedule filtering, scoring, coverage, and
parsing of the Aviasales Data API payload. No network — fake fetch callables
and an httpx MockTransport only."""

from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest

from deals.config import Config, DestinationCfg
from deals.destinations import Destination
from deals.radar import (
    API_URL,
    RadarAuthError,
    RadarCandidate,
    RadarError,
    fetch_route,
    radar_months,
    run_radar,
)
from deals.scoring import RouteBaseline

TODAY = date(2026, 8, 2)  # a Sunday

CFG = {
    "general": {"horizon_days": 200, "lead_days": 7},
    "origins": {"airports": ["YVR"]},
    "schedule": {
        "departure_weekdays": ["fri"],
        "blackout": [{"from": "2026-11-01", "to": "2026-11-30"}],
        "trip_length": {
            "short": {"min": 2, "max": 5},
            "medium": {"min": 4, "max": 8},
            "long": {"min": 10, "max": 14},
        },
    },
    "thresholds": {"max_price": {}, "below_median_pct": 25, "min_history_points": 5},
    "scan": {"keep_per_query": 2},
    "destinations": {"curated": [{"code": "NRT", "name": "Tokyo", "haul": "long"}]},
}


def make_cfg(**overrides) -> Config:
    return Config.model_validate({**CFG, **overrides})


def make_dest(code: str, haul: str = "long") -> Destination:
    return Destination(code=code, name=code, haul=haul, cfg=DestinationCfg(code=code, name=code))


def cand(depart: str, length: int, price: int, origin="YVR", dest="NRT") -> RadarCandidate:
    d = date.fromisoformat(depart)
    return RadarCandidate(
        origin=origin,
        dest=dest,
        depart_date=d,
        return_date=d + timedelta(days=length),
        trip_length=length,
        price=Decimal(price),
        currency="CAD",
    )


def fetch_from(data: dict):
    """dict keyed (origin, dest, month) -> fake fetch callable that also counts calls."""
    calls: list[tuple[str, str, str]] = []

    def fetch(origin: str, dest: str, month: str):
        calls.append((origin, dest, month))
        return data.get((origin, dest, month), [])

    fetch.calls = calls
    return fetch


# ---------------------------------------------------------------- month window


def test_radar_months_spans_lead_to_horizon():
    # 2026-08-02 +7d = 2026-08-09; +200d = 2027-02-18
    months = radar_months(TODAY, 7, 200, 12)
    assert months == ["2026-08", "2026-09", "2026-10", "2026-11", "2026-12", "2027-01", "2027-02"]


def test_radar_months_cap_and_lead_rollover():
    # lead pushes the start into September; cap trims the tail
    months = radar_months(date(2026, 8, 28), 7, 200, 3)
    assert months == ["2026-09", "2026-10", "2026-11"]


def test_radar_months_override_reaches_run_radar():
    out = run_radar(
        make_cfg(), [make_dest("NRT")], ["YVR"], TODAY, "tok", {},
        fetch=fetch_from({}), months_ahead=2, sleep=lambda s: None,
    )
    assert out.months == ["2026-08", "2026-09"]


# ---------------------------------------------------------- schedule filtering


def test_schedule_rules_filter_candidates():
    # rules: Fridays only, blackout all of Nov 2026, long haul = 10-14 days,
    # window 2026-08-09 .. 2027-02-18
    data = {
        ("YVR", "NRT", "2026-08"): [cand("2026-08-05", 10, 800)],  # before window
        ("YVR", "NRT", "2026-09"): [
            cand("2026-09-04", 10, 900),  # Friday, valid -> kept
            cand("2026-09-05", 10, 850),  # Saturday -> rejected
            cand("2026-09-04", 3, 500),   # too short for long haul -> rejected
        ],
        ("YVR", "NRT", "2026-11"): [cand("2026-11-06", 10, 700)],  # Friday but blackout
    }
    out = run_radar(
        make_cfg(), [make_dest("NRT")], ["YVR"], TODAY, "tok", {},
        fetch=fetch_from(data), sleep=lambda s: None,
    )
    assert [h.candidate.depart_date for h in out.kept] == [date(2026, 9, 4)]
    assert out.kept[0].candidate.trip_length == 10


# ----------------------------------------------------------------- scoring


def test_flags_only_candidates_that_score_as_deals():
    baselines = {("YVR", "NRT", 10): RouteBaseline(median=Decimal(1000), min=Decimal(900), points=6)}
    data = {
        ("YVR", "NRT", "2026-09"): [
            cand("2026-09-04", 10, 700),   # 30% below median -> deal
            cand("2026-09-11", 10, 900),   # only 10% below -> not a deal
        ]
    }
    out = run_radar(
        make_cfg(), [make_dest("NRT")], ["YVR"], TODAY, "tok", baselines,
        fetch=fetch_from(data), sleep=lambda s: None,
    )
    assert len(out.kept) == 2
    assert [h.candidate.price for h in out.flagged] == [Decimal(700)]
    assert out.flagged[0].score.history_pct == pytest.approx(30.0)


def test_no_baseline_and_no_cap_means_nothing_flagged():
    data = {("YVR", "NRT", "2026-09"): [cand("2026-09-04", 10, 300)]}
    out = run_radar(
        make_cfg(), [make_dest("NRT")], ["YVR"], TODAY, "tok", {},
        fetch=fetch_from(data), sleep=lambda s: None,
    )
    assert len(out.kept) == 1
    assert out.flagged == []


def test_keeps_cheapest_per_route():
    data = {
        ("YVR", "NRT", "2026-09"): [
            cand("2026-09-04", 10, 800),
            cand("2026-09-11", 10, 500),
            cand("2026-09-18", 10, 700),
            cand("2026-09-25", 10, 600),
        ]
    }
    out = run_radar(
        make_cfg(), [make_dest("NRT")], ["YVR"], TODAY, "tok", {},
        fetch=fetch_from(data), sleep=lambda s: None,
    )
    assert sorted(h.candidate.price for h in out.kept) == [Decimal(500), Decimal(600)]


# ------------------------------------------------------------ sparse coverage


def test_sparse_coverage_is_counted_not_fatal():
    dests = [make_dest("NRT"), make_dest("ICN"), make_dest("BKK")]
    data = {("YVR", "NRT", "2026-09"): [cand("2026-09-04", 10, 900)]}
    fetch = fetch_from(data)
    sleeps: list[float] = []
    out = run_radar(
        make_cfg(), dests, ["YVR"], TODAY, "tok", {}, fetch=fetch, sleep=sleeps.append
    )
    assert out.routes_total == 3
    assert out.routes_with_data == 1
    assert set(out.empty_routes) == {("YVR", "ICN"), ("YVR", "BKK")}
    # one call per (route, month), with a politeness sleep between each
    assert out.api_calls == len(fetch.calls) == 3 * len(out.months)
    assert len(sleeps) == out.api_calls - 1
    assert all(s == pytest.approx(0.2) for s in sleeps)


def test_route_error_is_recorded_and_other_routes_survive():
    def fetch(origin, dest, month):
        if dest == "ICN":
            raise RadarError("boom")
        if (dest, month) == ("NRT", "2026-09"):
            return [cand("2026-09-04", 10, 900)]
        return []

    out = run_radar(
        make_cfg(), [make_dest("ICN"), make_dest("NRT")], ["YVR"], TODAY, "tok", {},
        fetch=fetch, sleep=lambda s: None,
    )
    assert len(out.errors) == 1  # one error per route: remaining months skipped
    assert out.errors[0][0].startswith("YVR->ICN")
    assert len(out.kept) == 1


def test_auth_error_aborts_the_run():
    def fetch(origin, dest, month):
        raise RadarAuthError("bad token")

    with pytest.raises(RadarAuthError):
        run_radar(
            make_cfg(), [make_dest("NRT")], ["YVR"], TODAY, "tok", {},
            fetch=fetch, sleep=lambda s: None,
        )


# ----------------------------------------------------------- payload parsing

# Shape verified against the Aviasales Data API docs (v3 prices_for_dates):
# top-level {success, currency, data:[...]}; rows carry ISO datetimes and a
# relative aviasales.com link.
SAMPLE_PAYLOAD = {
    "success": True,
    "currency": "cad",
    "data": [
        {
            "origin": "YVR",
            "destination": "NRT",
            "origin_airport": "YVR",
            "destination_airport": "NRT",
            "price": 959,
            "airline": "AC",
            "flight_number": "3",
            "departure_at": "2026-10-06T08:35:00-07:00",
            "return_at": "2026-10-16T17:55:00+09:00",
            "transfers": 0,
            "return_transfers": 1,
            "duration": 1210,
            "duration_to": 590,
            "duration_back": 620,
            "link": "/search/YVR0610NRT16101?t=AC1759760100",
        },
        {  # null price -> skipped
            "origin": "YVR",
            "destination": "NRT",
            "price": None,
            "departure_at": "2026-10-07T08:35:00-07:00",
            "return_at": "2026-10-17T17:55:00+09:00",
        },
        {  # one-way row (no return_at) -> skipped
            "origin": "YVR",
            "destination": "NRT",
            "price": 512,
            "departure_at": "2026-10-08T09:00:00-07:00",
        },
        {  # malformed departure date -> skipped
            "origin": "YVR",
            "destination": "NRT",
            "price": 700,
            "departure_at": "not-a-date",
            "return_at": "2026-10-20T10:00:00+09:00",
        },
        {  # non-numeric price -> skipped
            "origin": "YVR",
            "destination": "NRT",
            "price": "N/A",
            "departure_at": "2026-10-01T08:00:00-07:00",
            "return_at": "2026-10-11T10:00:00+09:00",
        },
    ],
}


def client_returning(response: httpx.Response) -> httpx.Client:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["request"] = request
        return response

    client = httpx.Client(transport=httpx.MockTransport(handler))
    client.seen = seen
    return client


def test_fetch_route_parses_realistic_payload():
    client = client_returning(httpx.Response(200, json=SAMPLE_PAYLOAD))
    got = fetch_route(client, "tok", "YVR", "NRT", "2026-10", currency="cad")

    req = client.seen["request"]
    assert str(req.url).startswith(API_URL)
    assert req.headers["X-Access-Token"] == "tok"
    p = req.url.params
    assert p["origin"] == "YVR" and p["destination"] == "NRT"
    assert p["departure_at"] == "2026-10"
    assert p["one_way"] == "false" and p["direct"] == "false"
    assert p["sorting"] == "price" and p["limit"] == "1000"
    assert p["currency"] == "cad"

    assert len(got) == 1  # every malformed row skipped, not fatal
    c = got[0]
    assert c.origin == "YVR" and c.dest == "NRT"
    assert c.depart_date == date(2026, 10, 6)
    assert c.return_date == date(2026, 10, 16)
    assert c.trip_length == 10
    assert c.price == Decimal(959)
    assert c.currency == "CAD"  # normalized from the top-level "cad"
    assert c.source_link == "https://www.aviasales.com/search/YVR0610NRT16101?t=AC1759760100"


def test_fetch_route_empty_data_is_not_an_error():
    client = client_returning(httpx.Response(200, json={"success": True, "currency": "cad", "data": []}))
    assert fetch_route(client, "tok", "YVR", "NRT", "2026-10") == []


def test_fetch_route_bad_token_hints_at_env_var():
    client = client_returning(httpx.Response(401, text="Unauthorized"))
    with pytest.raises(RadarAuthError, match="TRAVELPAYOUTS_TOKEN"):
        fetch_route(client, "bad", "YVR", "NRT", "2026-10")


def test_fetch_route_api_failure_raises_radar_error():
    client = client_returning(httpx.Response(200, json={"success": False, "error": "rate limit exceeded"}))
    with pytest.raises(RadarError, match="rate limit exceeded"):
        fetch_route(client, "tok", "YVR", "NRT", "2026-10")


def test_fetch_route_http_error_raises_radar_error():
    client = client_returning(httpx.Response(500, text="oops"))
    with pytest.raises(RadarError, match="HTTP 500"):
        fetch_route(client, "tok", "YVR", "NRT", "2026-10")
