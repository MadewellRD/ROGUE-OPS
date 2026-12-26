#
# market_loop.py
#
# Market Autonomy Loop — SignalEngine path
#
# Drives the verified execution spine on live/paper market data:
#   market snapshot -> indicators -> SignalEngine -> StateMachine -> execution
# with exit supremacy (open positions are managed/exited before new entries).
#
# This loop has NO strategy/council/arbitration dependency: per the Phase 3
# decision, the SignalEngine path is the single live decision path. The loop
# itself has no execution authority — the StateMachine authorizes and the
# execution driver executes.
#

import datetime as dt
import time
from typing import Callable, Optional

from ops_config import OPSConfig
from governance.kill_switch import kill_active, engage_kill

from advisory.indicator_authority import IndicatorAssertion
from advisory.indicator_engine import IndicatorEngine
from advisory.signal_engine import SignalEngine

from execution.state_machine import StateMachineV2, SystemState
from execution.execution_driver import execute_and_apply
from execution.position_store import get_position_store
from market.session_calendar import is_expired, is_session_open


# Seconds between attempts to close a position when an exit did not complete.
EXIT_RETRY_SECONDS = 5.0


def _on_session_clock(execution_mode: str) -> bool:
    """SIM and REPLAY run on synthetic or historical time, not the wall clock."""
    return execution_mode not in ("SIM", "REPLAY")


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


# ==================================================
# Exit attempts
# ==================================================

def _attempt_exit(
    *,
    snapshot,
    indicators: dict,
    state_machine: StateMachineV2,
    account_id: str,
    execution_mode: str,
    now_utc: Optional[dt.datetime] = None,
) -> str:
    """Evaluate the exit rules once and act on them: EXIT | EXIT_FAILED | HOLD.
    A failed attempt leaves the position managed, so the caller can retry."""
    try:
        exit_env = state_machine.manage_position(
            snapshot=snapshot,
            indicators=indicators,
            execution_mode=execution_mode,
            now_utc=now_utc,
        )
    except Exception as e:
        # E.g. the kill engaged between the exit decision and sealing the order.
        print(f"[MARKET LOOP] exit not authorized: {e}")
        return "EXIT_FAILED"
    if exit_env is None:
        return "HOLD"
    ok = execute_and_apply(
        envelope=exit_env, state_machine=state_machine, account_id=account_id,
    )
    return "EXIT" if ok else "EXIT_FAILED"


def clock_exit_step(
    *,
    now_utc: dt.datetime,
    state_machine: StateMachineV2,
    positions,
    account_id: str,
    execution_mode: str,
) -> Optional[str]:
    """
    Enforce the hard exit from the wall clock, between bars. The hard exit must
    not depend on the data feed: with a stalled feed no bar would ever arrive to
    trigger it. Returns None when there is nothing to do.
    """
    if not _on_session_clock(execution_mode) or not positions.has_open_position():
        return None
    position = positions.get_open_position()
    if is_expired(position.expiry, now_utc):
        # Its session is over, so no order can close it any more.
        engage_kill(reason=f"POSITION_HELD_PAST_EXPIRY:{position.position_id}")
        return "EXPIRED_UNRESOLVED"
    if not state_machine.exit_engine.time_exit_due(position, now_utc):
        return None
    return _attempt_exit(
        snapshot=None, indicators={}, state_machine=state_machine,
        account_id=account_id, execution_mode=execution_mode, now_utc=now_utc,
    )


def flatten_on_kill(
    *,
    state_machine: StateMachineV2,
    positions,
    account_id: str,
    execution_mode: str,
    clock: Callable[[], dt.datetime] = _utc_now,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """
    Close the open position after a kill, then return. The kill still blocks
    every entry; this is the single reduce-only order path it leaves open.

    Retries until the position is closed or the session ends. Returns True when
    flat. False means a position is still open and needs the operator.
    """
    while positions.has_open_position():
        if _on_session_clock(execution_mode) and not is_session_open(clock()):
            break
        status = _attempt_exit(
            snapshot=None, indicators={}, state_machine=state_machine,
            account_id=account_id, execution_mode=execution_mode,
        )
        _publish_state()
        if status == "EXIT":
            break
        if not _on_session_clock(execution_mode):
            break   # the SIM fill is deterministic; a retry cannot differ
        sleep(EXIT_RETRY_SECONDS)

    if not positions.has_open_position():
        print("[MARKET LOOP] Kill active: flat.")
        return True
    p = positions.get_open_position()
    print(
        f"[MARKET LOOP][CRITICAL] Kill active and NOT FLAT: {p.action} {p.quantity} "
        f"{p.symbol} {p.expiry} {p.strike}{p.right} is still open. Close it in TWS, "
        f"then record it with tools/resolve_position.py."
    )
    return False


def _publish_state() -> None:
    """Keep the operator console's view fresh (best-effort)."""
    try:
        from api.terminal_state import publish_state_file
        publish_state_file()
    except Exception:
        pass


# ==================================================
# Single decision cycle (extracted for testability)
# ==================================================

def market_step(
    *,
    snapshot,
    indicators: IndicatorAssertion,
    signal_engine: SignalEngine,
    state_machine: StateMachineV2,
    positions,
    account_id: str,
    execution_mode: str,
) -> str:
    """
    Run one decision cycle against a snapshot + indicators.

    Returns a short status: EXIT | EXIT_FAILED | HOLD | ENTRY | ENTRY_DENIED | ENTRY_FAILED | NO_SIGNAL.
    No network, no sleep — safe to drive directly from tests.
    """

    # --------------------------------------------------
    # EXIT SUPREMACY — manage an open position first.
    # --------------------------------------------------
    if positions.has_open_position():
        if state_machine.state == SystemState.MANAGING_POSITION:
            return _attempt_exit(
                snapshot=snapshot,
                indicators=indicators.required,
                state_machine=state_machine,
                account_id=account_id,
                execution_mode=execution_mode,
            )
        return "HOLD"

    # --------------------------------------------------
    # ENTRY — only when flat.
    # --------------------------------------------------
    result = signal_engine.evaluate(snapshot=snapshot, indicators=indicators)
    if result is None:
        return "NO_SIGNAL"

    intent, _context = result

    try:
        entry_env = state_machine.authorize_entry(
            intent=intent,
            snapshot=snapshot,
            execution_mode=execution_mode,
        )
    except Exception as e:
        print(f"[MARKET LOOP] entry not authorized: {e}")
        return "ENTRY_DENIED"

    ok = execute_and_apply(
        envelope=entry_env,
        state_machine=state_machine,
        account_id=account_id,
    )
    return "ENTRY" if ok else "ENTRY_FAILED"


# ==================================================
# MARKET LOOP (HOST)
# ==================================================

def run_market_loop(
    *,
    ops_config: OPSConfig,
    primary_symbol: Optional[str],
    state_machine: StateMachineV2,
    account_id: str,
    snapshot_provider,
    strategy_registry=None,   # retained for call-site compatibility (unused)
) -> None:
    """
    Market runtime host. Acquires data, computes indicators, and runs one
    market_step per cycle. Kill-dominant: a kill blocks entries, flattens any open
    position through the reduce-only exit path, and ends the loop.

    Data source: `snapshot_provider` is REQUIRED — a callable(symbol) ->
    MarketSnapshot | None, where None means "no new bar this cycle" (skip). The
    legacy SteadyAPI feed was removed; the live feed is IBKR (see
    market_data_ibkr_live.IBKRSnapshotProvider). With no provider the loop fails
    closed (engages kill) rather than run blind.
    """

    indicator_engine = IndicatorEngine()
    signal_engine = SignalEngine()
    positions = get_position_store()
    symbol = primary_symbol or "SPY"
    execution_mode = ops_config.mode

    # Seed-warmup: feed the session's prior bars through the IndicatorEngine now
    # so a freshly (re)started loop is warm and can act on the very next live
    # bar, instead of waiting ~35 minutes for indicators to warm in real time.
    # The hook is optional (getattr) and fail-soft, so SIM/replay providers that
    # don't expose it are unaffected. The provider leaves the latest bar for the
    # live loop, so nothing is double-counted.
    _warmup = getattr(snapshot_provider, "warmup_snapshots", None)
    if callable(_warmup):
        try:
            seeds = _warmup()
            for _s in seeds:
                indicator_engine.update(_s)
            if seeds:
                print(f"[MARKET LOOP] indicator seed-warmup: {len(seeds)} bars")
        except Exception as e:
            print(f"[MARKET LOOP] seed-warmup skipped: {e}")

    print("\n--- ROGUE MARKET RUNTIME STARTED (SignalEngine path) ---")
    iteration = 0
    next_clock_exit = 0.0

    try:
        while True:
            if kill_active():
                print("[MARKET LOOP] Kill active — exiting.")
                flatten_on_kill(
                    state_machine=state_machine,
                    positions=positions,
                    account_id=account_id,
                    execution_mode=execution_mode,
                )
                _publish_state()
                return

            iteration += 1

            if snapshot_provider is None:
                # Steady was removed; the loop requires an injected live feed
                # (see tools/run_paper_ibkr.py). Fail closed rather than run blind.
                engage_kill(reason="NO_SNAPSHOT_PROVIDER")
                print("[MARKET LOOP] No snapshot_provider — fail-closed halt.")
                continue  # the kill branch above flattens and returns

            if time.monotonic() >= next_clock_exit:
                clock_status = clock_exit_step(
                    now_utc=_utc_now(),
                    state_machine=state_machine,
                    positions=positions,
                    account_id=account_id,
                    execution_mode=execution_mode,
                )
                if clock_status is not None:
                    print(f"[MARKET LOOP] hard exit: {clock_status}")
                    _publish_state()
                    next_clock_exit = time.monotonic() + EXIT_RETRY_SECONDS
                    continue

            snapshot = snapshot_provider(symbol)
            if snapshot is None:
                _publish_state()  # heartbeat: keep the console's view fresh between bars
                time.sleep(1)
                continue  # no new bar yet — do not advance indicators

            indicators = indicator_engine.update(snapshot)
            if not isinstance(indicators, IndicatorAssertion):
                engage_kill(reason="INDICATOR_AUTHORITY_VIOLATION")
                continue  # the kill branch above flattens and returns

            status = market_step(
                snapshot=snapshot,
                indicators=indicators,
                signal_engine=signal_engine,
                state_machine=state_machine,
                positions=positions,
                account_id=account_id,
                execution_mode=execution_mode,
            )

            # Surface live state to the operator terminal (best-effort).
            try:
                from api.terminal_state import publish_frame
                publish_frame(snapshot=snapshot, indicators=indicators, signal_status=status)
            except Exception:
                pass

            # Optional SHADOW LLM read (OFF unless OLLAMA_SHADOW=1). Runs on a
            # daemon thread, throttled + single-flight, logged only. It is fully
            # isolated and can never affect this loop's decision, result, or timing.
            try:
                from advisory.shadow_runner import maybe_shadow
                maybe_shadow(
                    symbol=symbol,
                    spot=getattr(snapshot, "spot", None),
                    session=getattr(snapshot, "session", "REGULAR"),
                    req=indicators.required,
                    vwap=(getattr(indicators, "advisory", {}) or {}).get("VWAP"),
                    det_signal=status,
                    det_passed=indicators.required_passed,
                )
            except Exception:
                pass

            print(f"[HEARTBEAT] iter={iteration} status={status} spot={snapshot.spot}")
            time.sleep(1)

    except (KeyboardInterrupt, SystemExit):
        print("[MARKET LOOP] Shutdown signal received. Exiting cleanly.")
        return
