# time_authority.py
#
# Live Session Time Authority
# PHASE 26 + PHASE 29 — ENTRY TIME & EXECUTION WINDOW JURISDICTION
#
# Single authoritative source for:
# - ENTRY eligibility (Phase 26)
# - Intraday execution window classification (Phase 29)
#
# Guarantees:
# - Deterministic (snapshot-driven)
# - Replay-safe
# - Auditable
# - ENTRY-only authority (EXIT always permitted elsewhere)
#
# Explicit exclusions:
# - No schedulers
# - No cron
# - No loops
# - No now()
#

import os
import datetime as dt
from typing import Literal, Optional, Tuple

from market.session_calendar import (
    SESSION_OPEN_ET,
    hard_exit_et,
    minus_minutes,
    session_close_et,
    to_eastern,
)


# ==================================================
# Session boundaries (America/New_York)
# ==================================================

MIDDAY_ET = dt.time(12, 0)
DEFAULT_LAST_ENTRY_ET = dt.time(14, 30)

# On a 13:00 early close the cutoff keeps the same distance to the close as on
# a normal day (14:30 is 90 minutes before 16:00), giving 11:30 ET.
LAST_ENTRY_BUFFER_MIN = 90


def _last_entry_override() -> Optional[dt.time]:
    """Optional ET 'HH:MM' override (ROGUE_LAST_ENTRY_ET), for a PAPER demo that
    needs a wider entry window. An unparseable value is ignored, which leaves
    the stricter default in force."""
    raw = os.getenv("ROGUE_LAST_ENTRY_ET")
    if not raw:
        return None
    try:
        hh, mm = (int(x) for x in raw.split(":"))
        return dt.time(hh, mm)
    except ValueError:
        print(f"[TIME AUTHORITY] ignoring invalid ROGUE_LAST_ENTRY_ET={raw!r}")
        return None


if os.getenv("ROGUE_LAST_ENTRY_UTC"):
    print(
        "[TIME AUTHORITY] ROGUE_LAST_ENTRY_UTC is no longer read: a UTC cutoff "
        "shifts by an hour with daylight saving. Use ROGUE_LAST_ENTRY_ET."
    )


def last_entry_et(day: dt.date) -> Optional[dt.time]:
    """Latest ET entry time for a date; None when the market is closed. Always
    earlier than the hard exit, whatever the override says."""
    close = session_close_et(day)
    if close is None:
        return None
    default = min(DEFAULT_LAST_ENTRY_ET, minus_minutes(close, LAST_ENTRY_BUFFER_MIN))
    return min(_last_entry_override() or default, minus_minutes(hard_exit_et(day), 1))


# ==================================================
# Execution Window Classification (PHASE 29)
# ==================================================

ExecutionWindow = Literal[
    "FULL_ENABLE",
    "RESTRICTED",
    "ENTRY_FORBIDDEN",
]


def _is_sim() -> bool:
    """SIM is a deterministic self-test that must pass at any hour, so it is
    exempt from the session clock. PAPER and CAPITAL never are."""
    return os.getenv("OPS_MODE") == "SIM"


def get_execution_window(timestamp_utc: dt.datetime) -> ExecutionWindow:
    """
    Determine the execution window classification for a given timestamp.
    """

    allowed, _reason = evaluate_entry_time(timestamp_utc)
    if not allowed:
        return "ENTRY_FORBIDDEN"

    if _is_sim() or to_eastern(timestamp_utc).time() < MIDDAY_ET:
        return "FULL_ENABLE"

    return "RESTRICTED"


# ==================================================
# ENTRY Eligibility Authority (PHASE 26)
# ==================================================

def evaluate_entry_time(timestamp_utc: dt.datetime) -> Tuple[bool, str]:
    """
    Determine whether ENTRY is allowed at the given tz-aware timestamp.
    """

    if timestamp_utc.tzinfo is None:
        return False, "TIMESTAMP_NOT_TZ_AWARE_UTC"

    if _is_sim():
        return True, "ENTRY_TIME_ALLOWED"

    et = to_eastern(timestamp_utc)
    t = et.time()
    close = session_close_et(et.date())

    if close is None:
        return False, "MARKET_CLOSED"

    if t < SESSION_OPEN_ET:
        return False, "BEFORE_MARKET_OPEN"

    if t >= close:
        return False, "AFTER_MARKET_CLOSE"

    if t > last_entry_et(et.date()):
        return False, "ENTRY_CUTOFF_EXCEEDED"

    return True, "ENTRY_TIME_ALLOWED"
