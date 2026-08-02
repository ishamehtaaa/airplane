"""Geo: haversine distances, band classification, HaulResolver behavior."""

from pathlib import Path

import pytest

from deals.config import HaulsCfg
from deals.geo import HaulResolver, classify_haul, haversine_km
from deals.store import Store

YVR = (49.1939, -123.184)
LHR = (51.4706, -0.461941)
DEN = (39.8617, -104.673)


def test_haversine_known_distances():
    assert haversine_km(*YVR, *LHR) == pytest.approx(7580, abs=100)
    assert haversine_km(*YVR, *DEN) == pytest.approx(1770, abs=60)
    assert haversine_km(*YVR, *YVR) == 0


def test_classify_band_boundaries():
    hauls = HaulsCfg()  # short <= 2800 < medium <= 5500 < long
    assert classify_haul(0, hauls) == "short"
    assert classify_haul(2800, hauls) == "short"
    assert classify_haul(2800.1, hauls) == "medium"
    assert classify_haul(5500, hauls) == "medium"
    assert classify_haul(5500.1, hauls) == "long"


def test_classify_respects_custom_bands():
    hauls = HaulsCfg(short_max_km=1000, medium_max_km=2000)
    assert classify_haul(1500, hauls) == "medium"
    assert classify_haul(2500, hauls) == "long"


@pytest.fixture
def resolver(tmp_path: Path):
    s = Store(tmp_path / "deals.db")
    yield HaulResolver(s, HaulsCfg())
    s.close()


def test_sanity_anchors_from_yvr(resolver):
    # near: Denver ~1,770 km, Anchorage ~2,150 km
    assert resolver.haul("YVR", "DEN") == "short"
    assert resolver.haul("YVR", "ANC") == "short"
    # medium: Hawaii ~4,350 km, Mexico ~3,900 km
    assert resolver.haul("YVR", "HNL") == "medium"
    assert resolver.haul("YVR", "MEX") == "medium"
    # long: Caribbean 6,500-7,300 km, Europe, Asia
    assert resolver.haul("YVR", "BGI") == "long"
    assert resolver.haul("YVR", "LHR") == "long"
    assert resolver.haul("YVR", "NRT") == "long"


def test_override_wins_over_distance(resolver):
    assert resolver.haul("YVR", "LHR", override="short") == "short"


def test_missing_code_falls_back_to_medium(resolver):
    assert resolver.haul("YVR", "QZX") == "medium"
    assert resolver.missing == {"QZX"}
    # a known pair afterwards is unaffected
    assert resolver.haul("YVR", "LHR") == "long"


def test_distance_km_none_for_missing(resolver):
    assert resolver.distance_km("YVR", "QZX") is None
    assert resolver.distance_km("YVR", "LHR") == pytest.approx(7580, abs=100)
