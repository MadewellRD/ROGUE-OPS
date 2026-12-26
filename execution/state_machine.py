# state_machine.py
#
# ROGUE:OPS State Machine v2 — Position-Aware
#
# PHASE C2 — KILL-DOMINANT, EXIT-SUPREME
# PHASE 26 — ENTRY TIME AUTHORITY (WIRED)
# PHASE 31 — CAPITAL READINESS GATE (WIRED)
#
# This file DOES NOT:
# - Execute broker orders
# - Mutate positions
#
# It ONLY:
# - Enforces lifecycle correctness
# - Authorizes ENTRY / EXIT envelopes
# - Actively asserts kill authority
# - Enforces ENTRY time jurisdiction (Phase 26)
# - Enforces CAPITAL readiness gate (Phase 31)
#

import datetime as dt
import time
from enum import Enum, auto

from execution.execution_contracts import ExecutionIntent
from execution.execution_envelope import ExecutionEnvelope
from market.market_data import MarketSnapshot
from governance.ops_state import get_ops_state
from governance.kill_switch import kill_active, engage_kill
from governance.arm_switch import arm_active
from advisory.time_authority import evaluate_entry_time

from governance.risk_engine import RiskEngineV2
from execution.position import Position
from execution.position_store import get_position_store
from execution.exit_engine import ExitEngine, ExitDirective


# ==================================================
# System States
# ==================================================

class SystemState(Enum):
    IDLE = auto()
    OPEN_POSITION = auto()
    MANAGING_POSITION = auto()
    EXITING_POSITION = auto()
    POST_TRADE_AUDIT = auto()
    HALTED = auto()


# ==================================================
# State Machine v2
# ==================================================

class StateMachineV2:
    """
    OPS-authoritative, position-aware state machine.

    This machine AUTHORIZES execution.
    The driver EXECUTES execution.
    Kill authority is ASSERTED here.
    """

    def __init__(self, *, ibkr_account_id: str):
        self.ibkr_account_id = ibkr_account_id

        # Authorities
        self.ops = get_ops_state()
        self.risk = RiskEngineV2()
        self.exit_engine = ExitEngine()
        self.positions = get_position_store()

        self.state = SystemState.IDLE
        self.entry_block_reason: str | None = None

        print("[OK] OPS State Machine READY (Phase C2 + Phase 26 + Phase 31)")

    # ==================================================
    # Inert Control Loop
    # ==================================================

    def run_main_loop(self) -> None:
        print("[OPS] Entering main control loop")

        while True:
            try:
                if self.ops.is_halted() or kill_active():
                    if self.state != SystemState.HALTED:
                        engage_kill(reason="OPS_OR_KILL_DETECTED")
                        self.state = SystemState.HALTED
                    time.sleep(5)
                    continue

                time.sleep(1)

            except KeyboardInterrupt:
                engage_kill(reason="MANUAL_INTERRUPT")
                self.ops.halt(reason="MANUAL_INTERRUPT")
                self.state = SystemState.HALTED

            except Exception as e:
                engage_kill(reason=f"STATE_MACHINE_FAILURE:{e}")
                self.ops.halt(reason="STATE_MACHINE_FAILURE")
                self.state = SystemState.HALTED

    # ==================================================
    # STARTUP RECONCILIATION
    # ==================================================

    def block_entries(self, reason: str) -> None:
        """Refuse every new entry for the life of this process. Exits are
        unaffected."""
        self.entry_block_reason = reason

    def adopt_position(self, position: Position) -> None:
        """Resume managing a position opened by an earlier process."""
        if self.state != SystemState.IDLE:
            raise RuntimeError("Can only adopt a position from IDLE")
        self.positions.open_position(position)
        self.state = SystemState.MANAGING_POSITION

    # ==================================================
    # ENTRY AUTHORIZATION
    # ==================================================

    def authorize_entry(
        self,
        *,
        intent: ExecutionIntent,
        snapshot: MarketSnapshot,
        execution_mode: str,
    ) -> ExecutionEnvelope:
        """
        Authorize a new position entry and produce an ENTRY envelope.
        """

        if self.state != SystemState.IDLE:
            raise RuntimeError("System not IDLE")

        if kill_active() or self.ops.is_halted():
            engage_kill(reason="ENTRY_WHILE_HALTED")
            self.ops.halt(reason="KILL_OR_OPS_HALTED")
            self.state = SystemState.HALTED
            raise RuntimeError("OPS HALTED")

        if self.entry_block_reason:
            raise RuntimeError(f"ENTRY_BLOCKED:{self.entry_block_reason}")

        if self.positions.has_open_position():
            raise RuntimeError("Open position already exists")

        # ----------------------------
        # Operator ARM gate (ROGUE-009)
        # PAPER/CAPITAL autonomy requires an explicit operator ARM (the console
        # ARM button / durable ARM file). SIM is exempt. ARM is
        # necessary-not-sufficient — CAPITAL still passes the capital gate in
        # execution_router. This makes the console ARM real, not cosmetic.
        # ----------------------------
        if execution_mode in ("PAPER", "CAPITAL") and not arm_active():
            raise RuntimeError("NOT_ARMED:operator ARM required for PAPER/CAPITAL autonomy")

        # ----------------------------
        # ENTRY Time Authority (PHASE 26)
        # ----------------------------
        allowed, reason = evaluate_entry_time(snapshot.timestamp_utc)
        if not allowed:
            raise RuntimeError(f"ENTRY_TIME_BLOCKED:{reason}")

        # ----------------------------
        # CAPITAL Readiness Gate (PHASE 31)
        # Enforced authoritatively in execution_router.execute_sized() against
        # the sealed ExecutionEnvelope. The prior call here used a stale
        # signature (intent=/ops_state=) and ran before the envelope existed.
        # ----------------------------

        # ----------------------------
        # Risk authority (supreme)
        # ----------------------------
        try:
            self.risk.pre_trade_check(
                intent=intent,
                snapshot=snapshot,
            )
        except Exception as e:
            engage_kill(reason=f"RISK_ENGINE_FAILURE:{e}")
            raise

        envelope = ExecutionEnvelope.create(
            intent=intent,
            action="ENTRY",
            execution_mode=execution_mode,
            ops_state=self.ops.get(),
            risk_ok=True,
            authorized=True,
        )

        self.state = SystemState.OPEN_POSITION
        return envelope

    # ==================================================
    # POSITION OPEN CONFIRMATION
    # ==================================================

    def on_position_opened(self) -> None:
        if self.state != SystemState.OPEN_POSITION:
            engage_kill(reason="INVALID_OPEN_TRANSITION")
            raise RuntimeError("Invalid state transition")

        self.state = SystemState.MANAGING_POSITION

    def on_entry_failed(self) -> None:
        """Recover from an entry that was AUTHORIZED but never opened (broker
        unreachable/rejected, or no fill). `authorize_entry` advances IDLE ->
        OPEN_POSITION before execution; if execution fails, `on_position_opened`
        never fires and the machine would otherwise deadlock in OPEN_POSITION
        (every later entry -> "System not IDLE"). This reverts to IDLE so the
        loop can retry. A failed entry is recoverable, not a safety breach, so
        it does NOT engage the kill. Only acts from OPEN_POSITION; else no-op."""
        if self.state == SystemState.OPEN_POSITION:
            self.state = SystemState.IDLE

    # ==================================================
    # POSITION MANAGEMENT
    # ==================================================

    def manage_position(
        self,
        *,
        snapshot: MarketSnapshot | None,
        indicators: dict,
        execution_mode: str,
        now_utc: dt.datetime | None = None,
    ) -> ExecutionEnvelope | None:
        """
        Evaluate exit conditions.

        If exit is required, return an EXIT envelope. Under kill or OPS HALT that
        is a kill_exit envelope: the one order still permitted.

        `snapshot` may be None when the kill or the clock drives the exit; the
        clock path passes `now_utc`.
        """

        if self.state != SystemState.MANAGING_POSITION:
            engage_kill(reason="MANAGE_WHEN_NOT_MANAGING")
            raise RuntimeError("Invalid manage_position call")

        halted = self.ops.is_halted() or kill_active()

        directive = self.exit_engine.evaluate(
            position=self.positions.get_open_position(),
            snapshot=snapshot,
            indicators=indicators,
            ops_halted=halted,
            now_utc=now_utc,
        )

        if directive is None:
            return None

        exit_intent = self.positions.get_open_position().to_exit_intent()

        envelope = ExecutionEnvelope.create(
            intent=exit_intent,
            action="EXIT",
            execution_mode=execution_mode,
            ops_state=self.ops.get(),
            risk_ok=True,
            authorized=True,
            kill_exit=halted,
        )

        self.state = SystemState.EXITING_POSITION
        return envelope

    # ==================================================
    # EXIT CONFIRMATION
    # ==================================================

    def on_position_closed(self) -> None:
        if self.state != SystemState.EXITING_POSITION:
            engage_kill(reason="INVALID_EXIT_TRANSITION")
            raise RuntimeError("Invalid exit transition")

        self.state = SystemState.POST_TRADE_AUDIT

    def on_exit_failed(self) -> None:
        """Recover from an EXIT that was authorized (manage_position advanced the
        state to EXITING_POSITION) but did not complete: the order was blocked,
        the broker raised, or it did not fill in time. Revert to MANAGING_POSITION so exit supremacy
        re-evaluates and re-issues the exit next cycle, instead of stranding the
        loop in EXITING_POSITION with a live position the engine can no longer
        act on. The working order is cancelled in the broker layer before this is
        called, so the retry does not double-submit. A no-fill is recoverable,
        not a safety breach, so it does NOT engage the kill. Only acts from
        EXITING_POSITION; else no-op."""
        if self.state == SystemState.EXITING_POSITION:
            self.state = SystemState.MANAGING_POSITION

    # ==================================================
    # AUDIT COMPLETION
    # ==================================================

    def on_audit_complete(self) -> None:
        if self.state != SystemState.POST_TRADE_AUDIT:
            engage_kill(reason="INVALID_AUDIT_TRANSITION")
            raise RuntimeError("Audit not complete")

        self.state = SystemState.IDLE
