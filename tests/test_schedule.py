from datetime import date

from deals.schedule import TripRules, pick_lengths, trip_allowed


def rules(**overrides) -> TripRules:
    base = dict(
        length_min=4,
        length_max=6,
        departure_weekdays=frozenset(),
        return_weekdays=frozenset(),
        blackouts=(),
        window_start=date(2026, 9, 1),
        window_end=date(2026, 12, 1),
    )
    base.update(overrides)
    return TripRules(**base)


class TestPickLengths:
    def test_small_span_returns_all(self):
        assert pick_lengths(4, 5) == [4, 5]
        assert pick_lengths(3, 5) == [3, 4, 5]
        assert pick_lengths(4, 4) == [4]

    def test_large_span_samples_min_mid_max(self):
        assert pick_lengths(10, 14) == [10, 12, 14]
        assert pick_lengths(3, 30) == [3, 16, 30]

    def test_limit_one_returns_mid(self):
        assert pick_lengths(10, 14, limit=1) == [12]
        assert pick_lengths(4, 5, limit=1) == [4]


class TestTripAllowed:
    def test_within_window_any_day(self):
        assert trip_allowed(date(2026, 9, 10), 4, rules())

    def test_outside_window(self):
        assert not trip_allowed(date(2026, 8, 31), 4, rules())
        assert not trip_allowed(date(2026, 12, 2), 4, rules())

    def test_window_boundaries_inclusive(self):
        assert trip_allowed(date(2026, 9, 1), 4, rules())
        assert trip_allowed(date(2026, 12, 1), 4, rules())

    def test_departure_weekday_filter(self):
        thu_fri = rules(departure_weekdays=frozenset({3, 4}))
        assert trip_allowed(date(2026, 9, 3), 4, thu_fri)  # Thursday
        assert trip_allowed(date(2026, 9, 4), 4, thu_fri)  # Friday
        assert not trip_allowed(date(2026, 9, 5), 4, thu_fri)  # Saturday

    def test_return_weekday_filter(self):
        # depart Wed Sep 9 + 4d = return Sun Sep 13
        sun_only = rules(return_weekdays=frozenset({6}))
        assert trip_allowed(date(2026, 9, 9), 4, sun_only)
        assert not trip_allowed(date(2026, 9, 9), 5, sun_only)

    def test_blackout_blocks_overlapping_trips(self):
        r = rules(blackouts=((date(2026, 10, 1), date(2026, 10, 10)),))
        # trip entirely inside blackout
        assert not trip_allowed(date(2026, 10, 2), 4, r)
        # trip starting before, ending inside
        assert not trip_allowed(date(2026, 9, 29), 4, r)
        # trip starting inside blackout's last day
        assert not trip_allowed(date(2026, 10, 10), 4, r)
        # trip spanning the entire blackout
        assert not trip_allowed(date(2026, 9, 28), 14, r)

    def test_blackout_edge_touching_is_blocked(self):
        r = rules(blackouts=((date(2026, 10, 1), date(2026, 10, 10)),))
        # returns exactly on blackout start
        assert not trip_allowed(date(2026, 9, 27), 4, r)

    def test_trips_clear_of_blackout_allowed(self):
        r = rules(blackouts=((date(2026, 10, 1), date(2026, 10, 10)),))
        assert trip_allowed(date(2026, 9, 20), 4, r)  # ends Sep 24
        assert trip_allowed(date(2026, 10, 11), 4, r)  # starts after
