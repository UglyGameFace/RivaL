"""Host-process health supervision for unattended read-only RivaL research.

Evidence checks use the real persisted source ledgers, never a GitHub CI
receipt or a Discord interaction. Alerts are transition-based to avoid spam.
"""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from parlay_bot.observability import health_alert_scope
from parlay_bot.perpetuals import shadow_score_hours
from parlay_bot.perpetuals.forward_audit import ISSUE_XMARKET_V1_CHALLENGERS
from parlay_bot.perpetuals.live_quotes import SUPPORTED_QUOTE_SOURCES
from parlay_bot.storage.hot import RelationalHotStore

_LOG = logging.getLogger(__name__)
# How long a challenger-regression verdict (a 7-day paired score) is reused.
REGRESSION_RECHECK = timedelta(minutes=10)
# How long the watchdog trusts a regression verdict it did not compute itself
# (three missed rechecks). Past this the verdict is unknown, not clear.
REGRESSION_STALE = timedelta(minutes=30)
# Faults that often clear on the next check alert only if still open this long.
CONFIRM_PREFIXES = ("feed:",)
CONFIRM_AFTER = timedelta(minutes=10)
# REVISIT (owner decision 2026-11-30): the known Binance HTTP 451 geo-block
# on the direct live leg does not escalate to a Sentry alert. The collector
# already records the venue "blocked" in perp_feed_health and pauses it for
# days, so the error escalation only re-fired the same unactionable alert
# every boot (10 error events in ~3h on 2026-11-30 across the four assets).
# The incident row is kept (the status card and host acceptance still read
# it) and one counted info line is logged per boot instead. A binance feed
# failing for any OTHER reason (timeout, network, invalid data) is not
# quieted and escalates exactly as before. Once the stable relay covers
# this leg, revisit this exemption: a genuinely-down binance connection
# must alert once rather than stay silent.
BINANCE_BLOCKED_PREFIX = "feed:binance:"
# REVISIT (scan 73, 2026-12-16): the Binance and Bybit direct legs are
# BOTH geo-blocked from the bot's network position (HTTP 451 / 403,
# verified from inside the bot container) and the relay route that
# could carry them is deferred by owner order. Their feed incidents
# have been open continuously since 2026-12-02; because escalation
# state is per-process, every bot restart re-escalated all eight keys
# as fresh Sentry errors (80 "still failing" errors in 6h during the
# 2026-12-16 restart storm, against a baseline of 16). A feed incident
# on these venues that has been open continuously for a day or more
# with a network/blocked shape is the known dead leg, not a new
# outage: it stays OPEN in the ledger (the status surfaces still read
# it) and logs one counted info line per boot instead of escalating.
# A fresh failure (< 1 day open) or any other failure shape escalates
# exactly as before. REVISIT when a relay covers these legs: a
# genuinely-down feed must alert once rather than stay silent.
GEO_BLOCKED_FEED_PREFIXES = ("feed:binance:", "feed:bybit:")
GEO_BLOCKED_FEED_DETAILS = ("source=network_error", "source=blocked")
LONG_OPEN_QUIET_AFTER = timedelta(days=1)
# REVISIT (owner decision 2026-12-01): XMarket shadow issuance is OFF by
# the owner's waste-stop order (2026-11-30), so a stored gate-passing fit
# with incumbent forecasts but no XMarket shadow rows is the intended
# state, not a failure. The incident row is kept (the xmarket watchdog
# receipt and the status surfaces still read it) and one counted info
# line is logged per boot instead; the scopes' resolve/reopen flap was
# re-firing a Sentry error on every reopen (~5 error events/hour across
# the five scopes on 2026-12-01). REVISIT: if XMarket shadow issuance
# resumes, remove this exemption in the same change — silence from these
# keys would then mean issuance is genuinely broken and must alert again.
# EXTENDED 2026-12-02: quieting the alert was not enough — the incidents
# themselves kept opening on every warm watchdog pass and resolving on
# every cold one, flapping the ledger across restarts (95+ occurrences
# per scope). _xmarket_issuance_faults now reads the SAME issuance
# switch that gates issuance in forward_audit
# (ISSUE_XMARKET_V1_CHALLENGERS): while it is off, fitted scopes are
# recorded in the census as "issuance_off" and no incident opens at all;
# any already-open incident resolves through the normal publish path.
# There is no second flag: flipping the issuance switch back on restores
# the silence fault (and this alert exemption is then revisited above).
XMARKET_NO_SHADOWS_PREFIX = "xmarket:no_shadows:"
# A challenger counts as in use if it issued a forecast this recently.
BACKLOG_GRACE = timedelta(minutes=10)
REGRESSION_IN_USE_WITHIN = timedelta(minutes=30)
# A stored XMarket fit with active incumbent issuance should not silently stop
# producing immutable shadows while generic forecasts and imports look healthy.
# This is a host-health incident, not a model promotion or economic verdict.
XMARKET_ISSUANCE_WINDOW = timedelta(hours=2)
XMARKET_ISSUANCE_LAG = timedelta(minutes=10)
XMARKET_IMPORT_GRACE = timedelta(hours=2)
XMARKET_MIN_INCUMBENT = 8


def _age(now: datetime, value: object) -> timedelta | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
        if parsed.utcoffset() is None or parsed > now:
            return None
        return now - parsed.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_stamp(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed.astimezone(UTC) if parsed.utcoffset() is not None else None


class RuntimeHealthMonitor:
    """Independent watchdog. Never alters model scores or approval flags."""

    def __init__(self, store: RelationalHotStore) -> None:
        self.store = store
        self.started_at = datetime.now(UTC)
        self.boot_id = uuid4().hex
        self._boot_written = False
        self._initialized = False
        # (computed_at, faults) from the last completed 7-day aggregate.
        self._regression_cache: tuple[datetime, dict[str, str]] | None = None
        self._regression_failed_at: datetime | None = None
        self._escalated: set[str] = set()
        # XMarket no-shadow scopes whose one-per-boot quieted info line
        # has already been logged (see XMARKET_NO_SHADOWS_PREFIX).
        self._xmarket_quieted: set[str] = set()
        # The same aggregate per stream and horizon, for the early-stop rule.
        self._paired_scores: tuple[dict, ...] = ()
        self._paired_in_use_since: str | None = None
        # A successful scope census must be observable even when it raises
        # no incident. Persist it only with the completed watchdog publish.
        self._xmarket_issuance_evidence: dict | None = None

    def initialize(self) -> None:
        if self._initialized:
            return
        with self.store.connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS rival_runtime_health_incidents (
                    issue_key TEXT PRIMARY KEY,
                    detail TEXT NOT NULL,
                    state TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    resolved_at TEXT,
                    occurrence_count INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rival_runtime_health_checkpoints (
                    component TEXT PRIMARY KEY,
                    checked_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rival_runtime_health_boots (
                    boot_id TEXT PRIMARY KEY,
                    started_at TEXT NOT NULL
                );
            """)
            from parlay_bot.storage.diagnostics import SCHEMA as DIAGNOSTICS_SCHEMA

            conn.execute(DIAGNOSTICS_SCHEMA)
        self._initialized = True

    def record_boot(self) -> None:
        self.initialize()
        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO rival_runtime_health_boots(boot_id,started_at) VALUES (?,?)",
                (self.boot_id, self.started_at.isoformat()),
            )
        self._boot_written = True

    def inspect(
        self, *, now: datetime | None = None,
        expected_feeds: tuple[tuple[str, str], ...] = (),
        learning_enabled: bool = False,
        streaming_enabled: bool = False,
        import_enabled: bool = False,
        import_checked_at: datetime | None = None,
        import_status: str = "",
        regressions_inline: bool = True,
        research_loop_enabled: bool = False,
    ) -> dict[str, str]:
        """Inspect causal host evidence without network calls or writes.

        Missing optional capabilities aren't treated as failures. A newly
        started process has a bounded warm-up window for its first cycle.

        ``regressions_inline=False`` is the watchdog's mode: this pass never
        runs the 7-day challenger aggregate, it only reads the verdict that
        ``refresh_regressions`` last stored (RIVAL-P/N/M: that one SELECT took
        11-12 s and cost the whole pass its 12 s statement bound or 15 s wait,
        so nothing was published).
        """
        stamp = now or datetime.now(UTC)
        if stamp.utcoffset() is None:
            raise ValueError("health check requires a UTC-aware clock")
        stamp = stamp.astimezone(UTC)
        warm = stamp - self.started_at >= timedelta(minutes=18)
        faults: dict[str, str] = {}
        self.initialize()
        with self.store.connect() as conn:
            active = {
                row["issue_key"]: row["detail"] for row in conn.execute(
                    "SELECT issue_key,detail FROM rival_runtime_health_incidents "
                    "WHERE state='OPEN'"
                ).fetchall()
            }
            if research_loop_enabled:
                driver = conn.execute("""SELECT checked_at,payload_json
                    FROM rival_runtime_diagnostics WHERE component='research_loop'""").fetchone()
                if driver:
                    age = _age(stamp, driver['checked_at'])
                    if (age is None and warm) or (age is not None and age > timedelta(minutes=75)):
                        faults['research_driver_stalled'] = 'No completed research-driver tick for 75 min'
                    try:
                        state = json.loads(driver['payload_json'])
                    except (TypeError, ValueError):
                        state = {}
                    if state.get('status') in ('failed', 'drive_unavailable'):
                        faults['research_driver_failed'] = (
                            f"Research driver {state['status']}; diagnostic reason recorded; retry scheduled")
                elif warm:
                    faults['research_driver_missing'] = 'No persisted research-driver outcome'
            if learning_enabled:
                cycle = conn.execute(
                    """SELECT completed_at,math_ok,ai_settlement_ok,model_review_ok
                       FROM perp_learning_cycle_health
                       ORDER BY completed_at DESC LIMIT 1"""
                ).fetchone()
                age = _age(stamp, cycle["completed_at"]) if cycle else None
                if age is None and (warm or "learning_missing" in active):
                    faults["learning_missing"] = "no valid completed learning cycle"
                elif age is not None and age > timedelta(minutes=16):
                    faults["learning_stalled"] = f"last completed cycle {int(age.total_seconds()//60)}m ago"
                failed = [name for key, name in (
                    ("math_ok", "prediction"), ("ai_settlement_ok", "AI grading"),
                    ("model_review_ok", "hourly model review"),
                ) if cycle and not int(cycle[key])]
                if failed:
                    # Say which stage: "a stage failed" sent every reader to
                    # the logs to find out.
                    faults["learning_failure"] = (
                        "persisted learning stage failed: " + ", ".join(failed))
                diagnostic = conn.execute(
                    """SELECT checked_at,selected_streams,issued_forecasts,
                              insufficient_causal_labels,insufficient_training,
                              stale_last_candle,short_history,
                              duplicate_forecasts,target_expired
                       FROM perp_forward_cycle_diagnostics
                       ORDER BY checked_at DESC LIMIT 1"""
                ).fetchone()
                if (diagnostic and
                        int(diagnostic["selected_streams"]) > 0
                        and int(diagnostic["issued_forecasts"]) == 0
                        and int(diagnostic["insufficient_causal_labels"]) == 0
                        and int(diagnostic["insufficient_training"]) == 0
                        and int(diagnostic["stale_last_candle"]) == 0
                        and int(diagnostic["short_history"]) == 0
                        # Already issued (the first cycle after a restart
                        # re-runs the bar the old process predicted, RIVAL-Z):
                        # a reason, not a gap.
                        and int(diagnostic["duplicate_forecasts"] or 0) == 0
                        and (_age(stamp, diagnostic["checked_at"]) or timedelta.max)
                        < timedelta(minutes=16)
                ):
                    if int(diagnostic["target_expired"] or 0):
                        faults["forecasts_late"] = (
                            f"every prediction this cycle ran too late "
                            f"({int(diagnostic['target_expired'])} skipped)")
                    else:
                        faults["missing_forecasts"] = (
                            "eligible sources selected but no forecasts issued")
            if expected_feeds:
                rows = conn.execute(
                    """SELECT venue,asset,status,last_attempt_at,last_success_at,
                              last_candle_close,failure_count
                       FROM perp_feed_health"""
                ).fetchall()
                feeds = {(r["venue"], r["asset"]): r for r in rows}
                for venue, asset in expected_feeds:
                    row = feeds.get((venue, asset))
                    key = f"feed:{venue}:{asset}"
                    if row is None:
                        if warm or key in active:
                            faults[key] = "never attempted"
                        continue
                    success_age = _age(stamp, row["last_success_at"])
                    candle_age = _age(stamp, row["last_candle_close"])
                    attempted_age = _age(stamp, row["last_attempt_at"])
                    if ((success_age is None or success_age > timedelta(minutes=20)
                         or candle_age is None or candle_age > timedelta(minutes=25)
                         or attempted_age is None or attempted_age > timedelta(minutes=20))
                            and (warm or row["last_success_at"])):
                        faults[key] = (
                            f"source={row['status']} failures={row['failure_count']} "
                            "no verified fresh completed candle"
                        )
            if learning_enabled:
                # Count only outcomes settlement will actually accept: the same
                # rules as ForwardAccuracyMonitor._settle (candle first seen
                # after issuance, issued before the target closed, a valid
                # positive close). Rows it rejects forever were counted as
                # "recoverable" and kept the alert open; they are now
                # reported separately instead of hidden.
                # The audit/candle join is one of the slow SELECTs on the
                # 2-minute watchdog pass, and the count barely moves in
                # minutes, so reuse it for the same 10-minute window as the
                # regression cache. A new backlog is then seen up to 10
                # minutes late, and the watchdog repair below re-runs on the
                # cached verdict until the next recheck — acceptable: the
                # 5-minute cycle settles anyway and the repair is idempotent.
                cached_backlog = getattr(self, "_backlog_cache", None)
                if cached_backlog is not None and (
                        timedelta(0) <= stamp - cached_backlog[0] < REGRESSION_RECHECK):
                    backlog_n, backlog_unsettleable = (
                        cached_backlog[1], cached_backlog[2])
                else:
                    backlog = conn.execute(
                        """SELECT
                             SUM(CASE WHEN f.issued_at<c.closed_at AND c.close_price>0
                                      THEN 1 ELSE 0 END) AS n,
                             SUM(CASE WHEN f.issued_at<c.closed_at AND c.close_price>0
                                      THEN 0 ELSE 1 END) AS unsettleable
                           FROM perp_forward_audit AS f
                           JOIN perp_market_candles AS c
                            ON c.venue=f.venue AND c.contract=f.contract
                           AND c.quote=f.quote AND c.interval_minutes=5
                           AND c.opened_at=f.target_opened_at
                           WHERE f.settled_at IS NULL
                           AND f.target_opened_at<?
                           AND c.first_observed_at>f.issued_at
                           AND c.first_observed_at<=? AND c.closed_at<?""",
                        # Settlement runs once per 5-minute cycle, so an outcome
                        # candle that arrived late (after a restart or a slow
                        # venue) is legitimately unsettled until the next cycle.
                        # Only one still unsettled after two full cycles is a
                        # backlog; production showed 38 incidents that each
                        # cleared within one cycle (Nov 5).
                        ((stamp-timedelta(minutes=15)).isoformat(),
                         (stamp-BACKLOG_GRACE).isoformat(), stamp.isoformat()),
                    ).fetchone()
                    backlog_n = int(backlog["n"] or 0)
                    backlog_unsettleable = int(backlog["unsettleable"] or 0)
                    self._backlog_cache = (stamp, backlog_n, backlog_unsettleable)
                if backlog_n > 0:
                    faults["settlement_backlog"] = f"{backlog_n} recoverable prospective outcomes"
                if backlog_unsettleable > 0:
                    _LOG.info("RivaL %s unsettled forecasts can never settle "
                              "(issued after target close or invalid price)",
                              backlog_unsettleable)
            if streaming_enabled and learning_enabled:
                # No claim of an executable fill: only verified matching
                # bid/ask observations. Require a meaningful sample size.
                # The shadow/quote join is one of the slow SELECTs on the
                # 2-minute watchdog pass, and the coverage ratio barely moves
                # in minutes, so reuse it for the same 10-minute window as
                # the regression cache.
                cached_quotes = getattr(self, "_quote_coverage_cache", None)
                if cached_quotes is not None and (
                        timedelta(0) <= stamp - cached_quotes[0] < REGRESSION_RECHECK):
                    n, matched, by_venue = (
                        cached_quotes[1], cached_quotes[2], cached_quotes[3])
                else:
                    sources = sorted(SUPPORTED_QUOTE_SOURCES)
                    source_pairs = ",".join("(?,?)" for _ in sources)
                    quote_rows = conn.execute(
                        f"""SELECT f.venue,COUNT(*) AS n,
                                  SUM(CASE WHEN q.entry_at IS NOT NULL THEN 1
                                           ELSE 0 END) AS matched
                           FROM rival_model_shadow_forecasts AS f
                           LEFT JOIN rival_family_quote_shadow AS q
                             ON q.venue=f.venue AND q.contract=f.contract
                            AND q.quote=f.quote AND q.horizon_minutes=f.horizon_minutes
                            AND q.family=f.family
                            AND q.reference_opened_at=f.reference_opened_at
                           WHERE (f.venue,f.quote) IN ({source_pairs})
                             AND (f.probability_up>=0.56 OR f.probability_up<=0.44
                                  OR f.incumbent_up>=0.56 OR f.incumbent_up<=0.44)
                             AND f.issued_at>=? AND f.issued_at<?
                           GROUP BY f.venue""",
                        (*[value for pair in sources for value in pair],
                         (stamp-timedelta(hours=2)).isoformat(),
                         (stamp-timedelta(minutes=5)).isoformat()),
                    ).fetchall()
                    n = sum(int(row["n"]) for row in quote_rows)
                    matched = sum(int(row["matched"] or 0) for row in quote_rows)
                    by_venue = ", ".join(
                        f'{row["venue"]} {int(row["matched"] or 0)}/{int(row["n"])}'
                        for row in quote_rows
                    )
                    self._quote_coverage_cache = (stamp, n, matched, by_venue)
                if n >= 12 and matched / n < 0.8:
                    faults["quote_coverage"] = (
                        f"{matched}/{n} prospective actionable family forecasts "
                        f"have a source-matched book (by venue: {by_venue})"
                    )
            cached = self._regression_cache
            if learning_enabled and cached is not None and (
                    timedelta(0) <= stamp - cached[0]
                    < (REGRESSION_RECHECK if regressions_inline else REGRESSION_STALE)):
                # A 7-day paired score barely moves in minutes; re-aggregating
                # the whole shadow ledger on every 2-minute watchdog pass was
                # one of the slow SELECTs. The alerts themselves are unchanged.
                faults.update(cached[1])
            elif learning_enabled and regressions_inline:
                faults.update(self._score_regressions(conn, stamp))
            elif learning_enabled:
                # No usable verdict (just restarted, or the aggregate has not
                # finished). Unknown is not clear: an open regression stays
                # open with its last verified detail instead of being closed
                # here and re-raised when the aggregate lands.
                faults.update({key: detail for key, detail in active.items()
                               if key.startswith("regression:")})
                if warm or "regression_check_stalled" in active:
                    faults["regression_check_stalled"] = (
                        "7-day challenger score check has not completed; "
                        "open regressions are carried forward unverified"
                    )
            if import_enabled and learning_enabled and warm:
                faults.update(self._xmarket_issuance_faults(conn, stamp))
            if import_enabled:
                import_age = _age(stamp, import_checked_at)
                if import_age is None and (warm or "import_unverified" in active):
                    faults["import_unverified"] = "no verified candidate scan"
                elif import_age is not None and import_age > timedelta(hours=7):
                    faults["import_stalled"] = "candidate scan overdue by more than 7 hours"
                if import_status in ("drive_read_unverified", "candidate_registry_unavailable"):
                    faults["import_failed"] = import_status
        return faults

    def _xmarket_issuance_faults(self, conn, stamp: datetime) -> dict[str, str]:
        """Detect fitted scopes that went silent while incumbent cycles still issue.

        One bounded, cached, read-only check per ten minutes. A rejected 5m
        candidate has no imported fit and cannot be reported as a runtime
        failure. New imports get two hours to produce their first forecast.
        No native source is backfilled, no predictions are issued, and no
        model is restarted or automatically promoted by this check.
        """
        cached = getattr(self, "_xmarket_issuance_cache", None)
        if cached is not None and (
                timedelta(0) <= stamp - cached[0] < REGRESSION_RECHECK):
            return dict(cached[1])

        required = ("rival_xmarket_models", "perp_forward_audit",
                    "rival_model_shadow_forecasts")
        if self.store.database.backend == "postgres":
            rows = conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema=current_schema() AND table_name IN (?,?,?)",
                required,
            ).fetchall()
            present = {r["table_name"] for r in rows}
        else:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN (?,?,?)", required,
            ).fetchall()
            present = {r["name"] for r in rows}
        if set(required) - present:
            # Cold-start hosts can legitimately lack the optional model
            # registry. Existing import watchdog owns that failure mode.
            self._xmarket_issuance_evidence = {
                "status": "not_initialized", "checked_at": stamp.isoformat(),
                "scopes": [],
            }
            return {}

        fits = conn.execute(
            "SELECT asset,horizon_minutes,MAX(imported_at) AS imported_at "
            "FROM rival_xmarket_models WHERE gates_passed=1 "
            "AND asset IN ('BTC','ETH','SOL','XRP') "
            "AND horizon_minutes IN (5,15,60) "
            "GROUP BY asset,horizon_minutes"
        ).fetchall()
        if not fits:
            self._xmarket_issuance_cache = (stamp, {})
            self._xmarket_issuance_evidence = {
                "status": "recorded", "checked_at": stamp.isoformat(), "scopes": [],
            }
            return {}

        since = (stamp - XMARKET_ISSUANCE_WINDOW).isoformat()
        until = (stamp - XMARKET_ISSUANCE_LAG).isoformat()
        incumbents = conn.execute(
            "SELECT asset,horizon_minutes,COUNT(*) AS n FROM perp_forward_audit "
            "WHERE issued_at>=? AND issued_at<? "
            "AND asset IN ('BTC','ETH','SOL','XRP') "
            "AND horizon_minutes IN (5,15,60) GROUP BY asset,horizon_minutes",
            (since, until),
        ).fetchall()
        shadows = conn.execute(
            "SELECT asset,horizon_minutes,COUNT(*) AS n "
            "FROM rival_model_shadow_forecasts "
            "WHERE family='xmarket_v1' AND issued_at>=? AND issued_at<? "
            "AND asset IN ('BTC','ETH','SOL','XRP') "
            "AND horizon_minutes IN (5,15,60) GROUP BY asset,horizon_minutes",
            (since, until),
        ).fetchall()
        incumbent_by_scope = {
            (r["asset"], int(r["horizon_minutes"])): int(r["n"])
            for r in incumbents
        }
        shadow_by_scope = {
            (r["asset"], int(r["horizon_minutes"])): int(r["n"])
            for r in shadows
        }
        faults, scope_evidence = {}, []
        for fit in fits:
            asset, horizon = str(fit["asset"]), int(fit["horizon_minutes"])
            scope = (asset, horizon)
            imported_age = _age(stamp, fit["imported_at"])
            count = incumbent_by_scope.get(scope, 0)
            shadow_count = shadow_by_scope.get(scope, 0)
            if imported_age is None:
                status = "invalid_import_clock"
            elif not ISSUE_XMARKET_V1_CHALLENGERS:
                # Issuance is off by the same switch that gates it in
                # forward_audit (owner waste-stop 2026-11-30): missing
                # shadows are the intended state, never a silence fault.
                # The scope stays in the census with its real counts so
                # the watchdog receipt keeps its execution evidence.
                status = "issuance_off"
            elif imported_age < XMARKET_IMPORT_GRACE:
                status = "import_grace"
            elif count < XMARKET_MIN_INCUMBENT:
                status = "insufficient_incumbents"
            elif shadow_count:
                status = "issuing"
            else:
                status = "silent"
                faults[f"xmarket:no_shadows:{asset}:{horizon}"] = (
                    f"{asset} {horizon}m has a stored gate-passing XMarket fit "
                    f"and {count} recent incumbent forecasts but no XMarket "
                    "shadow rows in the same completed window; check active "
                    "model pin, native source timing and dispersion candles"
                )
            scope_evidence.append({
                "asset": asset, "horizon_minutes": horizon, "status": status,
                "incumbent_rows": count, "shadow_rows": shadow_count,
            })
        self._xmarket_issuance_evidence = {
            "status": "recorded", "checked_at": stamp.isoformat(),
            "window_start": since, "window_end": until,
            "scopes": sorted(scope_evidence, key=lambda r: (r["asset"], r["horizon_minutes"])),
        }
        self._xmarket_issuance_cache = (stamp, faults)
        return dict(faults)

    def _score_regressions(self, conn, stamp: datetime, *,
                           full_scan: bool = True) -> dict[str, str]:
        """Run the 7-day paired challenger aggregate and store its verdict.

        The scores come from stored hourly tallies plus recent rows
        (shadow_score_hours: the same rows and numbers as one 7-day scan,
        which reached 60 s on production). While those tallies are still
        being built, ``full_scan=False`` (the watchdog's background refresh)
        keeps the last verdict instead of scanning the whole week.
        """
        try:
            scores = shadow_score_hours.window_scores(self.store, stamp)
        except shadow_score_hours.NoVenues:
            scores = self._full_scan(conn, stamp)   # a new, small ledger
        if scores is None and not full_scan:
            cached = self._regression_cache
            return dict(cached[1]) if cached is not None else {}
        if scores is None:
            scores = self._full_scan(conn, stamp)
        return self._verdict(scores, stamp)

    @staticmethod
    def _full_scan(conn, stamp: datetime) -> list[dict]:
        """The original single 7-day aggregate (tests and first-run inline use)."""
        # One scan serves two readers. The alert below pools a family's
        # horizons per venue, as before. The early-stop rule (early_stop.py)
        # needs each horizon by itself plus the spread of the paired loss, so
        # the scan groups by horizon and the alert re-pools in Python.
        return [dict(row) for row in conn.execute(
            """SELECT venue,contract,quote,horizon_minutes,family,COUNT(*) AS n,
                      AVG(model_brier) AS model_score,
                      AVG(incumbent_brier) AS incumbent_score,
                      AVG((model_brier-incumbent_brier)*(model_brier-incumbent_brier))
                          AS loss_square,
                      COUNT(DISTINCT SUBSTR(target_opened_at,1,10)) AS days,
                      MAX(issued_at) AS last_issued
               FROM rival_model_shadow_forecasts
               WHERE settled_at IS NOT NULL AND issued_at>=?
                 AND model_brier IS NOT NULL AND incumbent_brier IS NOT NULL
               GROUP BY venue,contract,quote,horizon_minutes,family""",
            ((stamp-timedelta(days=7)).isoformat(),),
        ).fetchall()]

    def _verdict(self, scores: list[dict], stamp: datetime) -> dict[str, str]:
        regression_faults: dict[str, str] = {}
        in_use_since = (stamp-REGRESSION_IN_USE_WITHIN).isoformat()
        pooled: dict[tuple[str, str, str, str], list] = {}
        for row in scores:
            count = int(row["n"])
            entry = pooled.setdefault(
                (row["venue"], row["contract"], row["quote"], row["family"]),
                [0, 0.0, 0.0, ""])
            entry[0] += count
            entry[1] += float(row["model_score"]) * count
            entry[2] += float(row["incumbent_score"]) * count
            entry[3] = max(entry[3], str(row["last_issued"]))
        for (venue, contract, _quote, family), (
                count, model_sum, incumbent_sum, last_issued) in sorted(pooled.items()):
            # Only families still issuing: a retired or replaced
            # challenger keeps its record but stops raising incidents.
            if count < 50 or last_issued < in_use_since:
                continue
            # Model Lab designs are expected to lose often: the lab closes
            # them itself, so a losing design is not an incident.
            if str(family).startswith("lab_"):
                continue
            model_score, incumbent_score = model_sum / count, incumbent_sum / count
            if model_score > incumbent_score + 0.025:
                regression_faults[f"regression:{venue}:{contract}:{family}"] = (
                    f"paired Brier {model_score:.4f} vs "
                    f"incumbent {incumbent_score:.4f}, "
                    f"n={count}; promotion must stay gated"
                )
        self._regression_cache = (stamp, regression_faults)
        self._paired_scores = tuple(scores)
        self._paired_in_use_since = in_use_since
        return regression_faults

    def paired_scores(self) -> tuple[tuple[dict, ...], str | None]:
        """The last aggregate per stream and horizon, and its in-use cutoff."""
        return self._paired_scores, self._paired_in_use_since

    def regressions_due(self, now: datetime) -> bool:
        """True when the stored regression verdict is missing or due a recheck.

        Never sooner than REGRESSION_RECHECK after a failed attempt.
        """
        stamp = now.astimezone(UTC)
        failed = self._regression_failed_at
        if failed is not None and timedelta(0) <= stamp - failed < REGRESSION_RECHECK:
            return False
        cached = self._regression_cache
        return cached is None or not (
            timedelta(0) <= stamp - cached[0] < REGRESSION_RECHECK)

    def refresh_regressions(self, *, now: datetime | None = None) -> dict[str, str]:
        """Recompute the regression verdict on its own connection.

        The watchdog runs this beside its pass, never inside it, so the pass
        stays point reads and cached verdicts. Read-only; a failure leaves
        the previous verdict in place and raises to the caller.
        """
        stamp = now or datetime.now(UTC)
        if stamp.utcoffset() is None:
            raise ValueError("regression check requires a UTC-aware clock")
        stamp = stamp.astimezone(UTC)
        try:
            with self.store.connect() as conn:
                return self._score_regressions(conn, stamp, full_scan=False)
        except Exception:
            # Wait REGRESSION_RECHECK before trying again, instead of
            # retrying every watchdog pass with another long read.
            self._regression_failed_at = stamp
            raise

    def publish(
        self, faults: dict[str, str], *, now: datetime | None = None,
        quote_streams: dict | None = None,
    ) -> list[tuple[str, str, str]]:
        """Persist incident transitions; return only new/cleared events for alerting."""
        stamp = now or datetime.now(UTC)
        if stamp.utcoffset() is None:
            raise ValueError("health transition requires aware clock")
        clock = stamp.astimezone(UTC).isoformat()
        events = []
        self.initialize()
        if not self._boot_written:
            self.record_boot()
        with self.store.connect() as conn:
            previous = {
                row["issue_key"]: dict(row) for row in conn.execute(
                    "SELECT issue_key,state,occurrence_count,first_seen_at "
                    "FROM rival_runtime_health_incidents"
                ).fetchall()
            }
            for key, detail in sorted(faults.items()):
                if key not in previous or previous[key]["state"] != "OPEN":
                    events.append(("OPEN", key, detail))
                conn.execute(
                    """INSERT INTO rival_runtime_health_incidents
                       (issue_key,detail,state,first_seen_at,last_seen_at,
                        resolved_at,occurrence_count)
                       VALUES (?,?,'OPEN',?,?,NULL,1)
                       ON CONFLICT(issue_key) DO UPDATE SET
                         detail=excluded.detail,state='OPEN',
                         first_seen_at=CASE WHEN rival_runtime_health_incidents.state='OPEN'
                            THEN rival_runtime_health_incidents.first_seen_at
                            ELSE excluded.first_seen_at END,
                         last_seen_at=excluded.last_seen_at,resolved_at=NULL,
                         occurrence_count=CASE WHEN rival_runtime_health_incidents.state='OPEN'
                            THEN rival_runtime_health_incidents.occurrence_count
                            ELSE rival_runtime_health_incidents.occurrence_count+1 END""",
                    (key, detail, clock, clock),
                )
            for key, old in previous.items():
                if old["state"] == "OPEN" and key not in faults:
                    conn.execute(
                        """UPDATE rival_runtime_health_incidents
                           SET state='RESOLVED',resolved_at=?,last_seen_at=?
                           WHERE issue_key=? AND state='OPEN'""",
                        (clock, clock, key),
                    )
                    events.append(("RESOLVED", key, "verified clear on current check"))
            conn.execute(
                """INSERT INTO rival_runtime_health_checkpoints(component,checked_at)
                   VALUES ('host_watchdog',?)
                   ON CONFLICT(component) DO UPDATE SET checked_at=excluded.checked_at""",
                (clock,),
            )
            if quote_streams is not None:
                conn.execute(
                    """INSERT INTO rival_runtime_diagnostics(component,checked_at,payload_json)
                       VALUES ('quote_streams',?,?)
                       ON CONFLICT(component) DO UPDATE SET
                         checked_at=excluded.checked_at,payload_json=excluded.payload_json""",
                    (clock, json.dumps({"sources": quote_streams, "boot_id": self.boot_id,
                                        "does_not_prove_prediction_edge": True},
                                       sort_keys=True, allow_nan=False)),
                )
            if self._xmarket_issuance_evidence is not None:
                evidence = {
                    **self._xmarket_issuance_evidence, "boot_id": self.boot_id,
                    "policy": "xmarket-issuance-v1",
                }
                conn.execute(
                    """INSERT INTO rival_runtime_diagnostics(component,checked_at,payload_json)
                       VALUES ('xmarket_issuance',?,?)
                       ON CONFLICT(component) DO UPDATE SET
                         checked_at=excluded.checked_at,payload_json=excluded.payload_json
                       WHERE rival_runtime_diagnostics.checked_at<>excluded.checked_at""",
                    (evidence["checked_at"], json.dumps(evidence, sort_keys=True)),
                )
        # A price feed that misses one check usually catches up on the next
        # (RIVAL-13/14: okx/gate BTC, one pass each). Such a fault is logged
        # as a warning when it opens and escalated to an error (a Sentry
        # alert) only if it is still open CONFIRM_AFTER later.
        open_since = {key: row for key, row in previous.items()}
        # The Binance 451 block is venue-wide: the collector stops after the
        # first blocked asset, so sibling assets report "never attempted"
        # while the attempted one reports source=blocked. Either shape is
        # the same known block (see BINANCE_BLOCKED_PREFIX above).
        binance_blocked = any(
            key.startswith(BINANCE_BLOCKED_PREFIX)
            and detail.startswith("source=blocked")
            for key, detail in faults.items()
        )
        escalate = []
        quieted = []
        long_dead = []
        for key in sorted(faults):
            if not key.startswith(CONFIRM_PREFIXES) or key in self._escalated:
                continue
            row = open_since.get(key)
            first = None
            if row is not None and row["state"] == "OPEN":
                first = _parse_stamp(row.get("first_seen_at"))
            if first is not None and stamp.astimezone(UTC) - first >= CONFIRM_AFTER:
                if binance_blocked and key.startswith(BINANCE_BLOCKED_PREFIX):
                    quieted.append(key)
                elif (key.startswith(GEO_BLOCKED_FEED_PREFIXES)
                        and faults[key].startswith(GEO_BLOCKED_FEED_DETAILS)
                        and stamp.astimezone(UTC) - first >= LONG_OPEN_QUIET_AFTER):
                    long_dead.append((key, first))
                else:
                    escalate.append(key)
                self._escalated.add(key)
        for key in quieted:
            _LOG.info(
                "RivaL HEALTH ALERT %s: %s (known Binance HTTP 451 geo-block "
                "on the direct leg; quieted, still failing after %d min)",
                key, faults[key], int(CONFIRM_AFTER.total_seconds() // 60),
            )
        for key, first in long_dead:
            _LOG.info(
                "RivaL HEALTH ALERT %s: %s (geo-blocked venue feed, open "
                "since %s; quieted)",
                key, faults[key], first.date().isoformat(),
            )
        for key in escalate:
            with health_alert_scope(key):
                _LOG.error("RivaL HEALTH ALERT %s: %s (still failing after %d min)",
                           key, faults[key], int(CONFIRM_AFTER.total_seconds() // 60))
        for status, key, detail in events:
            if status == "OPEN" and key.startswith(CONFIRM_PREFIXES):
                _LOG.warning("RivaL HEALTH ALERT %s: %s", key, detail)
                continue
            if status == "RESOLVED":
                self._escalated.discard(key)
            if status == "OPEN":
                if key.startswith(XMARKET_NO_SHADOWS_PREFIX):
                    # Shadow issuance is off by owner order (see
                    # XMARKET_NO_SHADOWS_PREFIX above): the incident row
                    # keeps tracking, but a reopen must not re-fire a
                    # Sentry error. One counted info line per boot;
                    # further reopens this boot stay silent here.
                    if key not in self._xmarket_quieted:
                        self._xmarket_quieted.add(key)
                        _LOG.info(
                            "RivaL HEALTH ALERT %s: %s (XMarket shadow "
                            "issuance off by owner order; quieted)",
                            key, detail)
                elif key.startswith("regression:"):
                    # A test model losing to the main model is the trial
                    # working as designed: promotion stays gated and the
                    # early-stop rule cuts it. Owner decision (Nov 11): no
                    # Sentry alert and no status-card warning for it. The
                    # incident row is kept (host acceptance and the research
                    # screens still read it); the log line is info only.
                    _LOG.info("RivaL test model losing %s: %s", key, detail)
                else:
                    with health_alert_scope(key):
                        _LOG.error("RivaL HEALTH ALERT %s: %s", key, detail)
            else:
                _LOG.info("RivaL HEALTH RECOVERED %s", key)
        return events

    def snapshot(self) -> dict:
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT issue_key,detail,first_seen_at FROM rival_runtime_health_incidents
                   WHERE state='OPEN' ORDER BY first_seen_at LIMIT 12"""
            ).fetchall()
            pulse = conn.execute(
                """SELECT checked_at FROM rival_runtime_health_checkpoints
                   WHERE component='host_watchdog'"""
            ).fetchone()
            boot = conn.execute(
                "SELECT boot_id,started_at FROM rival_runtime_health_boots ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
        return {
            "checked_at": pulse["checked_at"] if pulse else None,
            "boot_id": boot["boot_id"] if boot else None,
            "boot_started_at": boot["started_at"] if boot else None,
            "issues": [dict(r) for r in rows],
        }
