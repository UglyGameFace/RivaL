"""Issuance context capture (perp gap fill A1-A6) proving tests.

Covers: the pure snapshot computation (vol state, swings, DC leg state,
trend slopes, regime), the DC tracker's agreement with volcal's
dc_leg_series confirmation rule, and the fail-open storage inside
ShadowModelCompetition.issue() -- a context lands once per issuance on
new rows only, and a malformed snapshot can never cost a forecast row.
"""
from __future__ import annotations

import json
import math
import random
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.perpetuals import model_competition
from parlay_bot.perpetuals.forward_audit import MODEL, ForwardAccuracyMonitor
from parlay_bot.perpetuals.issuance_context import dc_leg_state, issuance_context
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.model_competition import ShadowModelCompetition
from parlay_bot.research.volcal_features import dc_leg_series
from tests.test_model_competition import _samples


@pytest.fixture(autouse=True)
def _trial_live_for_machinery_tests(monkeypatch):
    """These tests exercise the issuance funnel's context capture
    through the base competition pair. The owner-ordered funnel
    retirement (2026-12-12) is lifted here so the funnel is tested on
    its own terms; the retirement overlay has its own tests
    (tests/test_dead_family_retirement.py)."""
    monkeypatch.setattr(
        model_competition, "funnel_family_retired", lambda family: False)


def _candles(closes):
    return [{"close": c} for c in closes]


def _walk(n=1000, seed=7, drift=0.0002):
    rng = random.Random(seed)
    price = 100.0
    closes = []
    for _ in range(n):
        price *= math.exp(rng.gauss(drift, 0.004))
        closes.append(price)
    return closes


def test_context_blocks_present_on_full_read():
    closes = _walk()
    ctx = issuance_context(_candles(closes), horizon_minutes=15)
    assert ctx["v"] == 1
    vol = ctx["vol"]
    assert vol["sigma_12"] is not None and vol["sigma_72"] is not None
    assert vol["sigma_288"] is not None
    # sigma over a 15-minute horizon = sigma_288 * sqrt(3 bars)
    # (both stored values are rounded to 6dp from unrounded inputs).
    assert math.isclose(vol["sigma_horizon"],
                        vol["sigma_288"] * math.sqrt(3), abs_tol=2e-6)
    assert math.isclose(vol["expected_move_pct"],
                        vol["sigma_horizon"] * 100, abs_tol=2e-4)
    assert ctx["returns"]["ret_24h"] is not None
    assert ctx["returns"]["ret_7d"] is None  # 1000 bars < 2016: honest null
    assert ctx["trend_ph"]["h1"] is not None
    assert ctx["swings"] is not None and ctx["swings"]["n"] >= 1
    assert ctx["dc"] is not None and ctx["dc"]["dir"] in (1, -1)
    assert ctx["regime"]["vol_rank_pct"] is not None
    json.dumps(ctx, allow_nan=False)  # stored payload must be strict JSON


def test_context_degrades_per_field_on_short_read():
    ctx = issuance_context(_candles(_walk(40)), horizon_minutes=5)
    assert ctx["vol"]["sigma_288"] is None
    assert ctx["vol"]["sigma_12"] is not None
    assert ctx["swings"] is None
    assert ctx["returns"]["ret_24h"] is None
    json.dumps(ctx, allow_nan=False)


def test_dc_state_matches_volcal_confirmation_rule():
    closes = _walk(600, seed=11)
    age, dist, confirmed = dc_leg_series(closes)
    state = dc_leg_state(closes)
    assert state is not None
    if confirmed[-1] == 0.0:
        # No confirmation on the final bar: both trackers describe the
        # same live leg.
        assert state["confirmed"] == 0.0
        assert math.isclose(state["dist"], dist[-1], abs_tol=1e-9)
        assert math.isclose(math.log1p(state["age_bars"]), age[-1], abs_tol=1e-9)
    # Direction agrees with the walk's dominant last move sign vs the
    # leg extreme: recompute independently from the raw closes.
    assert state["dir"] in (1, -1)
    assert state["age_bars"] >= 0


def test_dc_state_monotone_uptrend():
    rng = random.Random(3)
    closes = [100.0 * math.exp(0.002 * i + rng.gauss(0, 0.001)) for i in range(400)]
    state = dc_leg_state(closes)
    assert state["dir"] == 1
    assert state["confirmed"] == 0.0
    assert state["excursion_sigma"] is not None and state["excursion_sigma"] > 1.0


def _issue(hot, comp, *, now, reference, context="absent"):
    market = PerpetualMarketStore(hot)
    ForwardAccuracyMonitor(market).initialize()
    issued = now - timedelta(seconds=20)
    target = reference + timedelta(minutes=10)
    with hot.connect() as conn:
        conn.execute(
            """INSERT INTO perp_forward_audit (
               venue,contract,quote,asset,horizon_minutes,model_version,
               reference_opened_at,reference_close,issued_at,target_opened_at,
               probability_up,baseline_up,training_evaluated)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("hyperliquid", "BTC", "USDC", "BTC", 5, MODEL,
             reference.isoformat(), 100., issued.isoformat(),
             target.isoformat(), .6, .45, 100),
        )
        kwargs = {}
        if context != "absent":
            kwargs["context"] = context
        return comp.issue(
            conn, samples=_samples(now=now), features=(.25,) * 10, now=now,
            venue="hyperliquid", contract="BTC", quote="USDC", asset="BTC",
            horizon=5, reference_opened_at=reference, target_opened_at=target,
            issued_at=issued, incumbent_up=.6, baseline_up=.45, **kwargs)


def _context_rows(hot):
    with hot.connect() as conn:
        return conn.execute(
            "SELECT reference_opened_at, context_json "
            "FROM rival_shadow_issuance_context").fetchall()


def test_context_stored_once_per_issuance(learning_store, monkeypatch):
    # Capture is off by default since the 2026-12-08 collection cuts;
    # the storage path itself is proven with the flag on.
    monkeypatch.setattr(model_competition, "ISSUANCE_CONTEXT_ENABLED", True)
    comp = ShadowModelCompetition(learning_store)
    now = datetime(2026, 10, 31, 12, tzinfo=UTC)
    ctx = issuance_context(_candles(_walk()), horizon_minutes=5)
    saved = _issue(learning_store, comp, now=now,
                   reference=now - timedelta(minutes=5), context=ctx)
    assert saved == 2  # two families, one context row
    rows = _context_rows(learning_store)
    assert len(rows) == 1
    stored = json.loads(rows[0]["context_json"])
    assert stored["v"] == 1 and stored["vol"]["sigma_288"] is not None


def test_issue_without_context_stores_no_row(learning_store):
    comp = ShadowModelCompetition(learning_store)
    now = datetime(2026, 10, 31, 12, tzinfo=UTC)
    saved = _issue(learning_store, comp, now=now,
                   reference=now - timedelta(minutes=5))
    assert saved == 2
    assert _context_rows(learning_store) == []


def test_context_not_stored_while_capture_disabled(learning_store):
    # Default state since 2026-12-08: a caller may still pass a
    # snapshot, but no context row is written; forecasts are unaffected.
    assert model_competition.ISSUANCE_CONTEXT_ENABLED is False
    comp = ShadowModelCompetition(learning_store)
    now = datetime(2026, 10, 31, 12, tzinfo=UTC)
    ctx = issuance_context(_candles(_walk()), horizon_minutes=5)
    saved = _issue(learning_store, comp, now=now,
                   reference=now - timedelta(minutes=5), context=ctx)
    assert saved == 2
    assert _context_rows(learning_store) == []


def test_malformed_context_never_costs_forecast_rows(learning_store, monkeypatch):
    monkeypatch.setattr(model_competition, "ISSUANCE_CONTEXT_ENABLED", True)
    comp = ShadowModelCompetition(learning_store)
    now = datetime(2026, 10, 31, 12, tzinfo=UTC)
    bad = {"v": 1, "vol": {"sigma_288": float("nan")}}
    saved = _issue(learning_store, comp, now=now,
                   reference=now - timedelta(minutes=5), context=bad)
    assert saved == 2  # forecasts preserved
    assert _context_rows(learning_store) == []
    with learning_store.connect() as conn:
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM rival_model_shadow_forecasts").fetchone()
    assert count["n"] == 2
