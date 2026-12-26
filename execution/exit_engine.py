#
# exit_engine.py
#
# Exit Engine — Deterministic, Indicator-Aware
# PHASE 21.2 — EXIT SIGNAL AUTHORITY (ATOMIC)
#
# Responsible for:
# - Determining when an open position must exit
# - Enforcing 0DTE hard stops
# - Applying indicator-based exit logic
# - Producing deterministic ExitDirective
#
# EXIT IS SUPREME:
# - EXIT may bypass risk
# - EXIT may bypass authorization
# - Under OPS HALT / Kill, only the KILL_SWITCH exit is permitted: a sealed,
#   audited, reduce-only order that flattens the open position. Everything
#   else stays blocked.
#
# Explicitly NOT responsible for:
# - Order execution
# - Position mutation
# - Market data fetching
# - Indicator fetching
#

import datetime as dt
from dataclasses import dataclass
from typing import Literal, Optional, Dict, Any

from execution.position import Position
from market.market_data import MarketSnapshot
from market.session_calendar import is_expired, is_hard_exit_due


# ==================================================
# Exit directive
# ==================================================

@dataclass(frozen=True)
class ExitDirective:
    """
    Deterministic instruction to exit a position.
    """

    reason: Literal[
        "TIME_HARD_STOP",
        "KILL_SWITCH",
        "INDICATOR_REVERSAL",
    ]


# ==================================================
# Exit Engine
# ==================================================

class ExitEngine:
    """
    Deterministic exit authority.

    Consumes:
    - Position
    - MarketSnapshot
    - Indicator assertions (pre-fetched)

    Produces:
    - ExitDirective or None
    """

    # --------------------------------------------------
    # Indicator thresholds (AUTHORITATIVE)
    # --------------------------------------------------
    RSI_EXIT_OVERBOUGHT = 70.0
    RSI_EXIT_OVERSOLD = 30.0

    # --------------------------------------------------
    # HARD TIME STOP (0DTE): 5 minutes before the session close, in ET
    # --------------------------------------------------
    @staticmethod
    def time_exit_due(position: Position, now_utc: dt.datetime) -> bool:
        return is_hard_exit_due(now_utc) or is_expired(position.expiry, now_utc)

    def evaluate(
        self,
        *,
        position: Position,
        snapshot: Optional[MarketSnapshot],
        indicators: Dict[str, Any],
        ops_halted: bool,
        now_utc: Optional[dt.datetime] = None,
    ) -> Optional[ExitDirective]:
        """
        Determine whether the position must exit.

        Inputs:
            position     : Open Position (Phase C1)
            snapshot     : MarketSnapshot (Phase 10); None when the exit is
                           driven by the clock or the kill, not by a new bar
            indicators   : Aggregated indicator assertions
            ops_halted   : OPS or Kill state
            now_utc      : decision time; defaults to the snapshot's timestamp

        Returns:
            ExitDirective if exit required, else None
        """

        # --------------------------------------------------
        # Kill / OPS override (absolute)
        # --------------------------------------------------
        if ops_halted:
            return ExitDirective(reason="KILL_SWITCH")

        # --------------------------------------------------
        # Time-based hard stop (0DTE)
        # --------------------------------------------------
        if self.time_exit_due(position, now_utc or snapshot.timestamp_utc):
            return ExitDirective(reason="TIME_HARD_STOP")

        # --------------------------------------------------
        # Indicator-based exit (signal symmetry)
        # --------------------------------------------------
        rsi_value = indicators.get("RSI(7)")

        if isinstance(rsi_value, (int, float)):
            # Long CALL exit
            if position.right == "C" and rsi_value >= self.RSI_EXIT_OVERBOUGHT:
                return ExitDirective(reason="INDICATOR_REVERSAL")

            # Long PUT exit
            if position.right == "P" and rsi_value <= self.RSI_EXIT_OVERSOLD:
                return ExitDirective(reason="INDICATOR_REVERSAL")

        return None
