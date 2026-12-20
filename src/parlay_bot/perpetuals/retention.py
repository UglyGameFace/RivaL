"""Prediction cleanup the owner approved on Nov 11, 2026, tightened by the
owner-approved DB diet (Step 2) on Nov 28, 2026.

All parts are permanent deletes in small batches (each on its own short
connection, so no long lock and no long-held pooled connection):

1. **Retired models, once.** Their calls are not shown anywhere and can
   never advance: liq_v1 (and its input table rival_liq1_features),
   flow_v1/v2/v3, the reverted per-exchange '<family>_venue' variants (#365,
   reverted in #366), and three replaced 6-year versions.
2. **Ungradable test-model calls.** Calls whose target is more than
   ``UNGRADABLE_AFTER`` (14 days) old and still ungraded: their main-model
   result never arrived (a target with no trades is withdrawn), so they
   never will be. This is also the dYdX void-row mechanism.
3. **Shadow forecasts, folded (DB diet Step 2; window corrected
   2026-11-30).** A settled call is deleted once it is folded into
   ``rival_shadow_score_hours`` — the per-row check is inside the delete
   predicate itself — and its issue time is more than ``FOLDED_AFTER``
   (35 days) old. The window must cover the promotion gate's 30-day
   lookback plus margin: the gate counts distinct days from the raw
   settled rows still present, and at the diet's 14 days the measured
   ceiling was 15 distinct days against the gate's 21-day floor, which
   no family could ever reach. A settled row with no matching
   score-hours bucket is NEVER deleted by this rule, however old:
   unfolded graded evidence exists nowhere else.
4. **Active-gate exemption.** The pooled designs in ``GATE_EXEMPT_FAMILIES``
   are exempt from the folded rule and keep the plain ``KEEP_DAYS`` (45
   days) age rule until the exemption is lifted after the Dec 1 pooled
   gate read.
5. **Age rule, daily.** The remaining per-prediction record tables keep
   per-table windows in ``AGED_TABLES`` sized to their deepest reader
   plus margin: 45 days for the audit proof record, lineage and regimes
   (regime evaluations join 35 days back), 35 days for forward path
   targets (deepest read-back 28 days), and 45 days for the advance
   forecast/readiness records (added 2026-11-30; previously unbounded).
6. **Post-settlement rules (DB diet Step 2; quote windows corrected
   2026-11-30).** Forward paths once settled, Polymarket observations
   once learned and expired, and odds changes once archived — each at
   14 days by issued/observed/first-seen time, exactly as replayed in
   the Step 0/1 report. The family/stream quote shadows instead keep
   ``QUOTE_EVIDENCE_DAYS`` (35 days): the gate's after-cost leg joins
   EXIT_QUOTED rows over its 30-day lookback (at 14 days the measured
   ceiling was 10 distinct quote days against the 21-day floor), and
   the stream report reads 30-day windows. MISSED_EXIT rows have no
   exit time, but the state is terminal — the observers only ever move
   OPEN rows to MISSED_EXIT and only ever select OPEN rows for an exit,
   so a missed row can never gain an exit quote, and its presence is
   gate-neutral (a target counts as covered only through an EXIT_QUOTED
   row) — so missed rows are deleted on the same 35-day issued_at
   anchor instead of being held forever.
7. **Candle hot window (DB diet Step 3; evidence-window bound added
   2026-11-30).** A perp candle older than ``CANDLE_HOT_DAYS`` (90 days)
   by opened_at is deleted only when a verified Drive archive receipt
   exists on exactly the candle's key (venue, contract, quote,
   interval_minutes, opened_at) — the per-row check is inside the delete
   predicate itself. Failure-atomic: no receipt, no delete; a candle
   inside the hot window is never deleted by this rule, receipted or
   not. A candle inside the six-complete-months evidence window (opened
   on or after ``six_complete_months_start``) is likewise never deleted:
   the history auditor certifies exactly that window, and the measured
   2026-11-30 inventory showed the unbounded rule deleting the archived
   head of every venue's window (receipts Apr 1–Jun 24, stored bars only
   from Jun 25) while the recovery cursors had already walked past it,
   leaving a permanent head gap no walk could durably refill — a
   re-inserted candle matches its old receipt and was re-deleted.
   Candles fall out of the evidence window monthly and become deletable
   then (they are far past the hot window by construction).
8. **Score-hours cap (owner-approved 2026-11-30).** The score-hours
   buckets (``rival_shadow_score_hours``) and their built marks
   (``rival_shadow_score_built``) keep ``SCORE_HOURS_DAYS`` (45 days) by
   ``hour``. The only live reader is the watchdog's 7-day window; the
   promotion gate and the Worker never read these tables. The window is
   NOT sized to that reader: it is sized to the fold-proof coupling in
   rule 3 — a settled raw row older than 35 days may be deleted only
   while its bucket exists, and gate-exempt raw rows live the full
   ``KEEP_DAYS`` (45 days) — so a shorter cap would strand raw rows
   undeletable forever. This part therefore runs LAST in the pass,
   after every shadow-forecast part has had its fold check. Measured
   before adoption (2026-11-30): 450,673 buckets, oldest hour
   2026-10-31, zero rows past the 45-day cutoff, so the first run
   deletes 0 rows; equilibrium is ~340 MB flat instead of ~8 MB/day
   unbounded.

9. **Collection cuts (owner-ordered 2026-12-08).** Tables the
   2026-12-08 collection audit found with NO rule at all are
   registered in ``AGED_TABLES``, each window sized to its deepest
   measured reader: the issuance-context stock at 35 days by
   ``reference_opened_at`` (its writes stopped the same day — the
   table was write-only, no reader exists — so the stock simply ages
   out); the XMarket observations at 35 days by ``observed_at``
   (recording continues, keeping the owner's re-flip option, but the
   stock no longer grows unbounded); the convergence book snapshots
   at 35 days by ``received_at`` (the evaluator reads only its
   registered epoch, 2026-11-19 to 2026-12-10, so nothing the
   verdict needs can age out before it lands); and the
   multi-exchange forward rows at 35 days by ``issued_at``
   (promotion reads 30 days back). The trigger learner's read log
   keeps 45 days by ``recorded_at`` instead of the 35-day standard:
   its S2 summary and join proof read the lane's whole history, so
   the window is sized to clear the composed test's gate read
   (2026-12-22) and the decision window behind it. The
   multi-exchange quote shadow joins the state rules of part 6 at
   the same 35 days, anchored on ``entry_at``: EXIT_QUOTED and
   MISSED_EXIT rows age out; OPEN rows are never deleted by age.

The recorder tables (``rival_kalshi_threshold_snapshots``,
``rival_options_surface_snapshots``, ``rival_threshold_market_snapshots``,
``rival_settlement_index_ticks``) are deliberately NOT touched here:
they are frozen/active test evidence, and the owner-approved policy
(2026-11-30, ``docs/RECORDER_TABLE_RETENTION.md``) is wholesale
deletion of each table only after its test's verdict lands — never
thinning, never pre-verdict deletion.

Nothing else is touched: promotion records, early stops and the Model Lab
tables stay.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.history_inventory import six_complete_months_start

_LOG = logging.getLogger(__name__)

KEEP_DAYS = 45
UNGRADABLE_AFTER = timedelta(days=14)
# 35 days: the promotion gate's 30-day lookback plus margin. The gate
# counts distinct days from raw rows still present, so this window is
# the longest a family's evidence can ever reach — it must exceed the
# gate's 21-day floor with room to spare (at 14 days the measured
# ceiling was 15 days and the floor was unreachable).
FOLDED_AFTER = timedelta(days=35)
POST_SETTLEMENT_DAYS = 14
# Quote-shadow evidence window, same reasoning as FOLDED_AFTER: the
# gate's after-cost leg joins EXIT_QUOTED rows over 30 days, and the
# stream report reads 30-day windows (at 14 days the measured ceiling
# was 10 distinct quote days against the 21-day floor).
QUOTE_EVIDENCE_DAYS = 35
CANDLE_HOT_DAYS = 90
# Score-hours cap (rule 8): 45 days — the full raw-row lifetime (the
# folded rule's 35 days, and the gate-exempt rows' KEEP_DAYS) plus the
# batch cadence. Sized by the fold-proof coupling, NOT by the 7-day
# watchdog reader; a reader-sized cap would strand raw rows.
SCORE_HOURS_DAYS = 45
BATCH = 5000
MAX_BATCHES = 400        # per table per run: at most 2M rows, then the next run

RETIRED_FAMILIES = (
    "liq_v1", "flow_v1", "flow_v2", "flow_v3",
    "pooled_15m_218257cd35a7", "pooled_60m_798009383b39", "pooled_5m_dea81c66b992",
)
RETIRED_SUFFIX = "_venue"

# Designs inside the active pooled gate/promotion window: exempt from the
# folded shadow rule, kept on the 45-day age rule instead. Lift this
# exemption ONLY after the Dec 1 pooled gate read — not before.
GATE_EXEMPT_FAMILIES = (
    "pooled_5m_1273de73aa15", "pooled_15m_1a10acfb6945",
    "pooled_15m_6adbebe5f234", "pooled_60m_af45f2997b70",
)

# Per-prediction record tables on per-table age rules (table, anchor
# column, days), each window sized to the table's deepest reader plus
# margin. The shadow forecast table is NOT here: it is governed by the
# folded rule plus the gate exemption above, so the generic rule can
# never bypass the fold check or delete an exempt row early.
AGED_TABLES = (
    ("perp_forward_audit", "issued_at", 45),
    ("rival_forward_model_lineage", "issued_at", 45),
    ("perp_forward_regimes", "issued_at", 45),
    ("rival_forward_path_targets", "issued_at", 35),
    ("rival_advance_forecasts", "issued_at", 45),
    ("rival_advance_readiness", "checked_at", 45),
    # Stock lane snapshots (slice 1, 2026-12-01): 35 days, registered in
    # the same change that created the tables -- the gate-window-plus-
    # margin sizing above. Issuance features will be frozen into the
    # calls table, so nothing downstream re-reads raw snapshots past
    # this window. The markets dimension and (later) calls/grades are
    # permanent and deliberately absent here.
    ("rival_stock_market_snapshots", "snapshot_at", 35),
    ("rival_stock_underlying_snapshots", "snapshot_at", 35),
    # Stock lane book-depth snapshots (2026-12-09): same 35-day rule,
    # registered in the same change that created the table.
    ("rival_stock_book_snapshots", "snapshot_at", 35),
    # PMUS price-target snapshots (slice 5, 2026-12-01): same 35-day
    # rule, registered in the same change that created the tables.
    # Issuance features are frozen into the target calls table, so
    # nothing downstream re-reads raw snapshots past this window. The
    # target markets dimension and calls/grades are permanent.
    ("rival_pmus_target_snapshots", "snapshot_at", 35),
    ("rival_pmus_target_surface_snapshots", "snapshot_at", 35),
    # Polymarket US lane snapshots (slice 1, 2026-12-01): same 35-day
    # rule, registered in the same change that created the tables.
    # Issuance features will be frozen into the calls table, so
    # nothing downstream re-reads raw snapshots past this window. The
    # markets dimension and (later) calls/grades are permanent.
    ("rival_pmus_market_snapshots", "snapshot_at", 35),
    ("rival_pmus_underlying_snapshots", "snapshot_at", 35),
    # Polymarket US weather lane snapshots (slice 4, 2026-12-01): same
    # 35-day rule, registered in the same change that created the
    # tables. Issuance features are frozen into the weather calls
    # table, so nothing downstream re-reads raw snapshots past this
    # window. The markets dimension and calls/grades are permanent.
    ("rival_pmus_weather_market_snapshots", "snapshot_at", 35),
    ("rival_pmus_weather_forecast_snapshots", "snapshot_at", 35),
    # PMUS full-catalog warehouse snapshots (record-only lane,
    # 2026-12-01): same 35-day rule, registered in the same change
    # that created the table. Projected accrual is ~80k rows/day
    # (~10 MB/day), so the steady-state footprint is ~2.8M rows; the
    # catalog markets dimension (with venue outcomes) is permanent
    # and deliberately absent here.
    ("rival_pmus_catalog_snapshots", "snapshot_at", 35),
    # Collection cuts (owner-ordered 2026-12-08; rule 9 in the module
    # docstring): tables the collection audit found with no rule at
    # all, registered at windows sized to their deepest readers.
    ("rival_shadow_issuance_context", "reference_opened_at", 35),
    ("rival_xmarket_observations", "observed_at", 35),
    ("rival_convergence_book_snapshots", "received_at", 35),
    ("perp_multi_forward", "issued_at", 35),
    # 45 days, not the 35-day standard: the learner's S2 summary and
    # join proof read the lane's whole history (rule 9).
    ("rival_poly_trigger_learner_reads", "recorded_at", 45),
)

# A shadow row is folded when a score-hours bucket exists on exactly the
# key the tally groups by (venue, contract, quote, horizon, family, hour).
# The check is a scalar COUNT, never an EXISTS: the correlation is on the
# score-hours primary key, so the count is 0 or 1 and the matched set is
# identical either way — but an EXISTS here is pulled up into a semi-join,
# and on 2026-11-29 the planner drove that join from the score-hours side
# (one full stream-history scan per bucket, ~35M buffer touches), taking
# ~73 s for one 5,000-row batch: past the 60 s statement timeout, so every
# cleanup run aborted before its later parts. As a scalar subquery the
# check stays a per-row probe (~0.02 ms), and with the settled/issued_at
# partial index (idx_rival_model_shadow_folded_retention) the same batch
# select measured 0.19 s.
_FOLDED = """(SELECT COUNT(*) FROM rival_shadow_score_hours AS folded
    WHERE folded.venue = rival_model_shadow_forecasts.venue
      AND folded.contract = rival_model_shadow_forecasts.contract
      AND folded.quote = rival_model_shadow_forecasts.quote
      AND folded.horizon_minutes = rival_model_shadow_forecasts.horizon_minutes
      AND folded.family = rival_model_shadow_forecasts.family
      AND folded.hour = SUBSTR(rival_model_shadow_forecasts.issued_at,1,13)) > 0"""

# A candle is archived when a verified Drive archive receipt exists on
# exactly the candle's key (the receipts table's primary key). Receipts
# are written only after the archive batch's source rows are re-read and
# verified unchanged, so a receipt row is the proof of the Drive copy.
_ARCHIVED = """EXISTS (SELECT 1 FROM perp_candle_archive_receipts AS archived
    WHERE archived.venue = perp_market_candles.venue
      AND archived.contract = perp_market_candles.contract
      AND archived.quote = perp_market_candles.quote
      AND archived.interval_minutes = perp_market_candles.interval_minutes
      AND archived.opened_at = perp_market_candles.opened_at)"""


def _delete_batched(store, table: str, where: str, params: tuple) -> int:
    """Delete matching rows BATCH at a time; returns how many went."""
    postgres = getattr(getattr(store, "database", None), "backend", "") == "postgres"
    key = "ctid" if postgres else "rowid"
    total = 0
    for _ in range(MAX_BATCHES):
        with store.connect() as conn:
            result = conn.execute(
                f"DELETE FROM {table} WHERE {key} IN "
                f"(SELECT {key} FROM {table} WHERE {where} LIMIT {BATCH})", params)
            removed = int(result.rowcount or 0)
        total += removed
        if removed < BATCH:
            break
    return total


def _venue_families(conn) -> list[str]:
    """The shadow ledger's family names matching the retired LIKE
    suffix, resolved without scanning the ledger.

    A plain SELECT DISTINCT over the (family, issued_at) index still
    reads every one of its millions of entries (measured 4.4 s
    isolated, 4.98 s in the first post-index production pass) because
    the leading-% LIKE cannot bound the scan. The recursive walk is a
    loose index scan: each step probes the index for the smallest
    family greater than the previous one, so the cost is one probe
    per distinct family (tens), and the LIKE is still evaluated by
    the database over exactly the distinct values — the returned set
    is the set the LIKE arm of the old OR matched, no more, no less.
    """
    rows = conn.execute(
        """
        WITH RECURSIVE families(family) AS (
            SELECT MIN(family) FROM rival_model_shadow_forecasts
            WHERE family IS NOT NULL
            UNION ALL
            SELECT (SELECT MIN(family) FROM rival_model_shadow_forecasts
                    WHERE family > families.family)
            FROM families WHERE families.family IS NOT NULL
        )
        SELECT family FROM families WHERE family LIKE ?
        """,
        (f"%{RETIRED_SUFFIX}",)).fetchall()
    return [row["family"] for row in rows]


def _exists(store, table: str) -> bool:
    try:
        with store.connect() as conn:
            conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchall()
        return True
    except Exception:  # noqa: BLE001 - a table that is not there has nothing to clean
        return False


class RetentionPartFailure(RuntimeError):
    """One or more cleanup parts failed; the rest still ran to completion."""


def _part(done: dict[str, int], failures: list, key: str,
          store, table: str, where: str, params: tuple) -> None:
    """Run one cleanup part; a failure is logged and recorded, never fatal
    to the parts after it. run() re-raises once every part has had its
    chance, so the caller still sees the failure — but one slow or broken
    part can no longer starve the parts behind it (on 2026-11-29 the
    folded part's statement timeout aborted every run before the candle
    part, which runs last, was ever reached)."""
    try:
        done[key] = done.get(key, 0) + _delete_batched(store, table, where, params)
    except Exception as exc:  # noqa: BLE001 - isolation is the point
        _LOG.warning("RivaL prediction cleanup part %s failed: %r", key, exc)
        failures.append((key, exc))


def run(store, now: datetime | None = None) -> dict[str, int]:
    """One cleanup pass; returns rows deleted per part. Safe to repeat.

    Parts are failure-isolated: a part that raises is logged and the
    remaining parts still run; if any part failed, RetentionPartFailure
    is raised after the pass so the caller still sees the failure."""
    stamp = (now or datetime.now(UTC)).astimezone(UTC)
    done: dict[str, int] = {}
    failures: list = []
    if _exists(store, "rival_model_shadow_forecasts"):
        marks = ",".join("?" for _ in RETIRED_FAMILIES)
        _part(done, failures, "retired_model_calls",
              store, "rival_model_shadow_forecasts",
              f"family IN ({marks})",
              tuple(RETIRED_FAMILIES))
        # Venue-model families end in RETIRED_SUFFIX and were matched
        # by a leading-% LIKE in the same OR as the IN list. No btree
        # can serve that pattern, so the OR forced a whole-heap scan of
        # the shadow ledger on every pass (measured 2026-12-19: the
        # combined select took 8.4 s in isolation returning zero rows).
        # Resolve the matching family names once and delete them
        # through the same IN predicate. The deleted set is identical:
        # a row matches the LIKE exactly when its family is in the
        # resolved list.
        try:
            with store.connect() as conn:
                venue_families = _venue_families(conn)
        except Exception as exc:  # noqa: BLE001 - same isolation as _part
            _LOG.warning("RivaL prediction cleanup part %s failed: %r",
                         "retired_model_calls", exc)
            failures.append(("retired_model_calls", exc))
            venue_families = []
        if venue_families:
            venue_marks = ",".join("?" for _ in venue_families)
            _part(done, failures, "retired_model_calls",
                  store, "rival_model_shadow_forecasts",
                  f"family IN ({venue_marks})",
                  tuple(venue_families))
        _part(done, failures, "ungradable_calls",
              store, "rival_model_shadow_forecasts",
              "settled_at IS NULL AND target_opened_at<?",
              ((stamp - UNGRADABLE_AFTER).isoformat(),))
        exempt = ",".join("?" for _ in GATE_EXEMPT_FAMILIES)
        folded_cutoff = (stamp - FOLDED_AFTER).isoformat()
        if _exists(store, "rival_shadow_score_hours"):
            _part(done, failures, "folded_shadow_calls",
                  store, "rival_model_shadow_forecasts",
                  f"""settled_at IS NOT NULL AND issued_at<?
                    AND family NOT IN ({exempt}) AND {_FOLDED}""",
                  (folded_cutoff, *GATE_EXEMPT_FAMILIES))
        # Gate-exempt designs keep the plain 45-day age rule until the
        # exemption is lifted after the Dec 1 pooled gate read.
        _part(done, failures,
              f"older_than_{KEEP_DAYS}d:rival_model_shadow_forecasts",
              store, "rival_model_shadow_forecasts",
              f"family IN ({exempt}) AND issued_at<?",
              (*GATE_EXEMPT_FAMILIES, (stamp - timedelta(days=KEEP_DAYS)).isoformat()))
    if _exists(store, "rival_liq1_features"):
        _part(done, failures, "retired_liq_inputs",
              store, "rival_liq1_features", "1=1", ())
    for table, column, days in AGED_TABLES:
        if _exists(store, table):
            _part(done, failures, f"older_than_{days}d:{table}",
                  store, table, f"{column}<?",
                  ((stamp - timedelta(days=days)).isoformat(),))
    post = (stamp - timedelta(days=POST_SETTLEMENT_DAYS)).isoformat()
    if _exists(store, "rival_forward_paths"):
        _part(done, failures,
              f"settled_older_than_{POST_SETTLEMENT_DAYS}d:rival_forward_paths",
              store, "rival_forward_paths",
              "(state='settled' OR settled_at IS NOT NULL) AND issued_at<?",
              (post,))
    quote_cutoff = (stamp - timedelta(days=QUOTE_EVIDENCE_DAYS)).isoformat()
    for table in ("rival_family_quote_shadow", "rival_stream_shadow"):
        if _exists(store, table):
            _part(done, failures,
                  f"exited_older_than_{QUOTE_EVIDENCE_DAYS}d:{table}",
                  store, table,
                  "state='EXIT_QUOTED' AND exit_at IS NOT NULL AND issued_at<?",
                  (quote_cutoff,))
            # MISSED_EXIT is terminal (observers select only OPEN rows
            # for exits, and only OPEN rows ever become MISSED_EXIT), so
            # the issued_at anchor is safe: a missed row can never gain
            # an exit quote after the fact.
            _part(done, failures,
                  f"missed_older_than_{QUOTE_EVIDENCE_DAYS}d:{table}",
                  store, table,
                  "state='MISSED_EXIT' AND issued_at<?",
                  (quote_cutoff,))
    # The multi-exchange quote shadow carries the same three states
    # and the same terminal-state reasoning, anchored on entry_at (it
    # has no issued_at): collection cuts, rule 9. OPEN rows are never
    # deleted by age here either.
    if _exists(store, "perp_multi_quote_shadow"):
        _part(done, failures,
              f"exited_older_than_{QUOTE_EVIDENCE_DAYS}d:perp_multi_quote_shadow",
              store, "perp_multi_quote_shadow",
              "state='EXIT_QUOTED' AND exit_at IS NOT NULL AND entry_at<?",
              (quote_cutoff,))
        _part(done, failures,
              f"missed_older_than_{QUOTE_EVIDENCE_DAYS}d:perp_multi_quote_shadow",
              store, "perp_multi_quote_shadow",
              "state='MISSED_EXIT' AND entry_at<?",
              (quote_cutoff,))
    if _exists(store, "rival_polymarket_observations"):
        _part(done, failures,
              f"learned_older_than_{POST_SETTLEMENT_DAYS}d:"
              "rival_polymarket_observations",
              store, "rival_polymarket_observations",
              "observed_at<? AND learned_at IS NOT NULL AND expires_at<?",
              (post, stamp.isoformat()))
    if _exists(store, "odds_changes"):
        _part(done, failures,
              f"archived_older_than_{POST_SETTLEMENT_DAYS}d:odds_changes",
              store, "odds_changes",
              "archived_batch_id IS NOT NULL AND first_seen<? AND last_seen<?",
              (post, post))
    if _exists(store, "perp_market_candles") and \
            _exists(store, "perp_candle_archive_receipts"):
        # DB diet Step 3: failure-atomic — the receipt check is inside
        # the predicate, so an unreceipted candle can never match, and
        # the age check keeps every candle inside the hot window. The
        # evidence-floor check keeps every candle the six-month auditor
        # can still certify (rule 7): both bounds must pass to delete.
        _part(done, failures,
              f"archived_older_than_{CANDLE_HOT_DAYS}d:perp_market_candles",
              store, "perp_market_candles",
              f"opened_at<? AND opened_at<? AND {_ARCHIVED}",
              ((stamp - timedelta(days=CANDLE_HOT_DAYS)).isoformat(),
               six_complete_months_start(stamp).isoformat()))
    # Score-hours cap (rule 8) runs LAST, on purpose: the folded rule
    # above may only delete a settled raw row while its score-hours
    # bucket still exists, so no bucket may go before every shadow
    # part has run its fold check in this same pass. Both tables are
    # keyed by the hour prefix ("2026-11-11T13"), so the cutoff is the
    # hour prefix of the 45-day line; the comparison is lexicographic
    # on the same format the tally writes.
    score_cutoff = (stamp - timedelta(days=SCORE_HOURS_DAYS)).isoformat()[:13]
    for table in ("rival_shadow_score_hours", "rival_shadow_score_built"):
        if _exists(store, table):
            _part(done, failures, f"older_than_{SCORE_HOURS_DAYS}d:{table}",
                  store, table, "hour<?", (score_cutoff,))
    if any(done.values()):
        _LOG.info("RivaL prediction cleanup deleted %s",
                  ", ".join(f"{k}={v}" for k, v in done.items() if v))
    if failures:
        keys = ", ".join(key for key, _ in failures)
        raise RetentionPartFailure(
            f"cleanup parts failed: {keys}") from failures[0][1]
    return done
