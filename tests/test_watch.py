from datetime import datetime
from pathlib import Path

from typer.testing import CliRunner

from deals.cli import _reload_config, app, next_wake
from deals.config import load_config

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


def test_next_slot_within_window():
    now = datetime(2026, 8, 1, 9, 15)
    assert next_wake(now, 3, 6, 23) == datetime(2026, 8, 1, 12, 15)


def test_past_window_end_rolls_to_next_morning():
    now = datetime(2026, 8, 1, 21, 30)
    assert next_wake(now, 3, 6, 23) == datetime(2026, 8, 2, 6, 0)


def test_before_window_start_clamps_to_start():
    now = datetime(2026, 8, 1, 2, 0)
    assert next_wake(now, 3, 6, 23) == datetime(2026, 8, 1, 6, 0)


def test_overnight_wrap():
    now = datetime(2026, 8, 1, 22, 45)
    assert next_wake(now, 3, 6, 23) == datetime(2026, 8, 2, 6, 0)


def test_reload_config_picks_up_edits(tmp_path: Path):
    p = tmp_path / "config.toml"
    p.write_text(MINIMAL)
    last_good = load_config(p)

    p.write_text(MINIMAL.replace('airports = ["YVR"]', 'airports = ["YVR", "SEA"]'))
    cfg, cfg_path = _reload_config(p, last_good)

    assert cfg.origins.airports == ["YVR", "SEA"]
    assert cfg_path == p


def test_reload_config_keeps_last_good_on_bad_edit(tmp_path: Path, capsys):
    # saving an intermediate/invalid config.toml while watch runs must not
    # kill the daemon
    p = tmp_path / "config.toml"
    p.write_text(MINIMAL)
    last_good = load_config(p)

    p.write_text("this is not valid toml [")
    cfg, cfg_path = _reload_config(p, last_good)

    assert cfg is last_good[0]
    assert cfg_path == last_good[1]
    assert "config reload failed" in capsys.readouterr().out


def test_watch_rejects_out_of_range_hours():
    result = CliRunner().invoke(app, ["watch", "--from-hour", "24"])
    assert result.exit_code != 0


def test_watch_rejects_inverted_hours():
    result = CliRunner().invoke(app, ["watch", "--from-hour", "20", "--to-hour", "6"])
    assert result.exit_code == 1
    assert "from-hour" in result.output
