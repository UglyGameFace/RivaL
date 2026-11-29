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
3. **Shadow forecasts, folded (DB diet Step 2).** A settled call is deleted
   once it is folded into ``rival_shadow_score_hours`` — the per-row check
   is inside the delete predicate itself — and its issue time is more than
   ``FOLDED_AFTER`` (14 days) old: settled, folded, plus a 7-day grace.
   A settled row with no matching score-hours bucket is NEVER deleted by
   this rule, however old: unfolded graded evidence exists nowhere else.
4. **Active-gate exemption.** The pooled designs in ``GATE_EXEMPT_FAMILIES``
   are exempt from the folded rule and keep the plain ``KEEP_DAYS`` (45
   days) age rule until the exemption is lifted after the Dec 1 pooled
   gate read.
5. **Age rule, daily.** The remaining per-prediction record tables keep
   ``KEEP_DAYS`` (45 days: the longest read-back is the 30-day promotion
   check, plus margin). perp_forward_audit is the live model's own proof
   record and is not tightened.
6. **14-day post-settlement rules (DB diet Step 2)** for the tables that
   had no rule before: forward paths once settled, family/stream quote
   shadows once EXIT_QUOTED with an exit time (MISSED_EXIT rows have no
   exit time to anchor to and are held), Polymarket observations once
   learned and expired, and odds changes once archived — each at 14 days
   by issued/observed/first-seen time, exactly as replayed in the Step 0/1
   report.
7. **Candle hot window (DB diet Step 3).** A perp candle older than
   ``CANDLE_HOT_DAYS`` (90 days) by opened_at is deleted only when a
   verified Drive archive receipt exists on exactly the candle's key
   (venue, contract, quote, interval_minutes, opened_at) — the per-row
   check is inside the delete predicate itself. Failure-atomic: no
   receipt, no delete; a candle inside the hot window is never deleted
   by this rule, receipted or not.

Nothing else is touched: promotion records, early stops and the Model Lab
tables stay.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

_LOG = logging.getLogger(__name__)

KEEP_DAYS = 45
UNGRADABLE_AFTER = timedelta(days=14)
FOLDED_AFTER = timedelta(days=14)
POST_SETTLEMENT_DAYS = 14
CANDLE_HOT_DAYS = 90
BATCH = 5000
MAX_BATCHES = 400        # per table per run: at most 2M rows, then the next run

RETIRED_FAMILIES = (
    "liq_v1", "flow_v1", "flow_v2", "flow_v3",
    "pooled_15m_218257cd35a7", "pooled_60m_798009383b39", "pooled_5m_dea81c66b992",
)
RETIRED_SUFFIX = "_venue"

# Designs inside the active pooled gate/promotion window: exempt from the
# folded 14-day shadow rule, kept on the 45-day age rule instead. Lift this
# exemption ONLY after the Dec 1 pooled gate read — not before.
GATE_EXEMPT_FAMILIES = (
    "pooled_5m_1273de73aa15", "pooled_15m_1a10acfb6945",
    "pooled_15m_6adbebe5f234", "pooled_60m_af45f2997b70",
)

# Per-prediction record tables on the plain 45-day age rule. The shadow
# forecast table is NOT here: it is governed by the folded rule plus the
# gate exemption above, so the generic rule can never bypass the fold
# check or delete an exempt row early.
AGED_TABLES = (
    ("perp_forward_audit", "issued_at"),
    ("rival_forward_model_lineage", "issued_at"),
    ("perp_forward_regimes", "issued_at"),
    ("rival_forward_path_targets", "issued_at"),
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
        done[key] = _delete_batched(store, table, where, params)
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
              f"(family IN ({marks}) OR family LIKE ?)",
              (*RETIRED_FAMILIES, f"%{RETIRED_SUFFIX}"))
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
    cutoff = (stamp - timedelta(days=KEEP_DAYS)).isoformat()
    for table, column in AGED_TABLES:
        if _exists(store, table):
            _part(done, failures, f"older_than_{KEEP_DAYS}d:{table}",
                  store, table, f"{column}<?", (cutoff,))
    post = (stamp - timedelta(days=POST_SETTLEMENT_DAYS)).isoformat()
    if _exists(store, "rival_forward_paths"):
        _part(done, failures,
              f"settled_older_than_{POST_SETTLEMENT_DAYS}d:rival_forward_paths",
              store, "rival_forward_paths",
              "(state='settled' OR settled_at IS NOT NULL) AND issued_at<?",
              (post,))
    for table in ("rival_family_quote_shadow", "rival_stream_shadow"):
        if _exists(store, table):
            # MISSED_EXIT rows have exit_at NULL: held, never matched here.
            _part(done, failures,
                  f"exited_older_than_{POST_SETTLEMENT_DAYS}d:{table}",
                  store, table,
                  "state='EXIT_QUOTED' AND exit_at IS NOT NULL AND issued_at<?",
                  (post,))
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
        # the age check keeps every candle inside the hot window.
        _part(done, failures,
              f"archived_older_than_{CANDLE_HOT_DAYS}d:perp_market_candles",
              store, "perp_market_candles",
              f"opened_at<? AND {_ARCHIVED}",
              ((stamp - timedelta(days=CANDLE_HOT_DAYS)).isoformat(),))
    if any(done.values()):
        _LOG.info("RivaL prediction cleanup deleted %s",
                  ", ".join(f"{k}={v}" for k, v in done.items() if v))
    if failures:
        keys = ", ".join(key for key, _ in failures)
        raise RetentionPartFailure(
            f"cleanup parts failed: {keys}") from failures[0][1]
    return done
