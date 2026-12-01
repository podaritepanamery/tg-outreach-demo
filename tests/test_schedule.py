import random
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from outreach.schedule import daily_slots, in_window

MSK = ZoneInfo("Europe/Moscow")
DAY = date(2026, 11, 20)


def test_twenty_slots_inside_window_with_gaps():
    slots = daily_slots(DAY, 20, time(11), time(17), MSK, random.Random(7), min_gap_min=7)
    assert len(slots) == 20
    assert slots == sorted(slots)
    start = datetime(2026, 11, 20, 11, tzinfo=MSK)
    end = datetime(2026, 11, 20, 17, tzinfo=MSK)
    assert all(start <= s <= end for s in slots)
    gaps = [(b - a) for a, b in zip(slots, slots[1:])]
    assert min(gaps) >= timedelta(minutes=7)
    assert len({g.seconds for g in gaps}) > 10          # паузы разные, ритма нет
    assert all(s.tzinfo == timezone.utc for s in slots)


def test_days_differ_and_seed_repeats():
    a = daily_slots(DAY, 20, time(11), time(17), MSK, random.Random(1))
    b = daily_slots(DAY, 20, time(11), time(17), MSK, random.Random(2))
    c = daily_slots(DAY, 20, time(11), time(17), MSK, random.Random(1))
    assert a != b and a == c


def test_narrow_window_still_fits():
    slots = daily_slots(DAY, 20, time(11), time(12), MSK, random.Random(3), min_gap_min=7)
    assert len(slots) == 20
    assert slots[-1] <= datetime(2026, 11, 20, 12, tzinfo=MSK)


def test_in_window_uses_moscow_time():
    assert in_window(datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc), time(11), time(17), MSK)       # 11:00
    assert not in_window(datetime(2026, 11, 20, 14, 0, tzinfo=timezone.utc), time(11), time(17), MSK)  # 17:00
    assert not in_window(datetime(2026, 11, 20, 7, 59, tzinfo=timezone.utc), time(11), time(17), MSK)
