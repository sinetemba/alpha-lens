"""JSE trading-day calendar helpers - Streamlit-free.

South African public holidays from the Public Holidays Act 36 of 1994; the
JSE is closed on all of them. Good Friday and Family Day move with Easter.
One-off proclaimed days (election days, e.g.) aren't modelled - they can
only over-count by one session.
"""
from datetime import date, timedelta
from functools import lru_cache

import numpy as np

_SA_FIXED_HOLIDAYS = (
    (1, 1), (3, 21), (4, 27), (5, 1), (6, 16), (8, 9), (9, 24), (12, 16), (12, 25), (12, 26),
)


def _easter_sunday(year: int) -> date:
    """Gregorian Easter (anonymous Gregorian / Meeus-Jones-Butcher algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(year, month, day)


@lru_cache(maxsize=None)
def sa_public_holidays(year: int) -> frozenset:
    """JSE-closed weekdays from South African public holidays in `year`.

    A holiday on a Sunday makes the following Monday a holiday (s2(1) of
    the Act) - unless that Monday already is one (Christmas on a Sunday:
    the 26th is Day of Goodwill either way, no third day).
    """
    days = {date(year, m, d) for m, d in _SA_FIXED_HOLIDAYS}
    easter = _easter_sunday(year)
    days |= {easter - timedelta(days=2), easter + timedelta(days=1)}  # Good Friday, Family Day
    for day in sorted(days):
        if day.weekday() == 6:
            days.add(day + timedelta(days=1))
    return frozenset(d for d in days if d.weekday() < 5)


def holidays_between(start: date, end: date) -> list:
    """Holiday dates for every year spanned by two dates."""
    return sorted(
        d for y in range(start.year, end.year + 1) for d in sa_public_holidays(y)
    )


def trading_sessions_between(start: date, end: date) -> int:
    """JSE trading sessions strictly after `start` up to and including `end`.

    A bar timestamped today is 0 sessions old; Friday's bar on Monday is 1.
    """
    if not start or not end or start >= end:
        return 0
    return int(np.busday_count(start, end, holidays=holidays_between(start, end)))
