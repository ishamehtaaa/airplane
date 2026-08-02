"""Destination resolution with distance-derived haul (curated + wide lists)."""

import tomllib
from pathlib import Path

import pytest

from deals.config import Config
from deals.destinations import WIDE_LIST_PATH, curated_destinations, wide_destinations
from deals.geo import HaulResolver
from deals.store import Store

MINIMAL = {
    "origins": {"airports": ["YVR"]},
    "schedule": {
        "trip_length": {
            "short": {"min": 3, "max": 5},
            "medium": {"min": 5, "max": 8},
            "long": {"min": 10, "max": 14},
        }
    },
    "destinations": {
        "curated": [
            {"code": "LAX", "name": "Los Angeles"},
            {"code": "NRT", "name": "Tokyo"},
            {"code": "LHR", "name": "London", "haul": "short"},  # override
        ]
    },
}


def make_cfg(**over) -> Config:
    return Config.model_validate({**MINIMAL, **over})


@pytest.fixture
def resolver(tmp_path: Path):
    s = Store(tmp_path / "deals.db")
    yield HaulResolver(s, make_cfg().hauls)
    s.close()


def test_curated_hauls_derived_from_distance(resolver):
    dests = {d.code: d for d in curated_destinations(make_cfg(), resolver, "YVR")}
    assert dests["LAX"].haul == "short"
    assert dests["NRT"].haul == "long"
    assert dests["LAX"].distance_km == pytest.approx(1740, abs=60)


def test_curated_override_wins(resolver):
    dests = {d.code: d for d in curated_destinations(make_cfg(), resolver, "YVR")}
    assert dests["LHR"].haul == "short"  # config override beats ~7,580 km
    assert dests["LHR"].distance_km == pytest.approx(7580, abs=100)


def test_only_filter_unknown_code_raises(resolver):
    with pytest.raises(ValueError, match="not in curated list"):
        curated_destinations(make_cfg(), resolver, "YVR", only=["ZZZ"])


def test_only_filter_selects(resolver):
    dests = curated_destinations(make_cfg(), resolver, "YVR", only=["nrt"])
    assert [d.code for d in dests] == ["NRT"]


def test_wide_list_carries_no_haul_keys():
    with WIDE_LIST_PATH.open("rb") as f:
        entries = tomllib.load(f)["dest"]
    assert all(set(e) == {"code", "name", "region"} for e in entries)


def test_wide_destinations_derive_haul_and_region(resolver):
    dests = {d.code: d for d in wide_destinations(make_cfg(), resolver, "YVR")}
    # previously-misclassified anchors now follow distance
    assert dests["ANC"].haul == "short"  # was medium
    assert dests["DEN"].haul == "short"
    assert dests["BGI"].haul == "long"  # Caribbean, was medium
    assert dests["PTY"].haul == "long"  # now consistent with CTG
    assert dests["CTG"].haul == "long"
    assert dests["HNL"].haul == "medium"
    assert dests["LAX"].region == "north-america"


def test_wide_region_filter(resolver):
    cfg = make_cfg(wide={"regions": ["hawaii"]})
    dests = wide_destinations(cfg, resolver, "YVR")
    assert {d.region for d in dests} == {"hawaii"}
    assert {d.haul for d in dests} == {"medium"}


def test_wide_unknown_region_raises(resolver):
    cfg = make_cfg(wide={"regions": ["atlantis"]})
    with pytest.raises(ValueError, match="unknown regions"):
        wide_destinations(cfg, resolver, "YVR")
