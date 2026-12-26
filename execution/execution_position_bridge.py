#
# execution/execution_position_bridge.py
#
# Execution → Position Bridge
# PHASE 15 + PHASE 59 — ATOMIC WITH REALIZED P&L
#
# Responsible for:
# - Translating ExecutionResult into authoritative Position mutations
# - Computing realized P&L at EXIT
# - Advancing StateMachine lifecycle callbacks
#
# Explicitly NOT responsible for:
# - Execution routing
# - Risk decisions
# - Strategy logic
# - Market data
# - Persistence format (see position_journal)
#

import datetime as dt
import uuid

from execution import position_journal
from execution.execution_envelope import ExecutionEnvelope
from execution.execution_contracts import ExecutionResult
from execution.position import Position
from execution.position_journal import is_journaled
from execution.position_store import get_position_store
from execution.state_machine import StateMachineV2
from governance.kill_switch import engage_kill


class ExecutionPositionBridge:
    """
    Authoritative bridge between execution results
    and position state.

    This replaces all test harness mutation logic.
    """

    def __init__(self, *, state_machine: StateMachineV2):
        self.state_machine = state_machine
        self.positions = get_position_store()

    # ==================================================
    # ENTRY HANDLING
    # ==================================================

    def handle_entry(
        self,
        *,
        envelope: ExecutionEnvelope,
        result: ExecutionResult,
        entry_price: float,
    ) -> None:
        """
        Handle successful position entry.
        """

        if result.status != "SUBMITTED":
            raise RuntimeError("Cannot open position — execution not submitted")

        intent = envelope.intent

        if intent.sec_type != "OPT":
            raise RuntimeError("Phase 15 only supports options positions")

        # What was actually executed, which sizing may have reduced below the
        # requested quantity. A reduce-only exit must match the real holding.
        quantity = result.raw.get("quantity", intent.quantity)

        position = Position(
            position_id=str(uuid.uuid4()),
            symbol=intent.symbol,
            sec_type="OPT",
            expiry=intent.option.expiry,
            strike=intent.option.strike,
            right=intent.option.right,
            action=intent.action,
            quantity=quantity,
            entry_price=entry_price,
            intent_id=intent.intent_id,
            envelope_hash=envelope.envelope_hash,
            opened_at_utc=dt.datetime.now(dt.timezone.utc),
        )

        # Authoritative mutation
        self.positions.open_position(position)

        # Advance lifecycle
        self.state_machine.on_position_opened()

        if is_journaled(envelope.execution_mode):
            try:
                position_journal.record_open(position)
            except Exception as e:
                # A live position that a restart would forget is not acceptable:
                # the kill stops entries and flattens it.
                print(f"[JOURNAL][ERROR] open not recorded: {e}")
                engage_kill(reason=f"POSITION_JOURNAL_WRITE_FAILED:{e}")

    # ==================================================
    # EXIT HANDLING (PHASE 59)
    # ==================================================

    def handle_exit(
        self,
        *,
        envelope: ExecutionEnvelope,
        result: ExecutionResult,
    ) -> dict:
        """
        Handle successful position exit.

        RETURNS:
        {
            "realized_pnl_usd": float
        }
        """

        if result.status != "SUBMITTED":
            raise RuntimeError("Cannot close position — execution not submitted")

        if not self.positions.has_open_position():
            raise RuntimeError("No open position to close")

        # --------------------------------------------------
        # Retrieve position BEFORE mutation
        # --------------------------------------------------

        position = self.positions.get_open_position()

        # --------------------------------------------------
        # Exit price (authoritative execution result)
        # --------------------------------------------------

        exit_price = result.raw.get("fill_price")
        if exit_price is None:
            raise RuntimeError("EXIT_FILL_PRICE_MISSING")

        # --------------------------------------------------
        # Realized P&L computation (brokerage-grade)
        # --------------------------------------------------

        qty = position.quantity
        realized_pnl = position.realized_pnl(exit_price)

        # --------------------------------------------------
        # Paired-trade record (entry + exit) for the scorecard.
        # Captured BEFORE we drop the position; advisory only.
        # --------------------------------------------------

        opened = position.opened_at_utc
        closed = dt.datetime.now(dt.timezone.utc)
        held_seconds = (closed - opened).total_seconds()

        paired = {
            "realized_pnl_usd": realized_pnl,
            "symbol": position.symbol,
            "right": position.right,
            "strike": position.strike,
            "expiry": position.expiry,
            "action": position.action,            # entry side (BUY/SELL)
            "quantity": qty,
            "entry_price": position.entry_price,
            "exit_price": exit_price,
            "opened_at_utc": str(opened),
            "closed_at_utc": closed.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "held_seconds": round(held_seconds, 1),
            "envelope_hash": getattr(envelope, "envelope_hash", None),
            "execution_mode": getattr(envelope, "execution_mode", None),
        }

        # --------------------------------------------------
        # Authoritative mutation
        # --------------------------------------------------

        self.positions.close_position()

        # Advance lifecycle
        self.state_machine.on_position_closed()
        self.state_machine.on_audit_complete()

        if is_journaled(envelope.execution_mode):
            try:
                position_journal.record_close(
                    position.position_id, exit_price=exit_price, realized_pnl_usd=realized_pnl,
                )
            except Exception as e:
                # The journal still shows the position open, so the next startup
                # will find a mismatch and block entries until it is resolved.
                print(f"[JOURNAL][ERROR] close not recorded: {e}")
                engage_kill(reason=f"POSITION_JOURNAL_WRITE_FAILED:{e}")

        return paired
