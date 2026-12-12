"""Gate validation suite: synthetic challengers with KNOWN ground truth
driving the REAL promotion gates (never reimplementations).

The promotion gate had never had a positive case in production (0
promotions ever), so its "yes" side was untested. This suite proves the
verdict machinery end to end:

1. KNOWN EDGE      -- a challenger with a genuine persistent after-cost
                      edge over incumbent + baseline MUST promote.
2. KNOWN NOISE     -- base-rate / confident-random challengers MUST be
                      rejected, on named legs.
3. NOISE SWARM     -- 100 independent noise challengers: the measured
                      false-promotion rate must be zero.
4. WIN-RATE TRAP   -- 90% wins at expensive entries (loses money after
                      costs) MUST be rejected by the after-cost leg
                      while the Brier/calibration legs pass.
5. HOT-THEN-DEAD   -- a real edge that decays to noise MUST be demoted
                      by the live gate; the test measures how many
                      settled decay windows the demotion takes.
6. COVERAGE        -- an edge challenger starved of quotes is rejected
                      on the coverage leg, and the recorder-start
                      alignment makes the leg passable in principle:
                      the achievable ceiling on the aligned denominator
                      is 1.0, while the same window unaligned would cap
                      below the 0.80 bar.
7. MISCALIBRATED   -- perfect ranking, badly calibrated probabilities
                      MUST be caught by the calibration leg while the
                      paired Brier legs pass.

Path A (perpetuals/promotion.py + MultiExchangeResearch) and the
offline archive gates (research/archive_training.py) get the same
known-edge / known-noise treatment.

All generators are deterministic (fixed seeds) and insert rows through
the same tables the live system writes. Verdicts and deciding legs are
asserted from the gate's own recorded evidence.
"""
from __future__ import annotations

import random
from datetime import UTC, date, datetime, time, timedelta

import pytest

from parlay_bot.perpetuals import family_governance
from parlay_bot.perpetuals.family_governance import (
    QUOTE_RECORDER_START,
    FamilyPromotion,
)
from parlay_bot.perpetuals.family_quotes import FamilyQuoteShadow
from parlay_bot.perpetuals.forward_audit import ForwardAccuracyMonitor
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.model_competition import FAMILIES


@pytest.fixture(autouse=True)
def _trial_live_for_machinery_tests(monkeypatch):
    """These tests exercise the promotion gate's mechanics end to end.
    The owner-ordered promotion-trial retirement (2026-12-12) is lifted
    here so the gate is tested on its own terms; the retirement overlay
    has its own tests (tests/test_dead_family_retirement.py)."""
    monkeypatch.setattr(
        family_governance, "promotion_family_retired", lambda family: False)


VENUE = "hyperliquid"
ASSET = "BTC"
CONTRACT = "BTC"
QUOTE = "USDC"
HORIZON = 5
FAMILY = FAMILIES[0]
NOW = datetime(2026, 12, 18, tzinfo=UTC)
FIRST_DAY = date(2026, 11, 27)  # 21 days -> 2026-12-17, all post-recorder


def _init(store):
    market = PerpetualMarketStore(store)
    ForwardAccuracyMonitor(market).initialize()
    FamilyQuoteShadow(store).initialize()


def _side(p: float) -> str:
    return "LONG" if p >= .56 else "SHORT" if p <= .44 else "CASH"


def _targets(first_day: date, n_days: int, per_day: int):
    base = datetime.combine(first_day, time.min, tzinfo=UTC)
    for d in range(n_days):
        for i in range(per_day):
            yield base + timedelta(days=d, minutes=HORIZON * i)


def _seed_family(store, family, rows, *, venue=VENUE):
    """rows: (target, outcome, p_model, p_incumbent, p_baseline,
    gross_challenger | None, gross_incumbent). A None gross writes no
    quote row for that target."""
    with store.connect() as conn:
        for target, y, p, inc, base, gross_c, gross_i in rows:
            issued = target - timedelta(seconds=40)
            reference = target - timedelta(minutes=5)
            settled = target + timedelta(minutes=6)
            conn.execute(
                """INSERT INTO rival_model_shadow_forecasts (
                  venue,contract,quote,asset,horizon_minutes,family,
                  reference_opened_at,issued_at,target_opened_at,
                  probability_up,incumbent_up,baseline_up,
                  training_count,training_sha256,settled_at,outcome_up,
                  model_brier,incumbent_brier,baseline_brier)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (venue, CONTRACT, QUOTE, ASSET, HORIZON, family,
                 reference.isoformat(), issued.isoformat(),
                 target.isoformat(), p, inc, base, 300, "a" * 64,
                 settled.isoformat(), y,
                 (p - y) ** 2, (inc - y) ** 2, (base - y) ** 2),
            )
            if gross_c is None:
                continue
            entry = issued + timedelta(seconds=10)
            exit_at = target + timedelta(minutes=5, seconds=20)
            conn.execute(
                """INSERT INTO rival_family_quote_shadow (
                  venue,contract,quote,asset,horizon_minutes,family,
                  reference_opened_at,issued_at,target_close_at,
                  training_sha256,challenger_up,incumbent_up,
                  challenger_side,incumbent_side,entry_at,
                  entry_bid,entry_ask,quantity,state,
                  exit_at,exit_bid,exit_ask,
                  challenger_gross_bps,incumbent_gross_bps)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (venue, CONTRACT, QUOTE, ASSET, HORIZON, family,
                 reference.isoformat(), issued.isoformat(),
                 (target + timedelta(minutes=5)).isoformat(),
                 "a" * 64, p, inc, _side(p), _side(inc),
                 entry.isoformat(), 100., 100.1, .25, "EXIT_QUOTED",
                 exit_at.isoformat(), 104., 104.1, gross_c, gross_i),
            )


def _gross_for(p: float, y: int, win: float) -> float:
    side = _side(p)
    won = (side == "LONG" and y == 1) or (side == "SHORT" and y == 0)
    return win if won else -win


def edge_rows(seed: int, *, first_day: date = FIRST_DAY, n_days: int = 21,
              per_day: int = 12, win: float = 350.0):
    """Ground truth: latent true probability q in {0.15, 0.85}; the
    challenger reports q exactly, the incumbent and baseline report the
    coin. Expected paired Brier gain ~ +0.12; after-cost gain strongly
    positive. This challenger HAS a real edge by construction."""
    rng = random.Random(seed)
    rows = []
    for target in _targets(first_day, n_days, per_day):
        q = rng.choice([0.15, 0.85])
        y = 1 if rng.random() < q else 0
        rows.append((target, y, q, 0.5, 0.5, _gross_for(q, y, win), 0.0))
    return rows


def confident_noise_rows(seed: int, *, first_day: date = FIRST_DAY,
                         n_days: int = 21, per_day: int = 8,
                         win: float = 350.0):
    """Ground truth: confident probabilities INDEPENDENT of the outcome
    (outcome is a fair coin). Expected Brier gain ~ -0.12, expected
    after-cost gain negative after the cost scenarios. Pure noise."""
    rng = random.Random(seed)
    rows = []
    for target in _targets(first_day, n_days, per_day):
        q = rng.choice([0.15, 0.85])
        y = 1 if rng.random() < 0.5 else 0
        rows.append((target, y, q, 0.5, 0.5, _gross_for(q, y, win), 0.0))
    return rows


def _evaluate(store, now=NOW, venue=VENUE):
    return FamilyPromotion(store).evaluate(
        asset=ASSET, venue=venue, contract=CONTRACT, quote=QUOTE,
        horizon=HORIZON, now=now)


# ---------------------------------------------------------------- case 1

def test_known_edge_promotes(learning_store):
    _init(learning_store)
    _seed_family(learning_store, FAMILY, edge_rows(11))
    result = _evaluate(learning_store)
    evidence = result["families"][FAMILY]
    assert result["status"] == "promoted_paper"
    assert result["selected_family"] == FAMILY
    assert evidence["qualified"]
    assert all(evidence["gate_status"].values()), evidence["gate_status"]
    assert evidence["quote_coverage"] == 1.0
    assert evidence["forward_gain"] > 0.05  # constructed ~ +0.12
    assert evidence["cost_proof"]["severe"]["qualified"]
    owner = FamilyPromotion(learning_store)
    assert owner.selected(
        asset=ASSET, venue=VENUE, contract=CONTRACT, quote=QUOTE,
        horizon=HORIZON, now=NOW) == FAMILY
    champion = owner.champion(
        asset=ASSET, venue=VENUE, contract=CONTRACT, quote=QUOTE,
        horizon=HORIZON)
    assert champion["family"] == FAMILY
    assert champion["promoted_at"] is not None
    assert champion["evidence_ref"] is not None
    assert champion["demoted_at"] is None


# ---------------------------------------------------------------- case 2

def test_known_noise_coin_rejected_on_named_legs(learning_store):
    _init(learning_store)
    rng = random.Random(23)
    rows = [
        (target, 1 if rng.random() < 0.5 else 0, 0.5, 0.5, 0.5, None, 0.0)
        for target in _targets(FIRST_DAY, 21, 8)
    ]
    _seed_family(learning_store, FAMILY, rows)
    result = _evaluate(learning_store)
    evidence = result["families"][FAMILY]
    assert result["status"] == "held"
    assert not evidence["qualified"]
    legs = evidence["gate_status"]
    assert legs["incumbent superiority"] is False
    assert legs["baseline superiority"] is False
    assert legs["calibration"] is False
    assert legs["quotes"] is False


def test_known_noise_confident_rejected(learning_store):
    _init(learning_store)
    _seed_family(learning_store, FAMILY, confident_noise_rows(29))
    result = _evaluate(learning_store)
    evidence = result["families"][FAMILY]
    assert result["status"] == "held"
    assert not evidence["qualified"]
    assert evidence["forward_gain"] < 0  # noise grades below the coin
    assert evidence["gate_status"]["incumbent superiority"] is False
    assert evidence["gate_status"]["after-cost proof"] is False


# ---------------------------------------------------------------- case 3

def test_noise_swarm_false_promotion_rate_is_zero(learning_store):
    _init(learning_store)
    families = [f"factory_noise_{i:03d}" for i in range(100)]
    for i, family in enumerate(families):
        _seed_family(
            learning_store, family, confident_noise_rows(1000 + i))
    result = _evaluate(learning_store)
    qualified = [f for f in families if result["families"][f]["qualified"]]
    assert qualified == [], (
        f"false promotions: {qualified} "
        f"({len(qualified)}/100 noise challengers passed the full gate)")
    assert result["selected_family"] is None
    assert result["status"] == "held"


# ---------------------------------------------------------------- case 4

def test_win_rate_trap_rejected_by_after_cost_leg(learning_store):
    """90% wins at p=0.95 whose quote economics lose money: small wins,
    large losses, before the cost scenarios are even subtracted. The
    Brier and calibration legs pass; the after-cost leg must be the one
    that kills it."""
    _init(learning_store)
    rng = random.Random(37)
    rows = []
    for target in _targets(FIRST_DAY, 21, 12):
        y = 1 if rng.random() < 0.90 else 0
        gross = 30.0 if y == 1 else -400.0
        rows.append((target, y, 0.95, 0.5, 0.5, gross, 0.0))
    _seed_family(learning_store, FAMILY, rows)
    result = _evaluate(learning_store)
    evidence = result["families"][FAMILY]
    legs = evidence["gate_status"]
    assert legs["incumbent superiority"] is True
    assert legs["baseline superiority"] is True
    assert legs["calibration"] is True
    assert legs["quotes"] is True
    assert legs["after-cost proof"] is False
    assert evidence["cost_proof"]["severe"]["qualified"] is False
    assert evidence["cost_proof"]["severe"]["challenger_net_bps"] < 0
    assert not evidence["qualified"]
    assert result["status"] == "held"


# ---------------------------------------------------------------- case 5

def test_hot_then_dead_demotes_and_measures_latency(learning_store):
    _init(learning_store)
    owner = FamilyPromotion(learning_store)
    _seed_family(learning_store, FAMILY, edge_rows(41, per_day=12))
    first = _evaluate(learning_store)
    assert first["status"] == "promoted_paper"
    # The edge dies: from NOW on the family emits confident noise.
    decay_first_day = NOW.date()
    _seed_family(
        learning_store, FAMILY,
        confident_noise_rows(43, first_day=decay_first_day, n_days=21,
                             per_day=8))
    demoted_after_windows = None
    demoted_at_now = None
    for k in range(1, 26):
        # Evaluate an hour into the day so every issued row in scope
        # has causally settled (the live driver evaluates minutes
        # after settlements land, never at the midnight boundary).
        now_k = NOW + timedelta(days=k, hours=1)
        result = _evaluate(learning_store, now=now_k)
        if result["status"] == "demoted":
            demoted_at_now = now_k
            with learning_store.connect() as conn:
                demoted_after_windows = conn.execute(
                    """SELECT COUNT(*) AS n FROM rival_model_shadow_forecasts
                       WHERE family=? AND venue=? AND settled_at IS NOT NULL
                         AND settled_at>? AND settled_at<=?""",
                    (FAMILY, VENUE, NOW.isoformat(), now_k.isoformat()),
                ).fetchone()["n"]
            break
    assert demoted_at_now is not None, "decayed champion was never demoted"
    assert demoted_after_windows is not None and demoted_after_windows > 0
    champion = owner.champion(
        asset=ASSET, venue=VENUE, contract=CONTRACT, quote=QUOTE,
        horizon=HORIZON)
    assert champion["demoted_at"] is not None
    assert owner.selected(
        asset=ASSET, venue=VENUE, contract=CONTRACT, quote=QUOTE,
        horizon=HORIZON, now=demoted_at_now) is None


# ---------------------------------------------------------------- case 6

def test_coverage_starved_edge_rejected_on_quotes_leg(learning_store):
    _init(learning_store)
    rows = edge_rows(53)
    starved = [
        row if i < 100 else (*row[:5], None, 0.0)
        for i, row in enumerate(rows)
    ]
    _seed_family(learning_store, FAMILY, starved)
    result = _evaluate(learning_store)
    evidence = result["families"][FAMILY]
    assert evidence["eligible_quotes"] == len(rows)
    assert evidence["closed_quotes"] == 100
    assert evidence["quote_coverage"] == pytest.approx(100 / len(rows))
    assert evidence["gate_status"]["quotes"] is False
    assert evidence["gate_status"]["incumbent superiority"] is True
    assert not evidence["qualified"]
    assert result["status"] == "held"


def test_coverage_ceiling_recorder_alignment_makes_leg_passable(
        learning_store):
    """The coverage leg's achievable maximum, shown from the gate's own
    evidence. The window spans the venue's quote-recorder start: on the
    raw denominator the same fully-quoted record would cap at
    192/336 = 0.571 -- below the 0.80 bar, i.e. unpassable by
    construction. The recorder-start alignment excludes targets that
    could never have been quoted, and on that aligned denominator the
    ceiling is exactly 1.0: the leg IS passable in principle today."""
    _init(learning_store)
    first_day = date(2026, 11, 8)  # 21 days -> Nov 28, spans the start
    now = datetime(2026, 11, 29, tzinfo=UTC)
    rows = edge_rows(59, first_day=first_day, per_day=16)
    _seed_family(learning_store, FAMILY, rows)
    result = _evaluate(learning_store, now=now)
    evidence = result["families"][FAMILY]
    start = QUOTE_RECORDER_START[VENUE]
    expected_eligible = sum(
        1 for target, *_ in rows
        if target - timedelta(seconds=40) >= start)
    assert 0 < expected_eligible < len(rows)
    assert evidence["targets"] == len(rows)  # paired legs score it all
    assert evidence["eligible_quotes"] == expected_eligible
    assert evidence["closed_quotes"] == expected_eligible
    assert evidence["quote_coverage"] == 1.0  # aligned ceiling reached
    assert evidence["gate_status"]["quotes"] is True
    # The unaligned ceiling for this same record would have failed:
    assert expected_eligible / len(rows) < 0.80


# ---------------------------------------------------------------- case 7

def test_miscalibrated_ranking_rejected_by_calibration_leg(learning_store):
    """Perfect ranking (the true class rates are 0.85 / 0.15 and the
    challenger separates them completely) but the stated probabilities
    are 0.99 / 0.01: ECE ~ 0.14 > 0.10. Paired Brier legs pass; the
    calibration leg must be the killer."""
    _init(learning_store)
    rng = random.Random(67)
    rows = []
    for target in _targets(FIRST_DAY, 21, 12):
        high = rng.random() < 0.5
        true_q = 0.85 if high else 0.15
        p = 0.99 if high else 0.01
        y = 1 if rng.random() < true_q else 0
        rows.append((target, y, p, 0.5, 0.5, _gross_for(p, y, 350.0), 0.0))
    _seed_family(learning_store, FAMILY, rows)
    result = _evaluate(learning_store)
    evidence = result["families"][FAMILY]
    legs = evidence["gate_status"]
    assert legs["incumbent superiority"] is True
    assert legs["baseline superiority"] is True
    assert evidence["calibration_status"] == "not_calibrated"
    assert evidence["ece"] > 0.10
    assert legs["calibration"] is False
    assert not evidence["qualified"]
    assert result["status"] == "held"


# ------------------------------------- daily-track readiness behaviour

async def test_daily_track_gate_blocks_closed_when_readiness_absent(
        tmp_path):
    """The M2A/M6 daily track reads its readiness from the census. With
    the signal absent (today's wired reality: the census carries no
    perp_context section), the sweep's gate must fail CLOSED -- every
    daily entry recorded blocked with the insufficient-history reason,
    nothing fit. With the signal present and true, the gate advances
    to its second, distinct lock (the all-asset daily job does not
    exist yet) -- proving the gate reads the signal rather than
    ignoring it in either direction."""
    import json

    from parlay_bot.research.factory import load_registry
    from parlay_bot.research.weekly_archive import _sweep_factory

    registry = load_registry()
    daily = [e for e in registry.active_entries()
             if e.label == "daily_cross_section"]
    assert daily, "registry must carry the daily-track entries"

    async def run(census, out):
        await _sweep_factory(
            registry, common={}, training={}, census=census, out=out,
            drive=None, asset="BTC", horizon=5, run_id="gate-validation")
        return [json.loads(line)
                for line in (out / "factory-trials.jsonl")
                .read_text().splitlines()]

    rows = await run({}, tmp_path / "absent")
    by_family = {row["family"]: row for row in rows}
    for entry in daily:
        assert by_family[entry.family]["outcome"] == "blocked"
        assert by_family[entry.family]["gate_failures"] == [
            "daily_track: insufficient_context_history"]

    rows = await run({"perp_context": {"daily_track_ready": True}},
                     tmp_path / "ready")
    by_family = {row["family"]: row for row in rows}
    for entry in daily:
        assert by_family[entry.family]["outcome"] == "blocked"
        assert by_family[entry.family]["gate_failures"] == [
            "daily_track: cross-sectional fit requires the all-asset daily job"]


# ------------------------------------------------------- Path A (multi)

def _seed_multi(store, rows, *, horizon=HORIZON):
    """rows: (target, outcome, p_challenger, p_reference, gross_challenger).
    Writes the perp_multi_forward / perp_multi_quote_shadow pair that
    MultiExchangeResearch.report and promotion.evaluate_promotion read."""
    from parlay_bot.perpetuals.multi_exchange import MODEL, MultiExchangeResearch

    MultiExchangeResearch(store).initialize()
    with store.connect() as conn:
        for target, y, p, ref, gross_c in rows:
            issued = target - timedelta(seconds=40)
            settled = target + timedelta(minutes=6)
            conn.execute(
                """INSERT INTO perp_multi_forward (
                  asset,horizon_minutes,target_opened_at,issued_at,
                  model_version,probability_up,reference_probability_up,
                  reference_venue,reference_contract,reference_quote,
                  reference_opened_at,contributor_count,contributors_json,
                  settled_at,outcome_up,challenger_brier,incumbent_brier)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ASSET, horizon, target.isoformat(), issued.isoformat(),
                 MODEL, p, ref, VENUE, CONTRACT, QUOTE,
                 (target - timedelta(minutes=5)).isoformat(), 10, "[]",
                 settled.isoformat(), y, (p - y) ** 2, (ref - y) ** 2),
            )
            entry = issued + timedelta(seconds=10)
            exit_at = target + timedelta(minutes=5, seconds=20)
            conn.execute(
                """INSERT INTO perp_multi_quote_shadow (
                  asset,horizon_minutes,target_opened_at,venue,
                  entry_at,entry_bid,entry_ask,state,
                  exit_at,exit_bid,exit_ask,
                  challenger_gross_bps,incumbent_gross_bps)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ASSET, horizon, target.isoformat(), VENUE,
                 entry.isoformat(), 100., 100.1, "EXIT_QUOTED",
                 exit_at.isoformat(), 104., 104.1, gross_c, 0.0),
            )


def _multi_edge_rows(seed: int, *, per_day: int = 16):
    rng = random.Random(seed)
    rows = []
    for target in _targets(FIRST_DAY, 21, per_day):
        q = rng.choice([0.15, 0.85])
        y = 1 if rng.random() < q else 0
        rows.append((target, y, q, 0.5, _gross_for(q, y, 350.0)))
    return rows


def test_path_a_known_edge_qualifies_and_promotes(learning_store):
    from parlay_bot.perpetuals.multi_exchange import MultiExchangeResearch
    from parlay_bot.perpetuals.promotion import evaluate_promotion

    _seed_multi(learning_store, _multi_edge_rows(71))
    report = MultiExchangeResearch(learning_store).report(
        asset=ASSET, horizon_minutes=HORIZON, now=NOW)
    assert report["model_advantage_qualified"] is True
    assert report["cost_advantage_qualified"] is True
    assert report["calibration"]["status"] == "research_screen_passed"
    assert report["quote_coverage"] == 1.0
    assert report["shadow_candidate_qualified"] is True
    row = evaluate_promotion(
        learning_store, asset=ASSET, horizon=HORIZON, now=NOW)
    assert row["status"] == "promoted"
    assert row["engine"] == "multi"


def test_path_a_known_noise_never_qualifies(learning_store):
    from parlay_bot.perpetuals.multi_exchange import MultiExchangeResearch
    from parlay_bot.perpetuals.promotion import evaluate_promotion

    rng = random.Random(73)
    rows = [
        (target, 1 if rng.random() < 0.5 else 0, 0.5, 0.5, 0.0)
        for target in _targets(FIRST_DAY, 21, 16)
    ]
    _seed_multi(learning_store, rows)
    report = MultiExchangeResearch(learning_store).report(
        asset=ASSET, horizon_minutes=HORIZON, now=NOW)
    assert report["model_advantage_qualified"] is False
    assert report["shadow_candidate_qualified"] is False
    row = evaluate_promotion(
        learning_store, asset=ASSET, horizon=HORIZON, now=NOW)
    assert row["status"] != "promoted"


# --------------------------------------------- offline archive gates

def _archive_frames(seed: int, *, edge: bool, bars: int = 15000):
    """Synthetic 5m frames for archive_training.train_run. The label at
    bar t is close[t+1] > close[t]; when edge is on, the latent signal
    baked into the ret_1 feature genuinely drives that move with true
    probability sigmoid(1.2 * s) -- a correctly specified edge. When
    off, the feature is independent noise."""
    import math

    import pandas as pd

    from parlay_bot.research import archive_features as af

    rng = random.Random(seed)
    index = pd.date_range("2026-08-01", periods=bars, freq="5min", tz="UTC")
    closes = [100.0]
    signal = []
    for t in range(bars):
        s = rng.gauss(0.0, 1.0)
        signal.append(s)
        if t == bars - 1:
            break
        p_up = 1.0 / (1.0 + math.exp(-1.2 * s)) if edge else 0.5
        up = rng.random() < p_up
        closes.append(closes[-1] * (1.001 if up else 0.999))
    candles = pd.DataFrame(
        {"close": closes, "trades": [100] * bars}, index=index)
    features = pd.DataFrame(0.0, index=index, columns=list(af.FEATURES))
    features["ret_1"] = signal
    features["hour_sin"] = [math.sin(2 * math.pi * ts.hour / 24)
                            for ts in index]
    features["hour_cos"] = [math.cos(2 * math.pi * ts.hour / 24)
                            for ts in index]
    features["dow"] = [float(ts.day_of_week) for ts in index]
    features["coin"] = 1.0
    return {"binance|BTCUSDT|USDT": (candles, features)}, index


def _train(frames, index):
    from parlay_bot.research import archive_training

    return archive_training.train_run(
        frames,
        asset="BTC", horizon=5,
        train_end=index[8000], test_start=index[11000],
        trained_through=index[-1],
        provenance={
            "provider_sha256_by_month": {"2026-08": "a" * 64},
            "months_without_provider_hash": [],
            "manifest_sha256_by_month": {},
        },
        code_version="gate-validation",
    )


def test_offline_gate_passes_known_edge(learning_store):
    frames, index = _archive_frames(83, edge=True)
    result = _train(frames, index)
    report = result["report"]
    assert report["gates_passed"], report["gate_failures"]
    assert result["publish_kind"] == "model"
    assert result["artifact"] is not None


def test_offline_gate_rejects_known_noise(learning_store):
    frames, index = _archive_frames(89, edge=False)
    result = _train(frames, index)
    report = result["report"]
    assert not report["gates_passed"]
    assert result["publish_kind"] == "report"
    assert result["artifact"] is None
    assert any("brier_gain" in failure for failure in report["gate_failures"])
