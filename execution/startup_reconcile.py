#
# execution/startup_reconcile.py
#
# Startup reconciliation: journal vs broker.
#
# Runs before the loop's first cycle. The journal says what this system believes
# it holds; the broker says what is actually held and working. Any disagreement
# blocks new entries for the life of the process. A journaled position that the
# broker confirms is adopted, so exits resume managing it.
#
# Holdings this system did not open are never touched: they only block entries.
#

import datetime as dt
from dataclasses import dataclass, field, replace
from typing import List, Optional

from broker.broker_truth import contract_key
from capital.daily_loss_governor import restore_realized_pnl
from execution import position_journal
from execution.position import Position
from execution.state_machine import StateMachineV2
from market.session_calendar import to_eastern


@dataclass(frozen=True)
class ReconcileReport:
    adopted: Optional[Position]
    problems: List[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.problems


def _adoptable_quantity(position: Position, holdings: list, problems: List[str]) -> int:
    """How much of the journaled position the broker confirms."""
    key = contract_key(position.symbol, position.expiry, position.strike, position.right)
    sign = 1 if position.action == "BUY" else -1
    held = sign * sum(h.quantity for h in holdings if h.key == key)
    if held != position.quantity:
        problems.append(
            f"journal has {position.quantity} x {key} open, broker holds {held}"
        )
    return max(0, min(held, position.quantity))


def reconcile_startup(
    *,
    state_machine: StateMachineV2,
    broker,
    account_id: str,
    now_utc: dt.datetime,
) -> ReconcileReport:
    """
    `broker` provides option_holdings(account_id) and working_option_orders(account_id),
    and raises when it cannot answer.
    """
    problems: List[str] = []
    journaled: Optional[Position] = None
    adopted: Optional[Position] = None

    try:
        events = position_journal.read_events()
        journaled = position_journal.open_position(events)
        restore_realized_pnl(
            pnl_usd=position_journal.realized_pnl_on(events, to_eastern(now_utc).date())
        )
    except position_journal.JournalError as e:
        problems.append(f"position journal unusable: {e}")

    try:
        holdings = broker.option_holdings(account_id)
        orders = broker.working_option_orders(account_id)
    except Exception as e:
        problems.append(f"broker state unavailable: {e}")
        # The journal is the best evidence there is. Keep managing the position;
        # the reduce-only check still consults the broker before any exit.
        adopted = journaled
    else:
        own_key = None
        if journaled is not None:
            own_key = contract_key(
                journaled.symbol, journaled.expiry, journaled.strike, journaled.right
            )
            quantity = _adoptable_quantity(journaled, holdings, problems)
            if quantity:
                adopted = replace(journaled, quantity=quantity)
        for h in holdings:
            if h.key != own_key:
                problems.append(f"broker holds {h.quantity} x {h.key}, not in the journal")
        for o in orders:
            problems.append(
                f"order {o.order_id} is still working: {o.action} {o.quantity} x {o.key}"
            )

    if adopted is not None:
        state_machine.adopt_position(adopted)
    if problems:
        state_machine.block_entries("RECONCILE_MISMATCH: " + "; ".join(problems))

    report = ReconcileReport(adopted=adopted, problems=problems)
    print(
        f"[RECONCILE] {'clean' if report.clean else 'ENTRIES BLOCKED'}"
        f" adopted={adopted.position_id if adopted else None}"
    )
    for p in problems:
        print(f"[RECONCILE]   - {p}")
    return report
