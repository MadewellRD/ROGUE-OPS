#
# tools/test_kill_flatten.py
#
# The kill switch closes the open position instead of abandoning it:
#   - the kill still blocks every entry and any ordinary exit envelope
#   - one sealed, audited, reduce-only exit path stays open, and is retried
#   - outside the session it sends nothing and reports NOT FLAT
#   - a position that was open when a killed process died is flattened on restart
#
#   python tools\test_kill_flatten.py
#

import dataclasses
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.paper_harness import ACCOUNT, Engine, FakeIBKR, arm_and_fund, at_et, is_flat

from execution.execution_contracts import ExecutionIntent, OptionSpec
from execution.execution_envelope import ExecutionEnvelope
from execution.execution_router import execute
from governance.audit_store import get_audit_store
from governance.kill_switch import engage_kill
from market import market_loop
from market.market_loop import flatten_on_kill
from ops_config import load_ops_config


def _envelope(action, intent, **kw):
    return ExecutionEnvelope.create(intent=intent, action=action, execution_mode="PAPER",
                                    ops_state="CLEAR", risk_ok=True, authorized=True, **kw)


def _raises(fn) -> bool:
    try:
        fn()
    except RuntimeError:
        return True
    return False


def main() -> None:
    arm_and_fund()
    ib = FakeIBKR()
    eng = Engine(ib)
    assert eng.bar(at_et(11, 0)) == "ENTRY"
    exit_intent = eng.positions.get_open_position().to_exit_intent()
    pre_kill_exit = _envelope("EXIT", exit_intent)

    engage_kill(reason="operator: console kill")

    # The kill still blocks everything except the flattening exit.
    entry_intent = ExecutionIntent.new(
        symbol="SPY", qty=1, action="BUY", sec_type="OPT", strategy_tag="T",
        option=OptionSpec(expiry="20260706", strike=600.0, right="C"))
    assert _raises(lambda: _envelope("ENTRY", entry_intent))
    assert _raises(lambda: _envelope("ENTRY", entry_intent, kill_exit=True))
    assert _raises(lambda: _envelope("EXIT", exit_intent))
    assert execute(pre_kill_exit, ACCOUNT).reason == "KILL_SWITCH"
    forged = dataclasses.replace(pre_kill_exit, kill_exit=True)
    assert execute(forged, ACCOUNT).reason == "ENVELOPE_SEAL_INVALID", "kill_exit is sealed"
    assert len(ib.placed) == 1, "only the entry has reached the broker"

    # Market closed: nothing is sent, and the operator is told.
    assert flatten_on_kill(clock=lambda: at_et(16, 30), sleep=lambda s: None, **eng.common) is False
    assert eng.is_open and len(ib.placed) == 1

    # The process dies while still holding. The next one adopts and flattens
    # through the real loop, retrying past a no-fill and a broker error.
    eng = Engine(ib)
    assert eng.is_open and eng.report.clean, eng.report.problems
    ib.script += ["no_fill", "raise"]
    sleeps = []
    flatten = market_loop.flatten_on_kill
    market_loop.flatten_on_kill = lambda **kw: flatten(
        clock=lambda: at_et(12, 0), sleep=sleeps.append, **kw)
    market_loop.run_market_loop(
        ops_config=load_ops_config(), primary_symbol="SPY", state_machine=eng.sm,
        account_id=ACCOUNT, snapshot_provider=lambda _s: None,
    )
    assert is_flat(ib) and not eng.is_open
    assert sleeps == [market_loop.EXIT_RETRY_SECONDS] * 2

    kinds = [r["record_type"] for r in get_audit_store().all_records()]
    assert kinds.count("KILL_EXIT_AUTHORIZED") == 3 and kinds[-1] == "BROKER_EXIT", kinds

    print("KILL FLATTEN PASS — entries blocked, sealed reduce-only exit retried to flat, restart covered")


if __name__ == "__main__":
    main()
