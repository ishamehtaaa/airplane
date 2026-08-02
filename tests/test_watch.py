from datetime import datetime

from deals.cli import next_wake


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
