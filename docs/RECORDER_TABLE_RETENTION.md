# Recorder table retention — adopted policy (owner-approved 2026-11-30)

Status: **ADOPTED 2026-11-30 by the owner.** This document is the
scheduling record for the four recorder tables that have no retention
rule. It authorizes no deletion today: every deletion below waits for
its verdict clock, and acting on a clock is a separate, separately
verified step at that time.

Confirmed 2026-12-08: correction 5 of the standing-rules audit
re-adopted items 1–2 of the 2026-11-30 open-decisions sheet — the
three verdict clocks below and the 45-day score-hours cap noted at
the end of this document — and added the footprint-declaration
requirement for future registrations and recorders, recorded in
ACTIVE_TASK.md ("Registration requirements and policy adoptions").

## The tables and the registered cost

| Table | Role |
|---|---|
| `rival_settlement_index_ticks` | Raw settlement-index ticks; fair-value and late-window recompute their frozen math from these |
| `rival_kalshi_threshold_snapshots` | Kalshi threshold snapshots; G-C grades one observation per snapshot row |
| `rival_threshold_market_snapshots` | Polymarket threshold snapshots; G-C grading and the N1 forward sample |
| `rival_options_surface_snapshots` | Deribit options surface; the N1 forward arm calibrates from the full surface (BTC and ETH, calls and puts) |

Measured 2026-11-30: combined stock ≈1.03 GiB, combined growth
≈102.8 MB/day ≈ 3.1 GB/month (6-day mean). That growth is accepted as
the registered cost of the frozen tests until their verdicts land.

## The policy

**Wholesale deletion of each table only after its test's verdict —
never thinning, never pre-verdict deletion.**

Every pre-verdict thinning option was examined and disqualified in the
2026-11-30 open-decisions sheet: the fair-value and late-window tests
recompute frozen math from the raw ticks, G-C grades one observation
per snapshot row of settled contracts, and the N1 forward evaluator
(not yet built) needs the full estate, including puts/ETH surface rows
and per-snapshot fee schedules. The three snapshot tables also share
identical `snapshot_at` instants that graders join on exactly, so any
instant-level thinning would silently lose observations.

## Verdict clocks

1. **`rival_settlement_index_ticks`** — deletable only after the
   fair-value Polymarket verdict, the late-window verdict, AND the
   late-window refined-core verdict (registered 2026-12-09 in
   ACTIVE_TASK.md) are all final. Late-window deadline:
   **2027-01-31** (plus the fair-value PM one borderline +7-day
   extension, if triggered); refined-core deadline: **2027-03-09**.
   No registered test reads ticks after that.
2. **`rival_kalshi_threshold_snapshots`** — deletable after the G-C
   verdict is treated as final. **Prep gap (open):** the Kalshi
   recorder's own governing registration was not located in the docs
   read for the decisions sheet; it must be located and checked
   against this clock before the clock is acted on.
3. **`rival_threshold_market_snapshots` + `rival_options_surface_snapshots`**
   — deletable after BOTH the G-C verdict AND the N1 forward verdict
   (or a formal NOT-MEASURABLE close of the N1 forward arm). The
   binding constraint is N1 forward accrual (planning range in its
   amendment: ~2–6 months from recorder deploy).

**Prep gap (open):** whether G-C has already printed a verdict was
not measured when this policy was adopted (the grader was not run
under the read-only scope of the decisions sheet). Confirm before
acting on clocks 2 or 3.

## Sub-threshold quote table (added 2026-12-09)

**`rival_family_quote_shadow_subthreshold`** — footprint and disposal
declaration, per correction 5's structural rule. Built under the
correction 5 rider (sub-threshold quote recorder, approved
2026-12-08): it records executable entry/exit quotes for forecasts
whose challenger AND incumbent probabilities both sit strictly inside
the (0.44, 0.56) band — the population the main quote recorder never
captured, which is why the 56/44 threshold's sensitivity was
unmeasurable from saved data. Identical schema and row shape to
`rival_family_quote_shadow`; the same graces, $25 depth check, and
60-row per-observation cap bound its rate. It is a separate table on
purpose: the promotion gate reads `rival_family_quote_shadow` for its
coverage denominator and after-cost legs, and writing both-CASH rows
there would shift gate inputs. `SCORE_THRESHOLD` is unchanged.

- **Footprint:** one new table, same columns and row size as
  `rival_family_quote_shadow`. The both-CASH share of forecast
  issuance is NOT MEASURED in the saved records, so no rows/day
  figure is claimed at build time; the first production week is to be
  measured and the figure appended here.
- **Disposal clock:** wholesale deletion only after the 56/44
  sensitivity question this table exists to answer has been read
  from its data AND the owner's decision on the constant is recorded
  (keep or move) — never thinning, never pre-read deletion. This
  table is deliberately NOT in `retention.py`'s aged quote-evidence
  deletion; acting on this clock ships as its own verified change,
  exactly like the clocks above.

## Shared book recording restored (2026-12-11) — growth registration

The convergence book collector was switched off on 2026-12-10 when
the convergence test closed. That stop also froze every other test
that reads `rival_convergence_book_snapshots` — the late-window
grader, the refined-core grader, and the fair-value Polymarket arm
all take their window universe from that table alone (board_feed's
streamed loader; fair_value_evaluation.load_windows) — leaving
late-window accrual stuck at 723 calls / 14 of 21 days with its
verdict read due. On 2026-12-11 the recording was restored
(recording only; the convergence evaluator, its jobs, and its
closed registration were not restarted).

- **Footprint of the resumed growth:** the collector's historical
  rate was ~20,000 rows/day (~298 MB over its first 21.6 days,
  ~14 MB/day). The first production week after restoration is to be
  measured and the figure appended here.
- **Disposal clock (resumed rows only):** rows recorded from the
  2026-12-11 restoration forward are deletable wholesale only after
  the late-window, refined-core, AND fair-value Polymarket verdicts
  are all final — the same events as clock 1 above — by their own
  verified change; never thinning, never pre-verdict deletion. The
  PRE-STOP stock's disposal is unchanged by this registration: it
  remains the owner's open decision, exactly as it stood.

## Tail book table (added 2026-12-11)

**`rival_late_window_book_tail`** — footprint and disposal
declaration, per correction 5's structural rule. Built for the
execution simulator's post-decision evidence: the convergence
collector's snapshots stop at a median of +805s into the 900s window
(the shared reader's 90-seconds-left admission gate drops the
contract at +810s), so the simulator's latency (5s/30s) and
sell-early wallets had zero fill evidence in 111 of 111 recorded
core-call windows. This table records the same Polymarket 15-minute
Up books from +600s through window close, with the convergence
collector's fail-closed validation. It is a separate table on
purpose: the frozen fair-value / late-window graders select their
decision snapshot from `rival_convergence_book_snapshots` (closest
to +840s within ±45s), and tail rows there would move that
selection mid-accrual. No grader reads this table; the execution
simulator's CLI is its only reader.

- **Footprint:** estimated at build time at ~3,840 rows/day
  (4 assets × 96 windows/day × ~10 snapshots from +600s at a 30s
  cadence), roughly 1 MB/day. The first production week is to be
  measured and the figure appended here.
- **Disposal clock:** wholesale deletion only after BOTH the
  late-window verdict AND the late-window refined-core verdict are
  final (the same events as clock 1 above; deadlines 2027-01-31 and
  2027-03-09) — never thinning, never pre-verdict deletion. This
  table is deliberately NOT in `retention.py`'s aged deletion rules;
  acting on this clock ships as its own verified change, exactly
  like the clocks above.

## What this policy is not

- It is not a retention rule in `retention.py`, and no code deletes
  these tables. When a clock fires, the deletion ships as its own
  change through the normal pipeline, with the verdict cited.
- It does not stop any recorder. Recording continues; the ~3.1
  GB/month growth continues until the clocks fire.
- It does not cover `rival_shadow_score_hours` /
  `rival_shadow_score_built`: those gained a 45-day cap in
  `retention.py` rule 8 on the same date, because no test evidence
  depends on them past the fold-proof window.
