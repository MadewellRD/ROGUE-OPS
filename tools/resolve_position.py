#
# tools/resolve_position.py
#
# Operator resolution for a journaled position the broker no longer holds (closed
# by hand in TWS, expired, or filled while the loop was down). Startup
# reconciliation blocks entries until such a position is accounted for.
#
# Appends a MANUAL_CLOSE event; nothing in the journal is edited or removed. It
# never contacts the broker and never places an order. Stop the loop first.
#
#   python tools\resolve_position.py                               (show the open position)
#   python tools\resolve_position.py --exit-price 0 --reason "expired worthless"
#

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from execution import position_journal


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Record how a journaled position was closed.")
    ap.add_argument("--exit-price", type=float, help="actual exit price per share (0 if it expired worthless)")
    ap.add_argument("--reason", help="how the position was closed")
    args = ap.parse_args(argv)

    position = position_journal.open_position(position_journal.read_events())
    if position is None:
        print("No open position in the journal.")
        return 0

    print(
        f"Open: {position.action} {position.quantity} {position.symbol} "
        f"{position.expiry} {position.strike}{position.right} @ {position.entry_price} "
        f"opened {position.opened_at_utc.isoformat()}"
    )
    if args.exit_price is None and args.reason is None:
        return 0
    if args.exit_price is None or not args.reason or args.exit_price < 0:
        print("Both a non-negative --exit-price and a --reason are required.")
        return 2

    pnl = position.realized_pnl(args.exit_price)
    position_journal.record_manual_close(
        position.position_id, exit_price=args.exit_price, realized_pnl_usd=pnl, reason=args.reason,
    )
    print(f"Recorded MANUAL_CLOSE, realized P&L {pnl:.2f} USD.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
