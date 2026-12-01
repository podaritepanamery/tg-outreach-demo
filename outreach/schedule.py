"""Расписание на день: N отправок в окне со случайными паузами.

Каждый день раскладка новая, ритм не повторяется. Между отправками всегда
не меньше min_gap минут, все отправки внутри окна (по умолчанию 11:00–17:00 МСК).
"""
import random
from datetime import date, datetime, time, timedelta, timezone
from typing import List
from zoneinfo import ZoneInfo


def daily_slots(day: date, n: int, start: time, end: time, tz: ZoneInfo,
                rng: random.Random, min_gap_min: int = 7) -> List[datetime]:
    begin = datetime.combine(day, start, tz)
    finish = datetime.combine(day, end, tz)
    total = (finish - begin).total_seconds()
    if n <= 0 or total <= 0:
        return []
    gap = min_gap_min * 60.0
    if n > 1 and (n - 1) * gap > total:
        gap = total / n                     # окно слишком узкое — паузы равномерно короче
    free = total - (n - 1) * gap
    points = sorted(rng.uniform(0, free) for _ in range(n))
    return [(begin + timedelta(seconds=p + i * gap)).astimezone(timezone.utc)
            for i, p in enumerate(points)]


def in_window(now: datetime, start: time, end: time, tz: ZoneInfo) -> bool:
    local = now.astimezone(tz).time()
    return start <= local < end


def local_day(now: datetime, tz: ZoneInfo) -> date:
    return now.astimezone(tz).date()


def day_start_utc(now: datetime, tz: ZoneInfo) -> datetime:
    return datetime.combine(local_day(now, tz), time(0, 0), tz).astimezone(timezone.utc)
