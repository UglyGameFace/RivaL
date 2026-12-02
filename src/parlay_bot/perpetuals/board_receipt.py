"""In-bot evidence-board receipt feed.

The signed base-layer receipt the Evidence Board renders was, until
2026-12-02, assembled by a GitHub Actions publisher that ran the host
readers inside the bot container through the Discloud console and
posted the result to the collector under a GitHub OIDC identity. The
death-correlation audit of 2026-12-02 convicted those injected console
sessions of repeatedly killing the bot, and the workflow is disabled
permanently. This module is the replacement the host-move plan (S7.1,
option a) designed: the SAME bounded receipt payload, computed inside
the bot by the bot's own readers and published over the bot's existing
HMAC stream channel (the collector's /stream/receipt extension accepts
that channel for receipts; no GitHub identity is involved and no
credential moves anywhere).

Faithfulness rules:

- The payload summarizers below (``summarize_host``,
  ``build_source_details``, ``read_drive`` and their helpers) are
  transcribed verbatim from the Actions publisher
  (``tools/evidence_board_receipt.py``); the equivalence test pins the
  two implementations together on fixture inputs, so the in-bot
  receipt cannot silently drift from the one the board has always
  rendered.
- The live-grading section is the LEAN streaming computation
  (``board_feed.read_live_grading_lean``) injected into
  ``learning_health_receipt.read_receipt`` -- the fat materializing
  reader never runs in this process.
- A failed read is published as unavailable with its real reason,
  never as a zero and never silently dropped (the training section is
  the one exception, mirroring the publisher: on a failed read it is
  omitted and the collector keeps the last good training snapshot).
- The github and training sections are read by ``board_github`` from
  the repository's public API. The bot holds no GitHub token and
  needs none: the repo is public, the endpoints are public metadata,
  and the closed pinned PRs are cached per process to stay inside
  the unauthenticated rate budget. A ``GITHUB_TOKEN`` is honored if
  one is ever provisioned, but it is not required.
- The job is env-gated and lands dark: without
  ``RIVAL_BOARD_RECEIPT_ENABLED`` the loop never starts; without
  ``RIVAL_BOARD_RECEIPT_PUSH`` every cycle is shadow -- the payload is
  computed, measured and sent to the collector in validate-only mode,
  and nothing is published.
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime
from urllib import error, parse, request

from parlay_bot.perpetuals import board_feed, board_github, live_stream

_LOG = logging.getLogger(__name__)

ENABLED_ENV = "RIVAL_BOARD_RECEIPT_ENABLED"
PUSH_ENV = "RIVAL_BOARD_RECEIPT_PUSH"
SECONDS_ENV = "RIVAL_BOARD_RECEIPT_SECONDS"
URL_ENV = "RIVAL_BOARD_RECEIPT_URL"
DEFAULT_CYCLE_SECONDS = 600.0
DISPATCH_TYPE = "in-bot-board-feed"

# --- Constants transcribed from tools/evidence_board_receipt.py -------------
ASSETS = {"BTC", "ETH", "SOL", "XRP"}
HORIZONS = {5, 15, 60}
REPORT_NAME = re.compile(r"xmarket-v1-(BTC|ETH|SOL|XRP)-(5|15|60)m-report\.json")
XMARKET_REASONS = {
    "no_prospective_export", "no_eligible_live_feature_bars", "no_independent_history",
    "no_eligible_historical_feature_bars", "no_exact_feature_bar_overlap",
    "insufficient_exact_pairs", "price_mismatch", "insufficient_overlap_coverage",
    "insufficient_overlap", "missing_history", "mismatch", "http_429", "unverified",
    "insufficient_training_split", "insufficient_labelled_rows", "offline_gates_failed",
    "offline_gates_passed",
}
INGEST_URL = "https://rival-evidence-collector.staytrippynlw.workers.dev/ingest"
RECEIPT_MAX_BYTES = 128_000
SOURCE_NAMES = (
    "discloud_forecast", "discloud_learning", "postgres", "drive",
    "github", "performance",
)
SOURCE_FRESHNESS_SECONDS = {
    "discloud_forecast": 900, "discloud_learning": 900, "postgres": 3600,
    "drive": 86400, "github": 3600, "performance": 3600,
}
SOURCE_STATUSES = {
    "ok", "unreachable", "auth_failed", "failed_read", "no_records",
    "measured_zero", "not_configured", "stale",
}
ATTEMPT_REASON = re.compile(r"[a-z0-9_]{1,80}")
READ_ERROR_LABELS = {
    "drive_credentials_not_configured": ("not_configured", "credentials_not_configured"),
    "host_credentials_not_configured": ("not_configured", "credentials_not_configured"),
    "drive_access_token_unavailable": ("auth_failed", "drive_access_token_unavailable"),
    "github_oidc_not_available": ("auth_failed", "github_oidc_not_available"),
    "github_oidc_token_missing": ("auth_failed", "github_oidc_token_missing"),
}


def env_flag(name: str) -> bool:
    """Opt-in env flag: only an explicit truthy value enables."""
    return os.environ.get(name, "").strip().lower() in (
        "1", "true", "yes", "on")


def cycle_seconds() -> float:
    """The receipt cadence: the board's target is 600 s (the value
    /api/status publishes as target_cadence_seconds); the env override
    exists so a shadow phase can cycle faster for measurement."""
    raw = os.environ.get(SECONDS_ENV, "").strip()
    try:
        value = float(raw) if raw else DEFAULT_CYCLE_SECONDS
    except ValueError:
        value = DEFAULT_CYCLE_SECONDS
    return min(max(value, 30.0), 3600.0)


# --- Payload summarizers, transcribed verbatim from
# --- tools/evidence_board_receipt.py (the GitHub Actions publisher).
# --- The equivalence test in tests/test_board_receipt.py pins them.
def _url_json(url: str, *, method: str = "GET", body: bytes | None = None,
              headers: dict[str, str] | None = None, timeout: int = 25,
              limit: int = 500_000) -> dict:
    req = request.Request(url, data=body, method=method, headers=headers or {})
    with request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("provider_response_too_large")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise TypeError("provider_response_not_object")
        return result


def _sha_prefix(value: object) -> str | None:
    """A 12-hex-char artifact identifier; never a full digest or weights."""
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{12}", value):
        return value
    return None


def _artifact_prefix(document: dict) -> str | None:
    """Canonical-JSON SHA prefix, the same identity the host import stores.

    The host keys an imported artifact by sha256 of the canonical document
    (sorted keys, compact separators). Recomputing it here from the same
    parsed Drive document lets the board match a report to its host import
    without ever publishing a full digest, weights or Drive file ID.
    """
    import hashlib

    try:
        digest = hashlib.sha256(
            json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    except (TypeError, ValueError):
        return None
    return digest[:12]


def _iso_timestamp(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        clock = datetime.fromisoformat(value)
        return clock.astimezone(UTC).isoformat() if clock.utcoffset() is not None else None
    except ValueError:
        return None


def _nonnegative(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 10_000_000 else None


def _recent_forecast_summary(source: object) -> dict:
    """Second allowlist before the signed Cloudflare receiver checks fields.

    Up to one research forecast per supported asset/horizon, no raw contracts,
    weights, lineages, account IDs, passwords or broker order identifiers.
    """
    unavailable = {"status": "read_unavailable", "captured_at": None,
                   "window_hours": 6, "rows": [], "rows_per_scope": 3,
                   "not_trading_calls": True}
    if not isinstance(source, dict) or source.get("status") not in (
        "observed", "no_recent_forecasts",
    ):
        return unavailable
    at = _iso_timestamp(source.get("captured_at"))
    if not at:
        return unavailable
    rows, counts = [], {}
    raw = source.get("rows")
    if not isinstance(raw, list):
        return unavailable
    from datetime import datetime as _dt

    capture = _dt.fromisoformat(at)
    for row in raw[:36]:
        if not isinstance(row, dict):
            continue
        asset, horizon = row.get("asset"), row.get("horizon")
        if asset not in ASSETS or horizon not in HORIZONS:
            continue
        if counts.get((asset, horizon), 0) >= 3:
            continue
        venue, quote = row.get("venue"), row.get("quote")
        if (not isinstance(venue, str)
                or re.fullmatch(r"[a-z0-9_-]{2,28}", venue) is None
                or not isinstance(quote, str)
                or re.fullmatch(r"[A-Z]{2,8}", quote) is None):
            continue
        issued, target = _iso_timestamp(row.get("issued_at")), _iso_timestamp(
            row.get("target_close_at")
        )
        opened = _iso_timestamp(row.get("target_opened_at"))
        settled_raw = row.get("settled_at")
        settled = (_iso_timestamp(settled_raw) if settled_raw is not None
                   else None)
        if issued is None or target is None or opened is None:
            continue
        # The audited outcome target is the close of a five-minute candle.
        if ((_dt.fromisoformat(target) - _dt.fromisoformat(opened))
                .total_seconds() != 300):
            continue
        if settled_raw is not None and settled is None:
            continue
        prob, baseline, lead = (row.get("probability_up"),
                                row.get("baseline_up"), row.get("lead_seconds"))
        if not (type(prob) in (int, float) and type(baseline) in (int, float)
                and 0 <= prob <= 1 and 0 <= baseline <= 1
                and type(lead) in (int, float) and 0 < lead <= 7200):
            continue
        direction, status, outcome = (
            row.get("direction"), row.get("status"), row.get("outcome_up")
        )
        if direction not in ("UP", "DOWN", "NEUTRAL") or status not in (
            "open", "awaiting_settlement", "settled", "ungraded",
        ):
            continue
        if (prob > 0.5 and direction != "UP" or
                prob < 0.5 and direction != "DOWN" or
                prob == 0.5 and direction != "NEUTRAL"):
            continue
        if status == "settled" and type(outcome) is not int or (
            status == "settled" and outcome not in (0, 1)
        ) or (status != "settled" and outcome is not None):
            continue
        # Preserve the original host event clock: an open target cannot
        # have closed yet, a settled/ungraded/awaiting target cannot claim
        # a future close, and a settlement cannot predate its target close.
        if ((status == "open" and _dt.fromisoformat(target) <= capture)
                or (status != "open"
                    and _dt.fromisoformat(target) > capture)):
            continue
        if status == "settled":
            if (settled is None
                    or _dt.fromisoformat(settled) < _dt.fromisoformat(target)
                    or (_dt.fromisoformat(settled) - capture).total_seconds() > 120):
                continue
        elif settled is not None:
            continue
        # The line and the settlement price are additive, optional fields:
        # a bot that predates them publishes rows without them and the
        # board renders "not recorded" rather than losing the row. A
        # present-but-invalid price is nulled, never passed through. A
        # settlement price is only meaningful once a row has settled
        # (graded or no-trade); it is forced to None before that.
        line_price = _finite_number(row.get("line_price"), limit=1e9)
        if line_price is not None and line_price <= 0:
            line_price = None
        settled_price = _finite_number(row.get("settled_price"), limit=1e9)
        if settled_price is not None and (
            settled_price <= 0 or status not in ("settled", "ungraded")
        ):
            settled_price = None
        counts[(asset, horizon)] = counts.get((asset, horizon), 0) + 1
        rows.append({
            "asset": asset, "horizon": horizon, "venue": venue,
            "quote": quote, "issued_at": issued,
            "target_opened_at": opened, "target_close_at": target,
            "settled_at": settled if status == "settled" else None,
            "line_price": line_price, "settled_price": settled_price,
            "probability_up": round(float(prob), 6),
            "baseline_up": round(float(baseline), 6),
            "direction": direction, "status": status,
            "lead_seconds": round(float(lead), 2),
            "outcome_up": outcome if status == "settled" else None,
            # The model version is a receipt-wide constant; the signed
            # receiver re-attaches it so rows do not repeat it 36 times.
        })
    status = "observed" if rows else (
        "no_recent_forecasts" if source["status"] == "no_recent_forecasts"
        else "read_unavailable"
    )
    return {"status": status, "captured_at": at, "window_hours": 6,
            "rows_per_scope": 3, "rows": rows, "not_trading_calls": True}


def _finite_number(value: object, *, limit: float) -> float | None:
    if type(value) in (int, float) and -limit <= float(value) <= limit:
        return round(float(value), 6)
    return None


def _paper_checks(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    keys = ("future_outcomes", "beats_baselines", "quote_coverage",
            "after_cost_paper", "valid_records")
    out = {}
    for key in keys:
        if type(value.get(key)) is not bool:
            return None
        out[key] = value[key]
    return out


def _paper_scope_row(value: object) -> dict | None:
    """One exact-source paper evaluation: counts, gates, cost, promotion."""
    if not isinstance(value, dict):
        return None
    asset, horizon = value.get("asset"), value.get("horizon_minutes")
    venue, quote = value.get("venue"), value.get("quote")
    if (asset not in ASSETS or type(horizon) is not int or horizon not in HORIZONS
            or not isinstance(venue, str)
            or re.fullmatch(r"[a-z0-9_-]{2,28}", venue) is None
            or not isinstance(quote, str)
            or re.fullmatch(r"[A-Z]{2,8}", quote) is None
            or type(value.get("fresh")) is not bool
            or type(value.get("qualified_paper")) is not bool):
        return None
    checks = _paper_checks(value.get("checks"))
    coverage = value.get("quote_coverage")
    if (checks is None or type(coverage) not in (int, float)
            or not 0 <= float(coverage) <= 1):
        return None
    row = {
        "asset": asset, "venue": venue, "quote": quote,
        "horizon_minutes": horizon, "fresh": value["fresh"],
        "targets": _nonnegative(value.get("targets")),
        "days": _nonnegative(value.get("days")),
        "eligible_quotes": _nonnegative(value.get("eligible_quotes")),
        "closed_quotes": _nonnegative(value.get("closed_quotes")),
        "quote_coverage": round(float(coverage), 4),
        "missing_quote_windows": _nonnegative(value.get("missing_quote_windows")),
        "qualified_paper": value["qualified_paper"],
        "checks": checks,
        "does_not_prove_real_fills": True,
    }
    if (row["targets"] is None or row["days"] is None
            or row["eligible_quotes"] is None or row["closed_quotes"] is None):
        return None
    # A trade count is a count like every other one: _nonnegative caps
    # it at 10,000,000 (Delivery 4 -- an unbounded int here passed
    # straight into the signed receipt and the collector stored it).
    trades = _nonnegative(value.get("trades"))
    if trades is not None:
        row["trades"] = trades
    gain = _finite_number(value.get("gain"), limit=10)
    if gain is not None:
        row["gain"] = gain
    severe = _finite_number(value.get("severe_lower_bps"), limit=100_000)
    if severe is not None:
        row["severe_lower_bps"] = severe
    if value.get("promotion_status") in ("promoted_paper", "demoted", "held"):
        row["promotion_status"] = value["promotion_status"]
    return row


def _paper_proof(value: object) -> dict:
    """Authoritative paper-evaluation gates; zero qualified is a real result.

    The xmarket_v1 sub-block is no longer published (operator decision
    2026-12-01: retired sections are removed from the board entirely).
    The host still computes it; it simply never leaves the host.
    """
    out = {
        "status": "unavailable", "evaluated_scopes": None,
        "fresh_scopes": None, "qualified_paper_scopes": None,
        "best_exact_source": None,
        "does_not_prove_real_fills": True,
    }
    if not isinstance(value, dict):
        return out
    if value.get("status") in ("recorded", "no_evaluations", "unavailable"):
        out["status"] = value["status"]
    out["evaluated_scopes"] = _nonnegative(value.get("evaluated_scopes"))
    out["fresh_scopes"] = _nonnegative(value.get("fresh_scopes"))
    out["qualified_paper_scopes"] = _nonnegative(
        value.get("qualified_paper_scopes"))
    best = _paper_scope_row(value.get("best_exact_source"))
    if best is not None:
        out["best_exact_source"] = best
    return out


def _model_artifacts(report: object, forecast_status: object,
                     scope_rows: object) -> dict:
    """Exact serving-artifact identities: version plus truncated digests.

    Three-layer baseline architecture (2026-12-01): the v3 artifact is
    the frozen historical comparator, published under
    ``baseline_comparator``. The old ``incumbent`` key stays as a
    deprecated alias (the same object) for one release so a deployed
    worker on the previous build never breaks. The xmarket artifact
    list is no longer published (retired sections removed entirely).
    """
    out = {"status": "unavailable", "baseline_comparator": None,
           "incumbent": None}
    if not isinstance(report, dict):
        return out
    lineage = report.get("actual_learning")
    if isinstance(lineage, dict) and lineage.get("status") not in (
            "read_unavailable", "unavailable", None):
        version = lineage.get("model_version")
        version = (version if isinstance(version, str)
                   and re.fullmatch(r"[a-z][a-z0-9-]{1,79}", version) else None)
        status = lineage.get("status")
        status = (status if isinstance(status, str) and status in (
            "weight_updates_observed", "no_recent_weight_change_proven",
            "insufficient_comparable_snapshots", "no_lineage") else "unknown")
        lab = lineage.get("lab") if isinstance(lineage.get("lab"), dict) else {}
        lab_status = lab.get("status")
        out["status"] = "recorded"
        artifact = {
            "family": "prospective-logistic-persistent-v3 — baseline "
                      "(unqualified)",
            "model_version": version,
            "serving_status": ("serving" if forecast_status == "fresh"
                               else "unverified"),
            "lineage_status": status,
            "weights_sha256_prefix": _sha_prefix(
                lineage.get("latest_weights_sha256_prefix")),
            "seed_sha256_prefix": _sha_prefix(
                lineage.get("latest_seed_sha256_prefix")),
            "online_training_updates": _nonnegative(
                lineage.get("latest_online_training_updates")),
            "sampled_forecasts": _nonnegative(lineage.get("sampled_forecasts")),
            "sampled_streams": _nonnegative(
                lineage.get("sampled_model_streams")),
            "verified_weight_updates": _nonnegative(
                lineage.get("streams_with_verified_weight_updates")),
            "lab": {
                "status": (lab_status if lab_status in (
                    "not_initialized", "recorded", "no_saved_learners")
                    else "unknown"),
                "sampled_streams": _nonnegative(lab.get("sampled_streams")),
                "streams_with_training_updates": _nonnegative(
                    lab.get("streams_with_training_updates")),
                "latest_checkpoint_at": _iso_timestamp(
                    lab.get("latest_checkpoint_at")),
            },
            "proves_improvement": False,
        }
        out["baseline_comparator"] = artifact
        # Deprecated alias for one release (worker version skew): the
        # same object under the old key, removed in the next release.
        out["incumbent"] = artifact
    return out


def _research_loop(value: object) -> dict:
    """Model Lab queue: real experiment statuses, never a leaderboard."""
    out = {"status": "unavailable", "enabled": None,
           "drive_folder_ids_present": None, "recent_by_status": {},
           "recent_submitted_to_drive": None}
    if not isinstance(value, dict):
        return out
    if value.get("status") in ("recorded", "unavailable"):
        out["status"] = value["status"]
    if type(value.get("enabled")) is bool:
        out["enabled"] = value["enabled"]
    if type(value.get("drive_folder_ids_present")) is bool:
        out["drive_folder_ids_present"] = value["drive_folder_ids_present"]
    by_status = value.get("recent_by_status")
    if isinstance(by_status, dict):
        for key, count in list(by_status.items())[:16]:
            if (isinstance(key, str)
                    and re.fullmatch(r"[a-z][a-z0-9_-]{2,40}", key)
                    and type(count) is int and 0 <= count <= 16):
                out["recent_by_status"][key] = count
    out["recent_submitted_to_drive"] = _nonnegative(
        value.get("recent_submitted_to_drive"))
    return out


def _perp_contexts_summary(value: object) -> dict:
    """Bounded per-venue perp-context census; counts and stamps only."""
    out = {"status": "unavailable", "venues": []}
    if not isinstance(value, dict):
        return out
    if value.get("status") in ("recorded", "no_records",
                               "not_initialized", "read_unavailable"):
        out["status"] = value["status"]
    rows = value.get("venues")
    if isinstance(rows, list):
        for row in rows[:12]:
            if not isinstance(row, dict):
                continue
            venue = row.get("venue")
            if (not isinstance(venue, str)
                    or re.fullmatch(r"[a-z0-9_-]{2,28}", venue) is None):
                continue
            out["venues"].append({
                "venue": venue,
                "rows_24h": _nonnegative(row.get("rows_24h")),
                "contracts": _nonnegative(row.get("contracts")),
                "latest_observed_at": _iso_timestamp(
                    row.get("latest_observed_at")),
            })
    return out


def _venue_streams_summary(value: object) -> dict:
    """Bounded per-venue candle-stream census.

    Deliberately NO venue allowlist (board spec B4b): any venue the
    host reports is published, so a venue added bot-side — binance and
    bybit arrived via the geo relays — can never be silently dropped
    publisher-side again.
    """
    out = {"status": "unavailable", "venues": []}
    if not isinstance(value, dict):
        return out
    if value.get("status") in ("recorded", "no_records",
                               "not_initialized", "read_unavailable"):
        out["status"] = value["status"]
    rows = value.get("venues")
    if isinstance(rows, list):
        for row in rows[:24]:
            if not isinstance(row, dict):
                continue
            venue = row.get("venue")
            if (not isinstance(venue, str)
                    or re.fullmatch(r"[a-z0-9_-]{2,28}", venue) is None):
                continue
            out["venues"].append({
                "venue": venue,
                "streams": _nonnegative(row.get("streams")),
                "candles_24h": _nonnegative(row.get("candles_24h")),
                "latest_observed_at": _iso_timestamp(
                    row.get("latest_observed_at")),
            })
    return out


def summarize_host(report: dict | None) -> tuple[dict, dict]:
    """Only persisted, bounded host aggregates, with unknown distinct from 0."""
    host = {
        "status": "unavailable", "forecast_status": "read_unavailable",
        "learning_status": "read_unavailable", "forecast_issued": None,
        "forecast_settled": None, "learning_settled": None,
        "model_artifacts": _model_artifacts(None, None, None),
        "research_loop": _research_loop(None),
        "paper_proof": _paper_proof(None),
        "perp_contexts": _perp_contexts_summary(None),
        "venue_streams": _venue_streams_summary(None),
        "kucoin_gap_recovery": {
            "status": "unavailable", "assets_observed": None,
            "queued_exact_gaps_14d": None, "due_exact_gaps_14d": None,
            "attempted_exact_gaps_14d": None,
            "bulk_upstream_empty_assets": None,
        },
        "pending_backlog": {
            "status": "unavailable", "pending_paths_14d": None,
            "due_pending_paths_14d": None, "unique_due_targets_14d": None,
        },
        "cycle_diagnostics": {
            "status": "unavailable", "cycles_24h": None,
            "mean_selected_streams_24h": None,
            "latest_selected_streams": None,
            "mean_target_expired_24h": None,
            "latest_target_expired": None,
            "mean_duplicate_forecasts_24h": None,
            "latest_duplicate_forecasts": None,
            "mean_insufficient_training_24h": None,
            "latest_insufficient_training": None,
            "mean_stale_last_candle_24h": None,
            "latest_stale_last_candle": None,
            "mean_short_history_24h": None,
            "latest_short_history": None,
            "latest_issued_forecasts": None,
            "latest_settled_forecasts": None,
            "latest_settled_graded": None,
            "latest_settled_no_trade": None,
        },
        "live_call_delivery": {
            "status": "unavailable", "active_channels": None,
            "recent_accepted_delivery_rows": None,
            "advance_model": None,
        },
        "recent_forward_calls": _recent_forecast_summary(None),
    }
    db = {
        "status": "unavailable", "weight_updates_observed": None,
        "compared_streams": None, "qualified_paper_scopes": None,
        "evaluated_paper_scopes": None,
    }
    if not isinstance(report, dict):
        return host, db
    forecast, learning = report.get("forecast"), report.get("learning")
    forecast = forecast if isinstance(forecast, dict) else {}
    learning = learning if isinstance(learning, dict) else {}
    host["status"] = (
        "verified" if report.get("outcome") == "verified"
        and forecast.get("status") == "fresh"
        and learning.get("status") == "fresh"
        and learning.get("math_ok") is True
        and learning.get("model_review_ok") is True else "unverified"
    )
    host["forecast_status"] = str(forecast.get("status", "read_unavailable"))
    host["learning_status"] = str(learning.get("status", "read_unavailable"))
    host["forecast_issued"] = _nonnegative(forecast.get("issued"))
    host["learning_settled"] = _nonnegative(learning.get("settled"))

    # The host report still carries its xmarket section; it is no
    # longer published (operator decision 2026-12-01: retired sections
    # are removed from the board entirely, display-only).

    # Only safe, bounded aggregate recovery counts leave the private host.
    # A gap queued or attempted is not proof that KuCoin returned the candle.
    paths = report.get("path_targets")
    recovery = paths.get("kucoin_gap_recovery") if isinstance(paths, dict) else None
    if isinstance(recovery, dict) and recovery.get("status") == "recorded":
        assets = recovery.get("assets")
        if isinstance(assets, list) and len(assets) <= 4:
            seen = set()
            valid = True
            for row in assets:
                if (not isinstance(row, dict)
                        or row.get("asset") not in ASSETS
                        or row["asset"] in seen
                        or not all(_nonnegative(row.get(key)) is not None
                                   for key in ("queued_exact_gaps_14d",
                                               "due_exact_gaps_14d",
                                               "attempted_exact_gaps_14d"))):
                    valid = False
                    break
                seen.add(row["asset"])
            if valid:
                host["kucoin_gap_recovery"] = {
                    "status": "recorded",
                    "assets_observed": len(assets),
                    "queued_exact_gaps_14d": sum(
                        row["queued_exact_gaps_14d"] for row in assets),
                    "due_exact_gaps_14d": sum(
                        row["due_exact_gaps_14d"] for row in assets),
                    "attempted_exact_gaps_14d": sum(
                        row["attempted_exact_gaps_14d"] for row in assets),
                    "bulk_upstream_empty_assets": sum(
                        row.get("bulk_status") == "upstream_empty"
                        for row in assets),
                }

    # The pending-paths backlog is a capacity watch, not a performance
    # claim: counts only, never raw rows or identities. A due path is one
    # whose target window has opened; unique targets collapse the two
    # correlated long/short sides of one target into one count. Unknown
    # stays unknown: a missing or negative count leaves the block
    # unavailable instead of publishing a zero.
    if isinstance(paths, dict):
        pending = _nonnegative(paths.get("pending_paths_14d"))
        due = _nonnegative(paths.get("due_pending_paths_14d"))
        unique = _nonnegative(paths.get("unique_due_targets_14d"))
        if pending is not None and due is not None and unique is not None:
            host["pending_backlog"] = {
                "status": "recorded",
                "pending_paths_14d": pending,
                "due_pending_paths_14d": due,
                "unique_due_targets_14d": unique,
            }

    # Forward-cycle stream diagnostics answer whether issuance is
    # stream-limited: 24h means plus the latest cycle row. Counts only,
    # never raw rows. Unknown stays unknown: any missing, negative, or
    # non-finite value leaves the block unavailable instead of publishing
    # a zero or a guess.
    if isinstance(paths, dict):
        diag = paths.get("cycle_diagnostics")
        if isinstance(diag, dict) and diag.get("status") == "recorded":
            mean_keys = ("mean_selected_streams_24h",
                         "mean_target_expired_24h",
                         "mean_duplicate_forecasts_24h",
                         "mean_insufficient_training_24h",
                         "mean_stale_last_candle_24h",
                         "mean_short_history_24h")
            int_keys = ("latest_selected_streams", "latest_target_expired",
                        "latest_duplicate_forecasts",
                        "latest_insufficient_training",
                        "latest_stale_last_candle", "latest_short_history",
                        "latest_issued_forecasts")
            cycles = _nonnegative(diag.get("cycles_24h"))
            means = {}
            for key in mean_keys:
                value = _finite_number(diag.get(key), limit=10_000_000)
                means[key] = value if value is not None and value >= 0 else None
            latest = {key: _nonnegative(diag.get(key)) for key in int_keys}
            if (cycles is not None
                    and all(value is not None for value in means.values())
                    and all(value is not None for value in latest.values())):
                host["cycle_diagnostics"] = {
                    "status": "recorded", "cycles_24h": cycles,
                    **means, **latest,
                }
                # A1: the headline issued/settled pair is taken from
                # THIS diagnostics row — one row of one table — so the
                # two numbers always describe the same forward cycle.
                # (Settled in a cycle can legitimately exceed issued in
                # it: settlements close forecasts from earlier cycles.
                # What must never happen is the old mix, where issued
                # came from the forward cycle and the headline settled
                # from the learning worker's separate, later cycle
                # record.) learning_settled keeps its own
                # learning-health meaning and is never paired with
                # forecast_issued.
                host["forecast_issued"] = latest["latest_issued_forecasts"]
                settled_total = _nonnegative(
                    diag.get("latest_settled_forecasts"))
                if settled_total is not None:
                    host["cycle_diagnostics"][
                        "latest_settled_forecasts"] = settled_total
                    host["forecast_settled"] = settled_total
                # The settled split rides along only when the host
                # report carries all three counts and they reconcile
                # (graded + no-trade == settled); anything else stays
                # unknown instead of publishing an unproven split. The
                # settled total above is NOT gated on the split: a
                # split that fails to reconcile must not silently drop
                # the cycle's settled count with it.
                settled_keys = ("latest_settled_forecasts",
                                "latest_settled_graded",
                                "latest_settled_no_trade")
                settled_split = {
                    key: _nonnegative(diag.get(key)) for key in settled_keys}
                if (all(value is not None
                        for value in settled_split.values())
                        and settled_split["latest_settled_graded"]
                        + settled_split["latest_settled_no_trade"]
                        == settled_split["latest_settled_forecasts"]):
                    host["cycle_diagnostics"].update(settled_split)

    # The channel opt-in and API-accepted message receipts are observable,
    # unlike whether a Discord user actually saw the call. Never publish IDs.
    advance = report.get("advance_forecasts")
    if isinstance(advance, dict):
        cards = advance.get("channel_cards")
        delivered = advance.get("recent_deliveries")
        if (isinstance(cards, dict) and cards.get("status") == "recorded"
                and _nonnegative(cards.get("active")) is not None
                and isinstance(delivered, list) and len(delivered) <= 100):
            model = advance.get("model")
            host["live_call_delivery"] = {
                "status": "recorded",
                "active_channels": cards["active"],
                "recent_accepted_delivery_rows": len(delivered),
                "advance_model": (model if isinstance(model, str)
                                  and re.fullmatch(r"[a-z][a-z0-9-]{1,79}", model)
                                  else None),
            }

    host["recent_forward_calls"] = _recent_forecast_summary(
        report.get("recent_forward_calls")
    )
    host["model_artifacts"] = _model_artifacts(
        report, host["forecast_status"], None)
    host["research_loop"] = _research_loop(report.get("research_loop"))
    host["paper_proof"] = _paper_proof(report.get("forward_proof"))
    host["perp_contexts"] = _perp_contexts_summary(
        report.get("perp_contexts"))
    host["venue_streams"] = _venue_streams_summary(
        report.get("venue_streams"))
    lineage = report.get("actual_learning")
    if isinstance(lineage, dict) and lineage.get("status") not in (
        "read_unavailable", "unavailable", None
    ):
        db["status"] = "verified_read"
        db["weight_updates_observed"] = _nonnegative(
            lineage.get("streams_with_verified_weight_updates")
        )
        db["compared_streams"] = _nonnegative(lineage.get("streams_with_before_after"))
    elif isinstance(lineage, dict) and lineage.get("status") in (
        "read_unavailable", "unavailable"
    ):
        # The in-host lineage read itself failed: keep that distinct from
        # "no lineage recorded" so the per-source detail can say failed
        # read instead of no_records_found (defect sweep D-4).
        db["status"] = "read_unavailable"
    paper = report.get("forward_proof")
    if isinstance(paper, dict) and paper.get("status") == "recorded":
        db["qualified_paper_scopes"] = _nonnegative(paper.get("qualified_paper_scopes"))
        db["evaluated_paper_scopes"] = _nonnegative(paper.get("evaluated_scopes"))
    return host, db


def classify_read_error(exc: BaseException) -> tuple[str, str | None]:
    """Map one upstream read failure to a publishable (status, reason).

    Only fixed labels leave the runner. Service unreachable, auth failure,
    stale data, no records, failed read and genuinely measured zero stay
    distinct: an auth failure must never be reported as "unavailable" with
    no further detail, and a failed read must never become a zero.
    """
    if isinstance(exc, ValueError) and str(exc) in READ_ERROR_LABELS:
        return READ_ERROR_LABELS[str(exc)]
    if isinstance(exc, error.HTTPError):
        if exc.code in (401, 403):
            return "auth_failed", f"auth_http_{exc.code}"
        if exc.code == 429:
            return "failed_read", "rate_limited_http_429"
        if exc.code >= 500:
            return "unreachable", "upstream_http_5xx"
        return "failed_read", "upstream_http_error"
    if isinstance(exc, TimeoutError):
        return "unreachable", "timeout"
    if isinstance(exc, (error.URLError, OSError)):
        return "unreachable", "network_error"
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return "failed_read", "invalid_response"
    return "failed_read", "read_failed"


def _source_detail(status: str, reason: str | None = None,
                   checked_at: str | None = None) -> dict:
    return {
        "status": status if status in SOURCE_STATUSES else "failed_read",
        "reason": reason if reason is None or ATTEMPT_REASON.fullmatch(reason) else "read_failed",
        "checked_at": _iso_timestamp(checked_at) or datetime.now(UTC).isoformat(),
    }


def _error_detail(exc: BaseException | None, checked_at: str) -> dict:
    if exc is None:
        return _source_detail("failed_read", "read_failed", checked_at)
    status, reason = classify_read_error(exc)
    return _source_detail(status, reason, checked_at)


def _host_source_details(host: dict, db: dict, errors: dict,
                         checked_at: str) -> dict:
    """Per-source status for the Discloud host and PostgreSQL reads.

    Forecast/learning freshness comes from the host receipt itself, so a
    stale forecast is reported stale (not failed), and a host read with no
    recorded forecast is no_records (not zero, not failed).
    """
    forecast_status = host.get("forecast_status")
    learning_status = host.get("learning_status")
    forecast = {
        "fresh": ("ok", None),
        "stale_or_clock_invalid": ("stale", "stale_or_clock_invalid"),
        "not_recorded": ("no_records", "no_records_found"),
    }.get(forecast_status, ("failed_read", "host_field_unavailable"))
    learning = {
        "fresh": ("ok", None),
        "stale_or_clock_invalid": ("stale", "stale_or_clock_invalid"),
        "not_recorded": ("no_records", "no_records_found"),
    }.get(learning_status, ("failed_read", "host_field_unavailable"))
    details = {
        "discloud_forecast": _source_detail(*forecast, checked_at),
        "discloud_learning": _source_detail(*learning, checked_at),
    }
    if "host" in errors:
        host_error = _error_detail(errors["host"], checked_at)
        details["discloud_forecast"] = host_error
        details["discloud_learning"] = host_error
    if db.get("status") == "verified_read":
        details["postgres"] = _source_detail("ok", None, checked_at)
    elif "database" in errors:
        details["postgres"] = _error_detail(errors["database"], checked_at)
    elif db.get("status") == "read_unavailable":
        # The in-host lineage read failed: a failed read, not an empty
        # database. Calling it no_records_found hid exactly the
        # Postgres-distress episodes this receipt exists to surface
        # (defect sweep D-4). Every other state (no_lineage, or the host
        # read itself unavailable) keeps the no_records label.
        details["postgres"] = _source_detail(
            "failed_read", "read_unavailable", checked_at)
    else:
        details["postgres"] = _source_detail(
            "no_records", "no_records_found", checked_at)
    return details


def _drive_source_detail(drive: dict, errors: dict, checked_at: str) -> dict:
    if drive.get("status") in ("verified_reports", "verified_metadata"):
        if drive.get("reports_considered") == 0:
            return _source_detail("no_records", "no_records_found", checked_at)
        return _source_detail("ok", None, checked_at)
    if "drive" in errors:
        return _error_detail(errors["drive"], checked_at)
    folder = os.getenv("RIVAL_DRIVE_REPORTS_FOLDER_ID", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", folder):
        return _source_detail("not_configured", "credentials_not_configured", checked_at)
    return _source_detail("failed_read", "incomplete_listing", checked_at)


def _snapshot_source_detail(value: dict, errors: dict, key: str,
                            checked_at: str, *, ok_status: str) -> dict:
    """GitHub detail from a snapshot dict."""
    if value.get("status") == ok_status:
        return _source_detail("ok", None, checked_at)
    if key in errors:
        return _error_detail(errors[key], checked_at)
    if key == "github" and not os.getenv("GITHUB_TOKEN", ""):
        return _source_detail("not_configured", "credentials_not_configured", checked_at)
    return _source_detail("failed_read", "read_failed", checked_at)


def build_source_details(host: dict, db: dict, drive: dict, github: dict,
                         performance: dict, errors: dict,
                         checked_at: str | None = None) -> dict:
    """One reliability entry per upstream, each with its freshness bar."""
    at = checked_at or datetime.now(UTC).isoformat()
    details = _host_source_details(host, db, errors, at)
    details["drive"] = _drive_source_detail(drive, errors, at)
    details["github"] = _snapshot_source_detail(
        github, errors, "github", at, ok_status="verified")
    if performance.get("status") == "observed":
        details["performance"] = _source_detail("ok", None, at)
    elif performance.get("status") == "partial":
        # Some scopes measured, some scope reads failed: the read did not
        # complete, so it is not "ok". The measured scopes stay visible in
        # the performance section itself; only the health claim is
        # corrected. No "partial" exists in the shared status vocabulary,
        # so this is failed_read with a precise reason rather than a new
        # status (which would need a collector + worker change).
        details["performance"] = _source_detail(
            "failed_read", "partial_performance", at)
    elif performance.get("status") == "no_pairs":
        details["performance"] = _source_detail(
            "measured_zero", "no_pairs_measured", at)
    elif "performance" in errors:
        details["performance"] = _error_detail(errors["performance"], at)
    else:
        details["performance"] = _source_detail("failed_read", "read_failed", at)
    for name in SOURCE_NAMES:
        details[name]["freshness_seconds"] = SOURCE_FRESHNESS_SECONDS[name]
    return details


def _oauth_access_token() -> str:
    parts = {
        "client_id": os.getenv("RIVAL_DRIVE_OAUTH_CLIENT_ID", ""),
        "client_secret": os.getenv("RIVAL_DRIVE_OAUTH_CLIENT_SECRET", ""),
        "refresh_token": os.getenv("RIVAL_DRIVE_OAUTH_REFRESH_TOKEN", ""),
        "grant_type": "refresh_token",
    }
    if not all(parts.values()):
        raise ValueError("drive_credentials_not_configured")
    result = _url_json(
        "https://oauth2.googleapis.com/token", method="POST",
        body=parse.urlencode(parts).encode("ascii"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=20, limit=50_000,
    )
    token = result.get("access_token")
    if not isinstance(token, str) or not token:
        raise ValueError("drive_access_token_unavailable")
    return token


def _drive_json(path: str, token: str, *, limit: int = 400_000) -> dict:
    return _url_json(
        "https://www.googleapis.com/drive/v3/" + path,
        headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
        timeout=30, limit=limit,
    )


def summarize_xmarket_report(doc: dict, modified_at: str | None,
                             artifact_prefix: str | None = None) -> dict | None:
    """Validate the model contract before making per-scope claims."""
    if not isinstance(doc, dict) or doc.get("schema") != "rival-xmarket-model-v1":
        return None
    asset, horizon = doc.get("asset"), doc.get("horizon_minutes")
    if asset not in ASSETS or horizon not in HORIZONS:
        return None
    checks = doc.get("data_checks")
    checks = checks if isinstance(checks, dict) else {}
    pm = checks.get("polymarket")
    kalshi = checks.get("kalshi")
    pm = pm if isinstance(pm, dict) else {}
    kalshi = kalshi if isinstance(kalshi, dict) else {}
    reason = pm.get("blocked_reason") or kalshi.get("blocked_reason")
    if reason not in XMARKET_REASONS:
        failures = doc.get("data_errors") or []
        reason = (
            "http_429" if isinstance(failures, list) and any(
                isinstance(e, dict) and e.get("failure_code") == "http_429"
                for e in failures
            ) else "unverified"
        )
    status = doc.get("training_status")
    if doc.get("evaluation_status") == "held-out evaluated":
        status = "accepted" if doc.get("gates_passed") is True else "rejected"
        reason = "offline_gates_passed" if status == "accepted" else "offline_gates_failed"
    elif reason == "unverified" and isinstance(doc.get("gate_failures"), list):
        failures = doc["gate_failures"]
        if any(isinstance(f, str) and f.startswith("split too small:") for f in failures):
            reason = "insufficient_training_split"
        elif any(isinstance(f, str) and f.startswith("not enough labelled overlap rows:")
                 for f in failures):
            reason = "insufficient_labelled_rows"
    if status not in ("blocked", "fitted", "accepted", "rejected"):
        status = "unverified"
    window = doc.get("effective_window")
    # A validated source report may identify an actual fitted artifact. A
    # blocked report has a model family but NO model version to claim as fit.
    family = "xmarket_v1" if doc.get("family") == "xmarket_v1" else None
    claimed_version = doc.get("model_version")
    version = (claimed_version if family and status in (
        "fitted", "accepted", "rejected"
    ) and isinstance(claimed_version, str)
        and re.fullmatch(r"xmarket-[a-z0-9-]{1,79}", claimed_version)
        else None)
    failures = doc.get("gate_failures")
    # Four short failures bound the signed receipt (80KB collector cap):
    # 80 chars keeps real failure messages whole ("split too small:
    # train=0 val=0 test=12" is 38 chars) while the 12-report Drive
    # section stays under ~8.5KB even at maximum length.
    gate_failures = ([
        failure[:80] for failure in failures[:4]
        if isinstance(failure, str) and failure
    ] if isinstance(failures, list) else [])
    return {
        "asset": asset, "horizon": horizon, "status": status,
        "family": family, "model_version": version,
        "artifact_sha256_prefix": _sha_prefix(artifact_prefix),
        "gate_failures": gate_failures,
        "pm_status": pm.get("status") if pm.get("status") in (
            "verified", "unverified", "blocked"
        ) else "unknown",
        "kalshi_status": kalshi.get("status") if kalshi.get("status") in (
            "verified", "unverified", "blocked"
        ) else "unknown",
        "pm_pairs": _nonnegative(pm.get("paired_points")),
        "kalshi_pairs": _nonnegative(kalshi.get("paired_points")),
        "eligible_rows": _nonnegative(window.get("rows")) if isinstance(window, dict) else None,
        "gate_passed": doc.get("gates_passed") is True,
        "report_modified_at": modified_at, "reason": reason,
    }


def read_drive() -> dict:
    """Read only the named reports folder, not the Drive root or arbitrary files."""
    out = {
        "status": "unavailable", "reports_considered": None,
        "latest_report_at": None, "reports": [],
    }
    folder = os.getenv("RIVAL_DRIVE_REPORTS_FOLDER_ID", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", folder):
        return out
    token = _oauth_access_token()
    query = f"'{folder}' in parents and trashed = false and name contains 'xmarket-v1-'"
    found: dict[tuple[str, int], dict] = {}
    page_token = ""
    fully_listed = False
    for _ in range(5):
        params = {
            "q": query, "fields": "nextPageToken,files(id,name,mimeType,modifiedTime)",
            "pageSize": "100", "orderBy": "modifiedTime desc",
        }
        if page_token:
            params["pageToken"] = page_token
        page = _drive_json("files?" + parse.urlencode(params), token)
        for f in page.get("files", []):
            if not isinstance(f, dict):
                continue
            name = f.get("name")
            match = REPORT_NAME.fullmatch(name) if isinstance(name, str) else None
            if not match or f.get("mimeType") not in ("application/json", "text/plain"):
                continue
            key = (match.group(1), int(match.group(2)))
            if key not in found:
                found[key] = f
        page_token = page.get("nextPageToken") or ""
        if not page_token:
            fully_listed = True
            break
    out["status"] = "verified_metadata" if fully_listed else "unavailable"
    if not fully_listed:
        return out
    out["reports_considered"] = len(found)
    if found:
        out["latest_report_at"] = max(
            (f.get("modifiedTime") or "" for f in found.values()), default=None
        ) or None
    all_parsed = True
    for (asset, horizon), info in sorted(found.items()):
        try:
            file_id = info["id"]
            if not isinstance(file_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", file_id):
                raise ValueError("invalid_drive_id")
            document = _drive_json(
                "files/" + parse.quote(file_id, safe="") + "?alt=media",
                token, limit=100_000,
            )
            item = summarize_xmarket_report(
                document, info.get("modifiedTime"),
                _artifact_prefix(document))
            if item is None or (item["asset"], item["horizon"]) != (asset, horizon):
                raise ValueError("mismatched_report_identity")
            out["reports"].append(item)
        except (error.URLError, OSError, TimeoutError, ValueError, KeyError, TypeError):
            all_parsed = False
    if all_parsed and len(out["reports"]) == len(found):
        out["status"] = "verified_reports"
    return out


def _bounded_copy(value, *, depth: int = 0):
    """Bounded JSON copy for a new payload section (the collector applies
    its own strict whitelist on top of this).

    Depth 6 is the live-grading section's schema depth: its leaves
    (a leg's CI bounds, a candidate's floor progress) sit at depth 6
    under the section root. A shallower cap silently nulls them --
    the section shipped with every fair-value floor and leg nulled
    at depth 5 until this was raised.
    """
    if depth > 6:
        return None
    if isinstance(value, dict):
        return {str(k)[:60]: _bounded_copy(v, depth=depth + 1)
                for k, v in list(value.items())[:48]}
    if isinstance(value, (list, tuple)):
        return [_bounded_copy(v, depth=depth + 1) for v in list(value)[:40]]
    if isinstance(value, str):
        return value[:400]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return None


def _live_grading_block(host_report: dict | None) -> dict:
    """The host report's live-grading section, bounded, or unavailable.

    The section is computed bot-side from recorded state (read-only);
    this collector only carries it into the receipt payload.
    """
    if not isinstance(host_report, dict):
        return {"status": "read_unavailable"}
    section = host_report.get("live_grading")
    if not isinstance(section, dict):
        return {"status": "read_unavailable"}
    return _bounded_copy(section)


# --- In-bot assembly ---------------------------------------------------------

def _lean_live_grading(store, now: datetime) -> dict:
    """The live-grading section from the lean streaming folds, with the
    same failure contract as learning_health_receipt._live_grading: a
    failure degrades the section, never the receipt."""
    try:
        return board_feed.read_live_grading_lean(store, now)
    except Exception:  # noqa: BLE001 - optional section by design
        _LOG.exception("board receipt: lean live grading unavailable")
        return {"schema": "rival-live-grading-v1",
                "status": "read_unavailable"}


def collection_block(now: datetime) -> dict:
    """Provenance for this collection attempt.

    The in-bot timer IS the scheduled collection mechanism now (the
    same honesty rule the collector applies to the keepalive dispatch:
    the entry keeps its real trigger). There is no GitHub run, so
    run_id / run_attempt stay null rather than borrowing an identity.
    """
    return {
        "event": "schedule",
        "dispatch_type": DISPATCH_TYPE,
        "run_id": None,
        "run_attempt": None,
        "attempted_at": now.astimezone(UTC).isoformat(),
        "coalesced": False,
    }


def build_receipt_payload(now: datetime | None = None) -> tuple[dict, dict]:
    """Assemble the bounded receipt payload from the bot's own readers.

    Returns (payload, parts): parts carries the un-bounded lean
    live-grading section and the paired-performance report for the
    live-stream echo emitted after an accepted publication.
    """
    from parlay_bot.perpetuals import (
        evidence_score_receipt,
        learning_health_receipt,
    )

    clock = (now or datetime.now(UTC)).astimezone(UTC)
    checked_at = clock.isoformat()
    errors: dict[str, BaseException] = {}
    report: dict | None = None
    try:
        report = learning_health_receipt.read_receipt(
            live_grading_fn=_lean_live_grading)
    except Exception as exc:  # noqa: BLE001 - reported, never hidden
        errors["host"] = exc
        _LOG.exception("board receipt: host report unavailable")
    try:
        host, db = summarize_host(report)
    except Exception as exc:  # noqa: BLE001 - the summary must not sink us
        errors["host"] = exc
        host, db = summarize_host(None)
    try:
        drive = read_drive()
    except Exception as exc:  # noqa: BLE001 - per-source honesty
        errors["drive"] = exc
        drive = {"status": "unavailable", "reports_considered": None,
                 "latest_report_at": None, "reports": []}
    # The github and training sections come from the repo's public
    # API (board_github): no token is provisioned in the bot's
    # environment and none is required, because the repository is
    # public. Failure semantics mirror the Actions publisher exactly:
    # a failed github read publishes unavailable with its error (the
    # collector keeps the last verified github snapshot) and a failed
    # training read omits the section (the collector keeps the last
    # good training snapshot). Because a failure always records its
    # error here, the source detail never needs the publisher's
    # no-token not_configured branch for these sections.
    github_token = os.getenv("GITHUB_TOKEN", "")
    try:
        github = board_github.read_github_snapshot(github_token)
    except Exception as exc:  # noqa: BLE001 - per-source honesty
        errors["github"] = exc
        github = {"status": "unavailable", "fetched_at": None,
                  "prs": [], "runs": []}
    try:
        performance = evidence_score_receipt.read_scores()
    except Exception as exc:  # noqa: BLE001 - per-source honesty
        errors["performance"] = exc
        performance = {"status": "unavailable", "scopes": []}
    try:
        training = board_github.read_training_snapshot(github_token)
    except Exception as exc:  # noqa: BLE001 - section omitted on failure
        errors["training"] = exc
        training = None
    sources = build_source_details(
        host, db, drive, github, performance, errors, checked_at)
    payload = {
        "schema_version": 1, "captured_at": checked_at,
        "collection": collection_block(clock),
        "sources": sources,
        "host": host, "database": db, "drive": drive,
        "github": github,
        "performance": performance,
        "live_grading": _live_grading_block(report),
        "training": training,
    }
    parts = {
        "live_grading": (report or {}).get("live_grading"),
        "performance": performance,
        "errors": sorted(errors),
    }
    return payload, parts


# --- Transport: the bot's existing HMAC stream channel -----------------------

def receipt_url() -> str:
    """The collector's receipt endpoint, beside the stream ingest URL."""
    explicit = os.environ.get(URL_ENV, "").strip()
    if explicit:
        return explicit
    ingest = (os.environ.get(live_stream.URL_ENV, "").strip()
              or live_stream.DEFAULT_INGEST_URL)
    if ingest.endswith("/stream/ingest"):
        return ingest[: -len("ingest")] + "receipt"
    return ""


def _post_transport(url: str, body: bytes, headers: dict) -> tuple[int, dict]:
    req = request.Request(url, data=body, method="POST", headers=headers)
    try:
        with request.urlopen(req, timeout=25) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as exc:
        raw = exc.read(1500)
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {}
        return exc.code, parsed if isinstance(parsed, dict) else {}


def post_receipt(payload: dict, *, mode: str = "publish",
                 transport=None) -> dict:
    """Sign the payload with the stream secret and POST it to the
    collector's receipt channel. ``mode='validate'`` asks the collector
    to clean the payload and report back WITHOUT storing anything (the
    shadow gate). Returns the collector's parsed reply with its HTTP
    status under ``_http_status``; raises only on transport-level
    failure or a missing secret/URL, so the caller records the real
    reason."""
    secret = os.environ.get(live_stream.SECRET_ENV, "")
    if len(secret) < 32:
        raise ValueError("stream_secret_not_configured")
    url = receipt_url()
    if not url:
        raise ValueError("receipt_url_not_configured")
    body = live_stream.canonical_body(payload)
    if len(body) > RECEIPT_MAX_BYTES:
        raise ValueError("receipt_too_large")
    headers = {
        "content-type": "application/json",
        "user-agent": live_stream.STREAM_USER_AGENT,
        "x-stream-signature": live_stream.sign_body(secret, body),
    }
    if mode == "validate":
        headers["x-receipt-mode"] = "validate"
    send = transport or _post_transport
    status, reply = send(url, body, headers)
    out = dict(reply) if isinstance(reply, dict) else {}
    out["_http_status"] = status
    return out


def emit_stream_blocks(parts: dict) -> None:
    """Echo the receipt's live-layer blocks through the bot's streamer
    after an accepted publication (the base layer stays the receipt of
    record; these are the same replace-semantics blocks the one-shot
    readers used to flush). Emitted via the facade only -- the bot's
    own flush loop owns delivery, and stream liveness remains the bot
    process's alone to claim."""
    section = parts.get("live_grading")
    if isinstance(section, dict):
        blocks = list(section.get("tests") or []) + list(
            section.get("completed_tests") or [])
        for block in blocks:
            if isinstance(block, dict) and block.get("id"):
                live_stream.emit("live_grading", block=block)
        for key in ("live_model", "candidates"):
            block = section.get(key)
            if isinstance(block, dict):
                live_stream.emit(
                    "live_grading", block={"id": key, **block})
    performance = parts.get("performance")
    if isinstance(performance, dict):
        for scope in performance.get("scopes") or []:
            if not isinstance(scope, dict):
                continue
            asset, horizon = scope.get("asset"), scope.get("horizon")
            if not asset or horizon is None:
                continue
            live_stream.emit(
                "scopes", scope={**scope, "id": f"{asset}|{horizon}"})


class BoardReceiptFeed:
    """One receipt cycle: compute, measure, validate or publish.

    Memory marks bracket the compute+post so every cycle reports the
    job's own in-process delta (VmRSS / VmHWM before and after) -- the
    measured distinction between in-bot arithmetic and the injected
    foreign process the audit convicted.
    """

    def __init__(self, *, push: bool = False) -> None:
        self._push = bool(push)
        self.cycles = 0

    def run_cycle(self, now: datetime | None = None) -> dict:
        clock = (now or datetime.now(UTC)).astimezone(UTC)
        rss_before, hwm_before = board_feed._rss_mb()
        payload, parts = build_receipt_payload(clock)
        body = live_stream.canonical_body(payload)
        result: dict | None = None
        failure: str | None = None
        try:
            result = post_receipt(
                payload, mode="publish" if self._push else "validate")
        except Exception as exc:  # noqa: BLE001 - recorded in the summary
            failure = type(exc).__name__
        published = bool(
            self._push and result is not None
            and result.get("_http_status") == 202
            and result.get("status") == "accepted")
        if published:
            try:
                emit_stream_blocks(parts)
            except Exception:  # noqa: BLE001 - the receipt already landed
                _LOG.exception("board receipt: stream echo failed")
        rss_after, hwm_after = board_feed._rss_mb()
        self.cycles += 1
        section = payload.get("live_grading") or {}
        summary = {
            "cycle": self.cycles,
            "mode": "publish" if self._push else "shadow",
            "captured_at": payload.get("captured_at"),
            "digest": board_feed.canonical_digest(payload),
            "bytes": len(body),
            "host": (payload.get("host") or {}).get("status"),
            "database": (payload.get("database") or {}).get("status"),
            "drive": (payload.get("drive") or {}).get("status"),
            "github": (payload.get("github") or {}).get("status"),
            "training": ("present" if payload.get("training")
                         else "omitted"),
            "performance": (payload.get("performance") or {}).get("status"),
            "grading_blocks": sorted(
                str(b.get("id")) for b in (
                    list(section.get("tests") or [])
                    + list(section.get("completed_tests") or []))
                if isinstance(b, dict) and b.get("id")),
            "collector_status": (
                result.get("status") if result else None),
            "collector_http": (
                result.get("_http_status") if result else None),
            "published": published,
            "failure": failure,
            "rss_before_mb": rss_before, "rss_after_mb": rss_after,
            "hwm_before_mb": hwm_before, "hwm_after_mb": hwm_after,
        }
        _LOG.info("board receipt cycle %s",
                  json.dumps(summary, sort_keys=True))
        return summary
