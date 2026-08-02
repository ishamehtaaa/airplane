"""CLI: haul filters, the destinations listing, config check distance display,
and currency-aware dedup wiring in _notify_new_deals."""

from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from typer.testing import CliRunner

from deals.cli import _notify_new_deals, app
from deals.config import Config
from deals.providers.base import FareResult

CONFIG = """
[general]
data_dir = "var"

[origins]
airports = ["YVR"]

[schedule]
[schedule.trip_length]
short = { min = 3, max = 5 }
medium = { min = 5, max = 8 }
long = { min = 10, max = 14 }

[destinations]
curated = [
    { code = "ANC", name = "Anchorage" },
    { code = "HNL", name = "Honolulu" },
    { code = "BGI", name = "Barbados" },
    { code = "NRT", name = "Tokyo" },
]
"""


def invoke(tmp_path: Path, *args: str, config: str = CONFIG):
    cfg = tmp_path / "config.toml"
    cfg.write_text(config)
    return CliRunner().invoke(app, [*args, "--config", str(cfg)])


def test_destinations_lists_distance_and_haul(tmp_path):
    r = invoke(tmp_path, "destinations")
    assert r.exit_code == 0
    lines = {line.split("│")[1].strip(): line for line in r.output.splitlines() if "│" in line}
    assert "short" in lines["ANC"] and "2," in lines["ANC"]  # ~2,150 km
    assert "medium" in lines["HNL"]
    assert "long" in lines["BGI"]  # Caribbean is farther than Europe
    assert "long" in lines["NRT"]


def test_destinations_haul_filter(tmp_path):
    r = invoke(tmp_path, "destinations", "--haul", "long")
    assert r.exit_code == 0
    assert "BGI" in r.output and "NRT" in r.output
    assert "ANC" not in r.output and "HNL" not in r.output


def test_destinations_wide_shows_regions(tmp_path):
    r = invoke(tmp_path, "destinations", "--wide", "--haul", "short")
    assert r.exit_code == 0
    assert "north-america" in r.output
    assert "DEN" in r.output and "ANC" in r.output
    assert "BGI" not in r.output


def test_bad_haul_rejected(tmp_path):
    r = invoke(tmp_path, "destinations", "--haul", "hyper")
    assert r.exit_code == 1
    assert "haul" in r.output


def test_scan_dry_run_haul_filter(tmp_path):
    r = invoke(tmp_path, "scan", "--dry-run", "--haul", "short")
    assert r.exit_code == 0
    assert "YVR->ANC" in r.output
    assert "BGI" not in r.output and "NRT" not in r.output


def test_haul_override_wins_in_listing(tmp_path):
    config = CONFIG.replace(
        '{ code = "NRT", name = "Tokyo" }',
        '{ code = "NRT", name = "Tokyo", haul = "medium" }',
    )
    r = invoke(tmp_path, "destinations", config=config)
    assert r.exit_code == 0
    nrt = next(line for line in r.output.splitlines() if "NRT" in line)
    assert "medium" in nrt and "override" in nrt


def test_config_check_shows_distance_and_haul(tmp_path):
    r = invoke(tmp_path, "config", "check")
    assert r.exit_code == 0
    anc = next(line for line in r.output.splitlines() if "ANC" in line)
    assert "km" in anc and "short" in anc


def test_config_check_fails_loudly_on_unknown_code(tmp_path):
    config = CONFIG.replace('{ code = "NRT", name = "Tokyo" }', '{ code = "QZX", name = "Nowhere" }')
    r = invoke(tmp_path, "config", "check", config=config)
    assert r.exit_code == 1
    assert "QZX" in r.output and "airports table" in r.output


# -- _notify_new_deals: currency-aware dedup + half-up cents ------------------


class RecordingStore:
    def __init__(self):
        self.is_new_args: list[tuple] = []
        self.marked: list[tuple] = []

    def prune_notified(self):
        pass

    def is_new_deal(self, *args):
        self.is_new_args.append(args)
        return True

    def mark_notified(self, *args):
        self.marked.append(args)


def outcome_with_fare(price: Decimal):
    fare = FareResult(
        origin="YVR",
        dest="LAX",
        depart_date=date(2026, 10, 1),
        return_date=date(2026, 10, 5),
        price=price,
        currency="CAD",
    )
    query = SimpleNamespace(dest=SimpleNamespace(name="Los Angeles"), haul="short")
    return SimpleNamespace(fares=[SimpleNamespace(fare=fare, query=query)])


def test_notify_passes_currency_and_rounds_cents_half_up(tmp_path, monkeypatch):
    from deals import notify as notify_mod

    class OkNotifier:
        channel = "fake"

        def send(self, text):
            return notify_mod.NotifyResult("fake", True, "")

    monkeypatch.setattr(notify_mod, "make_notifiers", lambda cfg: [OkNotifier()])
    cfg = Config.model_validate(
        {
            "origins": {"airports": ["YVR"]},
            "schedule": {
                "trip_length": {
                    "short": {"min": 3, "max": 5},
                    "medium": {"min": 5, "max": 8},
                    "long": {"min": 10, "max": 14},
                }
            },
            "destinations": {"curated": [{"code": "LAX", "name": "Los Angeles"}]},
            "thresholds": {"max_price": {"short": 500}},
        }
    )
    store = RecordingStore()

    # 123.455 * 100 = 12345.5 -> 12346 half-up (int() truncation gave 12345)
    _notify_new_deals(cfg, store, outcome_with_fare(Decimal("123.455")), {})

    (args,) = store.is_new_args
    assert args[4] == 12346
    assert args[6] == "CAD"  # currency reaches the dedup check
    (marked,) = store.marked
    assert marked[4] == 12346 and marked[5] == "CAD"  # and the notified record
