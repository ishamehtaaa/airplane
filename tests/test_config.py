from pathlib import Path

import pytest

from deals.config import DEFAULT_CONFIG_PATH, load_config

MINIMAL = """
[origins]
airports = ["YVR"]

[schedule]
[schedule.trip_length]
short = { min = 3, max = 5 }
medium = { min = 5, max = 8 }
long = { min = 10, max = 14 }

[destinations]
curated = [{ code = "LAX", name = "Los Angeles" }]
"""


def write_and_load(tmp_path: Path, body: str):
    p = tmp_path / "config.toml"
    p.write_text(body)
    return load_config(p)


def test_minimal_config_loads(tmp_path):
    cfg, _ = write_and_load(tmp_path, MINIMAL)
    assert cfg.general.currency == "CAD"
    assert cfg.origins.default == ["YVR"]  # defaults to all airports
    assert cfg.destinations.curated[0].code == "LAX"


def test_repo_config_is_valid():
    # the user edits config.toml freely — just prove it still validates
    cfg, _ = load_config(DEFAULT_CONFIG_PATH)
    assert cfg.origins.airports
    assert cfg.destinations.curated


def test_bad_iata_rejected(tmp_path):
    with pytest.raises(Exception, match="IATA"):
        write_and_load(tmp_path, MINIMAL.replace('"LAX"', '"la"'))


def test_bad_weekday_rejected(tmp_path):
    body = MINIMAL.replace("[schedule]", '[schedule]\ndeparture_weekdays = ["thursday"]')
    with pytest.raises(Exception, match="weekday"):
        write_and_load(tmp_path, body)


def test_blackout_range_order_enforced(tmp_path):
    body = MINIMAL.replace(
        "[schedule]",
        '[schedule]\nblackout = [{ from = "2026-10-10", to = "2026-10-01" }]',
    )
    with pytest.raises(Exception, match="after"):
        write_and_load(tmp_path, body)


def test_default_origins_must_be_subset(tmp_path):
    body = MINIMAL.replace('airports = ["YVR"]', 'airports = ["YVR"]\ndefault = ["SEA"]')
    with pytest.raises(Exception, match="not in origins"):
        write_and_load(tmp_path, body)


def test_trip_length_missing_haul_rejected(tmp_path):
    body = MINIMAL.replace("long = { min = 10, max = 14 }\n", "")
    with pytest.raises(Exception, match="missing haul"):
        write_and_load(tmp_path, body)
