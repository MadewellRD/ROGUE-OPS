#
# tools/paper_harness.py
#
# Test support: runs the real PAPER path (state machine -> envelope -> router ->
# IBKRBroker) against a fake IBKR session, with no ibapi and no network.
#
# FakeIBKR keeps its own book, so a test can ask what the broker really holds
# after rejects, timeouts, late fills and restarts.
#
# Import this before any other project module: it sets the environment.
#

import datetime as dt
import os
import sys
import tempfile
import types
from pathlib import Path

os.environ["ROGUE_OPS_HOME"] = tempfile.mkdtemp(prefix="rogue_paper_test_")
os.environ.update(
    OPS_MODE="PAPER", OPS_ENV="TEST", OPS_VERSION="test", EXECUTION_MODE="PAPER",
    MAX_DAILY_LOSS_USD="250", IBKR_ACCOUNT_ID="DU1", ROGUE_FORCE_MKT="0",
)
for _name in ("BROKER", "OPS_KILL_SWITCH", "ROGUE_LAST_ENTRY_ET"):
    os.environ.pop(_name, None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _install_ibapi_stub() -> None:
    def module(name, **attrs):
        m = types.ModuleType(name)
        m.__dict__.update(attrs)
        sys.modules[name] = m

    module("ibapi")
    module("ibapi.client", EClient=type("EClient", (), {}))
    module("ibapi.wrapper", EWrapper=type("EWrapper", (), {}))
    module("ibapi.order", Order=type("Order", (), {}))
    module("ibapi.contract", Contract=type("Contract", (), {}))


_install_ibapi_stub()

import broker.ibkr_broker as ibkr_broker
import broker.ibkr_runtime as ibkr_runtime
import execution.position_store as position_store
from advisory.indicator_authority import create_indicator_assertion
from advisory.signal_engine import SignalEngine
from broker.broker_truth import BrokerHolding, WorkingOrder
from capital import daily_loss_governor
from capital.account_balance_authority import AccountBalanceSnapshot
from capital.balance_store import write_snapshot
from execution.startup_reconcile import reconcile_startup
from execution.state_machine import StateMachineV2
from governance.paths import ops_home
from market.market_data import MarketSnapshot
from market.market_loop import market_step

ACCOUNT = "DU1"
SESSION_DAY = dt.date(2026, 7, 6)          # a summer Monday: ET is UTC-4


def at_et(hh: int, mm: int, day: dt.date = SESSION_DAY) -> dt.datetime:
    return dt.datetime(day.year, day.month, day.day, hh + 4, mm, tzinfo=dt.timezone.utc)


class FakeIBKR:
    """Stands in for IBKRRuntime. `script` holds one behaviour per upcoming
    order: "fill" (default), "no_fill", "late_fill" (fills after we gave up on
    it) or "raise". `quotes` holds upcoming (bid, ask) pairs."""

    def __init__(self):
        self.book = {}
        self.script = []
        self.quotes = []
        self.placed = []
        self.working = []
        self.answers_position_queries = True
        self._fills = {}
        self._next_id = 100

    def get_quote(self, _contract):
        return self.quotes.pop(0) if self.quotes else (1.00, 1.02)

    def next_order_id(self):
        self._next_id += 1
        return self._next_id

    def placeOrder(self, oid, contract, order):
        behaviour = self.script.pop(0) if self.script else "fill"
        if behaviour == "raise":
            raise ConnectionError("socket down")
        key = ibkr_runtime._contract_key(contract)
        self.placed.append((order.action, order.totalQuantity, key))
        if behaviour in ("fill", "late_fill"):
            signed = order.totalQuantity if order.action == "BUY" else -order.totalQuantity
            self.book[key] = self.book.get(key, 0) + signed
        if behaviour == "fill":
            self._fills[oid] = order.lmtPrice
        elif behaviour == "late_fill":
            self._late = (oid, order.lmtPrice)

    def wait_for_fill(self, oid, timeout):
        return self._fills.get(oid)

    def cancel_order(self, oid):
        pass

    def report_late_fill(self):
        oid, price = self._late
        self._fills[oid] = price

    def fill_price(self, oid):
        return self._fills.get(oid)

    def order_status(self, oid):
        return "Filled" if oid in self._fills else "Cancelled"

    def option_holdings(self):
        if not self.answers_position_queries:
            raise RuntimeError("IBKR_POSITIONS_TIMEOUT")
        return [BrokerHolding(ACCOUNT, k, q) for k, q in self.book.items() if q]

    def working_option_orders(self):
        return [WorkingOrder(oid, ACCOUNT, key, action, qty) for oid, key, action, qty in self.working]


class Engine:
    """One loop process. Building a new Engine on the same FakeIBKR is a restart:
    all in-memory state is new, the ops home and the broker's book are kept."""

    def __init__(self, ib: FakeIBKR, now: dt.datetime = None):
        self.ib = ib
        ibkr_runtime._RUNTIME = ib
        ibkr_broker._IBKR_BROKER = None
        position_store._POSITION_STORE = position_store.PositionStore()
        daily_loss_governor.reset()
        self.sm = StateMachineV2(ibkr_account_id=ACCOUNT)
        self.positions = self.sm.positions
        self.signals = SignalEngine()
        self.report = reconcile_startup(
            state_machine=self.sm, broker=ibkr_broker.get_ibkr_broker(),
            account_id=ACCOUNT, now_utc=now or dt.datetime.now(dt.timezone.utc),
        )

    @property
    def common(self) -> dict:
        return dict(state_machine=self.sm, positions=self.positions,
                    account_id=ACCOUNT, execution_mode="PAPER")

    def bar(self, ts: dt.datetime, rsi7: float = 55.0) -> str:
        """Feed one bar through the real decision cycle."""
        snapshot = MarketSnapshot(symbol="SPY", spot=600.0, timestamp_utc=ts,
                                  session="REGULAR", source="PAPER")
        indicators = create_indicator_assertion(required={
            "VWAP_Position": "above", "EMA(9)": 599.5, "EMA(21)": 598.0,
            "RSI(7)": rsi7, "RSI(14)": 52.0, "MACD_Histogram": 0.3, "ATR": 1.25,
        })
        return market_step(snapshot=snapshot, indicators=indicators,
                           signal_engine=self.signals, **self.common)

    @property
    def is_open(self) -> bool:
        return self.positions.has_open_position()


def arm_and_fund() -> None:
    (ops_home() / "ARM").write_text("test", encoding="utf-8")
    write_snapshot(AccountBalanceSnapshot(
        account_id="IBKR", currency="USD", net_liquidation=5000.0, available_funds=5000.0,
        excess_liquidity=5000.0, buying_power=5000.0,
        timestamp_utc=dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        .isoformat().replace("+00:00", "Z"),
        source="CAPITAL", snapshot_hash=None,
    ))


def clear_journal() -> None:
    (ops_home() / "position_journal.jsonl").unlink(missing_ok=True)


def is_flat(ib: FakeIBKR) -> bool:
    return not any(ib.book.values())
