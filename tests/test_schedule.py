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

    def test_small_span_ignores_offset(self):
        for offset in range(10):
            assert pick_lengths(3, 5, offset=offset) == [3, 4, 5]

    def test_offset_zero_samples_min_mid_max(self):
        assert pick_lengths(10, 14) == [10, 12, 14]

    def test_offset_zero_includes_endpoints(self):
        for lo, hi, limit in [(10, 14, 3), (3, 30, 3), (4, 8, 3), (10, 14, 2), (3, 30, 2)]:
            picks = pick_lengths(lo, hi, limit=limit)
            assert lo in picks and hi in picks

    def test_limit_one_at_offset_zero_returns_mid(self):
        assert pick_lengths(10, 14, limit=1) == [12]
        assert pick_lengths(4, 5, limit=1) == [4]

    def test_deterministic_sorted_distinct_in_range(self):
        for lo, hi, limit in [(4, 8, 3), (10, 14, 3), (3, 30, 3), (10, 14, 2), (5, 9, 1)]:
            for offset in range(0, 2 * (hi - lo + 1)):
                picks = pick_lengths(lo, hi, limit=limit, offset=offset)
                assert picks == pick_lengths(lo, hi, limit=limit, offset=offset)  # deterministic
                assert picks == sorted(set(picks))  # sorted, distinct
                assert all(lo <= p <= hi for p in picks)  # in range
                assert len(picks) == min(limit, hi - lo + 1)

    def test_rotation_covers_full_range_over_consecutive_offsets(self):
        for lo, hi, limit in [(4, 8, 3), (10, 14, 3), (3, 30, 3), (10, 14, 2), (5, 12, 1)]:
            span = hi - lo + 1
            seen: set[int] = set()
            for offset in range(span):
                seen.update(pick_lengths(lo, hi, limit=limit, offset=offset))
            assert seen == set(range(lo, hi + 1))

    def test_limit_two_does_not_permanently_drop_max(self):
        # old bug: sorted({min, mid, max})[:2] never returned max
        span = 14 - 10 + 1
        seen: set[int] = set()
        for offset in range(span):
            seen.update(pick_lengths(10, 14, limit=2, offset=offset))
        assert 14 in seen
        assert 14 in pick_lengths(10, 14, limit=2)  # offset 0 already spreads to max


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
