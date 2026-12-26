#
# tools/test_options_backtest.py
#
# E1 payoff-core test: the Iron Condor settlement P&L is pure + deterministic, so it
# is unit-tested independently of the Massive data path (which is exercised live via
# research.options_backtest.run() in the console container).
#
#   python tools\test_options_backtest.py
#

import datetime as dt
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("ROGUE_OPS_HOME", tempfile.mkdtemp(prefix="rogue_optbt_test_"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from market.market_data_massive import Bar
from research.options_backtest import _day_map, condor_pnl, summarize

K = dict(net_credit=0.50, short_put_k=735, long_put_k=733, short_call_k=745, long_call_k=747, cost_usd=6.0)


def test_max_profit():
    # spot between the shorts: both spreads expire worthless -> keep full credit - cost
    assert condor_pnl(spot_close=740, **K) == 0.50 * 100 - 6.0


def test_put_side_max_loss():
    # below the long put: put spread loss capped at width 2
    assert condor_pnl(spot_close=730, **K) == round((0.5 - 2) * 100 - 6, 2)


def test_call_side_max_loss():
    assert condor_pnl(spot_close=750, **K) == round((0.5 - 2) * 100 - 6, 2)


def test_partial_breach():
    # 1 point past the short call (width 2): loss = 1
    assert condor_pnl(spot_close=746, **K) == round((0.5 - 1) * 100 - 6, 2)


def test_summarize_tail():
    s = summarize([44.0, 44.0, -156.0])
    assert s["n"] == 3 and s["worst"] == -156.0 and s["best"] == 44.0
    assert s["win_rate"] == round(100 * 2 / 3, 1)
    assert s["expectancy"] == round((44 + 44 - 156) / 3, 2)
    assert summarize([])["n"] == 0


def _bar(day, hh, mm, close, offset=-4):
    ts = dt.datetime.fromisoformat(f"{day}T00:00:00+00:00") + dt.timedelta(hours=hh - offset, minutes=mm)
    return Bar(t_ms=int(ts.timestamp() * 1000), open=close, high=close, low=close, close=close, volume=1)


def test_settles_at_the_regular_close():
    # The original defect: an after-hours print of 606 replaced the 600 close.
    normal, early, cut = "2026-06-24", "2026-11-27", "2026-06-25"
    days = _day_map([
        _bar(normal, 8, 0, 590.0), _bar(normal, 10, 0, 598.0), _bar(normal, 15, 55, 600.0),
        _bar(normal, 16, 0, 603.0), _bar(normal, 19, 55, 606.0),
        # 13:00 early close, in winter time: the 15:55 bar is after hours
        _bar(early, 10, 0, 700.0, -5), _bar(early, 12, 55, 702.0, -5), _bar(early, 15, 55, 709.0, -5),
        # closing bar missing: no settlement price, so no trade
        _bar(cut, 10, 0, 601.0), _bar(cut, 14, 0, 602.0),
    ])
    assert days == {normal: (598.0, 600.0), early: (700.0, 702.0)}, days


def main():
    test_max_profit()
    test_put_side_max_loss()
    test_call_side_max_loss()
    test_partial_breach()
    test_summarize_tail()
    test_settles_at_the_regular_close()
    print("OPTIONS BACKTEST PASS — iron-condor payoff (max-profit / partial / max-loss both sides) + tail summary + settlement at the regular close")


if __name__ == "__main__":
    main()
