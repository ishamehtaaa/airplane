"""Pure schedule logic: turn config rules into valid trip windows.

No I/O, no provider imports — everything here is unit-testable with plain dates.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from .config import WEEKDAY_NAMES, Config, DestinationCfg


@dataclass(frozen=True)
class TripRules:
    """Fully resolved rules for one destination (global config + overrides)."""

    length_min: int
    length_max: int
    departure_weekdays: frozenset[int]  # empty = any day allowed
    return_weekdays: frozenset[int]
    blackouts: tuple[tuple[date, date], ...]
    window_start: date  # earliest allowed departure
    window_end: date  # latest allowed departure


def resolve_rules(cfg: Config, dest: DestinationCfg, haul: str, today: date) -> TripRules:
    length = dest.trip_length or cfg.schedule.trip_length[haul]
    dep_names = dest.departure_weekdays if dest.departure_weekdays is not None else cfg.schedule.departure_weekdays
    return TripRules(
        length_min=length.min,
        length_max=length.max,
        departure_weekdays=frozenset(WEEKDAY_NAMES[n] for n in dep_names),
        return_weekdays=frozenset(WEEKDAY_NAMES[n] for n in cfg.schedule.return_weekdays),
        blackouts=tuple((b.start, b.end) for b in cfg.schedule.blackout),
        window_start=today + timedelta(days=cfg.general.lead_days),
        window_end=today + timedelta(days=cfg.general.horizon_days),
    )


def pick_lengths(length_min: int, length_max: int, limit: int = 3, offset: int = 0) -> list[int]:
    """Sample trip lengths to query: all if the range fits in `limit`, else `limit`
    evenly-spaced picks from the range, rotated by `offset` so that successive
    offsets (e.g. one per day) eventually sample every length in the range.

    Deterministic for a given offset; at offset 0 the picks include both endpoints
    (limit >= 2). The union over any `span` consecutive offsets covers the range.
    """
    span = length_max - length_min + 1
    if span <= limit:
        return list(range(length_min, length_max + 1))
    lengths = list(range(length_min, length_max + 1))
    phase = offset % span
    rotated = lengths[phase:] + lengths[:phase]
    if limit == 1:
        return [rotated[(span - 1) // 2]]
    step = (span - 1) / (limit - 1)
    picks = {rotated[round(i * step)] for i in range(limit)}
    return sorted(picks)


def trip_allowed(depart: date, length: int, rules: TripRules) -> bool:
    """Does a trip departing `depart` for `length` days satisfy the rules?"""
    if not rules.window_start <= depart <= rules.window_end:
        return False
    if rules.departure_weekdays and depart.weekday() not in rules.departure_weekdays:
        return False
    ret = depart + timedelta(days=length)
    if rules.return_weekdays and ret.weekday() not in rules.return_weekdays:
        return False
    for b_start, b_end in rules.blackouts:
        if depart <= b_end and ret >= b_start:
            return False
    return True


def describe_weekdays(weekdays: frozenset[int]) -> str:
    if not weekdays:
        return "any day"
    inverse = {v: k for k, v in WEEKDAY_NAMES.items()}
    return "/".join(inverse[d].capitalize() for d in sorted(weekdays))
