"""Load and validate config.toml into typed models."""

from __future__ import annotations

import os
import re
import tomllib
from datetime import date
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

WEEKDAY_NAMES = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
HAUL_CLASSES = ("short", "medium", "long")
STATUS_LEVELS = ("book", "watch", "soon", "closed", "none")


def _parse_weekdays(names: list[str]) -> list[str]:
    for n in names:
        if n.lower() not in WEEKDAY_NAMES:
            raise ValueError(f"unknown weekday {n!r}; use {'/'.join(WEEKDAY_NAMES)}")
    return [n.lower() for n in names]


class TripLength(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min: int = Field(ge=1, le=60)
    max: int = Field(ge=1, le=60)

    @model_validator(mode="after")
    def _ordered(self) -> "TripLength":
        if self.min > self.max:
            raise ValueError(f"trip_length min {self.min} > max {self.max}")
        return self


class BlackoutRange(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    start: date = Field(alias="from")
    end: date = Field(alias="to")

    @model_validator(mode="after")
    def _ordered(self) -> "BlackoutRange":
        if self.start > self.end:
            raise ValueError(f"blackout from {self.start} is after to {self.end}")
        return self


class GeneralCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    currency: str = "CAD"
    country: str = "CA"
    horizon_days: int = Field(default=330, ge=14, le=330)
    lead_days: int = Field(default=7, ge=0, le=60)
    data_dir: str = "var"


class OriginsCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    airports: list[str] = Field(min_length=1)
    default: list[str] = []

    @field_validator("airports", "default")
    @classmethod
    def _iata(cls, v: list[str]) -> list[str]:
        for code in v:
            if len(code) != 3 or not code.isalpha() or not code.isupper():
                raise ValueError(f"{code!r} is not a 3-letter IATA code")
        return v

    @model_validator(mode="after")
    def _default_subset(self) -> "OriginsCfg":
        unknown = set(self.default) - set(self.airports)
        if unknown:
            raise ValueError(f"origins.default contains airports not in origins.airports: {sorted(unknown)}")
        if not self.default:
            self.default = list(self.airports)
        return self


class ScheduleCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    departure_weekdays: list[str] = []  # empty = any day
    return_weekdays: list[str] = []
    blackout: list[BlackoutRange] = []
    trip_length: dict[str, TripLength]

    _wd = field_validator("departure_weekdays", "return_weekdays")(_parse_weekdays)

    @field_validator("trip_length")
    @classmethod
    def _hauls(cls, v: dict[str, TripLength]) -> dict[str, TripLength]:
        unknown = set(v) - set(HAUL_CLASSES)
        if unknown:
            raise ValueError(f"trip_length keys must be one of {HAUL_CLASSES}, got {sorted(unknown)}")
        missing = set(HAUL_CLASSES) - set(v)
        if missing:
            raise ValueError(f"trip_length missing haul classes: {sorted(missing)}")
        return v


class HaulsCfg(BaseModel):
    """Distance bands (km) for derived haul: short <= short_max_km < medium <= medium_max_km < long."""

    model_config = ConfigDict(extra="forbid")
    short_max_km: float = Field(default=2800, gt=0)
    medium_max_km: float = Field(default=5500, gt=0)

    @model_validator(mode="after")
    def _ordered(self) -> "HaulsCfg":
        if self.short_max_km >= self.medium_max_km:
            raise ValueError(
                f"hauls.short_max_km {self.short_max_km} must be < medium_max_km {self.medium_max_km}"
            )
        return self


class ThresholdsCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_price: dict[str, float] = {}
    below_median_pct: float = Field(default=25, ge=1, le=90)
    # Distinct scan days of history required per route+trip-length before the
    # median comparison applies:
    min_history_points: int = Field(default=5, ge=2)
    # When a route has enough history, a fare under the absolute cap only counts
    # as a deal if it is not above the historical median (history_pct >= 0);
    # without history the cap works as before. Set False for cap-only behavior.
    abs_requires_history_ok: bool = True

    @field_validator("max_price")
    @classmethod
    def _hauls(cls, v: dict[str, float]) -> dict[str, float]:
        unknown = set(v) - set(HAUL_CLASSES)
        if unknown:
            raise ValueError(f"max_price keys must be one of {HAUL_CLASSES}, got {sorted(unknown)}")
        return v


class DelayRange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min: float = Field(ge=0)
    max: float = Field(ge=0)

    @model_validator(mode="after")
    def _ordered(self) -> "DelayRange":
        if self.min > self.max:
            raise ValueError("delay_seconds min > max")
        return self


class ScanCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    delay_seconds: DelayRange = DelayRange(min=0.8, max=2.0)
    cache_ttl_hours: float = Field(default=6, ge=0)
    max_queries: int = Field(default=250, ge=1)
    keep_per_query: int = Field(default=2, ge=1, le=10)
    # concurrent query threads; fli rate-limits globally at 10 req/s regardless
    workers: int = Field(default=4, ge=1, le=8)
    # wall-clock budget per scan; queries still pending when it expires are
    # abandoned and reported as failures (they retry next scan). 0 = no limit.
    max_minutes: float = Field(default=30, ge=0)
    # Saving settings from the website starts a scan, but no sooner than this
    # many minutes after the previous one started:
    min_gap_minutes: float = Field(default=30, ge=0)


class DestinationCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str
    name: str
    haul: str | None = None
    trip_length: TripLength | None = None
    departure_weekdays: list[str] | None = None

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

    @field_validator("departure_weekdays")
    @classmethod
    def _wd(cls, v: list[str] | None) -> list[str] | None:
        return None if v is None else _parse_weekdays(v)


class DestinationsCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    curated: list[DestinationCfg] = []

    @model_validator(mode="after")
    def _unique(self) -> "DestinationsCfg":
        codes = [d.code for d in self.curated]
        dupes = {c for c in codes if codes.count(c) > 1}
        if dupes:
            raise ValueError(f"duplicate curated destinations: {sorted(dupes)}")
        return self


class NotifyCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Telegram: token from @BotFather, chat id from api.telegram.org/bot<t>/getUpdates.
    # Env vars TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID override (preferred for the token).
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    # Re-notify an already-seen deal only if its price drops by at least this %
    # (0 = re-notify on any price drop; equal prices never re-notify):
    renotify_drop_pct: float = Field(default=5.0, ge=0, le=90)
    # Deals per notification message (extras roll into follow-up messages):
    max_lines: int = Field(default=8, ge=1, le=25)


class RadarCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Travelpayouts/Aviasales Data API token — prefer the TRAVELPAYOUTS_TOKEN
    # env var over storing it here (a free travelpayouts.com account provides one).
    token: str = ""
    # Calendar months of cached prices to sweep, starting at general.lead_days:
    months_ahead: int = Field(default=6, ge=1, le=12)


class WideCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    regions: list[str] = []  # empty = all regions
    trip_lengths_per_dest: int = Field(default=1, ge=1, le=3)
    origins: list[str] = []  # empty = origins.default


class FeedSource(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    url: str

    @field_validator("url")
    @classmethod
    def _http(cls, v: str) -> str:
        if not v.startswith("http"):
            raise ValueError(f"feed url must start with http(s)://, got {v!r}")
        return v


class FeedsCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Deal-blog RSS/Atom feeds polled by `deals feeds` and every `deals watch` loop:
    sources: list[FeedSource] = []
    # Case-insensitive substring filters over title+summary; empty include = keep
    # everything, exclude always wins:
    include: list[str] = []
    exclude: list[str] = []


class DayRange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min: int = Field(ge=0, le=365)
    max: int = Field(ge=0, le=365)

    @model_validator(mode="after")
    def _ordered(self) -> "DayRange":
        if self.min > self.max:
            raise ValueError(f"day range min {self.min} > max {self.max}")
        return self


class DashboardCfg(BaseModel):
    """Limits for var/dashboard.json and the website's flights page."""

    model_config = ConfigDict(extra="forbid")
    # Days before departure when round-trip fares tend to be lowest, per haul:
    sweet_spot: dict[str, DayRange] = {
        "short": DayRange(min=21, max=75),
        "medium": DayRange(min=45, max=120),
        "long": DayRange(min=60, max=210),
    }
    # Mark the status as stale when the newest scan is older than this:
    stale_after_hours: float = Field(default=12, gt=0)
    # Ignore price moves smaller than this (currency units):
    min_change: float = Field(default=1, ge=0)
    # Flag "lowest tracked" only once a trip has been priced this many times:
    lowest_after_scans: int = Field(default=3, ge=2)
    # Fares outside your trips listed before "show all":
    other_shown: int = Field(default=10, ge=0)
    # Fares outside your trips included at all (0 = none):
    other_max: int = Field(default=100, ge=0)
    # Calendar months shown, starting with the current one (0 = through the last trip or pricing horizon):
    calendar_months: int = Field(default=0, ge=0, le=24)
    # Trip cards open on load when their status is one of these:
    open_levels: list[str] = ["book", "soon"]

    @field_validator("sweet_spot")
    @classmethod
    def _hauls(cls, v: dict[str, DayRange]) -> dict[str, DayRange]:
        unknown = set(v) - set(HAUL_CLASSES)
        if unknown:
            raise ValueError(f"sweet_spot keys must be one of {HAUL_CLASSES}, got {sorted(unknown)}")
        return v

    @field_validator("open_levels")
    @classmethod
    def _levels(cls, v: list[str]) -> list[str]:
        unknown = set(v) - set(STATUS_LEVELS)
        if unknown:
            raise ValueError(f"open_levels must be from {STATUS_LEVELS}, got {sorted(unknown)}")
        return v


class TravelWindow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    depart: date
    return_on: date
    destinations: list[str] = Field(min_length=1)
    max_stops: int = Field(default=1, ge=0, le=2)
    # Also price departures this many days either side of `depart` (same
    # Google query, so free) and suggest them when cheaper. 0 = exact dates only.
    flex_days: int = Field(default=3, ge=0, le=7)
    pto: list[date] = []
    wfh: list[date] = []

    @model_validator(mode="after")
    def _validate_window(self) -> "TravelWindow":
        if not 1 <= (self.return_on - self.depart).days <= 60:
            raise ValueError("travel window must span 1–60 nights")
        if len(set(self.destinations)) != len(self.destinations):
            raise ValueError("travel window destinations must be unique")
        work_days = self.pto + self.wfh
        if len(set(work_days)) != len(work_days):
            raise ValueError("travel window PTO and WFH dates must be distinct")
        if any(not self.depart <= day <= self.return_on for day in work_days):
            raise ValueError("travel window PTO and WFH dates must be inside the window")
        return self


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    general: GeneralCfg = GeneralCfg()
    origins: OriginsCfg
    schedule: ScheduleCfg
    hauls: HaulsCfg = HaulsCfg()
    thresholds: ThresholdsCfg = ThresholdsCfg()
    scan: ScanCfg = ScanCfg()
    destinations: DestinationsCfg = DestinationsCfg()
    travel_windows: list[TravelWindow] = []
    wide: WideCfg = WideCfg()
    feeds: FeedsCfg = FeedsCfg()
    notify: NotifyCfg = NotifyCfg()
    radar: RadarCfg = RadarCfg()
    dashboard: DashboardCfg = DashboardCfg()

    @model_validator(mode="after")
    def _wide_origins_known(self) -> "Config":
        unknown = set(self.wide.origins) - set(self.origins.airports)
        if unknown:
            raise ValueError(f"wide.origins contains airports not in origins.airports: {sorted(unknown)}")
        return self

    @model_validator(mode="after")
    def _travel_windows_valid(self) -> "Config":
        known = {dest.code for dest in self.destinations.curated}
        windows = sorted(self.travel_windows, key=lambda window: window.depart)
        for window in windows:
            unknown = set(window.destinations) - known
            if unknown:
                raise ValueError(f"{window.name}: add {sorted(unknown)} to destinations.curated")
        for first, second in zip(windows, windows[1:]):
            if first.return_on >= second.depart:
                raise ValueError(f"travel windows overlap: {first.name} and {second.name}")
        return self

    def data_dir(self, config_path: Path) -> Path:
        d = Path(self.general.data_dir)
        return d if d.is_absolute() else config_path.parent / d


DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config.toml"


def load_env_file(path: Path | None = None) -> None:
    """Best-effort .env loader (KEY=VALUE lines, `export ` prefixes and inline
    comments allowed) so local runs see the same secrets docker-compose injects
    on the server. Existing environment variables always win. Empty values are
    skipped so a blank `TOKEN=` line (as shipped in .env.example) never shadows
    a token configured in config.toml. Missing file is fine."""
    path = path or DEFAULT_CONFIG_PATH.parent / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        if not key or any(ch.isspace() for ch in key):
            continue  # malformed key, e.g. "BAD KEY=x"
        value = value.strip()
        if value[:1] in ("'", '"') and (end := value.find(value[0], 1)) != -1:
            value = value[1:end]  # quoted: keep verbatim, drop trailing comment
        else:
            # a "#" at the start or after whitespace begins a comment; a "#"
            # embedded in the value (pass#word) does not
            value = re.split(r"(?:^|\s)#", value, maxsplit=1)[0].strip().strip("'\"")
        if value and key not in os.environ:
            os.environ[key] = value


def _read_toml(path: Path | None) -> tuple[dict, Path]:
    path = path or DEFAULT_CONFIG_PATH
    if not path.exists():
        raise FileNotFoundError(f"config file not found: {path}")
    with path.open("rb") as f:
        return tomllib.load(f), path


def load_config(path: Path | None = None) -> tuple[Config, Path]:
    """config.toml, with your saved places, trips and limits (settings.json
    in the data dir) laid over it."""
    from .settings import overlay, settings_path

    raw, path = _read_toml(path)
    return Config.model_validate(overlay(raw, settings_path(raw, path))), path


def save_settings(new: dict, path: Path | None = None) -> Config:
    """Validate edited settings against the full config and save them.
    Raises pydantic.ValidationError (nothing saved) when they don't fit."""
    import json

    from .settings import pick, settings_path, write

    raw, path = _read_toml(path)
    sp = settings_path(raw, path)
    current = json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else json.loads(
        json.dumps(pick(raw), default=str))
    merged = {**pick(current), **pick(new)}
    cfg = Config.model_validate({**raw, **merged})
    write(sp, merged)
    return cfg


def editable_settings(cfg: Config) -> dict:
    from .settings import EDITABLE

    return cfg.model_dump(mode="json", by_alias=True, include=set(EDITABLE))
