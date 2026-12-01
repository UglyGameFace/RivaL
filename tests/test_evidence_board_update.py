"""Proving tests for the Evidence Board Signals & Outcomes update.

Board spec: BOARD-UPDATE-SPEC.md items B1-B8 (2026-12-01). Each test
names the spec test it implements (B1-T1, B2-T1, ...). The worker-side
render halves of B2-T1 / B5-T1 / B7-T1 live in
tools/test_evidence_board_ui.js; these are the publisher/bot halves.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "src"))

from parlay_bot.perpetuals import evidence_score_receipt  # noqa: E402
from parlay_bot.perpetuals import late_window_evaluation  # noqa: E402
from parlay_bot.perpetuals import learning_health_receipt  # noqa: E402
from parlay_bot.perpetuals import live_grading  # noqa: E402
from parlay_bot.perpetuals.model_competition import (  # noqa: E402
    RETIRED_SHADOW_FAMILIES,
)

import evidence_board_receipt as receipt  # noqa: E402

NOW = datetime(2026, 12, 1, 5, 0, tzinfo=UTC)


def _row(*, opened: datetime, model: float, baseline: float,
         market: float | None = None, horizon: int = 15) -> dict:
    row = {
        "venue": "binance", "contract": "BTCUSDT", "quote": "USDT",
        "horizon_minutes": horizon,
        "issued_at": (opened - timedelta(minutes=4)).isoformat(),
        "target_opened_at": opened.isoformat(),
        "settled_at": (opened + timedelta(minutes=10)).isoformat(),
        "model_brier": model, "baseline_brier": baseline,
    }
    if market is not None:
        row["market_brier"] = market
    return row


# ---------------------------------------------------------------- B1-T1

def test_b1_market_gain_matches_independent_recomputation() -> None:
    opened = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    rows = [
        _row(opened=opened, model=0.20, baseline=0.25, market=0.30),
        _row(opened=opened + timedelta(minutes=15), model=0.10,
             baseline=0.25, market=0.22),
        _row(opened=opened + timedelta(minutes=30), model=0.40,
             baseline=0.25, market=0.44),
    ]
    (scope,) = evidence_score_receipt.summarize_rows("BTC", rows)
    expected = round((0.30 + 0.22 + 0.44) / 3 - (0.20 + 0.10 + 0.40) / 3, 6)
    assert scope["market_gain"] == expected
    # Legacy fields byte-identical to the same rows without a market
    # reference: the rework is addition only.
    plain = [_row(opened=r["target_opened_at"] and datetime.fromisoformat(
        r["target_opened_at"]), model=r["model_brier"],
        baseline=r["baseline_brier"]) for r in rows]
    (legacy,) = evidence_score_receipt.summarize_rows("BTC", plain)
    for key in ("asset", "horizon", "paired_outcomes", "model_brier",
                "baseline_brier", "unique_target_windows", "venue_count"):
        assert scope[key] == legacy[key], key
    # No market reference on any row -> null, never a substituted number.
    assert legacy["market_gain"] is None
    # Partial coverage is also null: a scope never mixes references.
    mixed = rows[:2] + [plain[2]]
    (partial,) = evidence_score_receipt.summarize_rows("BTC", mixed)
    assert partial["market_gain"] is None


# ---------------------------------------------------------------- B3-T1

def test_b3_champion_fields_publish_as_explicit_nulls() -> None:
    opened = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    (scope,) = evidence_score_receipt.summarize_rows(
        "BTC", [_row(opened=opened, model=0.2, baseline=0.25)])
    assert scope["champion_family"] is None
    assert scope["champion_promoted_at"] is None
    assert scope["champion_market_gain"] is None
    # The registry reader does not exist yet on this branch: attaching
    # champions is a no-op that leaves the nulls standing.
    evidence_score_receipt._attach_champions(
        object(), [scope], {("BTC", 15): {("binance", "BTCUSDT", "USDT")}})
    assert scope["champion_family"] is None


# ---------------------------------------------------------------- B2-T1

def test_b2_baseline_comparator_alias_and_family_label() -> None:
    report = {
        "actual_learning": {
            "status": "weight_updates_observed",
            "model_version": "prospective-logistic-persistent-v3",
            "latest_weights_sha256_prefix": "abcdef012345",
            "lab": {"status": "recorded"},
        },
    }
    artifacts = receipt._model_artifacts(report, "fresh", None)
    comparator = artifacts["baseline_comparator"]
    assert comparator is artifacts["incumbent"]  # deprecated alias
    assert comparator["family"] == (
        "prospective-logistic-persistent-v3 — baseline (unqualified)")
    assert "xmarket" not in artifacts


# ------------------------------------------------------------- B4a / B4-T1

class _FakeStore:
    """Minimal hot-store stand-in over an in-memory SQLite database."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.database = SimpleNamespace(backend="sqlite")

    def connect(self):
        return _ConnCtx(self._conn)


class _ConnCtx:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __enter__(self) -> sqlite3.Connection:
        return self._conn

    def __exit__(self, *exc) -> bool:
        return False


def _contexts_store() -> _FakeStore:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE perp_market_contexts (
               venue TEXT NOT NULL, contract TEXT NOT NULL,
               quote TEXT NOT NULL, observed_at TEXT NOT NULL,
               mark_price REAL NOT NULL, oracle_price REAL NOT NULL,
               funding_rate REAL NOT NULL,
               open_interest_base REAL NOT NULL,
               PRIMARY KEY (venue, contract, quote, observed_at))""")
    conn.execute(
        """CREATE TABLE perp_market_candles (
               venue TEXT NOT NULL, contract TEXT NOT NULL,
               quote TEXT NOT NULL, interval_minutes INTEGER NOT NULL,
               opened_at TEXT NOT NULL, closed_at TEXT NOT NULL,
               first_observed_at TEXT NOT NULL,
               PRIMARY KEY (venue, contract, quote, interval_minutes,
                            opened_at))""")
    stamp = (NOW - timedelta(hours=1)).isoformat()
    for venue, rows in (("bitget", 3), ("deribit", 2), ("kucoin", 4)):
        for i in range(rows):
            conn.execute(
                "INSERT INTO perp_market_contexts VALUES (?,?,?,?,?,?,?,?)",
                (venue, "BTCUSDT", "USDT",
                 (NOW - timedelta(hours=1, minutes=-i)).isoformat(),
                 100.0, 100.0, 0.0001, 5.0))
    for venue in ("binance", "bybit", "bitget"):
        for i in range(5):
            conn.execute(
                "INSERT INTO perp_market_candles VALUES (?,?,?,?,?,?,?)",
                (venue, "BTCUSDT", "USDT", 5,
                 (NOW - timedelta(hours=2, minutes=5 * i)).isoformat(),
                 (NOW - timedelta(hours=2, minutes=5 * i - 5)).isoformat(),
                 stamp))
    conn.commit()
    return _FakeStore(conn)


def test_b4a_perp_contexts_match_database_counts() -> None:
    store = _contexts_store()
    block = learning_health_receipt._perp_contexts(store, NOW)
    assert block["status"] == "recorded"
    by_venue = {row["venue"]: row for row in block["venues"]}
    assert by_venue["bitget"]["rows_24h"] == 3
    assert by_venue["deribit"]["rows_24h"] == 2
    assert by_venue["kucoin"]["rows_24h"] == 4
    assert by_venue["kucoin"]["contracts"] == 1
    assert by_venue["kucoin"]["latest_observed_at"] == (
        NOW - timedelta(hours=1, minutes=-3)).isoformat()
    # Publisher pass-through preserves the census exactly.
    published = receipt._perp_contexts_summary(block)
    assert published["status"] == "recorded"
    assert {row["venue"]: row["rows_24h"]
            for row in published["venues"]} == {
                "bitget": 3, "deribit": 2, "kucoin": 4}


def test_b4b_venue_streams_retain_relay_venues() -> None:
    store = _contexts_store()
    block = learning_health_receipt._venue_stream_coverage(store, NOW)
    venues = {row["venue"] for row in block["venues"]}
    assert {"binance", "bybit"} <= venues  # the geo-relay venues
    host, _ = receipt.summarize_host({"venue_streams": block})
    published = {row["venue"] for row in host["venue_streams"]["venues"]}
    assert published == venues  # publisher drops no venue


# ---------------------------------------------------------------- B4-T3

def test_b4c_late_window_block_matches_evaluator(monkeypatch) -> None:
    from parlay_bot.perpetuals import fair_value_evaluation
    monkeypatch.setattr(
        fair_value_evaluation, "load_windows", lambda store: [])
    direct = late_window_evaluation.evaluate_late_window([], now=NOW)
    block = live_grading._late_window_block(object(), NOW)
    assert block["status"] == direct["status"] == "ACCRUAL"
    assert block["verdict"] is None
    assert block["floors"]["graded_calls"] == direct["floors"]["calls"]
    assert block["floors"]["distinct_days"] == direct["floors"]["distinct_days"]
    assert block["floors"]["graded_calls"]["need"] == 150
    assert block["floors"]["distinct_days"]["need"] == 21
    assert "Standing, not a verdict" in block["note"]
    assert block["legs"]["mean_net_per_call"]["passing_now"] is False
    assert block["legs"]["both_halves_net"]["passing_now"] is False


def test_b4c_late_window_block_transforms_a_canned_report(monkeypatch) -> None:
    canned = {
        "status": "ACCRUAL", "verdict": None,
        "floors": {
            "calls": {"have": 181, "need": 150},
            "distinct_days": {"have": 4, "need": 21},
            "calls_first_half": {"have": 90, "need": 50},
            "calls_second_half": {"have": 91, "need": 50},
        },
        "standing": {
            "mean_net": 0.0166,
            "mean_net_ci95": {"lower": -0.02224, "upper": 0.06172},
            "first_half_mean_net": 0.01212,
            "second_half_mean_net": 0.02111,
            "adverse_share": None, "preliminary": True,
        },
    }
    from parlay_bot.perpetuals import fair_value_evaluation
    monkeypatch.setattr(
        fair_value_evaluation, "load_windows", lambda store: [])
    monkeypatch.setattr(
        late_window_evaluation, "evaluate_late_window",
        lambda windows, *, now: canned)
    block = live_grading._late_window_block(object(), NOW)
    assert block["floors"]["graded_calls"]["have"] == 181
    leg = block["legs"]["mean_net_per_call"]
    assert leg["value"] == 0.0166
    assert leg["ci95"]["lower"] == -0.02224
    assert leg["passing_now"] is False  # CI crosses zero: not passing
    halves = block["legs"]["both_halves_net"]
    assert halves["first"] == 0.0121 and halves["second"] == 0.0211
    assert halves["first_n"] == 90 and halves["second_n"] == 91
    assert halves["passing_now"] is True
    assert "Standing, not a verdict" in block["note"]


# ---------------------------------------------------------------- B6-T1

def test_b6_publisher_drops_retired_and_xmarket_sections() -> None:
    report = {
        "forecast": {"status": "fresh", "issued": 10},
        "learning": {"status": "fresh", "settled": 9,
                     "math_ok": True, "model_review_ok": True},
        "outcome": "verified",
        "xmarket": {"status": "shadow_issuing", "shadow_rows_24h": 5,
                    "imported_scopes": [{"asset": "BTC"}],
                    "source_coverage": {"fresh_scopes": 2,
                                        "expected_scopes": 2},
                    "scope_progress": []},
        "forward_proof": {
            "status": "recorded", "evaluated_scopes": 3,
            "fresh_scopes": 3, "qualified_paper_scopes": 0,
            "xmarket_v1": {"status": "recorded", "evaluated_scopes": 71,
                           "scopes": [{"asset": "BTC"}]},
        },
        "xmarket_quote_progress": {"status": "recorded", "scopes": []},
        "xmarket_watchdog": {"status": "fresh", "scopes": []},
    }
    host, _ = receipt.summarize_host(report)
    blob = json.dumps(host)
    assert not any(key.startswith("xmarket") for key in host)
    assert "xmarket_v1" not in host["paper_proof"]
    assert '"xmarket' not in blob


def test_b6_candidates_block_excludes_retired_families(monkeypatch) -> None:
    retired = sorted(RETIRED_SHADOW_FAMILIES)[0]
    record = {"candidates": [
        {"candidate_id": retired, "display": "retired pooled",
         "status": "EVALUATED", "verdict": "KILL",
         "evaluated_at": "2026-11-29T00:00:00+00:00"},
        {"candidate_id": "active-candidate", "display": "active",
         "status": "ACCRUAL", "verdict": None,
         "evaluated_at": "2026-11-30T00:00:00+00:00"},
    ]}
    snapshot = json.dumps(record, sort_keys=True)
    from parlay_bot.perpetuals import replay_generation
    monkeypatch.setattr(
        replay_generation, "read_results_for_board",
        lambda store: record)
    block = live_grading._candidates_block(object())
    ids = [c["id"] for c in block["candidates"] + block["stopped_candidates"]]
    assert ids == ["active-candidate"]
    assert block["counts"]["total"] == 1
    assert block["counts"]["killed"] == 0
    # Stored rows untouched: the source record is byte-identical.
    assert json.dumps(record, sort_keys=True) == snapshot


def test_b6_future_proof_denominators_count_active_only(monkeypatch) -> None:
    retired = sorted(RETIRED_SHADOW_FAMILIES)[0]

    def evaluation(name: str, *, qualified: bool) -> dict:
        candidate = {
            "name": name, "valid": True, "targets": 200, "days": 22,
            "eligible_quotes": 190, "closed_quotes": 180,
            "quote_coverage": 0.95, "qualified_paper": qualified,
            "checks": {"future_outcomes": True, "beats_baselines": True,
                       "quote_coverage": True, "after_cost_paper": True,
                       "valid_records": True},
        }
        return {"quote": "USDT", "candidate": candidate, "horizon": 15,
                "fresh": True, "evaluated_at": NOW.isoformat(),
                "age_seconds": 60, "paper_qualified": qualified}

    def fake_progress(store, *, asset, venue, now):
        # One retired and one active evaluation per (venue, asset) call
        # would multiply counts; return each exactly once overall by
        # keying on the first venue/asset pair only.
        if (venue, asset) != ("binance", "BTC"):
            return {"status": "recorded", "evaluations": []}
        return {"status": "recorded", "evaluations": [
            evaluation(retired, qualified=True),
            evaluation("archive_v1", qualified=False),
        ]}

    monkeypatch.setattr(
        learning_health_receipt, "proof_progress", fake_progress)
    monkeypatch.setattr(
        learning_health_receipt, "_reference_venue_coverage",
        lambda store, best, now: {"status": "unavailable"})
    proof = learning_health_receipt._future_proof(object(), NOW)
    assert proof["evaluated_scopes"] == 1  # active only
    assert proof["qualified_paper_scopes"] == 0  # the qualified one retired
    assert proof["best_exact_source"] is not None


# --------------------------------------------------------------- ALL-T1

def test_all_t1_full_payload_stays_under_receipt_cap() -> None:
    host, db = receipt.summarize_host(None)
    host["perp_contexts"] = receipt._perp_contexts_summary({
        "status": "recorded", "venues": [
            {"venue": f"venue{i}", "rows_24h": 100000,
             "contracts": 400,
             "latest_observed_at": "2026-12-01T04:59:00+00:00"}
            for i in range(12)]})
    host["venue_streams"] = receipt._venue_streams_summary({
        "status": "recorded", "venues": [
            {"venue": f"venue{i}", "streams": 400,
             "candles_24h": 100000,
             "latest_observed_at": "2026-12-01T04:59:00+00:00"}
            for i in range(24)]})
    scopes = [{
        "asset": asset, "horizon": horizon, "paired_outcomes": 500,
        "model_brier": 0.25, "baseline_brier": 0.25,
        "market_gain": None, "champion_family": None,
        "champion_promoted_at": None, "champion_market_gain": None,
        "sample_bounded": True, "after_cost_qualified": False,
        "model_version": "prospective-logistic-persistent-v3",
        "sampling_policy": "per-asset-horizon-close-v3",
        "unique_target_windows": 500, "venue_count": 10,
        "within_target_candle_pairs": 0, "minimum_lead_seconds": 1.0,
        "outcome_clock": "target_5m_candle_close",
    } for asset in ("BTC", "ETH", "SOL", "XRP") for horizon in (5, 15, 60)]
    payload = {
        "schema_version": 1, "captured_at": NOW.isoformat(),
        "collection": receipt._collection_block(),
        "sources": receipt.build_source_details(
            host, db, {"status": "unavailable", "reports_considered": None,
                       "latest_report_at": None, "reports": []},
            {"status": "unavailable", "fetched_at": None, "prs": [],
             "runs": []},
            {"status": "observed", "scopes": scopes}, {}),
        "host": host, "database": db,
        "drive": {"status": "unavailable", "reports_considered": None,
                  "latest_report_at": None, "reports": []},
        "github": {"status": "unavailable", "fetched_at": None,
                   "prs": [], "runs": []},
        "performance": {"status": "observed", "scopes": scopes},
        "live_grading": receipt._live_grading_block(None),
    }
    body = json.dumps(payload, separators=(",", ":")).encode()
    receipt._check_receipt_size(body)  # must not raise
    assert len(body) < receipt.RECEIPT_MAX_BYTES
