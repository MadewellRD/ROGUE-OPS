#
# market/session_calendar.py
#
# US equity-options session clock (SINGLE SOURCE OF TRUTH).
#
# Every session boundary in ROGUE:OPS (entry window, hard exit, regular-hours
# filtering, settlement bar) is defined in America/New_York wall-clock time and
# derived here. A fixed UTC time is wrong for half the year: 15:55 ET is
# 19:55 UTC in summer and 20:55 UTC in winter.
#
# Pure and deterministic: no now(), no IO beyond loading the tz database.
# Fail-closed: if the tz database is missing, importing this module raises, so
# the trading loop cannot start with a guessed clock. (Windows has no system tz
# database: `pip install tzdata`, listed in requirements*.txt.)
#
# Holiday and 13:00 ET early-close rules follow the published NYSE calendar and
# are pinned to its 2026-2028 dates in tools/test_session_calendar.py.
# Unscheduled closures (e.g. a national day of mourning) are not predictable by
# rule and are not modeled; there are no bars on such days.
#

import datetime as dt
from functools import lru_cache
from typing import FrozenSet, Optional
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")

SESSION_OPEN_ET = dt.time(9, 30)
REGULAR_CLOSE_ET = dt.time(16, 0)
EARLY_CLOSE_ET = dt.time(13, 0)

# 0DTE positions are flattened this long before the session closes.
HARD_EXIT_BUFFER_MIN = 5


# ==================================================
# Conversions
# ==================================================

def to_eastern(ts: dt.datetime) -> dt.datetime:
    """Convert a tz-aware datetime to America/New_York. Naive input raises."""
    if ts.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return ts.astimezone(EASTERN)


def eastern_to_utc(day: dt.date, at: dt.time) -> dt.datetime:
    """The UTC instant of an ET wall-clock time on a given date."""
    return dt.datetime.combine(day, at, tzinfo=EASTERN).astimezone(dt.timezone.utc)


def minus_minutes(at: dt.time, minutes: int) -> dt.time:
    return (dt.datetime.combine(dt.date(2000, 1, 1), at) - dt.timedelta(minutes=minutes)).time()


# ==================================================
# Calendar rules
# ==================================================

def _nth_weekday(year: int, month: int, weekday: int, n: int) -> dt.date:
    first = dt.date(year, month, 1)
    return first + dt.timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_monday_of_may(year: int) -> dt.date:
    last = dt.date(year, 5, 31)
    return last - dt.timedelta(days=last.weekday())


def _easter(year: int) -> dt.date:
    """Gregorian Easter Sunday (anonymous / Meeus algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return dt.date(year, month, day + 1)


def _observed(day: dt.date) -> dt.date:
    """Saturday holidays are observed on Friday, Sunday holidays on Monday."""
    if day.weekday() == 5:
        return day - dt.timedelta(days=1)
    if day.weekday() == 6:
        return day + dt.timedelta(days=1)
    return day


@lru_cache(maxsize=None)
def _holidays(year: int) -> FrozenSet[dt.date]:
    days = {
        _nth_weekday(year, 1, 0, 3),                    # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),                    # Washington's Birthday
        _easter(year) - dt.timedelta(days=2),           # Good Friday
        _last_monday_of_may(year),                      # Memorial Day
        _observed(dt.date(year, 7, 4)),                 # Independence Day
        _nth_weekday(year, 9, 0, 1),                    # Labor Day
        _nth_weekday(year, 11, 3, 4),                   # Thanksgiving
        _observed(dt.date(year, 12, 25)),               # Christmas
    }
    new_year = dt.date(year, 1, 1)
    if new_year.weekday() != 5:                         # a Saturday New Year is not observed
        days.add(_observed(new_year))
    if year >= 2022:
        days.add(_observed(dt.date(year, 6, 19)))       # Juneteenth
    return frozenset(days)


def is_trading_day(day: dt.date) -> bool:
    return day.weekday() < 5 and day not in _holidays(day.year)


def is_early_close(day: dt.date) -> bool:
    """13:00 ET close: July 3, the day after Thanksgiving, and December 24."""
    if not is_trading_day(day):
        return False
    return (
        (day.month, day.day) in ((7, 3), (12, 24))
        or day == _nth_weekday(day.year, 11, 3, 4) + dt.timedelta(days=1)
    )


# ==================================================
# Session boundaries
# ==================================================

def session_close_et(day: dt.date) -> Optional[dt.time]:
    """ET close for a date, or None when the market is closed all day."""
    if not is_trading_day(day):
        return None
    return EARLY_CLOSE_ET if is_early_close(day) else REGULAR_CLOSE_ET


def hard_exit_et(day: dt.date) -> Optional[dt.time]:
    """ET time at which 0DTE positions must be flattened (15:55, or 12:55 on
    an early close), or None when the market is closed all day."""
    close = session_close_et(day)
    return None if close is None else minus_minutes(close, HARD_EXIT_BUFFER_MIN)


def is_session_open(ts: dt.datetime) -> bool:
    """True iff `ts` falls inside the regular session (open inclusive, close
    exclusive)."""
    et = to_eastern(ts)
    close = session_close_et(et.date())
    return close is not None and SESSION_OPEN_ET <= et.time() < close


def is_hard_exit_due(ts: dt.datetime) -> bool:
    """True from the hard-exit time to the end of that ET day."""
    et = to_eastern(ts)
    cutoff = hard_exit_et(et.date())
    return cutoff is not None and et.time() >= cutoff


def is_expired(expiry_yyyymmdd: str, ts: dt.datetime) -> bool:
    """True once an option can no longer trade: its expiry session has closed."""
    et = to_eastern(ts)
    expiry = dt.datetime.strptime(expiry_yyyymmdd, "%Y%m%d").date()
    if et.date() != expiry:
        return et.date() > expiry
    close = session_close_et(expiry)
    return close is None or et.time() >= close
