import os
from pathlib import Path

import pytest

from deals.config import DEFAULT_CONFIG_PATH, load_config, load_env_file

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


def test_hauls_defaults(tmp_path):
    cfg, _ = write_and_load(tmp_path, MINIMAL)
    assert cfg.hauls.short_max_km == 2800
    assert cfg.hauls.medium_max_km == 5500


def test_hauls_band_order_enforced(tmp_path):
    body = MINIMAL + "\n[hauls]\nshort_max_km = 6000\nmedium_max_km = 5500\n"
    with pytest.raises(Exception, match="short_max_km"):
        write_and_load(tmp_path, body)


def fake_environ(monkeypatch, **initial: str) -> dict[str, str]:
    """Swap os.environ for a plain dict so tests can't leak env vars,
    even when an assert fails."""
    env = dict(initial)
    monkeypatch.setattr(os, "environ", env)
    return env


def test_load_env_file_sets_missing_vars_only(tmp_path, monkeypatch):
    env = fake_environ(monkeypatch, EXISTING_VAR="from-env")
    envfile = tmp_path / ".env"
    envfile.write_text(
        "# comment\n"
        "\n"
        "NEW_VAR=hello\n"
        'QUOTED_VAR="secret value"\n'
        "EXISTING_VAR=from-file\n"
        "not a kv line\n"
    )

    load_env_file(envfile)

    assert env["NEW_VAR"] == "hello"
    assert env["QUOTED_VAR"] == "secret value"
    assert env["EXISTING_VAR"] == "from-env"  # real env wins


def test_load_env_file_skips_empty_values(tmp_path, monkeypatch):
    # .env.example ships `TRAVELPAYOUTS_TOKEN=` blank; call sites use
    # os.environ.get(KEY, cfg_fallback), so setting "" would shadow a token
    # configured in config.toml
    env = fake_environ(monkeypatch)
    envfile = tmp_path / ".env"
    envfile.write_text('TRAVELPAYOUTS_TOKEN=\nEMPTY_QUOTED=""\nREAL=x\n')

    load_env_file(envfile)

    assert "TRAVELPAYOUTS_TOKEN" not in env
    assert "EMPTY_QUOTED" not in env
    assert env["REAL"] == "x"


def test_load_env_file_strips_export_prefix(tmp_path, monkeypatch):
    env = fake_environ(monkeypatch)
    (tmp_path / ".env").write_text("export TOKEN=abc\n")

    load_env_file(tmp_path / ".env")

    assert env == {"TOKEN": "abc"}  # not a var literally named "export TOKEN"


def test_load_env_file_strips_inline_comments(tmp_path, monkeypatch):
    env = fake_environ(monkeypatch)
    (tmp_path / ".env").write_text(
        "TOKEN=abc # prod token\n"
        'QUOTED="abc # not a comment"\n'
        "HASH_VALUE=pass#word\n"
    )

    load_env_file(tmp_path / ".env")

    assert env["TOKEN"] == "abc"
    assert env["QUOTED"] == "abc # not a comment"
    assert env["HASH_VALUE"] == "pass#word"  # embedded # is not a comment


def test_load_env_file_skips_keys_with_whitespace(tmp_path, monkeypatch):
    env = fake_environ(monkeypatch)
    (tmp_path / ".env").write_text("BAD KEY=x\nGOOD=y\n")

    load_env_file(tmp_path / ".env")

    assert env == {"GOOD": "y"}


def test_load_env_file_missing_file_is_noop(tmp_path):
    load_env_file(tmp_path / "nope.env")  # must not raise


def test_cli_load_reads_env_next_to_config(tmp_path, monkeypatch):
    # `deals scan --config /srv/deals/config.toml` must read /srv/deals/.env,
    # not the repo-root one
    from deals.cli import _load

    env = fake_environ(monkeypatch)
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(MINIMAL)
    (tmp_path / ".env").write_text("ADJACENT_TOKEN=abc\n")

    cfg, cfg_path = _load(cfg_file)

    assert cfg_path == cfg_file
    assert env["ADJACENT_TOKEN"] == "abc"
