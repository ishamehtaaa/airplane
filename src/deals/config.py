"""Settings: config.toml (scanner settings, in git) plus <data_dir>/settings.json
(your places, trips and limits, edited on the website's /flights/settings)."""

from __future__ import annotations

import json
import os
import threading
import tomllib
from datetime import date, timedelta
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

HAUL_CLASSES = ("short", "medium", "long")
# Sections that live in settings.json rather than config.toml:
EDITABLE = ("destinations", "travel_windows", "thresholds", "dashboard", "stays")
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config.toml"


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Range(Model):
    min: int = Field(ge=0, le=365)
    max: int = Field(ge=0, le=365)

    @model_validator(mode="after")
    def _ordered(self) -> "Range":
        if self.min > self.max:
            raise ValueError(f"min {self.min} > max {self.max}")
        return self


def _hauls_only(v: dict) -> dict:
    unknown = set(v) - set(HAUL_CLASSES)
    if unknown:
        raise ValueError(f"keys must be from {HAUL_CLASSES}, got {sorted(unknown)}")
    return v


class GeneralCfg(Model):
    currency: str = "CAD"
    country: str = "CA"
    origins: list[str] = ["YVR"]  # the first one decides hauls and is used for explore
    horizon_days: int = Field(default=330, ge=14, le=330)
    lead_days: int = Field(default=7, ge=0, le=60)
    data_dir: str = "var"


class HaulsCfg(Model):
    """Haul by great-circle distance: short <= short_max_km < medium <= medium_max_km < long."""

    short_max_km: float = Field(default=2800, gt=0)
    medium_max_km: float = Field(default=5500, gt=0)


class ScanCfg(Model):
    delay_seconds: tuple[float, float] = (2.0, 4.0)  # jitter between Google requests
    # Wall-clock budget per scan; queries still pending are skipped until next scan. 0 = none.
    max_minutes: float = Field(default=30, ge=0)
    # Saving settings on the website starts a scan, at most this often:
    min_gap_minutes: float = Field(default=30, ge=0)


# --- edited on the website (settings.json) -----------------------------------


class Place(BaseModel):
    # "ignore": older settings.json files carry per-place fields that no longer exist
    model_config = ConfigDict(extra="ignore")
    code: str
    name: str
    haul: str | None = None  # overrides the distance-derived haul

    @field_validator("code")
    @classmethod
    def _iata(cls, v: str) -> str:
        if len(v) != 3 or not v.isalpha() or not v.isupper():
            raise ValueError(f"{v!r} is not a 3-letter IATA code")
        return v

    @field_validator("haul")
    @classmethod
    def _haul(cls, v: str | None) -> str | None:
        if v is not None and v not in HAUL_CLASSES:
            raise ValueError(f"haul must be one of {HAUL_CLASSES}, got {v!r}")
        return v


class DestinationsCfg(Model):
    curated: list[Place] = []

    @model_validator(mode="after")
    def _unique(self) -> "DestinationsCfg":
        codes = [d.code for d in self.curated]
        dupes = {c for c in codes if codes.count(c) > 1}
        if dupes:
            raise ValueError(f"duplicate places: {sorted(dupes)}")
        return self


class ThresholdsCfg(Model):
    max_price: dict[str, float] = {}  # per haul
    below_median_pct: float = Field(default=25, ge=1, le=90)
    min_history_points: int = Field(default=5, ge=2)  # scan days before the median counts
    # With enough history, a fare under max_price is only a deal if it isn't
    # above the route's usual price.
    abs_requires_history_ok: bool = True

    _h = field_validator("max_price")(_hauls_only)


class DashboardCfg(Model):
    """Limits for the website's flights page."""

    sweet_spot: dict[str, Range] = {  # days before departure when fares tend to be lowest
        "short": Range(min=21, max=75),
        "medium": Range(min=45, max=120),
        "long": Range(min=60, max=210),
    }
    stale_after_hours: float = Field(default=12, gt=0)
    min_change: float = Field(default=1, ge=0)
    lowest_after_scans: int = Field(default=3, ge=2)  # unused: the page stopped showing "lowest"

    _h = field_validator("sweet_spot")(_hauls_only)


class StaysCfg(Model):
    """Hotels and vacation rentals for your trips (SerpApi Google Hotels)."""

    enabled: bool = True
    guests: int = Field(default=2, ge=1, le=6)
    refresh_days: int = Field(default=3, ge=1, le=30)  # search a trip's place again after this long
    monthly_searches: int = Field(default=240, ge=0, le=100_000)  # SerpApi's free plan is 250


class TravelWindow(Model):
    name: str = Field(min_length=1)
    depart: date
    return_on: date
    destinations: list[str] = Field(min_length=1)
    max_stops: int = Field(default=1, ge=0, le=2)
    flex_days: int = Field(default=3, ge=0, le=7)  # also price departures this many days either side
    pto: list[date] = []
    wfh: list[date] = []

    @model_validator(mode="after")
    def _valid(self) -> "TravelWindow":
        if not 1 <= (self.return_on - self.depart).days <= 60:
            raise ValueError("travel window must span 1–60 nights")
        if len(set(self.destinations)) != len(self.destinations):
            raise ValueError("travel window destinations must be unique")
        days = self.pto + self.wfh
        if len(set(days)) != len(days):
            raise ValueError("travel window PTO and WFH dates must be distinct")
        if any(not self.depart <= d <= self.return_on for d in days):
            raise ValueError("travel window PTO and WFH dates must be inside the window")
        return self

    @property
    def nights(self) -> int:
        return (self.return_on - self.depart).days


class Config(Model):
    general: GeneralCfg = GeneralCfg()
    trip_length: dict[str, Range]  # nights per haul, for fares found by explore
    hauls: HaulsCfg = HaulsCfg()
    scan: ScanCfg = ScanCfg()
    destinations: DestinationsCfg = DestinationsCfg()
    travel_windows: list[TravelWindow] = []
    thresholds: ThresholdsCfg = ThresholdsCfg()
    dashboard: DashboardCfg = DashboardCfg()
    stays: StaysCfg = StaysCfg()

    @field_validator("trip_length")
    @classmethod
    def _all_hauls(cls, v: dict[str, Range]) -> dict[str, Range]:
        if set(v) != set(HAUL_CLASSES):
            raise ValueError(f"trip_length needs exactly {HAUL_CLASSES}")
        return v

    @model_validator(mode="after")
    def _windows(self) -> "Config":
        known = {d.code for d in self.destinations.curated}
        windows = sorted(self.travel_windows, key=lambda w: w.depart)
        for w in windows:
            unknown = set(w.destinations) - known
            if unknown:
                raise ValueError(f"{w.name}: add {sorted(unknown)} to your places first")
        for a, b in zip(windows, windows[1:]):
            if a.return_on >= b.depart:
                raise ValueError(f"travel windows overlap: {a.name} and {b.name}")
        return self

    def trip_departures(self, w: TravelWindow, today: date) -> tuple[date, date] | None:
        """First and last departure to price for a trip (its dates and the flex
        days around them); None while it's too soon or too far off to price."""
        earliest = today + timedelta(days=self.general.lead_days)
        latest = today + timedelta(days=self.general.horizon_days)
        start = max(earliest, w.depart - timedelta(days=w.flex_days))
        if w.depart < earliest or start + timedelta(days=w.nights) > latest:
            return None
        return start, w.depart + timedelta(days=w.flex_days)

    def data_dir(self, config_path: Path) -> Path:
        return config_path.parent / self.general.data_dir  # an absolute data_dir wins


def load_env_file(path: Path) -> None:
    """KEY=VALUE lines from .env into os.environ; real env vars win."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        key = key.strip()
        if not sep or not key or key.startswith("#"):
            continue
        value = value.split(" #")[0].strip().strip("'\"")
        if value:
            os.environ.setdefault(key, value)


_write_lock = threading.Lock()


def _read(path: Path | None) -> tuple[dict, Path, Path]:
    path = path or DEFAULT_CONFIG_PATH
    with path.open("rb") as f:
        raw = tomllib.load(f)
    data_dir = path.parent / raw.get("general", {}).get("data_dir", "var")  # as Config.data_dir
    return raw, path, data_dir / "settings.json"


def _saved(settings_path: Path) -> dict:
    if not settings_path.exists():
        return {}
    saved = json.loads(settings_path.read_text(encoding="utf-8"))
    return {k: v for k, v in saved.items() if k in EDITABLE}


def load_config(path: Path | None = None) -> tuple[Config, Path]:
    raw, path, settings_path = _read(path)
    return Config.model_validate(raw | _saved(settings_path)), path


def editable_settings(cfg: Config) -> dict:
    return cfg.model_dump(mode="json", include=set(EDITABLE))


def save_settings(new: dict, path: Path | None = None) -> Config:
    """Validate edited settings against the full config and save them.
    Raises pydantic.ValidationError (nothing saved) when they don't fit."""
    raw, path, settings_path = _read(path)
    with _write_lock:
        merged = _saved(settings_path) | {k: v for k, v in new.items() if k in EDITABLE}
        cfg = Config.model_validate(raw | merged)
        write_atomic(settings_path, json.dumps(editable_settings(cfg), indent=2, ensure_ascii=False))
    return cfg


def write_atomic(path: Path, text: str) -> None:
    """Write-then-rename, so a reader never sees a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
