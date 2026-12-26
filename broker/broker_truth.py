#
# broker/broker_truth.py
#
# Normalized view of what the broker actually holds and is working. Used by
# startup reconciliation and by the reduce-only check on every exit. Broker-SDK
# free, so it imports in SIM and CI.
#

from dataclasses import dataclass
from typing import Tuple


# (symbol, expiry YYYYMMDD, strike, right)
ContractKey = Tuple[str, str, float, str]


def contract_key(symbol: str, expiry: str, strike: float, right: str) -> ContractKey:
    """Canonical option identity. IBKR reports the right as C/CALL or P/PUT."""
    return (symbol.upper(), str(expiry)[:8], round(float(strike), 3), right[:1].upper())


@dataclass(frozen=True)
class BrokerHolding:
    """An option position at the broker. quantity is signed: long > 0, short < 0."""
    account: str
    key: ContractKey
    quantity: int


@dataclass(frozen=True)
class WorkingOrder:
    """An option order still live at the broker."""
    order_id: int
    account: str
    key: ContractKey
    action: str
    quantity: int
