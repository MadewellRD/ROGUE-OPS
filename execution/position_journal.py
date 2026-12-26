#
# execution/position_journal.py
#
# Durable position journal (PAPER / CAPITAL).
#
# The PositionStore is in-memory, so on its own a restart forgets an open
# position and the day's realized P&L. This append-only, hash-chained JSONL file
# under ROGUE_OPS_HOME records every open, close and failed exit, and startup
# reconciliation rebuilds state from it (execution/startup_reconcile.py).
#
# Events: OPEN, CLOSE, EXIT_FAILED, MANUAL_CLOSE (operator resolution).
#
# Guarantees:
# - Append-only: records are never edited or removed; each append is fsynced
# - Tamper-evident: every record carries the previous record's hash
# - Fail-closed: a damaged journal raises JournalError instead of being guessed at
#
# SIM and REPLAY are never journaled.
#

import dataclasses
import datetime as dt
import hashlib
import json
import os
from typing import Any, Dict, List, Optional

from execution.position import Position
from governance.paths import ops_home
from market.session_calendar import to_eastern

GENESIS_HASH = "0" * 64
_CLOSING_EVENTS = ("CLOSE", "MANUAL_CLOSE")


class JournalError(RuntimeError):
    """The journal cannot be read or its hash chain does not verify."""


def is_journaled(execution_mode: str) -> bool:
    return execution_mode not in ("SIM", "REPLAY")


def journal_path():
    return ops_home() / "position_journal.jsonl"


# ==================================================
# Read
# ==================================================

def _hash(record: Dict[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def read_events() -> List[Dict[str, Any]]:
    """All events in order, with the hash chain verified."""
    path = journal_path()
    if not path.exists():
        return []
    events: List[Dict[str, Any]] = []
    prev = GENESIS_HASH
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        try:
            record = json.loads(line)
            valid = record["prev_hash"] == prev and record["hash"] == _hash(record)
        except (ValueError, KeyError, TypeError) as e:
            raise JournalError(f"{path} line {n} is unreadable: {e}") from e
        if not valid:
            raise JournalError(f"{path} line {n} breaks the hash chain")
        prev = record["hash"]
        events.append(record)
    return events


def open_position(events: List[Dict[str, Any]]) -> Optional[Position]:
    """The position left open by the event sequence, if any."""
    current: Optional[Dict[str, Any]] = None
    for e in events:
        if e["event"] == "OPEN":
            current = e["position"]
        elif e["event"] in _CLOSING_EVENTS:
            current = None
    if current is None:
        return None
    fields = dict(current)
    fields["opened_at_utc"] = dt.datetime.fromisoformat(fields["opened_at_utc"])
    return Position(**fields)


def realized_pnl_on(events: List[Dict[str, Any]], day_et: dt.date) -> float:
    """Realized P&L of the trades closed on one ET trading day."""
    return round(sum(
        e["realized_pnl_usd"] for e in events
        if e["event"] in _CLOSING_EVENTS
        and to_eastern(dt.datetime.fromisoformat(e["ts_utc"])).date() == day_et
    ), 2)


# ==================================================
# Append
# ==================================================

def _append(event: str, fields: Dict[str, Any]) -> None:
    events = read_events()
    record = {
        "seq": len(events) + 1,
        "ts_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "event": event,
        **fields,
        "prev_hash": events[-1]["hash"] if events else GENESIS_HASH,
    }
    record["hash"] = _hash(record)
    path = journal_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())


def record_open(position: Position) -> None:
    fields = dataclasses.asdict(position)
    fields["opened_at_utc"] = position.opened_at_utc.isoformat()
    _append("OPEN", {"position": fields})


def record_close(position_id: str, *, exit_price: float, realized_pnl_usd: float) -> None:
    _append("CLOSE", {
        "position_id": position_id,
        "exit_price": exit_price,
        "realized_pnl_usd": realized_pnl_usd,
    })


def record_exit_failed(position_id: str, *, reason: str, kill_exit: bool) -> None:
    _append("EXIT_FAILED", {
        "position_id": position_id, "reason": reason, "kill_exit": kill_exit,
    })


def record_manual_close(
    position_id: str, *, exit_price: float, realized_pnl_usd: float, reason: str
) -> None:
    _append("MANUAL_CLOSE", {
        "position_id": position_id,
        "exit_price": exit_price,
        "realized_pnl_usd": realized_pnl_usd,
        "reason": reason,
    })
