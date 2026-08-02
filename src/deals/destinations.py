"""Destination resolution: curated list and wide sweep list.

Haul is derived from great-circle distance to the primary origin (see geo.py);
a per-destination `haul` in config.toml is an explicit override that wins.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from .config import Config, DestinationCfg
from .geo import HaulResolver

WIDE_LIST_PATH = Path(__file__).parent / "data" / "wide_destinations.toml"


@dataclass(frozen=True)
class Destination:
    code: str
    name: str
    haul: str  # as seen from the primary origin (config override wins)
    cfg: DestinationCfg
    region: str | None = None
    distance_km: float | None = None  # great-circle from the primary origin


def curated_destinations(
    cfg: Config,
    resolver: HaulResolver,
    primary_origin: str,
    only: list[str] | None = None,
) -> list[Destination]:
    """The user's curated list, optionally filtered to specific codes via --dest."""
    dests = [
        Destination(
            code=d.code,
            name=d.name,
            haul=resolver.haul(primary_origin, d.code, d.haul),
            cfg=d,
            distance_km=resolver.distance_km(primary_origin, d.code),
        )
        for d in cfg.destinations.curated
    ]
    if only:
        wanted = {c.upper() for c in only}
        unknown = wanted - {d.code for d in dests}
        if unknown:
            raise ValueError(
                f"--dest codes not in curated list: {sorted(unknown)} "
                f"(add them to config.toml [destinations] first)"
            )
        dests = [d for d in dests if d.code in wanted]
    return dests


def wide_regions() -> set[str]:
    with WIDE_LIST_PATH.open("rb") as f:
        return {d["region"] for d in tomllib.load(f)["dest"]}


def wide_destinations(
    cfg: Config, resolver: HaulResolver, primary_origin: str
) -> list[Destination]:
    """The built-in sweep list, filtered by config [wide].regions (empty = all)."""
    with WIDE_LIST_PATH.open("rb") as f:
        entries = tomllib.load(f)["dest"]
    regions = set(cfg.wide.regions)
    if regions:
        known = {d["region"] for d in entries}
        unknown = regions - known
        if unknown:
            raise ValueError(f"[wide].regions has unknown regions {sorted(unknown)}; known: {sorted(known)}")
        entries = [d for d in entries if d["region"] in regions]
    return [
        Destination(
            code=d["code"],
            name=d["name"],
            haul=resolver.haul(primary_origin, d["code"]),
            cfg=DestinationCfg(code=d["code"], name=d["name"]),
            region=d["region"],
            distance_km=resolver.distance_km(primary_origin, d["code"]),
        )
        for d in entries
    ]
