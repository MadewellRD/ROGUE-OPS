# ROGUE:OPS — Edge Roadmap (ROGUE-008)

**Date:** 2026-06-29   Owner: Will (options approval **Level 3**)   Engineer: Claude
**Premise (unchanged from GO_LIVE_PLAN):** a capital-ready machine ≠ an edge. This
doc is about whether an edge exists, tested evidence-first, before any wiring.

## The decisive result so far: we cannot predict direction

Backtest on 90 days of Massive 5-min RTH bars (55 sessions, 4,271 bars), trend
signal = EMA9/EMA21 + MACD-hist, walk-forward 60/40, 2 bps cost:

| Variant | In-sample (n, ret%, win%) | Out-of-sample (n, ret%, win%) |
|---|---|---|
| Long-only (calls) | 66, **+2.91%**, 45.5% | 48, **−2.29%**, 31.2% |
| Directional (calls **and** puts) | 123, −0.08%, 35.0% | 96, **−4.56%**, 30.2% |

Reading it honestly:

- In-sample-positive flips **negative** out-of-sample → overfit/noise, not signal.
- Adding the short side made it **worse**, not better — so "just add PUTs" is dead.
- This is the **underlying-move proxy.** A real long 0DTE option is *strictly worse*
  (theta decay + bid/ask). So a directional long-call/long-put system on this signal
  **loses money.** This matches every prior test (daily + intraday): breakeven-to-negative.

**Conclusion:** directional prediction is not our edge. Stop trying to time direction.

## What Level 3 actually unlocks (and what it doesn't)

Approved structures (no naked shorts — Level 4 — ever):

- **L2 — long calls/puts:** directional. *Tested: no edge.* Shelved.
- **L3 — debit verticals:** directional but cheaper/defined. Same directional dependency → same problem.
- **L3 — credit verticals / iron condors:** **non-directional.** Monetize *theta* + the
  tendency of an index to stay in a range intraday; **defined max loss** by construction.
  This is the only mechanism left whose edge does **not** depend on predicting direction —
  which is the thing we've repeatedly shown we can't do.

So the one honest shot left is **defined-risk premium/theta capture** (0DTE credit
spreads / iron condors), not direction.

## Why this is a real build, not a tweak

A premium-structure edge needs three things we don't have yet:

1. **Option-priced backtest.** The current harness simulates underlying % moves; it
   cannot see premium, theta, or IV — exactly the things a credit spread lives on. We need
   to backtest on **historical option prices** (Massive Options-Basic has historical option
   aggregates) and model spread entry credit → exit/expiry payoff, **including the tail
   losses** (premium selling = many small wins, occasional max-width losses).
2. **Multi-leg execution.** Today everything is single-leg (`OptionSpec` = one contract).
   Spreads need combo orders, multi-leg pricing, multi-leg sizing under the $250/day cap,
   and multi-leg position tracking + exit. That's a genuine architecture addition.
3. **Honest risk framing.** A defined-risk 0DTE condor can still lose its full width on a
   trend day; the daily-loss kill ($250) must bound a *spread's* worst case, not a single leg.

## Plan (evidence-gated, in order)

| Phase | Work | Gate to advance |
|---|---|---|
| **E1** | Option-priced backtest of a 0DTE credit spread / iron condor on Massive historical option data. Model credit, theta, max-loss tail. | Positive, cost-aware, **out-of-sample** expectancy **with the tail included**. If flat/negative → **stop**; keep the machine as a paper-evidence tool. |
| **E2** | *Only if E1 clears:* multi-leg execution architecture (combo orders, multi-leg sizing/pricing/tracking/exit) behind the existing gates. | Suite green; one paper multi-leg round-trip reconciled. |
| **E3** | Paper-forward the structure; score vs forward returns. | GO/NO-GO per `GO_LIVE_PLAN.md` (1-contract, $250 cap, signed re-cert). |

## Honest bottom line

We've now proven the negative cleanly: **ROGUE can't predict direction, and the short
side doesn't rescue it.** Level 3's real value isn't more directional bets — it's
**defined-risk premium structures** whose edge doesn't require direction. That's worth a
look, but it's a real build that must first clear an **option-priced backtest with the tail
losses included**. Until E1 shows a positive out-of-sample number, **capital stays NO-GO**
and the safest, most honest use of the (now P0-hardened) machine is gathering paper
evidence — not trading.

## E1 RESULTS — corrected 2026-12-26 (Massive; real option minute-aggregates)

0DTE iron condor on SPY, 2026-04-03 to 2026-07-02, **62 sessions**, walk-forward 60/40,
$6 cost/round-trip, entry ~10:00 ET, held to settlement at the 16:00 ET close. Five configs
(short-strike % OTM / wing width). Reproduce with `research.options_backtest.run(days=90,
end="2026-07-02", short_pct=..., wing=...)`.

| short% / wing | trades | exp $/trade | win % | worst | total | IS exp | **OOS exp** | OOS total |
|---|---|---|---|---|---|---|---|---|
| 0.4% / $2 | 62 | −13.58 | 61% | −174 | −842 | −6.76 | **−23.68** | −592 |
| 0.6% / $2 | 61 | −8.80 | 77% | −183 | −537 | −3.58 | **−16.32** | −408 |
| 0.8% / $3 | 61 | −2.08 | 90% | −280 | −127 | +9.53 | **−18.80** | −470 |
| 1.2% / $5 | 61 | −0.33 | 57% | −255 | −20 | +4.08 | **−6.68** | −167 |
| 0.6% / $5 | 62 | −0.65 | 77% | −451 | −40 | +12.92 | **−20.72** | −518 |

Three trades are missing: Massive returned an error for two option legs on one session.

**Verdict: NO EDGE. E1 gate = STOP.** Every config loses out-of-sample. Three of the five are
positive in-sample and then lose out-of-sample, which is what overfitting noise looks like,
not an edge. Pushing strikes further OTM raises the win rate to 90% but the tail losses grow
faster: the textbook premium-selling trap. This is the second edge family tested and
rejected: **directional (long calls/puts) = no edge; defined-risk premium (condors) = no edge.**

### What the correction changed

The run published on 2026-07-02 had two defects, both fixed in `research/options_backtest.py`:

1. **Settlement price.** It settled each condor on the day's last 5-minute bar, and Massive's
   bars include after-hours trading, so the price could be from as late as 19:55 ET. The mean
   error was $1.40 per session, and $14.37 on 2026-04-07. Settlement is now the last
   regular-session bar, which must end at the close; it is within $1.04 of the official
   daily close on every session.
2. **Missing sessions.** It read only the first page of underlying bars, which ended on
   2026-06-23, so it covered 55 sessions instead of 62.

Replaying the old method on the same data reproduces the published table to within a few
dollars per config, which confirms the data and the comparison. The original table, for the
record:

| short% / wing | exp $/trade | win % | worst | total | OOS exp | OOS total |
|---|---|---|---|---|---|---|
| 0.4% / $2 | −10.91 | 65% | −181 | −600 | −19.46 | −428 |
| 0.6% / $2 | −11.04 | 76% | −183 | −607 | −16.95 | −373 |
| 0.8% / $3 | −13.55 | 87% | −281 | −745 | −26.00 | −572 |
| 1.2% / $5 | −18.68 | 53% | −483 | −1028 | −30.03 | −661 |
| 0.6% / $5 | −15.29 | 78% | −451 | −841 | −32.23 | −709 |

Losses are smaller after correction, and the 1.2% / $5 and 0.6% / $5 configs are close to
breakeven over the whole sample. Sixty-two sessions are too few to tell a −$0.33 expectancy
from zero, so this result says there is no evidence of an edge, not that every condor
structure must lose.

## Conclusion

Both plausible edge families are exhausted and negative out-of-sample on real data. **There is
no demonstrated edge in this system.** Per the gate, we STOP: do not build E2/E3, do not
deploy capital. This is a *success* of the evidence process — a well-built, safe, audited
machine was prevented from trading a strategy that loses. The system's honest value is as a
hardened execution + research **platform**; real capital stays **NO-GO** until genuinely novel
signal research (e.g. IV/greeks/flow — now available on the data plan) produces a positive,
cost-aware, out-of-sample edge. Absent that, the disciplined answer is not to trade.

## Foundational forward-return study — 2026-07-05 (daily, 2 years, unlimited data)

Before expanding DTE / symbol / structure, tested the prerequisite: does ANY signal predict
N-day forward returns of the ETF, out-of-sample? Signals: ETF 10-day momentum, mega-cap
top-10 breadth-momentum (5d), breadth (% up). Targets: 1/3/5/7-day forward returns of
SPY/QQQ/IWM. Walk-forward 60/40, Pearson corr(signal, forward), IS vs OOS — 36 cells.

**Result: OOS correlations ≈ 0 (noise).** Only 1 of 36 cells exceeds |corr|≥0.10 — and it's
NEGATIVE, on IWM (weakest instrument). Signs flip IS→OOS. The few small-positive QQQ cells
(max OOS corr +0.076, ~0.6% of variance) are within chance across 36 tests. **No predictive
power: momentum and top-10 breadth do not forecast SPY/QQQ/IWM forward returns, any horizon.**

## FINAL edge conclusion

Three independent tests on real data, all negative out-of-sample:
1. 0DTE directional (long calls/puts, trend) — no edge.
2. 0DTE iron condor (5 configs, 62 expiries, corrected 2026-12-26) — no edge, every config negative OOS.
3. Multi-day forward returns from momentum + top-10 breadth (3 ETFs × 4 horizons) — OOS corr ≈ 0.

No signal tested predicts returns, so **no DTE, symbol, or structure choice will make money** —
the efficient-market result. **Capital is NO-GO, comprehensively and on evidence.** Further
edge work would require genuinely different inputs (options flow/positioning, event or
vol-surface signals) and is speculative, low-base-rate research — not more permutations of
price momentum. Disciplined outcome: do not trade real capital. The system's value is a
hardened execution + research platform, and the judgment to have proven the negative cleanly.
