#
# tools/test_paper_lifecycle.py
#
# PAPER entry -> exit against a fake broker, through the real state machine,
# envelope, router and IBKR broker layer (ROGUE-015):
#   - the hard exit fires at 15:55 ET in summer, also when no bar arrives
#   - a blocked, raised or unfilled exit is retried until the position is closed
#   - a late fill is booked once, never sold twice
#   - a restart adopts the open position and restores the day's P&L
#   - any journal/broker mismatch blocks entries, never exits
#
#   python tools\test_paper_lifecycle.py
#

import dataclasses
import sys
import threading
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.paper_harness import (
    Engine, FakeIBKR, arm_and_fund, at_et, clear_journal, is_flat,
)

import tools.resolve_position as resolve_position
from broker.broker_truth import contract_key
from broker.ibkr_runtime import IBKRRuntime
from capital.daily_loss_governor import current_realized_pnl
from execution import position_journal
from execution.execution_envelope import ExecutionEnvelope
from execution.execution_router import execute
from execution.state_machine import SystemState
from governance.kill_switch import kill_active
from governance.paths import ops_home
from market.market_loop import clock_exit_step


def _fresh():
    clear_journal()
    ib = FakeIBKR()
    return ib, Engine(ib)


def _with_open_position():
    ib, eng = _fresh()
    assert eng.report.clean
    assert eng.bar(at_et(11, 0)) == "ENTRY"
    assert eng.is_open and not is_flat(ib)
    return ib, eng


def _events():
    return [e["event"] for e in position_journal.read_events()]


def test_round_trip_exits_at_1555_et():
    ib, eng = _with_open_position()
    assert eng.bar(at_et(15, 54)) == "HOLD"
    assert eng.bar(at_et(15, 55)) == "EXIT"
    assert is_flat(ib) and not eng.is_open and eng.sm.state == SystemState.IDLE
    assert _events() == ["OPEN", "CLOSE"]


def test_hard_exit_without_a_bar():
    ib, eng = _with_open_position()
    assert clock_exit_step(now_utc=at_et(15, 54), **eng.common) is None
    assert clock_exit_step(now_utc=at_et(15, 55), **eng.common) == "EXIT"
    assert is_flat(ib) and not eng.is_open


def test_failed_exits_are_retried():
    for label, sabotage in {
        "blocked, no bid": lambda ib: ib.quotes.append((None, None)),
        "broker raised": lambda ib: ib.script.append("raise"),
        "no fill": lambda ib: ib.script.append("no_fill"),
    }.items():
        ib, eng = _with_open_position()
        sabotage(ib)
        assert eng.bar(at_et(15, 55)) == "EXIT_FAILED", label
        assert eng.sm.state == SystemState.MANAGING_POSITION and eng.is_open, label
        assert eng.bar(at_et(15, 56)) == "EXIT", label
        assert is_flat(ib) and not eng.is_open, label
        assert _events() == ["OPEN", "EXIT_FAILED", "CLOSE"], label
    assert not kill_active()


def test_late_fill_is_not_sold_twice():
    ib, eng = _with_open_position()
    ib.script.append("late_fill")
    assert eng.bar(at_et(15, 55)) == "EXIT_FAILED"
    # Broker is already flat but the fill report has not arrived: do not re-sell.
    assert eng.bar(at_et(15, 56)) == "EXIT_FAILED"
    ib.report_late_fill()
    assert eng.bar(at_et(15, 57)) == "EXIT"
    assert is_flat(ib) and not eng.is_open
    assert [p[0] for p in ib.placed] == ["BUY", "SELL"]


def test_exit_waits_for_a_working_order_and_for_broker_truth():
    ib, eng = _with_open_position()
    key = next(iter(ib.book))
    ib.working.append((55, key, "SELL", 1))
    assert eng.bar(at_et(15, 55)) == "EXIT_FAILED"
    ib.working.clear()
    ib.answers_position_queries = False
    assert eng.bar(at_et(15, 56)) == "EXIT_FAILED"
    ib.answers_position_queries = True
    assert eng.bar(at_et(15, 57)) == "EXIT"
    assert is_flat(ib)


def test_router_refuses_an_exit_that_does_not_reduce():
    ib, eng = _with_open_position()
    good = eng.positions.get_open_position().to_exit_intent()
    for bad in (
        dataclasses.replace(good, quantity=2),
        dataclasses.replace(good, action="BUY"),
        dataclasses.replace(good, option=dataclasses.replace(good.option, strike=601.0)),
    ):
        env = ExecutionEnvelope.create(intent=bad, action="EXIT", execution_mode="PAPER",
                                       ops_state="CLEAR", risk_ok=True, authorized=True)
        assert execute(env, "DU1").reason == "EXIT_NOT_REDUCE_ONLY"
    assert len(ib.placed) == 1


def test_restart_adopts_position_and_restores_pnl():
    ib, eng = _with_open_position()
    ib.quotes.append((0.50, 0.52))
    assert eng.bar(at_et(12, 0), rsi7=75.0) == "EXIT"          # 1.02 -> 0.50
    assert current_realized_pnl() == -52.0
    assert eng.bar(at_et(12, 5)) == "ENTRY"
    before = eng.positions.get_open_position()

    eng = Engine(ib)
    assert eng.report.clean, eng.report.problems
    assert eng.positions.get_open_position() == before
    assert eng.sm.state == SystemState.MANAGING_POSITION
    assert current_realized_pnl() == -52.0
    assert eng.bar(at_et(15, 55)) == "EXIT"
    assert is_flat(ib)


def test_mismatches_block_entries():
    # Broker holds something the journal does not know about: left alone.
    ib, _ = _fresh()
    ib.book[contract_key("SPY", "20260706", 610, "C")] = 1
    eng = Engine(ib)
    assert not eng.report.clean and not eng.is_open
    assert eng.bar(at_et(11, 0)) == "ENTRY_DENIED" and not ib.placed

    # An order is still working.
    ib, _ = _fresh()
    ib.working.append((9, contract_key("SPY", "20260706", 600, "C"), "BUY", 1))
    assert Engine(ib).bar(at_et(11, 0)) == "ENTRY_DENIED"

    # Broker cannot answer: entries blocked, the journaled position still managed.
    ib, _ = _with_open_position()
    ib.answers_position_queries = False
    eng = Engine(ib)
    assert eng.is_open and not eng.report.clean
    ib.answers_position_queries = True
    assert eng.bar(at_et(15, 55)) == "EXIT" and is_flat(ib)
    assert eng.bar(at_et(11, 0)) == "ENTRY_DENIED"


def test_operator_resolution_unblocks():
    # The journal has a position the broker no longer holds (July 2026 case).
    ib, _ = _with_open_position()
    ib.book.clear()
    eng = Engine(ib)
    assert not eng.is_open and eng.bar(at_et(11, 0)) == "ENTRY_DENIED"
    assert resolve_position.main(["--exit-price", "0"]) == 2, "a reason is required"
    assert resolve_position.main(["--exit-price", "0", "--reason", "expired worthless"]) == 0
    assert _events() == ["OPEN", "MANUAL_CLOSE"]
    eng = Engine(ib)
    assert eng.report.clean and current_realized_pnl() == -102.0


def test_damaged_journal_blocks_entries():
    ib, _ = _with_open_position()
    path = ops_home() / "position_journal.jsonl"
    path.write_text(path.read_text(encoding="utf-8").replace('"quantity": 1', '"quantity": 9'), encoding="utf-8")
    eng = Engine(ib)
    assert any("hash chain" in p for p in eng.report.problems), eng.report.problems
    assert eng.bar(at_et(11, 0)) == "ENTRY_DENIED"


def test_runtime_reads_broker_truth():
    # The real IBKRRuntime callbacks, driven by a scripted session.
    def contract(sec_type="OPT", right="CALL"):
        return types.SimpleNamespace(symbol="SPY", secType=sec_type, strike=600.0, right=right,
                                     lastTradeDateOrContractMonth="20260706")

    def order(action):
        return types.SimpleNamespace(action=action, totalQuantity=1, account="DU1", permId=7)

    rt = IBKRRuntime.__new__(IBKRRuntime)
    rt._truth_lock = threading.Lock()
    rt._holdings = rt._open_orders = None
    rt._holdings_done, rt._open_orders_done = threading.Event(), threading.Event()
    rt.cancelPositions = lambda: None

    def positions():
        rt.position("DU1", contract(), 1.0, 102.0)
        rt.position("DU1", contract(right="P"), 0.0, 0.0)       # closed today
        rt.position("DU1", contract(sec_type="STK"), 5.0, 600.0)
        rt.positionEnd()

    def open_orders():
        rt.openOrder(3, contract(), order("SELL"), types.SimpleNamespace(status="Submitted"))
        rt.openOrder(4, contract(), order("SELL"), types.SimpleNamespace(status="Cancelled"))
        rt.openOrderEnd()

    rt.reqPositions, rt.reqAllOpenOrders = positions, open_orders
    key = contract_key("SPY", "20260706", 600, "C")
    assert [(h.key, h.quantity) for h in rt.option_holdings()] == [(key, 1)]
    assert [(o.order_id, o.key, o.action) for o in rt.working_option_orders()] == [(3, key, "SELL")]

    # No answer must raise, never read as "flat".
    rt.reqPositions = lambda: None
    try:
        rt.option_holdings(timeout=0.01)
    except RuntimeError as e:
        assert "TIMEOUT" in str(e)
    else:
        raise AssertionError("an unanswered position query must raise")


def test_position_held_past_expiry_engages_kill():
    # Last: the in-process kill is irreversible.
    ib, eng = _with_open_position()
    assert clock_exit_step(now_utc=at_et(16, 0), **eng.common) == "EXPIRED_UNRESOLVED"
    assert kill_active() and len(ib.placed) == 1, "no order after the option stopped trading"


def main() -> None:
    arm_and_fund()
    test_round_trip_exits_at_1555_et()
    test_hard_exit_without_a_bar()
    test_failed_exits_are_retried()
    test_late_fill_is_not_sold_twice()
    test_exit_waits_for_a_working_order_and_for_broker_truth()
    test_router_refuses_an_exit_that_does_not_reduce()
    test_restart_adopts_position_and_restores_pnl()
    test_mismatches_block_entries()
    test_operator_resolution_unblocks()
    test_damaged_journal_blocks_entries()
    test_runtime_reads_broker_truth()
    test_position_held_past_expiry_engages_kill()
    print("PAPER LIFECYCLE PASS — 15:55 ET exit, retries, late fill, restart adoption, mismatch blocks entries")


if __name__ == "__main__":
    main()
