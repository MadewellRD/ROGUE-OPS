#
# tools/test_session_calendar.py
#
# Session clock: every boundary is America/New_York wall-clock time.
#   - calendar rules match the published NYSE 2026-2028 holidays / early closes
#   - hard exit and entry window are right on both sides of each clock change
#   - early-close days exit at 12:55 ET and stop entries at 11:30 ET
#
#   python tools\test_session_calendar.py
#

import datetime as dt
import os
import sys
from pathlib import Path

os.environ.pop("ROGUE_LAST_ENTRY_ET", None)
os.environ["OPS_MODE"] = "PAPER"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from advisory.time_authority import evaluate_entry_time, get_execution_window
from execution.exit_engine import ExitEngine
from execution.position import Position
from market import session_calendar as cal
from market.market_data import MarketSnapshot
from market.market_data_ibkr_live import _session_et

D = dt.date

# NYSE Group, "2026, 2027 and 2028 Holiday and Early Closings Calendar" (2025-12-23)
HOLIDAYS = {
    2026: [D(2026, 1, 1), D(2026, 1, 19), D(2026, 2, 16), D(2026, 4, 3), D(2026, 5, 25),
           D(2026, 6, 19), D(2026, 7, 3), D(2026, 9, 7), D(2026, 11, 26), D(2026, 12, 25)],
    2027: [D(2027, 1, 1), D(2027, 1, 18), D(2027, 2, 15), D(2027, 3, 26), D(2027, 5, 31),
           D(2027, 6, 18), D(2027, 7, 5), D(2027, 9, 6), D(2027, 11, 25), D(2027, 12, 24)],
    2028: [D(2028, 1, 17), D(2028, 2, 21), D(2028, 4, 14), D(2028, 5, 29), D(2028, 6, 19),
           D(2028, 7, 4), D(2028, 9, 4), D(2028, 11, 23), D(2028, 12, 25)],
}
EARLY = {
    2026: [D(2026, 11, 27), D(2026, 12, 24)],
    2027: [D(2027, 11, 26)],
    2028: [D(2028, 7, 3), D(2028, 11, 24)],
}

# (date, UTC offset in hours): the Friday before and Monday after each change
CLOCK_CHANGES = [
    (D(2026, 3, 6), -5), (D(2026, 3, 9), -4),
    (D(2026, 10, 30), -4), (D(2026, 11, 2), -5),
]


def _utc(day, hh, mm, offset):
    return dt.datetime(day.year, day.month, day.day, hh, mm, tzinfo=dt.timezone.utc) - dt.timedelta(hours=offset)


def _position(day):
    return Position(
        position_id="p", symbol="SPY", sec_type="OPT", expiry=day.strftime("%Y%m%d"),
        strike=600.0, right="C", action="BUY", quantity=1, entry_price=1.0,
        intent_id="i", envelope_hash="h", opened_at_utc=dt.datetime.now(dt.timezone.utc),
    )


def _exit_reason(day, ts):
    snap = MarketSnapshot(symbol="SPY", spot=600.0, timestamp_utc=ts, session="REGULAR", source="PAPER")
    d = ExitEngine().evaluate(position=_position(day), snapshot=snap, indicators={}, ops_halted=False)
    return d.reason if d else None


def test_calendar_matches_nyse():
    for year in HOLIDAYS:
        days = [D(year, 1, 1) + dt.timedelta(days=n) for n in range(366)]
        weekdays = [d for d in days if d.year == year and d.weekday() < 5]
        assert [d for d in weekdays if not cal.is_trading_day(d)] == HOLIDAYS[year], year
        assert [d for d in weekdays if cal.is_early_close(d)] == EARLY[year], year


def test_hard_exit_across_clock_changes():
    for day, off in CLOCK_CHANGES:
        assert _exit_reason(day, _utc(day, 15, 54, off)) is None, day
        assert _exit_reason(day, _utc(day, 15, 55, off)) == "TIME_HARD_STOP", day
    # The original defect: 15:55 ET in summer is 19:55 UTC, not 20:55.
    july = D(2026, 7, 6)
    assert _exit_reason(july, dt.datetime(2026, 7, 6, 19, 55, tzinfo=dt.timezone.utc)) == "TIME_HARD_STOP"


def test_entry_window_across_clock_changes():
    for day, off in CLOCK_CHANGES:
        expected = [
            ((9, 29), "BEFORE_MARKET_OPEN"), ((9, 30), "ENTRY_TIME_ALLOWED"),
            ((14, 30), "ENTRY_TIME_ALLOWED"), ((14, 31), "ENTRY_CUTOFF_EXCEEDED"),
            ((16, 0), "AFTER_MARKET_CLOSE"),
        ]
        for (hh, mm), reason in expected:
            assert evaluate_entry_time(_utc(day, hh, mm, off))[1] == reason, (day, hh, mm)
        assert get_execution_window(_utc(day, 11, 59, off)) == "FULL_ENABLE"
        assert get_execution_window(_utc(day, 12, 0, off)) == "RESTRICTED"


def test_early_close_and_holiday():
    day = D(2026, 11, 27)
    assert _exit_reason(day, _utc(day, 12, 54, -5)) is None
    assert _exit_reason(day, _utc(day, 12, 55, -5)) == "TIME_HARD_STOP"
    assert evaluate_entry_time(_utc(day, 11, 30, -5))[0]
    assert evaluate_entry_time(_utc(day, 11, 31, -5)) == (False, "ENTRY_CUTOFF_EXCEEDED")
    assert _session_et(_utc(day, 12, 59, -5)) == "REGULAR"
    assert _session_et(_utc(day, 13, 0, -5)) == "POST"
    assert evaluate_entry_time(_utc(D(2026, 12, 25), 11, 0, -5)) == (False, "MARKET_CLOSED")
    assert _session_et(_utc(D(2026, 12, 25), 11, 0, -5)) == "CLOSED"


def test_expired_position_is_always_due():
    # Held overnight: due at any time of the next day, not only from 15:55.
    assert _exit_reason(D(2026, 7, 1), _utc(D(2026, 7, 2), 9, 31, -4)) == "TIME_HARD_STOP"


def test_override_never_reaches_the_hard_exit():
    os.environ["ROGUE_LAST_ENTRY_ET"] = "15:59"
    try:
        day = D(2026, 7, 6)
        assert evaluate_entry_time(_utc(day, 15, 54, -4))[0]
        assert not evaluate_entry_time(_utc(day, 15, 55, -4))[0]
        os.environ["ROGUE_LAST_ENTRY_ET"] = "nonsense"
        assert not evaluate_entry_time(_utc(day, 14, 31, -4))[0]
    finally:
        del os.environ["ROGUE_LAST_ENTRY_ET"]


def main() -> None:
    test_calendar_matches_nyse()
    test_hard_exit_across_clock_changes()
    test_entry_window_across_clock_changes()
    test_early_close_and_holiday()
    test_expired_position_is_always_due()
    test_override_never_reaches_the_hard_exit()
    print("SESSION CALENDAR PASS — NYSE 2026-2028, hard exit + entry window across DST, early closes, expiry")


if __name__ == "__main__":
    main()
