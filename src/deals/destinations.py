"""Destination resolution: curated list, haul classification, wide sweep list."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from .config import Config, DestinationCfg

WIDE_LIST_PATH = Path(__file__).parent / "data" / "wide_destinations.toml"

# Rough haul classes as seen from the Pacific Northwest (YVR/YXX/SEA).
# A destination's config `haul` always wins; unknown codes default to medium.
BUILTIN_HAUL: dict[str, str] = {
    # short: West Coast + nearby
    **dict.fromkeys(
        ["LAX", "SFO", "SAN", "SJC", "OAK", "LAS", "PHX", "PDX", "SMF", "SLC",
         "BOI", "GEG", "YYC", "YEG", "YXS", "YKA", "DEN"],
        "short",
    ),
    # medium: rest of North America, Hawaii, Mexico, Central America
    **dict.fromkeys(
        ["YYZ", "YUL", "YOW", "YHZ", "YWG", "ORD", "MSP", "DFW", "IAH", "AUS",
         "ATL", "MSY", "MIA", "MCO", "TPA", "JFK", "EWR", "LGA", "BOS", "DCA",
         "IAD", "PHL", "CLT", "NAS", "HNL", "OGG", "KOA", "LIH", "ANC", "MEX",
         "GDL", "CUN", "PVR", "SJD", "ZIH", "OAX", "SJO", "LIR", "PTY", "GUA",
         "BZE", "SJU", "MBJ", "PUJ", "AUA", "CUR"],
        "medium",
    ),
    # long: everything overseas
    **dict.fromkeys(
        ["NRT", "HND", "KIX", "ICN", "TPE", "HKG", "PVG", "PEK", "BKK", "SGN",
         "HAN", "SIN", "KUL", "CGK", "DPS", "MNL", "DEL", "BOM", "SYD", "MEL",
         "BNE", "AKL", "NAN", "PPT", "LHR", "LGW", "CDG", "AMS", "FRA", "MUC",
         "ZRH", "GVA", "VIE", "PRG", "BUD", "WAW", "CPH", "OSL", "ARN", "HEL",
         "KEF", "DUB", "EDI", "BCN", "MAD", "LIS", "OPO", "FCO", "MXP", "VCE",
         "NAP", "ATH", "IST", "DXB", "DOH", "TLV", "CAI", "CMN", "JNB", "CPT",
         "NBO", "GRU", "GIG", "EZE", "SCL", "LIM", "BOG", "UIO"],
        "long",
    ),
}


@dataclass(frozen=True)
class Destination:
    code: str
    name: str
    haul: str
    cfg: DestinationCfg


def haul_for(code: str, override: str | None = None) -> str:
    return override or BUILTIN_HAUL.get(code, "medium")


def curated_destinations(cfg: Config, only: list[str] | None = None) -> list[Destination]:
    """The user's curated list, optionally filtered to specific codes via --dest."""
    dests = [
        Destination(code=d.code, name=d.name, haul=haul_for(d.code, d.haul), cfg=d)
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


def wide_destinations(cfg: Config) -> list[Destination]:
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
            haul=d["haul"],
            cfg=DestinationCfg(code=d["code"], name=d["name"], haul=d["haul"]),
        )
        for d in entries
    ]
