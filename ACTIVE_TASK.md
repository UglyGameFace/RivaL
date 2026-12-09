# RivaL ACTIVE_TASK — canonical execution plan

Updated 2026-12-08. This is a repository checkpoint, not a global task lock; prior details remain in Git history. The current user-directed priority below supersedes older next-action lists.

## Current user-directed priority — model measurement integrity

- Objective: repair the demonstrated G-D evidence-unit and signed-reporting defects before expanding model designs. The owner authorized implementation on 2026-11-25 after the model-quality diagnosis.
- Branch: `fix/model-evidence-integrity-20261125`; base `main@2300c54f`. Existing overlapping board PRs #777/#778/#779 are merged and retained. No competing open PR was returned at task start.
- Root causes: G-D counted venue/instrument identities (roughly 8–9 per coin) toward a 40-cluster floor; live grading reused a nonnegative, two-decimal operations sanitizer; exchange historical-UP-frequency baselines were described as market-implied prices.
- Changes: versioned G-D coin/target-clock clusters shared across venues/horizons; unchanged numeric floors and verdict legs; signed six-decimal metrics through receipt storage and rendering; explicit exchange baseline identity and separate target-clock counts; bounded streaming of the live-grade reader instead of materializing its full week. Prior result rows and frozen verdicts remain intact.
- Validation: focused Python/Node integration checks and Ruff pass locally (119 focused tests at the current checkpoint). Full SQLite suite, hosted PostgreSQL CI, main integration, Worker source/binding readback and fresh signed production receipt are pending. Do not infer deployment or model improvement from this record.
- Latest authenticated pre-change receipt: [45559873842](https://github.com/UglyGameFace/RivaL/actions/runs/45559873842), captured 2026-11-25T06:21:26Z: 0 qualified / 96 evaluated paper scopes; 34 workbench candidates = 0 PASS, 18 KILL, 15 NOT_MEASURABLE, 1 DATA-BLOCKED. Live exchange grade had 183,244 settled venue/horizon rows in its rolling week; its old sanitized accuracies were approximately 50% model / 51% baseline. Scope counts are not counts of different model designs.
- Production validation and cleanup: update this checkpoint with the PR, actual checks, deployed source/receipt evidence and safe branch retirement. Keep #299/#6 open: a measurement repair does not resolve model quality. Preserve the independent #347/#554 reliability work and all unrelated work.
- Research focus: pause expansion, complete current frozen tests, then consider only a registered Polymarket BTC 15m proposal after the standing price-first requirement is met. Use its issuance-time market price and executable costs; one changed input family, untouched future outcomes, no holdout mining. Existing broader recorders/tests continue. Trial issuance was resumed 2026-11-25 on the owner's direct order (decision below); no live gate is relaxed — issuance only lets evidence accrue again. Details: [MODEL_EVIDENCE_INTEGRITY.md](docs/MODEL_EVIDENCE_INTEGRITY.md).

## Objective and immutable gates
Recover authenticated, chronologically eligible XMarket history; maintain independent prospective shadows; prove source-baseline and executable after-cost performance before promotion; verify Discord next-target and settlement behavior. No real orders, retroactive forecasts, holdout mining, recurring historical retraining, or relaxed gates (>=150 independent forward targets, >=21 UTC days, >=80% matched quotes, positive robust after-cost versus baseline).

## Standing truth
No qualified predictive improvement or promotion has been established. The current authenticated counts are in the checkpoint above. The live exchange model is the per-stream online logistic (`prospective-logistic-persistent-v3`); its probability comparator is historical UP frequency frozen at issuance. Prediction-market book screens use the exact market's issuance-time probability. Neither an exchange probability score nor a baseline-implied unit-payout diagnostic proves executable after-cost performance. Engineering completeness is not profitable performance, and neither 21 days of real time nor provider releases can be fabricated.

## Standing registration aim (ratified 2026-11-29, policy audit decision 5)

Where new registrations should aim, per the audit's flicker map —
the places a real edge has repeatedly almost shown up in the graded
record. In priority order:

1. **Settlement mechanics** — edges in how contracts settle, not in
   predicting direction (the late-window test is the working example:
   near-determined states held 85.6% of the time on a 5–10bp lead
   with 3 minutes left).
2. **60-minute and longer horizons** — BTC 60m is the standing
   flicker; 5m/15m directional space is saturated and measured dead.
3. **Contract-type-separated designs** — Above/Dip barrier types
   graded apart (ΔBrier −0.0196 / −0.0058 in the record), never
   blended into a directional pool.
4. **Extreme price bands** — the 0.90–0.97 band is the only positive
   after-fee census in the record; calm regimes (91.5% vs 82.1%
   baseline hit rate) are the regime split to test with it.

And the negative rule: **stop registering pooled 5m/15m directional
designs.** That family shape has been measured to death — the pooled
gate read FAIL on every leg that matters and the designs were retired
2026-11-29 (PR #822). A new registration that is a pooled 5m/15m
directional design needs an owner decision recorded in its
registration before it uses the fast-lane template at all.

## Registration requirements and policy adoptions (owner-adopted 2026-12-08)

Adopted by the owner on 2026-12-08 from the standing-rules audit
(corrections 1–5). These bind registrations made after 2026-12-08
only; no existing or frozen test changes — every registered test
keeps its floors, deadlines, and terms exactly as frozen.

### Feasibility record and early-close clauses (correction 1)

Every new registration must carry a feasibility record before its
floors freeze: the signal's measured firing rate from a
pre-registration observation window, and a floor/deadline pair that
is reachable at that rate with ≥2× margin. A registration whose
floors cannot be reached at the measured rate does not freeze — the
floors or the deadline are re-set to reachable values first, or the
test is not registered. Every registration carries two early-close
rules:

- **Accrual early-close** — if at 25% of the deadline the accrual is
  below 25% of the floor, or the measured qualifying rate over any
  30-day span is zero, the test closes ACCRUAL_FAILED at the next
  daily read instead of running out its clock.
- **Determined-verdict early-close** — if an interim full read on
  the frozen criteria determines the verdict, the test closes on
  that verdict and recording for it stops.

Neither rule changes any leg, floor, or criterion; they change only
how long a decided test keeps spending.

### Class ruling (correction 4)

Class rulings are made in writing at registration time, by the
controller, against one test: does the signal's information exist
independently of the venue's own traded price at issuance? A
cross-venue measurement gap (mark vs index, venue vs settlement
source) is measurement-process class. Banned-class data may be used
for measurement and execution studies that fit no directional
forecaster. A candidate whose class is unruled does not accrue; the
ruling is due within 7 days of the question being raised, or the
candidate is formally retired. The venue-price ban itself is
unchanged.

Ruling on record (2026-12-08): basis (mark vs index gap) is a
cross-venue measurement gap and is therefore measurement-process
class; it is registerable forward. The ruling is not a registration
— a basis registration must still carry the feasibility record
above before its floors freeze.

### Data footprint and disposal clock (correction 5)

Every new registration or recorder declares, at creation, its data
footprint (tables, expected growth) and its disposal clock (which
verdict or date ends the stockpile, and the delete that follows). No
registration freezes without its feasibility record AND its
footprint declaration. The standing post-verdict delete-all clocks
for the four recorder tables and the 45-day score-hours cap live in
[RECORDER_TABLE_RETENTION.md](docs/RECORDER_TABLE_RETENTION.md)
(adopted 2026-11-30; confirmed by correction 5 on 2026-12-08).

### PROVING presentation rule (correction 2)

This text replaces the 2026-11-28 regime wording ("the proving tier
is standing and display, not serving"), which stopped describing the
live system on 2026-12-08 when the composed engine became the
presenter of record on the live Polymarket panel and the Desk-feed
subscriber DMs.

PROVING has two rungs. Display: any challenger may show its live
prospective record, labeled PROVING. Presentation: a challenger may
become the presenter of record for a surface only if it has ≥150
settled outcomes, a positive mean net after costs on that record,
and every presented call carries the PROVING label and its current
standing (settled count, mean net, and the name of the gate leg it
has not passed). Presentation is not qualification, confers no
promotion, and ends automatically if the running mean net on the
last 150 settled outcomes turns negative. The qualification gates
are unchanged.

Standing at adoption: the composed engine meets the presentation
conditions (1,838 settled agrees, +2.04¢ mean net after fees at the
2026-12-08 flip); the gate leg it has not passed is the calibration
leg. Owed in code: the automatic off-ramp as a guard on the
presentation path, and the presented-call standing note naming the
unpassed leg (it currently says "the promotion gate is unpassed"
generically).

### Coverage leg — window alignment and dYdX (correction 3)

The ≥80% executable quote coverage leg denominates over targets
issued after that venue's quote recorder start. The 0.80 bar, the
90-second graces, and the $25 depth check are unchanged. dYdX is
ruled out of the coverage measure until a quote source exists for
it; its structural zero (no quote source) is not a model property.
Owed in code: the coverage computation change in the gate paths;
until it ships, gate reads that cite coverage state the window
defect alongside the number. Also owed in the same change: verify
whether every live gate path implements the 2026-11-29 effect-size
calibration leg (not measured at adoption).

## Milestones P0–P6
- **P0 Production reliability — hardened, verdict pending.** Pool checkout fix #640. On 2026-11-20 the bot's own incident ledger proved a distinct saturation failure (pool arithmetic max_size=8, uncached full-window aggregations over multi-GB tables, hour-boundary job stacking); PRs #737–#740 bound, batch, de-stack, or stream each traced mechanism (details below). A 15-minute collection watchdog is live. Whether saturation is *gone* needs days of clean incident-ledger history — not yet claimable. Memory: #727 streaming shipped, but RIVAL-41 fired again on 2026-11-20 after it deployed, so the 7-day no-pressure bar's clock restarted (verdicts Nov 25 / ~Nov 27 below).
- **P1 Authentic data recovery + 12 XMarket scopes — chain whole; scopes partial.** Collect→verify→join→split proven end to end by workflow run #103 (2026-11-19); the recorded metadata repair stamped 152 files, 7 already valid, 0 unfixable, and no admission rule was relaxed to get there. Step-8 inner fold accruing at 2/7 days. XMarket fits: 5 of 12 scopes (BTC 15m/60m, SOL 15m, XRP 15m/60m); 7 missing (BTC 5m, ETH 5m/15m/60m, SOL 5m/60m, XRP 5m — ETH has no fitted scope at any horizon); 0 after-cost qualified. Do not force the missing scopes; they fit when per-scope data clears the unchanged inner gate.
- **P2 Forward evaluation — live.** Settlement-faithful grading on both venues, with per-market fee evidence persisted at issuance (#721). Fair-value test recording on Polymarket (from 2026-11-20T03:17Z) and Kalshi (from 2026-11-20T04:57Z) under frozen criteria; verdicts ~Nov 28. Convergence evaluator shipped (#705) under frozen criteria; the test itself is expected to die 2026-12-10 (below).
- **P3 Discord live calls — blocked by qualification, correctly.** Zero qualified models means an empty call panel is the expected state, not a defect. The owner has the enablement steps (delivered twice); deliveries 0.
- **P4 Settlement recovery + PostgreSQL contention — recovery done; contention addressed, verdict pending.** 5-minute settlement chain repaired (#641→#653→#656→#661; resolved_24h 0 → 9,988; all completeness/source/ordering rules untouched). PostgreSQL contention is the P0 saturation item above: exhaustion, not deadlock (1 cumulative deadlock at diagnosis; one new 40P01 during the 2026-11-20 episode).
- **P5 Autonomous learning / promotion / rollback — machinery real, never exercised.** Promotion gates are real code evaluated hourly; a fresh ≤48h promotion is the only path to serving `multi`, and expiry is the automatic rollback. No promotion has ever been produced because nothing has ever qualified. Trial issuance was stopped TOTAL by #704 (2026-11-19) and resumed 2026-11-25 on the owner's direct order (decision below). The Model Lab was repurposed 2026-11-20 as a replay-workbench factory paired with XMarket (#730/#731): 34 registered candidates — 0 PASS, 18 KILL, 15 NOT_MEASURABLE, 1 DATA-BLOCKED.
- **P6 Evidence Board + market coverage — board closed out; coverage broad.** Evidence Board (sibling repo) closed out 2026-11-20: alert dedupe live-proven, alert throttle moved into a Durable Object, deploy binding check fixed; stays on the free Cloudflare tier by the owner's choice. Market coverage: 9 quote-eligible venues + dYdX directional-only (KuCoin #650, Phemex #658 live); coverage is carried mostly by Hyperliquid and is not the binding constraint — the edge is. Crypto.com dropped (its MDLA refuses learning use).

## Current checkpoint (2026-11-23 22:00 UTC)
- Latest returned main `a033c0432b09aba282817cc398a5a16d1f930638` merged PR #761 (timestamp-bounded promotion scope selection); no open PRs returned. PR #761 documents the measured post-stamp drift root cause and 93/93 live-DB historical replay matches. It also records a residual: overwritten upserted evaluation timestamps can change as-of ordering if >40 eligible streams; observed production count was 36. Preserve this limitation rather than declaring universal purity.
- PR #761's earlier full CI run #45262569837 exited 137; the new no-content-change CI rerun commit `6e547731` precedes merge. **Passing complete SQLite/PostgreSQL CI for the merged SHA has not been independently verified in this checkpoint.** Do not infer a green suite from the merge.
- #759 lazy Discord import, #760 boundary+60s stamp and #761 as-of scope bounds are integrated in source. **Production handoff remains OFF** until bot/worker running SHAs match and multiple pinned-input live canary hashes MATCH. No evidence yet of those live conditions, or of post-deployment PostgreSQL index build/query plans/incident clearance for #756/#757.
- Next: verify merged-SHA CI and read-only running bot/worker SHA plus consecutive production canary results; diagnose any mismatch before handoff. Independently verify PostgreSQL index and incident evidence. Keep #347/#554 open, OKX conflicts fail-closed, 5 XMarket fits research-only, trial issuance ON (resumed 2026-11-25), and unchanged qualification gates.

## Current repository and parallel work
- Inspected `main@8579c17075ec0c890762639e24e89013d2a73be1` (PR #749 merge). GitHub `discloud/commit` reports success at this SHA; running-process SHA, post-deploy index build and incident-ledger recovery were not independently verified this checkpoint. Earlier Discloud observation at #740: app online, ramKilled false, syncGit lastCommit = `62617d30`, autoDeploy on main. Rollback chain for the health stack: #737 `f8ba4d54` (rollback `d5e9508c`), #738 `ffea15c7`, #739 `9166c062`, #740 `62617d30`.
- Shipped since the pre-#692 state of this file, in summary: Drive diagnostics chain #693/#696/#701/#703 and records diagnostics #712; trial-issuance stop #704; convergence evaluator #705 with reference repairs #707/#709; fair-value recorder + evaluator #716; N1 options-surface/threshold recorders #719 and Kalshi threshold recorder #722; fee-evidence persistence #721; the five-part product pass #715/#717/#718/#724/#725/#726 (answer-first call boards, one canonical name set, Bot Performance as the single surface; Kalshi confidence never shown — no Kalshi qualification state exists); evaluation memory streaming #727; Models-board honesty #728/#729 (leaderboard shows live contenders only — currently zero); replay workbench phases 1–2 #730/#731; decision-time feature recording #734 (hash-verified live); dated Polymarket fee-schedule fix #735; hourly market-slug fix #736 (every hourly Polymarket read had been 404ing on a retired slug); DB/health hardening #737–#740 (initialize-once, all 37 workers under the 60s background statement scope, FIFO pool waiters, N1 recorder inserts batched ~3,600 → ~36 round trips/hr, hour-boundary de-stacking, streamed scorecard/promotion/evaluator readers).
- One mechanism the health stack did **not** cover is already visible: at 2026-11-21T04:38Z the ledger opened `database:trial_board._hit_rates_uncached` (8 operations ≥5s in 10 min, max 33.7s, 0 failures) — the slowest reader in the 2026-11-20 diagnosis. PR #742 merged at 2026-11-21T05:15Z: a covering index for the 7-day hit-rate aggregate, retaining the old index. PostgreSQL 16 seeded 1.66M-row comparison reported identical outputs, zero heap fetches on the new plan, and 39 targeted tests passed. Live incident resolution remains unverified; first-boot index build may temporarily add load.
- Also in flight: the N2 weather recorder build and the N3 crypto-only recorder build (both off-bot; neither touches this repo's hot paths).
- **Drive account boundary (standing, absolute):** RivaL Drive work uses **uglygameface@gmail.com only**. Never inventory, search, or write the owner's personal account for RivaL work. Bot Drive access is restored and verified in-container; bot env folder IDs match the uglygameface warehouse.
- Source inspection: `source_native.py` already implements typed fail-closed manifest conflict receipts, second-original SHA readback and bounded field signatures. Do not reimplement these or conflate the separate daily-record archive metadata problem with OKX native-month conflicts.
- **Evidence reconciliation (unchanged):** `docs/OKX_SOURCE_RECORD_DIVERGENCE.md` documents authenticated source runs #43916036555 and #43922686148: both OKX original normalized histories were SHA-readback verified; field-level differences were observation timestamps and volume fields, not OHLC or candle-grid identity. The source families are PostgreSQL first-observed exports and official OKX public-history backfills. Current source already offers explicit whitelisted OKX source-integrity pinning for isolated research, without silently coalescing families. These observations supersede the initial November 16 undiagnosed-manifest framing, but do not prove provider-signed original authenticity or training eligibility. Recorded-partition recovery run #44517973204 separately rejected originals for missing verified SHA-256/size metadata; the 2026-11-19 metadata repair and run #103 (above) are the current state of that chain.
- Historical #43878923264 train-only ablation had 2 distinct eligible inner evaluation UTC days versus required 7 for 12 scopes; the five fitted / seven missing counts above are the current state of that measurement. No newly verified fit or after-cost edge this checkpoint.

## Verdicts and decisions on record
- Cross-market challenger pre-test: **KILL** (2026-11-18) — the raw market price beat the baseline on Brier in every cell. PRs #678/#686 closed unmerged; #608 closed unmerged at the owner's explicit word.
- Trial issuance: **ON — resumed 2026-11-25 on the owner's direct order**, reversing the #704 stop (live 2026-11-19T14:46Z to 2026-11-25). Every switch the stop turned off is on again, including the pooled 6-year model (frozen at 16/21 days and 4,097 targets — it resumes accruing from there) and the lab designs; Model Lab refill and scheduled variants are back on. Families retired BEFORE the stop on their own graded records (flow_v1-v3, liq_v1, regime_v2) stay off. Promotion gates unchanged: the resume lets evidence accrue, nothing more. The 2026-11-20 delegated "stays off" decision is superseded by the owner's 2026-11-25 order.
- Convergence (PM↔Kalshi lead-lag): premise externally dead per research sweep #3 (no supporting study exists; the one "PM leads" result in any category was retracted Oct 2026). 9 trigger windows in 2 days against 300 required by 2026-12-10T02:12Z — expect **ACCRUAL_FAILED** on that date; do not re-register; a KILL ends the pivot with no re-cuts.
- Fair-value: the exact claim (projected settlement average) is untested anywhere externally; criteria frozen. First verdicts when the 2,500-window floor is met (Kalshi late Nov 27, Polymarket Nov 28); the t=840s sub-test is reported beside the primary pooled verdict, by name.
- N1 options-implied, three arms: **forward arm LIVE** (the Polymarket arm survives sweep #3; the Kalshi arm's wedge prior collapsed — Tolmatskiy & Demin, Sep 2026, graded the wedge a null on Kalshi — criteria unchanged, Breeden–Litzenberger sensitivity printed beside verdicts; earliest verdict ~2–6 months out). **Historical arm RUNNING** on Tardis's free first-of-month tier (4/35 days thinned; quota-throttled; free-route verdict Nov 26–Dec 3+). **BTC-EOD arm KILL** (2026-11-20: floors all met — 525 calls / 64 contracts / 179 days — leg 1 CI crossed 0 and leg 2 ΔBrier −0.00327 vs ≤ −0.005; retires that arm only). SOL/XRP arm not registered (receipts are BTC/ETH-only; era geometry straddles the floors).
- Replay workbench: recalibration family **retired** (all 5 variants KILL — the live model's deviation from the market is anti-information); pooled book-feature refits significantly worse than the market on log-loss; X2 BTC 60m was the strongest skill signal any candidate has produced and is **KILL** on the frozen ΔBrier leg (−0.00283 vs ≤ −0.005), no re-cuts. G-C weekly-threshold candidates re-grade Nov 28.
- N3 post-determination: pooled registration **NOT MEASURABLE** (125 calls vs the ≥150 floor; pooled economics were negative anyway — mean net −5.60¢/call, adverse rate 11.20%). Weather subset decisively adverse (28.6% of apparent winners flipped — the discount is adverse selection). Crypto subset positive but unregistered (+5.81¢/call, CI entirely above 0, 0 losses in 76 calls) → The owner approved a **new crypto-only prospective registration** on 2026-11-20 23:33 EST (same floors/legs, prospective data only, off-bot recorder, accrual deadline 2027-03-31; never a re-cut of the pooled scan). Sports subset is unscannable from free data (no source timestamps the determination instant); no Kalshi arm exists (Kalshi publishes no public fills tape).
- N2 weather: design **frozen on paper** 2026-11-20, re-based on settlement-definition mechanics (Kalshi settles on The Weather Company's climate-report high = max of 1-minute readings; Polymarket is METAR-primary; measured +0.72°F mean Kalshi−PM gap). Recorder build started 2026-11-20 under the owner's directive; no bot loop is wired to it.
- Sweep #3 calibration findings, for **future registrations only** (no live test's frozen legs move, no gate loosens): the ΔBrier ≤ −0.005 leg is mis-scaled for market-baseline tests (correcting a bias b gains exactly b² in expected Brier; the bar demands a ~7.1pp perfectly-corrected bias while measured biases run 1–3pp) — derive the leg from the receipt's effect size; and floors should count independent clusters plus a pre-registered MDE line, not calls alone. Both fixes are already applied in the N2 and N3 registrations. Stated limit of the whole stack: it detects large edges (≳5pp conditioned bias); "no edge found" means no *large* edge found.
- Free-data exhaustion sweep (2026-11-20): **no usable free full-grid Deribit options source exists** beyond Tardis's free tier, which is Deribit's own sanctioned bulk channel. The €100 CryptoStruct pack is therefore purely a time purchase.
- **D1 — pending the owner:** buy the €100 CryptoStruct pack (N1 historical verdict in ~2–4 days on the full registered grid) or stay on the free Tardis route (Nov 26–Dec 3+, month-start sample). His standing rule governs: buy only if a free test PASSes first; none has. No purchase is authorized.

## Open items with dates
- **2026-11-25 09:00 EST** — Track 3 memory plateau verdict (multiple readings vs the 950 MB line). If it still fails on the full #737–#740 stack, the standing contingency is moving the 20-minute proof review out of the bot process.
- **~2026-11-27 17:00 EST** — Track 3 final bar verdict (exact RIVAL-41 last-seen + 7 full days).
- **2026-11-27/28** — run the fair-value evaluator the morning each venue's floors are met; same morning, the workbench G-C re-grade (first weekly threshold settlements land Nov 27).
- **2026-11-26 – Dec 3+** — N1 historical verdict on the free Tardis route (continuation cron owns it; it self-disables after reporting).
- **2026-12-10T02:12Z** — convergence ACCRUAL_FAILED readout (automatic; nothing to spend on it).
- **Months out** — N1 forward verdict (floors-gated, ~2–6 months); N3 crypto-only verdict (~60 days at the observed pace; accrual deadline 2027-03-31); step-8 fold completion at 7/7 days gates any new XMarket fits.

## New authenticated scheduled receipt (2026-11-23 03:20 UTC)
- Cloudflare D1 `rival-evidence-store` read-only `bookkeeping.last_schedule_attempt` confirms `event=schedule`, accepted run [45105306239](https://github.com/UglyGameFace/RivaL/actions/runs/45105306239) at 03:20:49Z. GitHub's job 137465104934 completed successfully, including the signed-summary publication step. This is a **second distinct accepted scheduled run** after #45080142077 (2026-11-22 22:54:40Z), but their ~4h26m separation does **not** establish ten-minute recurring cadence; issue #554 stays open. Latest publication #45107378410 at 03:42:29Z was manual and must not be counted as scheduled.
- Continue reconciling schedule-trigger runs versus D1 receiver records and verify consecutive ~10-minute unattended signed receipts before closing #554. PostgreSQL incident clearance, materialized-reader parity and running Discloud SHA remain separate unverified gates; keep reader flag off.

## Authenticated Evidence Board D1 checkpoint (2026-11-23 00:32 UTC)
- Read-only Cloudflare D1 query of `rival-evidence-store.evidence_store` found four valid-JSON keys (`latest`, `metrics-series`, `github-snapshot`, `bookkeeping`) updated at 00:32:04–06 UTC. The `latest` receipt reports verified `github-actions-oidc` provenance for run [45089193823](https://github.com/UglyGameFace/RivaL/actions/runs/45089193823), event `workflow_dispatch`; this proves persistence and receiver-verified provenance, **not unattended cadence**.
- Crucially, `bookkeeping.last_schedule_attempt` reports an **accepted** `event=schedule` run [45080142077](https://github.com/UglyGameFace/RivaL/actions/runs/45080142077) received 2026-11-22T22:54:40.804Z. This is one observed unattended receipt; issue #554 requires at least two schedule runs and verified ~10-minute cadence, so remains open. Verify a second distinct scheduled receipt and per-run matching provenance before closing.
- No live Discloud process SHA, PostgreSQL incident-ledger clearance, index completion, materialization freshness comparison or forecast-settlement continuity was established by this D1 read. Keep `RIVAL_MATERIALIZED_READS` off; no training or trading changes.

## Latest source integration (2026-11-22 UTC)
- Current returned main is `136b2da42b8619258c3e547c3f10ffd892e85207`. PR #750 merged a materialized-scorecard worker, table and shadow canary; #751 repaired fee-era-dependent test expectations; #752 merged flag-gated materialized readers for forward accuracy and Polymarket scorecards. `RIVAL_MATERIALIZED_READS` defaults **off**, so merged readers alone do not establish lower live PostgreSQL pressure. Missing/stale materializations fall back to live reads; historical-clock reads remain live. Prior #745–#749 fixes remain integrated. GitHub PR search returned no open PRs at this checkpoint.
- No authenticated live process SHA, materialization freshness/canary comparison, PostgreSQL incident-ledger recovery, first-boot index build, or forecast/settlement continuity receipt was obtained. Do not enable the flag or assert production recovery without these checks. The next safe action is authenticated read-only live evidence, then bounded canary activation only with a verified rollback path and observed baseline.
- XMarket's last evidenced 2/7 inner days, five fitted research-only scopes, seven missing and zero qualified models are unchanged; no historical originals or qualification gates changed.

## November 21 evening reconciliation
- `main@8579c170` incorporates PR #748 (removed deleted RivaL-Intelligence Evidence Board probes) and PR #749 (removed remaining bot/service/Discord Intelligence dependencies). PR #749's earlier CI passed before merge; the merged SHA has a GitHub `discloud/commit: success` status, **not** authenticated live process or collector proof. These are repository integration changes, not proof that the hourly Evidence Board warning disappeared in production.
- Historical P0 database repairs through #747 remain source-merged, but no new authenticated incident-ledger, PostgreSQL index-build or running-SHA receipt was obtained at this checkpoint. Preserve the November 25/27 observation windows and do not add speculative database patches.
- Open issue #554's unattended schedule proof and #347's actual deadlock graph remain outstanding; neither is resolved by the Intelligence removal. XMarket's last verified 2/7-day inner gate, five research fits and zero qualified models are unchanged.

## Current execution checkpoint (2026-11-23 15:41 UTC)
- Current main includes [#756](https://github.com/UglyGameFace/RivaL/pull/756) (`44dc7693`) and [#757](https://github.com/UglyGameFace/RivaL/pull/757) (`1c18072d`), both merged 15:41 UTC. No open PRs returned. These are independent, source-backed PostgreSQL pressure repairs: #756 adds a covering index for history-quality candle keyset scans; #757 adds three expiry/slug/condition covering indexes for Polymarket unsettled scans. Neither changes settlement rules, forecast history, or model gates. The PR descriptions report seeded PostgreSQL plan/row-identity measurements and focused tests; merged-commit status reports `discloud/commit: success` for both. Full SQLite/PostgreSQL CI, running-process SHA, index-build completion and post-release incident-ledger recovery were **not** independently verified here. Do not infer live latency recovery from source merges or deployment status.
- The 2026-11-23 Evidence Board scheduled receipt [#45182733695](https://github.com/UglyGameFace/RivaL/actions/runs/45182733695) demonstrates another accepted unattended publication, not uninterrupted ten-minute cadence. Keep [#554](https://github.com/UglyGameFace/RivaL/issues/554) open until consecutive scheduled executions and matching signed receiver receipts prove cadence. Keep [#347](https://github.com/UglyGameFace/RivaL/issues/347) open pending an actual PostgreSQL deadlock graph and live clearance.
- XMarket: five research-only fitted scopes, seven missing, zero qualified. Trial challenger issuance was disabled by #704 and resumed 2026-11-25 on the owner's direct order (recorded above); zero trial shadows after the resume IS a worker fault. OKX conflict diagnostics and source-family provenance already exist; do not admit divergent originals or alter frozen training gates.

## Next highest-value engineering action
1. Read authenticated Discloud running SHA and PostgreSQL incident ledger after #756/#757; verify both index builds and source-level plan improvements against live latency, memory and pool pressure, with no interruption to forecast/settlement continuity. Only fix a newly proven remaining root cause; avoid duplicate PRs and speculative retries.
2. Correlate scheduled GitHub executions with signed receiver records for issue #554. Preserve distinct manual and workflow_run events; two isolated scheduled successes are not cadence proof.
3. Observe November 25 memory and approximately November 27 seven-day saturation verdicts; run frozen fair-value and workbench evaluations only at their registered floors. Keep materialized readers off pending authenticated parity and rollback evidence. Do not resume historical training. (Trial issuance was resumed 2026-11-25 on the owner's direct order.)

This checkpoint reconciles independently merged changes; this edit changes documentation only, not running code or production state.
